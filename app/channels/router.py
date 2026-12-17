"""Platform-neutral dispatch for Assistant messages and commands."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.backends.base import DISABLED_CHAT_MESSAGE, get_backend_name, is_backend_enabled
from app.briefings import (
    BriefingStore,
    paginate_briefing_for_channel,
    shanghai_today_str,
    validate_briefing_date,
)
from app.enrichment_diagnostics import format_enrichment_error_for_chat
from app.plugins import PluginContext, PluginManager, PluginResult

from .base import (
    _TRAILING_PUNCT,
    _URL,
    Channel,
    InboundMessage,
    OutboundMessage,
    markdown_to_plain_text,
    normalize_session_key,
    sanitize_outbound_urls,
    split_message_chunks,
)
from .coalescer import InboundCoalescer
from .registry import ChannelRegistry

if TYPE_CHECKING:
    from app.agy_runner import AgyStreamEvent
    from app.briefing_service import DailyBriefingService
    from app.config import Settings
    from app.models import AccountSummary, Annotation, ArticleDetail, ArticleSummary, CaptureResult

logger = logging.getLogger(__name__)
_PAGE_TOKEN_RE = re.compile(r"^p?(\d+)$", re.IGNORECASE)
_COMMAND_HELP = {
    "/start": "显示命令帮助",
    "/help": "显示命令帮助",
    "/new": "开始新会话",
    "/compact [instructions]": "压缩当前会话",
    "/model [name|reset]": "查看或切换模型",
    "/deep <prompt>": "使用深度模型",
    "/stop": "停止当前请求",
    "/status": "查看助手状态",
    "/recent": "列出最近的文章",
    "/accounts": "列出公众号",
    "/search <query>": "搜索文章",
    "/note [--article <id>] <content>": "给指定文章或最近收录的文章添加笔记",
    "/brief [日期|list|now|pN]": "查看或生成每日深度简报",
    "/jobs": "查看主动任务",
    "/weblogin": "获取网页端一次性登录链接与登录码",
}
_CORE_COMMANDS = {usage.split()[0] for usage in _COMMAND_HELP}
_DEFAULT_PASSIVE_REPLY_TTL_SECONDS = 300.0
_PENDING_ENRICHMENT_MAX_AGE_SECONDS = 3600.0
_PENDING_ENRICHMENT_MAX_ARTICLES = 512


@dataclass
class _PendingEnrichment:
    channel_name: str
    session_key: str
    reply_to_message_id: str | None
    received_at: float


@dataclass
class _RouterTurnItem:
    channel: Channel
    msg: InboundMessage
    text: str
    force_deep: bool = False


class _Session(Protocol):
    @property
    def active_model(self) -> str: ...

    @property
    def turn_count(self) -> int: ...

    @property
    def last_input_tokens(self) -> int: ...


class _TurnResult(Protocol):
    @property
    def response(self) -> str: ...


class RunnerProtocol(Protocol):
    def get_session(self, session_key: str, /) -> _Session: ...

    def reset_session(self, session_key: str, /) -> None: ...

    def set_model(self, session_key: str, model: str | None, /) -> str: ...

    async def compact_session(
        self, session_key: str, /, instructions: str = ...
    ) -> _TurnResult: ...

    async def cancel_chat(self, session_key: str, /) -> bool: ...

    async def run_turn(
        self,
        session_key: str,
        prompt: str,
        /,
        *,
        force_deep: bool = False,
        on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None,
    ) -> _TurnResult: ...


class _Job(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def enabled(self) -> bool: ...

    @property
    def schedule_expr(self) -> str: ...


class SchedulerProtocol(Protocol):
    def list_jobs(self) -> Sequence[_Job]: ...


class _ArticleStorage(Protocol):
    def list_articles(
        self, *, query: str | None = None, sort: str = "recent", limit: int = 20
    ) -> Sequence[ArticleSummary]: ...

    def list_official_accounts(self) -> Sequence[AccountSummary]: ...

    def get_latest_captured_article(
        self, *, within_minutes: int | None = None
    ) -> ArticleDetail | None: ...

    def get_article(self, article_id: str, /) -> ArticleDetail | None: ...

    def add_annotation(self, article_id: str, content: str, /, *, source: str) -> Annotation: ...


class ArticleServiceProtocol(Protocol):
    @property
    def storage(self) -> _ArticleStorage: ...

    async def capture_url(self, url: str, /, *, source: str) -> CaptureResult: ...

    def add_annotation_by_reply_or_window(
        self, content: str, /, *, source: str
    ) -> tuple[ArticleDetail | None, Annotation | None]: ...


class WebAuthProtocol(Protocol):
    def create_one_time_login(
        self, source_channel: str, ttl_seconds: int = 300
    ) -> tuple[str, str, str]: ...


def extract_urls(text: str) -> list[str]:
    urls = (match.rstrip(_TRAILING_PUNCT) for match in _URL.findall(text))
    return list(dict.fromkeys(url for url in urls if not url.endswith("://")))


def is_pure_url_message(
    text: str, *, urls: list[str] | None = None, has_media: bool = False
) -> bool:
    if has_media or not (extract_urls(text) if urls is None else urls):
        return False
    remaining = _URL.sub("", text)
    return (
        sum(not char.isspace() and unicodedata.category(char)[0] not in "PS" for char in remaining)
        < 4
    )


def parse_command(text: str) -> tuple[str, str] | None:
    text = text.strip()
    if not text.startswith("/"):
        return None
    command, *args = text.split(maxsplit=1)
    command = command.partition("@")[0].lower()
    return (command, args[0] if args else "") if command != "/" else None


def sanitize_assistant_prompt(text: str) -> str:
    stripped = text.lstrip()
    return f"[用户消息] {stripped}" if stripped.startswith("/") else text


class AssistantRouter:
    def __init__(
        self,
        *,
        settings: Settings,
        channel_registry: ChannelRegistry,
        plugin_manager: PluginManager | None = None,
        plugin_context: PluginContext | None = None,
        service: ArticleServiceProtocol | None = None,
        agy_runner: RunnerProtocol | None = None,
        scheduler: SchedulerProtocol | None = None,
        web_auth: WebAuthProtocol | None = None,
        briefing_store: BriefingStore | None = None,
        briefing_service: DailyBriefingService | None = None,
        stream_edit_interval: float = 2.0,
        stream_edit_min_delta: int = 60,
        passive_reply_ttl_seconds: float = _DEFAULT_PASSIVE_REPLY_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.channel_registry = channel_registry
        self.plugin_manager = plugin_manager
        self.service = service
        self.agy_runner = agy_runner
        self.scheduler = scheduler
        self.web_auth = web_auth
        self.briefing_store = briefing_store
        self.briefing_service = briefing_service
        self.stream_edit_interval = stream_edit_interval
        self.stream_edit_min_delta = stream_edit_min_delta
        self.passive_reply_ttl_seconds = passive_reply_ttl_seconds
        self._clock = clock
        self._pending_enrichments: dict[str, list[_PendingEnrichment]] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._coalescer = InboundCoalescer[_RouterTurnItem, list[OutboundMessage]](
            handler=self._run_turn_batch,
            cancelled_result=list,
            text_debounce_ms=settings.message_coalesce_text_ms,
            media_debounce_ms=settings.message_coalesce_media_ms,
            max_wait_ms=settings.message_coalesce_max_wait_ms,
            max_batch_size=settings.message_coalesce_max_batch_size,
            clock=clock,
        )
        self.plugin_context = (
            plugin_context
            if plugin_context is not None
            else PluginContext(settings, channel_registry, service, agy_runner, scheduler, self)
        )

    @staticmethod
    def _format_text(channel: Channel, text: str) -> str:
        if not channel.capabilities.allows_plain_urls:
            text = sanitize_outbound_urls(text)
        if not channel.capabilities.supports_markdown:
            text = markdown_to_plain_text(text)
        return text

    async def send_reply(
        self,
        channel: Channel,
        session_key: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
        parse_mode: str | None = None,
        metadata: dict[str, Any] | None = None,
        reply_all_chunks: bool = False,
    ) -> list[OutboundMessage]:
        if not channel.capabilities.supports_markdown:
            parse_mode = None
        formatted = self._format_text(channel, text)
        chunks = split_message_chunks(formatted, channel.capabilities.max_message_len)
        sent = []
        for index, chunk in enumerate(chunks):
            reply = OutboundMessage(
                session_key,
                chunk,
                reply_to_message_id if (reply_all_chunks or index == 0) else None,
                parse_mode,
                dict(metadata or {}),
            )
            await channel.send_message(reply)
            sent.append(reply)
        return sent

    async def _send_plugin_result(
        self, channel: Channel, msg: InboundMessage, result: PluginResult
    ) -> list[OutboundMessage]:
        reply = result.reply
        if reply is not None:
            return await self.send_reply(
                channel,
                msg.session_key,
                reply.text,
                reply_to_message_id=reply.reply_to_message_id or msg.message_id,
                parse_mode=reply.parse_mode,
                metadata=reply.metadata,
            )
        if result.reply_text is not None:
            return await self.send_reply(
                channel, msg.session_key, result.reply_text, reply_to_message_id=msg.message_id
            )
        return []

    async def handle_message(self, msg: InboundMessage) -> list[OutboundMessage]:
        received_at = self._clock()
        channel = self.channel_registry.get(msg.channel)
        if channel is None:
            logger.warning("Message arrived from unregistered channel %s", msg.channel)
            return []

        command = None if msg.attachments else parse_command(msg.text)
        sent: list[OutboundMessage] = []
        if self.plugin_manager is not None:
            manager = self.plugin_manager
            if command is not None:
                result = await manager.dispatch_command(
                    command[0][1:], command[1], msg, self.plugin_context
                )
                if result is not None and result.handled:
                    sent.extend(await self._send_plugin_result(channel, msg, result))
                    if result.stop_propagation:
                        return sent
            result = await manager.dispatch_message(msg, self.plugin_context)
            if result is not None and result.handled:
                sent.extend(await self._send_plugin_result(channel, msg, result))
                if result.stop_propagation:
                    return sent

        if command is not None and command[0] in _CORE_COMMANDS:
            sent.extend(await self._dispatch_core(channel, msg, *command))
            return sent

        urls = msg.urls or extract_urls(msg.text)
        if self.service is not None and is_pure_url_message(
            msg.text, urls=urls, has_media=bool(msg.attachments)
        ):
            for url in urls:
                article_id = ""
                try:
                    capture = await self.service.capture_url(url, source=msg.channel)
                    article_id = getattr(capture.article, "id", "") or ""
                    if getattr(capture, "enrichment_queued", False) and article_id:
                        self._register_pending_enrichment(
                            article_id=article_id,
                            channel_name=channel.name,
                            session_key=msg.session_key,
                            reply_to_message_id=msg.message_id,
                            received_at=received_at,
                        )
                    confirmation = self._format_capture_confirmation(capture, channel)
                except Exception:
                    logger.exception("URL capture failed on channel %s", msg.channel)
                    confirmation = f"收录失败：{url}"
                sent.extend(
                    await self.send_reply(
                        channel,
                        msg.session_key,
                        confirmation,
                        reply_to_message_id=msg.message_id,
                        metadata={"article_id": article_id} if article_id else None,
                    )
                )
            return sent

        sent.extend(await self._submit_turn(channel, msg, msg.text, force_deep=False))
        return sent

    async def _dispatch_core(
        self, channel: Channel, msg: InboundMessage, command: str, arg: str
    ) -> list[OutboundMessage]:
        runner = self.agy_runner
        if command in {"/start", "/help"}:
            lines = [f"{usage} · {description}" for usage, description in _COMMAND_HELP.items()]
            if self.plugin_manager is not None:
                for name, registration in self.plugin_manager.list_commands().items():
                    lines.append(f"/{name} · {registration.description}".rstrip(" ·"))
            text = "\n".join(lines)
        elif command == "/status":
            text = self._format_status(msg.session_key)
        elif command == "/jobs":
            text = self._format_jobs()
        elif command == "/brief":
            return await self._handle_brief_command(channel, msg, arg)
        elif command == "/weblogin":
            text = self._format_weblogin(channel, msg)
        elif command in {"/recent", "/accounts", "/search", "/note"}:
            quoted_article_id = (
                str(msg.metadata.get("quoted_article_id") or "").strip() or None
                if command == "/note"
                else None
            )
            text = self._article_command(
                command, arg, msg.channel, quoted_article_id=quoted_article_id
            )
        elif command == "/deep" and not arg:
            text = (
                DISABLED_CHAT_MESSAGE
                if runner is not None and not is_backend_enabled(runner)
                else "用法：/deep <prompt>"
            )
        elif runner is None:
            text = "助手暂不可用。"
        elif not is_backend_enabled(runner):
            if command == "/compact":
                result = (
                    await runner.compact_session(msg.session_key, arg)
                    if arg
                    else await runner.compact_session(msg.session_key)
                )
                text = result.response or DISABLED_CHAT_MESSAGE
            elif command == "/deep":
                return await self._run_turn(channel, msg, arg, force_deep=True)
            else:
                text = DISABLED_CHAT_MESSAGE
        elif command == "/deep":
            return await self._submit_turn(channel, msg, arg, force_deep=True)
        elif command == "/new":
            self._coalescer.clear_pending(msg.session_key)
            runner.reset_session(msg.session_key)
            text = "已开始新会话。"
        elif command == "/compact":
            result = (
                await runner.compact_session(msg.session_key, arg)
                if arg
                else await runner.compact_session(msg.session_key)
            )
            text = result.response or "会话压缩未返回结果。"
        elif command == "/model":
            model = (
                runner.set_model(
                    msg.session_key, None if arg.lower() in {"reset", "default"} else arg
                )
                if arg
                else runner.get_session(msg.session_key).active_model
            )
            text = f"当前模型：{model}"
        else:  # /stop
            self._coalescer.clear_pending(msg.session_key)
            cancelled = await runner.cancel_chat(msg.session_key)
            text = "已停止当前请求。" if cancelled else "当前没有运行中的请求。"
        return await self.send_reply(
            channel, msg.session_key, text, reply_to_message_id=msg.message_id
        )

    def _format_status(self, session_key: str) -> str:
        lines = []
        if self.service is not None:
            accounts = self.service.storage.list_official_accounts()
            count = sum(account.article_count for account in accounts)
            lines.append(f"知识库：{count} 篇文章 / {len(accounts)} 个公众号")
        if self.agy_runner is not None:
            backend_name = get_backend_name(self.agy_runner, default="agy")
            if is_backend_enabled(self.agy_runner):
                session = self.agy_runner.get_session(session_key)
                lines.append(
                    f"AI 后端：{backend_name} | 当前模型：{session.active_model} "
                    f"| {session.turn_count} 轮 | 上轮输入 {session.last_input_tokens} tokens"
                )
            else:
                lines.append(f"AI 后端：{backend_name}（纯知识库模式）")
        if self.scheduler is not None:
            jobs = self.scheduler.list_jobs()
            lines.append(f"主动任务：{sum(job.enabled for job in jobs)}/{len(jobs)} 项启用")
        return "\n".join(lines) or "暂无可用的状态信息。"

    def _format_jobs(self) -> str:
        if self.scheduler is None:
            return "调度器暂不可用。"
        lines = []
        for job in self.scheduler.list_jobs():
            raw_targets = getattr(job, "delivery_targets", None)
            if isinstance(raw_targets, (list, tuple)) and raw_targets:
                target_label = ", ".join(str(t) for t in raw_targets if str(t).strip())
            else:
                target = getattr(job, "target_session_key", None)
                legacy_chat_id = getattr(job, "chat_id", None)
                if target is None and isinstance(legacy_chat_id, int):
                    target = normalize_session_key(legacy_chat_id)
                target_label = target or "未指定目标"
            state = "启用" if job.enabled else "停用"
            lines.append(f"• {job.name} · {state} · {job.schedule_expr} · {target_label}")
        return "\n".join(lines) or "暂无主动任务。"

    def _article_web_url(self, article_id: str) -> str:
        return f"{self.settings.normalized_base_url}/articles/{article_id}"

    def _register_pending_enrichment(
        self,
        *,
        article_id: str,
        channel_name: str,
        session_key: str,
        reply_to_message_id: str | None,
        received_at: float,
    ) -> None:
        now = self._clock()
        stale_ids = []
        for existing_id, entries in self._pending_enrichments.items():
            fresh = [
                entry
                for entry in entries
                if now - entry.received_at < _PENDING_ENRICHMENT_MAX_AGE_SECONDS
            ]
            if fresh:
                self._pending_enrichments[existing_id] = fresh
            else:
                stale_ids.append(existing_id)
        for existing_id in stale_ids:
            self._pending_enrichments.pop(existing_id, None)

        entries = [
            entry
            for entry in self._pending_enrichments.get(article_id, [])
            if not (entry.channel_name == channel_name and entry.session_key == session_key)
        ]
        entries.append(
            _PendingEnrichment(
                channel_name=channel_name,
                session_key=session_key,
                reply_to_message_id=reply_to_message_id,
                received_at=received_at,
            )
        )
        self._pending_enrichments[article_id] = entries
        while len(self._pending_enrichments) > _PENDING_ENRICHMENT_MAX_ARTICLES:
            oldest_id = next(iter(self._pending_enrichments))
            self._pending_enrichments.pop(oldest_id, None)

    def _format_capture_confirmation(self, capture: CaptureResult, channel: Channel) -> str:
        article = capture.article
        title = getattr(article, "title", "")
        official_account = getattr(article, "official_account", "")
        image_count = getattr(article, "image_count", None)
        capture_count = getattr(article, "capture_count", 1)
        is_recapture = bool(getattr(capture, "is_recapture", False))
        enrichment_queued = bool(getattr(capture, "enrichment_queued", False))
        article_id = getattr(article, "id", "")

        if is_recapture:
            suffix = (
                f"（第 {capture_count} 次）"
                if isinstance(capture_count, int) and capture_count > 1
                else ""
            )
            lines = [f"已再次收录：{title}{suffix}"]
        else:
            lines = [f"已收录：{title}"]

        meta_parts: list[str] = []
        if official_account:
            meta_parts.append(f"公众号：{official_account}")
        if isinstance(image_count, int):
            meta_parts.append(f"图片 {image_count} 张")
        if meta_parts:
            lines.append(" | ".join(meta_parts))

        if is_recapture:
            summary = getattr(article, "summary", "")
            tags = getattr(article, "tags", None) or []
            annotations = getattr(article, "annotations", None) or []
            if summary:
                lines.append(f"\n摘要：{summary}")
            if tags:
                lines.append("标签：" + " ".join(f"#{tag}" for tag in tags))
            if annotations:
                lines.append("\n近期批注：")
                for ann in annotations[-3:]:
                    lines.append(f"• {ann.content}")
            if enrichment_queued:
                lines.append("\n正在后台自动整理，完成后将自动推送摘要...")
            elif not summary and getattr(article, "status", "") != "enriched":
                lines.append("当前处于纯知识库模式（未启用 AI 自动整理），可使用 /note 追加批注。")
        elif enrichment_queued:
            lines.append("正在后台自动整理，完成后将自动推送摘要...")
        else:
            lines.append("当前处于纯知识库模式（未启用 AI 自动整理），可使用 /note 追加批注。")

        if article_id and channel.capabilities.allows_plain_urls:
            lines.append(f"知识库阅读：{self._article_web_url(article_id)}")
        return "\n".join(lines)

    def _format_enriched_card(self, article: ArticleDetail, channel: Channel) -> str:
        badge = f"（第 {article.capture_count} 次收录）" if article.capture_count > 1 else ""
        if article.status != "enriched":
            lines = [f"📚 整理未完成：{article.title}{badge}"]
            if article.official_account:
                lines.append(f"公众号：{article.official_account}")
            err = format_enrichment_error_for_chat(article.enrichment_error)
            lines.append(f"\n⚠️ 原文与图片已永久存档，但本次自动整理未完成（{err}）。")
        else:
            lines = [f"📚 整理完成：{article.title}{badge}"]
            if article.official_account:
                lines.append(f"公众号：{article.official_account}")
            if article.summary:
                lines.append(f"\n摘要：{article.summary}")
            if article.key_takeaways:
                lines.append("\n核心要点：")
                lines.extend(f"• {item}" for item in article.key_takeaways)
            if article.tags:
                lines.append("\n标签：" + " ".join(f"#{tag}" for tag in article.tags))
            if article.reuse_contexts:
                lines.append("\n复用场景：")
                lines.extend(f"• {ctx}" for ctx in article.reuse_contexts)
            lines.append(f"\n可使用 /note --article {article.id} <内容> 为这篇文章追加笔记。")

        if article.id and channel.capabilities.allows_plain_urls:
            lines.append(f"知识库阅读：{self._article_web_url(article.id)}")
        return "\n".join(lines)

    async def on_enriched(self, article: ArticleDetail) -> None:
        """Deliver completed Enrichment results back to the originating non-Telegram session."""
        targets = self._pending_enrichments.pop(article.id, None)
        if not targets:
            return
        for target in targets:
            channel = self.channel_registry.get(target.channel_name)
            if channel is None:
                continue
            formatted = self._format_text(channel, self._format_enriched_card(article, channel))
            within_passive_window = (
                bool(target.reply_to_message_id)
                and (self._clock() - target.received_at) < self.passive_reply_ttl_seconds
            )
            if within_passive_window:
                chunks = split_message_chunks(formatted, channel.capabilities.max_message_len)
                sent_index = 0
                try:
                    for index, chunk in enumerate(chunks):
                        reply_id = (
                            target.reply_to_message_id
                            if (channel.name == "qq" or index == 0)
                            else None
                        )
                        await channel.send_message(
                            OutboundMessage(
                                target.session_key,
                                chunk,
                                reply_to_message_id=reply_id,
                                metadata={"article_id": article.id},
                            )
                        )
                        sent_index = index + 1
                    continue
                except Exception:
                    logger.warning(
                        "Passive enrichment delivery failed on channel %s for article %s; "
                        "falling back to proactive push",
                        channel.name,
                        article.id,
                        exc_info=True,
                    )
                    if sent_index >= len(chunks):
                        continue
                    if sent_index > 0:
                        formatted = "".join(chunks[sent_index:])

            delivered, _ = await self.channel_registry.send_proactive(
                target.session_key, formatted, article_id=article.id
            )
            if not delivered:
                logger.warning(
                    "Could not deliver enrichment notification for article %s to %s",
                    article.id,
                    target.session_key,
                )

    async def cancel_background_tasks(self) -> None:
        """Cancel and await any background tasks spawned by commands (e.g. `/brief now`)."""
        await self._coalescer.shutdown()
        tasks = list(self._background_tasks)
        self._background_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def wait_for_background_tasks(self) -> None:
        """Await any currently running command background tasks."""
        if self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)

    @staticmethod
    def _parse_brief_args(arg: str) -> tuple[str, str | None, int]:
        """Parse `/brief` arguments into `(mode, date_or_none, page)`."""
        tokens = [t.strip() for t in (arg or "").split() if t.strip()]
        if not tokens:
            return "read", None, 1
        first = tokens[0].lower()
        if first in {"list", "ls", "history"}:
            return "list", None, 1
        if first in {"now", "gen", "generate"}:
            return "now", None, 1

        page_match = _PAGE_TOKEN_RE.fullmatch(first)
        if page_match and len(tokens) == 1:
            return "read", None, max(1, int(page_match.group(1)))

        try:
            date_str = validate_briefing_date(tokens[0])
        except ValueError:
            return "help", None, 1

        page = 1
        if len(tokens) >= 2:
            pm = _PAGE_TOKEN_RE.fullmatch(tokens[1])
            if not pm:
                return "help", None, 1
            page = max(1, int(pm.group(1)))
        return "read", date_str, page

    async def _handle_brief_command(
        self, channel: Channel, msg: InboundMessage, arg: str
    ) -> list[OutboundMessage]:
        store = self.briefing_store or (
            self.briefing_service.store if self.briefing_service is not None else None
        )
        if store is None:
            return await self.send_reply(
                channel,
                msg.session_key,
                "每日简报服务暂不可用。",
                reply_to_message_id=msg.message_id,
            )

        mode, target_date, page = self._parse_brief_args(arg)
        if mode == "help":
            usage = (
                "用法：\n"
                "• /brief · 查看今日深度简报全文\n"
                "• /brief p2 · 查看今日简报第 2 页\n"
                "• /brief YYYY-MM-DD · 查看指定日期简报\n"
                "• /brief list · 查看最近 10 期简报目录\n"
                "• /brief now · 手动触发生成今日简报（若今日已生成则直接返回）"
            )
            return await self.send_reply(
                channel, msg.session_key, usage, reply_to_message_id=msg.message_id
            )

        if mode == "list":
            items = store.list_briefings(limit=10)
            if not items:
                return await self.send_reply(
                    channel,
                    msg.session_key,
                    "还没有已归档的每日简报。可以发送 /brief now 立即生成今日简报。",
                    reply_to_message_id=msg.message_id,
                )
            lines = ["📰 最近归档的每日深度简报"]
            for item in items:
                topic_suffix = f" · 知识：{item.knowledge_topic}" if item.knowledge_topic else ""
                lines.append(
                    f"• {item.date}｜{item.title}（约 {item.reading_minutes} 分钟{topic_suffix}）"
                )
            lines.append("\n发送 /brief YYYY-MM-DD 查看指定日期全文。")
            return await self.send_reply(
                channel, msg.session_key, "\n".join(lines), reply_to_message_id=msg.message_id
            )

        today = shanghai_today_str()
        if mode == "now":
            existing = store.get_briefing(today)
            if existing is not None:
                reply_text = (
                    f"今日深度简报（{today}）已经生成，每天仅保留一篇无需重复生成。\n\n"
                    f"{existing.teaser}"
                )
                return await self.send_reply(
                    channel, msg.session_key, reply_text, reply_to_message_id=msg.message_id
                )

            service = self.briefing_service
            if service is None:
                return await self.send_reply(
                    channel,
                    msg.session_key,
                    "每日简报生成服务暂不可用。",
                    reply_to_message_id=msg.message_id,
                )
            if self.agy_runner is not None and not is_backend_enabled(self.agy_runner):
                return await self.send_reply(
                    channel,
                    msg.session_key,
                    DISABLED_CHAT_MESSAGE,
                    reply_to_message_id=msg.message_id,
                )
            if service.is_generating(today):
                return await self.send_reply(
                    channel,
                    msg.session_key,
                    f"今日深度简报（{today}）正在生成中，请稍候片刻再发 /brief 查看。",
                    reply_to_message_id=msg.message_id,
                )

            ack = await self.send_reply(
                channel,
                msg.session_key,
                f"⏳ 正在联网检索并撰写今日深度简报（{today}），预计需要 2–4 分钟，完成后会自动发给你导读。",
                reply_to_message_id=msg.message_id,
            )

            async def _run_generate() -> None:
                try:
                    gen = await service.generate_for_date(
                        target_session_key=msg.session_key,
                        date=today,
                    )
                    if gen.status in {"generated", "generated_fallback_saved", "already_exists"}:
                        follow_up = gen.teaser
                    elif gen.status == "disabled":
                        follow_up = DISABLED_CHAT_MESSAGE
                    else:
                        follow_up = f"今日深度简报（{today}）生成失败，请稍后重试 /brief now。" + (
                            f"\n原因：{gen.error}" if gen.error else ""
                        )
                    await self.send_reply(
                        channel,
                        msg.session_key,
                        follow_up,
                        reply_to_message_id=msg.message_id,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Background /brief now generation failed for %s", today)

            task = asyncio.create_task(_run_generate(), name=f"brief-now-{today}")
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return ack

        # mode == "read"
        lookup_date = target_date or today
        briefing = store.get_briefing(lookup_date)
        if briefing is None:
            latest = store.get_latest_briefing()
            if target_date is None:
                if self.briefing_service is not None and self.briefing_service.is_generating(today):
                    text = f"今日深度简报（{today}）正在生成中，请稍候片刻再试 /brief。"
                elif latest is not None:
                    text = (
                        f"今日深度简报（{today}）尚未生成。\n"
                        f"可以发送 /brief now 立即生成，或发送 /brief {latest.date} 查看最近一期。"
                    )
                else:
                    text = f"今日深度简报（{today}）尚未生成，可以发送 /brief now 立即生成。"
            else:
                text = f"未找到 {lookup_date} 的每日简报归档。可发送 /brief list 查看已有期数。"
            return await self.send_reply(
                channel, msg.session_key, text, reply_to_message_id=msg.message_id
            )

        caps = channel.capabilities
        max_chunks = 4 if channel.name == "qq" else 8
        chunks, _resolved_page, _total_pages = paginate_briefing_for_channel(
            briefing.body_markdown,
            date=briefing.date,
            title=briefing.title,
            max_chunk_len=caps.max_message_len,
            max_chunks_per_page=max_chunks,
            allow_plain_urls=caps.allows_plain_urls,
            supports_markdown=caps.supports_markdown,
            page=page,
        )
        sent: list[OutboundMessage] = []
        for chunk in chunks:
            reply = OutboundMessage(
                msg.session_key,
                chunk,
                msg.message_id,
                None,
                {},
            )
            await channel.send_message(reply)
            sent.append(reply)
        return sent

    def _format_weblogin(self, channel: Channel, msg: InboundMessage) -> str:
        if self.web_auth is None:
            return "网页登录服务暂不可用。"
        token, code, _expires_at = self.web_auth.create_one_time_login(msg.channel, ttl_seconds=300)
        login_url = f"{self.settings.normalized_base_url}/login/one-time?token={token}"
        caps = channel.capabilities
        allow_urls = bool(caps.allows_plain_urls)
        if channel.name == "qq":
            allow_urls = allow_urls and bool(self.settings.qq_allow_outbound_urls)

        lines = ["🔐 网页知识库一次性登录（5 分钟内有效，仅限单次使用）"]
        if allow_urls:
            if caps.supports_markdown and (
                channel.name != "qq" or bool(self.settings.qq_enable_markdown)
            ):
                lines.append(f"登录链接：[点此确认登录知识库]({login_url})")
            else:
                lines.append(f"登录链接：{login_url}")
            lines.append(f"备用登录码：{code}")
            lines.append("也可在登录页点击「忘记密码？使用一次性登录码」输入上方登录码。")
        else:
            lines.append(f"一次性登录码：{code}")
            lines.append(
                "请打开知识库 /login 页面，点击「忘记密码？使用一次性登录码」并输入上方登录码。"
            )
        lines.append("登录后 10 分钟内，可前往 /settings 页面免旧密码直接重设网页密码。")
        return "\n".join(lines)

    def _article_command(
        self,
        command: str,
        arg: str,
        channel_name: str,
        *,
        quoted_article_id: str | None = None,
    ) -> str:
        if self.service is None:
            return "知识库暂不可用。"
        storage = self.service.storage
        if command == "/note":
            if not arg:
                return "用法：/note <content> 或 /note --article <id> <content>"
            parts = arg.split(maxsplit=2)
            if parts[0] == "--article":
                if len(parts) != 3:
                    return "用法：/note --article <id> <content>"
                _, article_id, content = parts
                article = storage.get_article(article_id)
                missing = "未找到指定文章。"
            else:
                content = arg
                article = (
                    storage.get_article(quoted_article_id)
                    if quoted_article_id is not None
                    else None
                )
                if article is None:
                    article = storage.get_latest_captured_article(within_minutes=None)
                missing = "暂无可添加笔记的文章。"
            if article is None:
                return missing
            storage.add_annotation(article.id, content, source=channel_name)
            return f"已为《{article.title}》添加笔记。"
        if command == "/accounts":
            return (
                "\n".join(
                    f"• {account.name}（{account.article_count} 篇）"
                    for account in storage.list_official_accounts()
                )
                or "暂无公众号。"
            )
        if command == "/search":
            if not arg:
                return "用法：/search <query>"
            articles = storage.list_articles(query=arg, limit=8)
        else:
            articles = storage.list_articles(sort="recent", limit=8)
        return "\n".join(f"• {article.title}" for article in articles) or "暂无相关的文章。"

    async def _submit_turn(
        self, channel: Channel, msg: InboundMessage, text: str, *, force_deep: bool = False
    ) -> list[OutboundMessage]:
        runner = self.agy_runner
        if runner is None:
            return []
        if not is_backend_enabled(runner):
            return await self._run_turn(channel, msg, text, force_deep=force_deep)
        item = _RouterTurnItem(channel=channel, msg=msg, text=text, force_deep=force_deep)
        return await self._coalescer.submit(msg.session_key, item, is_media=bool(msg.attachments))

    async def _run_turn_batch(
        self, session_key: str, items: list[_RouterTurnItem]
    ) -> list[OutboundMessage]:
        anchor = items[-1]
        channel = anchor.channel
        anchor_msg = anchor.msg
        force_deep = any(item.force_deep for item in items)

        text_parts = [sanitize_assistant_prompt(item.text) for item in items if item.text.strip()]
        merged_text = "\n\n".join(text_parts)
        attachments = [att for item in items for att in item.msg.attachments]

        if attachments and not merged_text and all(att.error for att in attachments):
            details = "、".join(f"{att.filename}（{att.error}）" for att in attachments)
            return await self.send_reply(
                channel,
                session_key,
                f"附件下载失败，未能获取内容：{details}",
                reply_to_message_id=anchor_msg.message_id,
                reply_all_chunks=(channel.name == "qq"),
            )

        if attachments:
            has_local = any(att.local_path is not None for att in attachments)
            lines = []
            for att in attachments:
                if att.local_path is not None:
                    lines.append(f"- {att.filename} ({att.local_path})")
                elif att.error:
                    lines.append(f"- {att.filename}（下载失败：{att.error}）")
                else:
                    lines.append(f"- {att.filename}（未下载到本地工作区）")
            if not merged_text:
                merged_text = (
                    "请查看以下附件并结合上下文回答。"
                    if has_local
                    else "用户发送了附件，但未能下载到本地工作区。"
                )
            header = "附件（已保存的文件请用 read_file 查看）：" if has_local else "附件："
            prompt = f"{merged_text}\n\n{header}\n" + "\n".join(lines)
        else:
            prompt = merged_text

        quoted_prefixes = self._build_quoted_context_prefixes(items)
        if quoted_prefixes:
            prefix_block = "\n\n".join(quoted_prefixes)
            prompt = f"{prefix_block}\n\n{prompt}" if prompt else prefix_block

        return await self._run_turn_prompt(
            channel,
            anchor_msg,
            prompt,
            force_deep=force_deep,
        )

    def _build_quoted_context_prefixes(self, items: list[_RouterTurnItem]) -> list[str]:
        prefixes: list[str] = []
        seen_quote_ids: set[str] = set()
        seen_article_ids: set[str] = set()
        has_missing_quote = False
        role_labels = {"assistant": "助手", "user": "用户"}

        for item in items:
            quoted = item.msg.metadata.get("quoted_message")
            if isinstance(quoted, dict):
                quoted_id = str(quoted.get("message_id") or "").strip()
                if quoted_id:
                    if quoted_id in seen_quote_ids:
                        continue
                    seen_quote_ids.add(quoted_id)

                article_id = str(quoted.get("article_id") or "").strip()
                if article_id and self.service is not None and article_id not in seen_article_ids:
                    article = self.service.storage.get_article(article_id)
                    if article is not None:
                        seen_article_ids.add(article.id)
                        prefixes.append(
                            f"[上下文提示：用户正在回复知识库文章《{article.title}》"
                            f"(article_id: {article.id}, 公众号: {article.official_account})；"
                            "如需要原文请调用 wechat-kb.get_article，如需记录批注可调用 wechat-kb.add_annotation]"
                        )

                raw_text = quoted.get("text")
                if isinstance(raw_text, str) and raw_text.strip():
                    snippet = raw_text.strip()
                    if len(snippet) > 600:
                        snippet = snippet[:600].rstrip() + "…"
                    role = str(quoted.get("role") or "").strip().lower()
                    role_label = role_labels.get(role, "历史")
                    prefixes.append(f"[用户引用了之前的{role_label}消息：\n{snippet}\n]")
            elif item.msg.metadata.get("quoted_message_missing"):
                has_missing_quote = True

        if not prefixes and has_missing_quote:
            prefixes.append(
                "[提示：用户引用了一条历史消息，但系统未缓存该消息原文，"
                "请结合当前消息回答或在需要时向用户确认引用内容。]"
            )
        return prefixes

    async def _run_turn(
        self, channel: Channel, msg: InboundMessage, text: str, *, force_deep: bool = False
    ) -> list[OutboundMessage]:
        runner = self.agy_runner
        if runner is None:
            return []
        if not is_backend_enabled(runner):
            result = await runner.run_turn(msg.session_key, text, force_deep=force_deep)
            return await self.send_reply(
                channel,
                msg.session_key,
                result.response or DISABLED_CHAT_MESSAGE,
                reply_to_message_id=msg.message_id,
            )
        return await self._run_turn_batch(
            msg.session_key,
            [_RouterTurnItem(channel=channel, msg=msg, text=text, force_deep=force_deep)],
        )

    async def _run_turn_prompt(
        self,
        channel: Channel,
        msg: InboundMessage,
        prompt: str,
        *,
        force_deep: bool = False,
    ) -> list[OutboundMessage]:
        runner = self.agy_runner
        if runner is None:
            return []
        if channel.capabilities.supports_typing_indicator:
            try:
                await channel.send_typing(msg.session_key)
            except Exception:
                logger.debug("Typing indicator failed on channel %s", channel.name, exc_info=True)

        draft_id: str | None = None
        preview_enabled = True
        last_preview = ""
        deltas: list[str] = []
        total_chars = 0
        last_update_chars = 0
        last_update: float | None = None
        limit = channel.capabilities.max_message_len

        async def on_event(event: AgyStreamEvent) -> None:
            nonlocal \
                draft_id, \
                preview_enabled, \
                last_preview, \
                total_chars, \
                last_update_chars, \
                last_update
            if not preview_enabled or not event.text_delta:
                return
            deltas.append(event.text_delta)
            total_chars += len(event.text_delta)
            now = time.monotonic()
            if last_update is not None and (
                now - last_update < self.stream_edit_interval
                or total_chars - last_update_chars < self.stream_edit_min_delta
            ):
                return
            preview = self._format_text(channel, "".join(deltas))[:limit]
            if not preview.strip() or preview == last_preview:
                return
            last_update, last_update_chars = now, total_chars
            try:
                if draft_id is None:
                    draft_id = await channel.send_message(
                        OutboundMessage(msg.session_key, preview, msg.message_id)
                    )
                    if draft_id is None:
                        preview_enabled = False
                        return
                else:
                    edited = await channel.edit_message(msg.session_key, draft_id, preview)
                    if edited is None:
                        return
                    draft_id = edited
                last_preview = preview
            except Exception:
                logger.warning(
                    "Streaming preview failed on channel %s", channel.name, exc_info=True
                )

        if channel.capabilities.supports_stream_edit:
            result = await runner.run_turn(
                msg.session_key, prompt, force_deep=force_deep, on_event=on_event
            )
        else:
            result = await runner.run_turn(msg.session_key, prompt, force_deep=force_deep)
        final = result.response or "助手未返回内容。"
        if draft_id is not None:
            chunks = split_message_chunks(self._format_text(channel, final), limit)
            try:
                updated = (
                    draft_id
                    if chunks[0] == last_preview
                    else await channel.edit_message(msg.session_key, draft_id, chunks[0])
                )
            except Exception:
                logger.warning(
                    "Could not finalize preview on channel %s", channel.name, exc_info=True
                )
                updated = None
            if updated is not None:
                sent = [OutboundMessage(msg.session_key, chunks[0], msg.message_id)]
                for chunk in chunks[1:]:
                    reply = OutboundMessage(msg.session_key, chunk)
                    await channel.send_message(reply)
                    sent.append(reply)
                return sent
        return await self.send_reply(
            channel,
            msg.session_key,
            final,
            reply_to_message_id=msg.message_id,
            reply_all_chunks=(channel.name == "qq"),
        )
