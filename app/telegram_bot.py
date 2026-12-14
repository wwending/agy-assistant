from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx

from app.backends import (
    DISABLED_CHAT_MESSAGE,
    DISABLED_ENRICHMENT_MESSAGE,
    get_backend_name,
    is_backend_enabled,
)
from app.briefings import BriefingStore, paginate_briefing_for_channel, shanghai_today_str
from app.channels.base import (
    InboundMessage,
    OutboundMessage,
    make_session_key,
    split_message_chunks,
)
from app.channels.coalescer import InboundCoalescer
from app.channels.registry import ChannelRegistry
from app.channels.router import AssistantRouter, parse_command
from app.channels.telegram import TelegramChannel
from app.config import Settings
from app.enrichment_diagnostics import format_enrichment_error_for_chat
from app.models import ArticleDetail
from app.plugins import PluginContext, PluginManager, PluginResult
from app.service import ArticleService

if TYPE_CHECKING:
    from app.agy_runner import AgyRunner, AgyStreamEvent, AgyTurnResult
    from app.backends.base import ChatBackend
    from app.briefing_service import DailyBriefingService
    from app.scheduler import ProactiveScheduler, ScheduledJob
    from app.web_auth import WebAuthStore

logger = logging.getLogger(__name__)

URL_REGEX = re.compile(r"https?://[^\s<>\"']+")
TRAILING_PUNCT = ".,;:!?)】》」』，。！？；：）】>"
TELEGRAM_MAX_MESSAGE_LEN = 4000
TELEGRAM_HARD_MAX_LEN = 4096
DEFAULT_CHUNK_LEN = 3900
DRAFT_PREVIEW_MAX_LEN = 3700
STREAM_EDIT_MIN_INTERVAL = 2.0
STREAM_EDIT_MIN_CHAR_DELTA = 60
DEFAULT_MEDIA_DOWNLOAD_CONCURRENCY = 4
DEFAULT_MEDIA_DOWNLOAD_MAX_ATTEMPTS = 3
DEFAULT_MEDIA_RETRY_MAX_DELAY = 10.0
DEFAULT_SEND_MESSAGE_MAX_ATTEMPTS = 3
DEFAULT_POLL_RESET_THRESHOLD = 3

_RETRYABLE_TRANSPORT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    httpx.TransportError,
    httpx.TimeoutException,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    anyio.EndOfStream,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))

# Characters stripped when testing whether a URL message contains meaningful prose.
_NOISE_CHARS_RE = re.compile(
    r"[\s.,;:!?()\[\]{}<>'\"~`@#$%^&*+\-=_|/\\，。！？；：、（）【】《》「」『』“”‘’—…·～]+"
)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")

KNOWN_BOT_COMMANDS: frozenset[str] = frozenset(
    {
        "/start",
        "/help",
        "/recent",
        "/accounts",
        "/search",
        "/reenrich",
        "/status",
        "/resume",
        "/note",
        "/new",
        "/compact",
        "/model",
        "/deep",
        "/stop",
        "/brief",
        "/jobs",
        "/weblogin",
    }
)

_FENCE_BLOCK_RE = re.compile(r"```([A-Za-z0-9_+\-.]*)[ \t]*\n(.*?)```", re.DOTALL)
_FENCE_LINE_RE = re.compile(r"^[ \t]*```([A-Za-z0-9_+\-.]*)[ \t]*$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*#*$", re.MULTILINE)
_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_(?=\S)([^_\n]+?)(?<=\S)_(?!\w)")


def extract_urls(text: str, entities: list[dict[str, Any]] | None = None) -> list[str]:
    """Extract unique HTTP(S) URLs from message text and Telegram text_link entities."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        cleaned = raw.strip().rstrip(TRAILING_PUNCT)
        if cleaned and cleaned.startswith(("http://", "https://")) and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)

    for match in URL_REGEX.findall(text or ""):
        _add(match)

    for entity in entities or []:
        if entity.get("type") == "text_link" and isinstance(entity.get("url"), str):
            _add(entity["url"])

    return urls


def is_pure_url_message(
    text: str,
    entities: list[dict[str, Any]] | None = None,
    *,
    has_media: bool = False,
) -> bool:
    """Return True when a message contains URL(s), no media, and <4 non-URL prose chars."""
    if has_media:
        return False

    raw_text = text or ""
    urls = extract_urls(raw_text, entities)
    if not urls:
        return False

    # Strip text_link entity spans first (using UTF-16 offsets when valid), then raw URLs.
    working = raw_text
    if entities and raw_text:
        utf16 = raw_text.encode("utf-16-le")
        spans: list[tuple[int, int]] = []
        for ent in entities:
            if ent.get("type") == "text_link":
                off = ent.get("offset")
                length = ent.get("length")
                if isinstance(off, int) and isinstance(length, int) and off >= 0 and length > 0:
                    start_b = off * 2
                    end_b = (off + length) * 2
                    if end_b <= len(utf16):
                        spans.append((start_b, end_b))
        if spans:
            spans.sort()
            pieces: list[bytes] = []
            cursor = 0
            for start_b, end_b in spans:
                if start_b > cursor:
                    pieces.append(utf16[cursor:start_b])
                cursor = max(cursor, end_b)
            if cursor < len(utf16):
                pieces.append(utf16[cursor:])
            working = b"".join(pieces).decode("utf-16-le", errors="ignore")

    without_urls = URL_REGEX.sub("", working)
    residual = _NOISE_CHARS_RE.sub("", without_urls)
    return len(residual) < 4


def sanitize_assistant_prompt(text: str) -> str:
    """Prevent untrusted forwarded text starting with `/` from invoking `agy` slash commands."""
    stripped = (text or "").lstrip()
    if stripped.startswith("/"):
        return f"[用户消息] {stripped}"
    return text


def _strip_html_tags(raw_html: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", raw_html))


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown output into clean, safe Telegram HTML."""
    if not text:
        return ""

    # Normalize CRLF
    working = text.replace("\r\n", "\n").replace("\r", "\n")

    fenced_placeholders: list[tuple[str, str]] = []
    inline_placeholders: list[tuple[str, str]] = []

    def _replace_fence(match: re.Match[str]) -> str:
        lang = (match.group(1) or "").strip()
        code = match.group(2)
        if code.endswith("\n"):
            code = code[:-1]
        escaped_code = html.escape(code, quote=False)
        if lang and re.fullmatch(r"[A-Za-z0-9_+\-.]+", lang):
            rendered = f'<pre><code class="language-{html.escape(lang, quote=True)}">{escaped_code}</code></pre>'
        else:
            rendered = f"<pre><code>{escaped_code}</code></pre>"
        token = f"\x00FENCE{len(fenced_placeholders)}\x00"
        fenced_placeholders.append((token, rendered))
        return token

    working = _FENCE_BLOCK_RE.sub(_replace_fence, working)

    def _replace_inline(match: re.Match[str]) -> str:
        escaped_code = html.escape(match.group(1), quote=False)
        token = f"\x00CODE{len(inline_placeholders)}\x00"
        inline_placeholders.append((token, f"<code>{escaped_code}</code>"))
        return token

    working = _INLINE_CODE_RE.sub(_replace_inline, working)

    # Escape raw HTML characters across all remaining prose.
    working = html.escape(working, quote=False)

    # Convert Markdown links into placeholders so their URLs aren't mangled by bold/italic regexes.
    link_placeholders: list[tuple[str, str]] = []

    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = html.unescape(match.group(2))
        safe_url = html.escape(url, quote=True)
        token = f"\x00LINK{len(link_placeholders)}\x00"
        link_placeholders.append((token, f'<a href="{safe_url}">{label}</a>'))
        return token

    working = _MD_LINK_RE.sub(_replace_link, working)

    # Group consecutive blockquote lines (> ...) into Telegram <blockquote> blocks.
    out_lines: list[str] = []
    quote_buf: list[str] = []

    def _flush_quote() -> None:
        if quote_buf:
            out_lines.append("<blockquote>" + "\n".join(quote_buf) + "</blockquote>")
            quote_buf.clear()

    for line in working.split("\n"):
        if line.startswith("&gt; ") or line == "&gt;":
            quote_buf.append(line[5:] if line.startswith("&gt; ") else "")
        elif line.startswith("&gt;"):
            quote_buf.append(line[4:].lstrip())
        else:
            _flush_quote()
            out_lines.append(line)
    _flush_quote()
    working = "\n".join(out_lines)

    # Headings -> bold lines
    working = _HEADING_RE.sub(r"<b>\1</b>", working)

    # Inline formatting
    working = _BOLD_STAR_RE.sub(r"<b>\1</b>", working)
    working = _BOLD_UNDER_RE.sub(r"<b>\1</b>", working)
    working = _STRIKE_RE.sub(r"<s>\1</s>", working)
    working = _ITALIC_STAR_RE.sub(r"<i>\1</i>", working)
    working = _ITALIC_UNDER_RE.sub(r"<i>\1</i>", working)

    # Restore placeholders (links first in case link label contains inline code)
    for token, rendered in link_placeholders:
        working = working.replace(token, rendered)
    for token, rendered in inline_placeholders:
        working = working.replace(token, rendered)
    for token, rendered in fenced_placeholders:
        working = working.replace(token, rendered)

    return working


def split_markdown_chunks(text: str, max_len: int = DEFAULT_CHUNK_LEN) -> list[str]:
    """Split Markdown text into chunks <= `max_len`, preserving paragraphs & reopening code fences."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) <= max_len:
        return [normalized]

    limit = max(200, int(max_len))
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    in_fence = False
    fence_header = "```"

    def _closing_overhead() -> int:
        return 4 if in_fence else 0  # "\n```"

    def _flush_chunk(*, split_inside_fence: bool) -> None:
        nonlocal current_lines, current_len
        if not current_lines:
            return
        body = "\n".join(current_lines)
        if split_inside_fence:
            body = body + "\n```"
        chunks.append(body.rstrip("\n"))
        if split_inside_fence:
            current_lines = [fence_header]
            current_len = len(fence_header)
        else:
            current_lines = []
            current_len = 0

    lines = normalized.split("\n")
    for line in lines:
        fence_match = _FENCE_LINE_RE.match(line)
        is_fence_toggle = fence_match is not None

        # Handle an individual line that alone cannot fit in an empty chunk.
        max_single_line = max(50, limit - (len(fence_header) + 1 if in_fence else 0) - 4)
        if len(line) > max_single_line and not is_fence_toggle:
            if current_lines:
                _flush_chunk(split_inside_fence=in_fence)
            remaining = line
            while len(remaining) > max_single_line:
                piece = remaining[:max_single_line]
                remaining = remaining[max_single_line:]
                current_lines.append(piece)
                current_len += len(piece) + (1 if len(current_lines) > 1 else 0)
                _flush_chunk(split_inside_fence=in_fence)
            if remaining:
                current_lines.append(remaining)
                current_len += len(remaining) + (1 if len(current_lines) > 1 else 0)
            continue

        added_len = len(line) + (1 if current_lines else 0)
        projected = current_len + added_len + (_closing_overhead() if not is_fence_toggle else 0)

        if current_lines and projected > limit:
            # Prefer breaking at the last blank line outside a code fence when available.
            if not in_fence:
                blank_idx: int | None = None
                for idx in range(len(current_lines) - 1, 0, -1):
                    if current_lines[idx].strip() == "":
                        blank_idx = idx
                        break
                if blank_idx is not None and blank_idx >= len(current_lines) // 3:
                    head = "\n".join(current_lines[:blank_idx]).rstrip("\n")
                    tail_lines = current_lines[blank_idx + 1 :]
                    if head:
                        chunks.append(head)
                    current_lines = list(tail_lines)
                    current_len = sum(len(x) for x in current_lines) + max(
                        0, len(current_lines) - 1
                    )
                    # Check if line fits now; if still too large, flush tail too.
                    added_after = len(line) + (1 if current_lines else 0)
                    if current_lines and current_len + added_after > limit:
                        _flush_chunk(split_inside_fence=False)
                else:
                    _flush_chunk(split_inside_fence=False)
            else:
                _flush_chunk(split_inside_fence=True)

        current_lines.append(line)
        current_len += len(line) + (1 if len(current_lines) > 1 else 0)

        if is_fence_toggle:
            if not in_fence:
                in_fence = True
                lang = (fence_match.group(1) or "").strip() if fence_match else ""
                fence_header = f"```{lang}" if lang else "```"
            else:
                in_fence = False
                fence_header = "```"

    if current_lines:
        body = "\n".join(current_lines)
        if in_fence:
            body = body + "\n```"
        cleaned = body.strip("\n")
        if cleaned:
            chunks.append(cleaned)

    return chunks or [""]


def _render_markdown_chunks_for_telegram(
    text: str, max_chunk_len: int = DEFAULT_CHUNK_LEN
) -> list[tuple[str, str]]:
    """Split Markdown and convert each chunk to `(telegram_html, plain_fallback)` <= 4096 chars."""
    result: list[tuple[str, str]] = []

    def _process(segment: str, limit: int) -> None:
        for md_chunk in split_markdown_chunks(segment, max_len=limit):
            rendered = markdown_to_telegram_html(md_chunk)
            if len(rendered) <= TELEGRAM_HARD_MAX_LEN or limit <= 500:
                if len(rendered) > TELEGRAM_HARD_MAX_LEN:
                    plain = (
                        md_chunk[: TELEGRAM_HARD_MAX_LEN - 20].rstrip() + "\n...(内容过长已截断)"
                    )
                    result.append((html.escape(plain, quote=False), plain))
                else:
                    result.append((rendered, md_chunk))
            else:
                # Re-split Markdown tighter to account for HTML tag / entity expansion.
                ratio = TELEGRAM_MAX_MESSAGE_LEN / max(len(rendered), 1)
                next_limit = max(500, min(limit - 300, int(len(md_chunk) * ratio * 0.9)))
                _process(md_chunk, next_limit)

    _process(text, max_chunk_len)
    return result


def _truncate_text(text: str, max_len: int = TELEGRAM_MAX_MESSAGE_LEN) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 20].rstrip() + "\n...(内容过长已截断)"


def _is_pid_running(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _sanitize_filename(name: str, fallback: str = "attachment.bin") -> str:
    base = Path(name or "").name.strip()
    if not base:
        base = fallback
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 80:
        stem = Path(cleaned).stem[:64].rstrip("._") or "file"
        suffix = Path(cleaned).suffix[:15]
        cleaned = f"{stem}{suffix}"
    return cleaned


def _parse_retry_after(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        delay = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(delay) or delay <= 0:
        return None
    return delay


def _media_retry_delay(attempt: int, retry_after: float | None) -> float:
    if retry_after is not None:
        return min(max(retry_after, 0.1), DEFAULT_MEDIA_RETRY_MAX_DELAY)
    return min(0.5 * attempt, DEFAULT_MEDIA_RETRY_MAX_DELAY)


def _format_shanghai_time(iso_str: str | None) -> str:
    if not iso_str:
        return "—"
    try:
        normalized = iso_str[:-1] + "+00:00" if iso_str.endswith(("Z", "z")) else iso_str
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(SHANGHAI_TZ).strftime("%m-%d %H:%M")
    except ValueError:
        return iso_str


@dataclass
class _TelegramTurnItem:
    chat_id: int
    user_msg_id: int
    text: str
    message: dict[str, Any]
    force_deep: bool = False


class TelegramBot:
    """Unified Telegram Bot adapter for the Knowledge Base and AGY Personal Assistant."""

    def __init__(
        self,
        settings: Settings,
        service: ArticleService,
        agy_runner: ChatBackend | AgyRunner | None = None,
        scheduler: ProactiveScheduler | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        web_auth: WebAuthStore | None = None,
        plugin_manager: PluginManager | None = None,
        plugin_context: PluginContext | None = None,
        briefing_store: BriefingStore | None = None,
        briefing_service: DailyBriefingService | None = None,
    ) -> None:
        self.settings = settings
        self.service = service
        self.storage = service.storage
        self.agy_runner = agy_runner
        self.scheduler = scheduler
        self.web_auth = web_auth
        self.plugin_manager = plugin_manager
        self.plugin_context = plugin_context
        self.briefing_store = briefing_store
        self.briefing_service = briefing_service
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._poll_client: httpx.AsyncClient | None = client
        self._client_reset_lock = asyncio.Lock()
        self._client_inflight: dict[int, int] = {}
        self._retired_clients: dict[int, httpx.AsyncClient] = {}
        self._media_download_semaphore = asyncio.Semaphore(DEFAULT_MEDIA_DOWNLOAD_CONCURRENCY)
        self._media_download_max_attempts = DEFAULT_MEDIA_DOWNLOAD_MAX_ATTEMPTS
        self._media_retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._send_message_max_attempts = DEFAULT_SEND_MESSAGE_MAX_ATTEMPTS
        self._send_retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._poll_reset_threshold = DEFAULT_POLL_RESET_THRESHOLD
        self._poll_task: asyncio.Task[None] | None = None
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._offset: int | None = None
        # article_id -> (chat_id, message_id_to_edit_or_None)
        self._pending_enrichment: dict[str, tuple[int, int | None]] = {}
        self._article_chat_ids: dict[str, int] = {}
        self._stream_edit_interval = STREAM_EDIT_MIN_INTERVAL
        self._typing_interval = 4.0
        self._coalescer = InboundCoalescer[_TelegramTurnItem, None](
            handler=self._handle_assistant_turn_batch,
            cancelled_result=lambda: None,
            text_debounce_ms=settings.message_coalesce_text_ms,
            media_debounce_ms=settings.message_coalesce_media_ms,
            max_wait_ms=settings.message_coalesce_max_wait_ms,
            max_batch_size=settings.message_coalesce_max_batch_size,
        )

    @property
    def is_configured(self) -> bool:
        return bool((self.settings.telegram_bot_token or "").strip())

    @property
    def _assistant_name(self) -> str:
        return (self.settings.assistant_name or "Assistant").strip() or "Assistant"

    def _api_url(self, method: str) -> str:
        token = self.settings.telegram_bot_token.strip()
        return f"https://api.telegram.org/bot{token}/{method}"

    def _file_download_url(self, file_path: str) -> str:
        token = self.settings.telegram_bot_token.strip()
        return f"https://api.telegram.org/file/bot{token}/{file_path.lstrip('/')}"

    def _article_web_url(self, article_id: str) -> str:
        base = self.settings.public_base_url.rstrip("/")
        return f"{base}/articles/{article_id}"

    def is_allowed(self, user_id: int | None) -> bool:
        allowed = self.settings.allowed_tg_ids
        if not allowed or user_id is None:
            return False
        return user_id in allowed

    def _redact_token(self, text: str) -> str:
        token = (self.settings.telegram_bot_token or "").strip()
        if not token:
            return text
        return text.replace(token, "<redacted>")

    def _format_exception(self, exc: BaseException) -> str:
        detail = self._redact_token(str(exc)).strip()
        return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__

    def _format_media_error(self, exc: BaseException) -> str:
        if type(exc) is RuntimeError:
            detail = self._redact_token(str(exc)).strip()
            if detail:
                return detail
        return self._format_exception(exc)

    def _create_http_client(self) -> httpx.AsyncClient:
        proxy = (self.settings.http_proxy or "").strip() or None
        return httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(45.0, connect=15.0),
        )

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = self._create_http_client()
        return self._client

    def _get_poll_client(self) -> httpx.AsyncClient:
        if self._poll_client is None:
            self._poll_client = self._create_http_client()
        return self._poll_client

    async def _close_client_safely(self, client: httpx.AsyncClient) -> None:
        if client is self._external_client:
            return
        try:
            await client.aclose()
        except Exception as exc:
            logger.debug(
                "Ignoring error closing stale Telegram HTTP client: %s", type(exc).__name__
            )

    @asynccontextmanager
    async def _borrow_client(self, *, poll: bool = False) -> AsyncIterator[httpx.AsyncClient]:
        client = self._get_poll_client() if poll else self._get_client()
        managed = self._external_client is None and client is not self._external_client
        cid = id(client)
        if managed:
            self._client_inflight[cid] = self._client_inflight.get(cid, 0) + 1
        try:
            yield client
        finally:
            retired: httpx.AsyncClient | None = None
            if managed:
                remaining = self._client_inflight.get(cid, 0) - 1
                if remaining > 0:
                    self._client_inflight[cid] = remaining
                else:
                    self._client_inflight.pop(cid, None)
                    retired = self._retired_clients.pop(cid, None)
            if retired is not None:
                await self._close_client_safely(retired)

    async def _reset_client(
        self, *, failed_client: httpx.AsyncClient | None = None, poll: bool = False
    ) -> bool:
        """Detach an internally managed `httpx.AsyncClient` and close it only once idle."""
        if self._external_client is not None:
            return False
        close_now: httpx.AsyncClient | None = None
        async with self._client_reset_lock:
            current = self._poll_client if poll else self._client
            if current is None:
                return False
            if failed_client is not None and current is not failed_client:
                return False
            if poll:
                self._poll_client = None
            else:
                self._client = None
            cid = id(current)
            if self._client_inflight.get(cid, 0) > 0:
                self._retired_clients[cid] = current
            else:
                close_now = current
        kind = "polling" if poll else "API"
        if close_now is not None:
            await self._close_client_safely(close_now)
            logger.info("Rebuilt Telegram %s HTTP client after transport/pool error", kind)
        else:
            logger.info(
                "Detached busy Telegram %s HTTP client after transport/pool error; closing once idle",
                kind,
            )
        return True

    async def _api_call_raw(
        self, method: str, payload: dict[str, Any]
    ) -> tuple[Any | None, str | None, bool, float | None]:
        if not self.is_configured and self._external_client is None:
            return None, "bot not configured", False, None
        failed_client: httpx.AsyncClient | None = None
        try:
            async with self._borrow_client() as client:
                failed_client = client
                resp = await client.post(self._api_url(method), json=payload)
            try:
                data = resp.json()
            except Exception:
                data = None
            if isinstance(data, dict):
                if data.get("ok"):
                    return data.get("result"), None, False, None
                desc = self._redact_token(
                    str(data.get("description") or f"HTTP {resp.status_code}")
                )
                params = data.get("parameters")
                retry_after = (
                    _parse_retry_after(params.get("retry_after"))
                    if isinstance(params, dict)
                    else None
                )
                if retry_after is None:
                    retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                retryable = (
                    resp.status_code == 429
                    or data.get("error_code") == 429
                    or resp.status_code >= 500
                )
                logger.warning("Telegram API %s returned not ok: %s", method, desc)
                return None, desc, retryable, retry_after
            if resp.status_code == 429 or resp.status_code >= 500:
                retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                desc = f"HTTP {resp.status_code}"
                logger.warning("Telegram API %s returned %s", method, desc)
                return None, desc, True, retry_after
            if resp.status_code >= 400:
                desc = f"HTTP {resp.status_code}"
                logger.warning("Telegram API %s returned %s", method, desc)
                return None, desc, False, None
            return None, f"Unexpected Telegram response for {method}", False, None
        except _RETRYABLE_TRANSPORT_EXCEPTIONS as exc:
            formatted = self._format_exception(exc)
            logger.warning("Telegram API %s failed: %s", method, formatted)
            if failed_client is not None:
                await self._reset_client(failed_client=failed_client)
            return None, formatted, True, None
        except httpx.HTTPError as exc:
            formatted = self._format_exception(exc)
            logger.warning("Telegram API %s failed: %s", method, formatted)
            return None, formatted, False, None
        except Exception as exc:
            formatted = self._format_exception(exc)
            logger.warning("Telegram API %s failed: %s", method, formatted)
            return None, formatted, False, None

    async def _api_call_with_retry(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        max_attempts: int,
        sleep_fn: Callable[[float], Awaitable[None]],
    ) -> tuple[Any | None, str | None, bool]:
        if (
            "_api_call_detail" in self.__dict__
            or type(self)._api_call_detail is not TelegramBot._api_call_detail
        ):
            result, error = await self._api_call_detail(method, payload)
            return result, error, False
        attempts = max(1, int(max_attempts))
        last_error: str | None = None
        last_retryable = False
        for attempt in range(1, attempts + 1):
            result, error, retryable, retry_after = await self._api_call_raw(method, payload)
            if result is not None:
                return result, None, False
            last_error = error
            last_retryable = retryable
            if retryable and attempt < attempts:
                await sleep_fn(_media_retry_delay(attempt, retry_after))
                continue
            return None, error, retryable
        return None, last_error, last_retryable

    async def _api_call_detail(
        self, method: str, payload: dict[str, Any]
    ) -> tuple[Any | None, str | None]:
        result, error, _, _ = await self._api_call_raw(method, payload)
        return result, error

    async def _api_call(self, method: str, payload: dict[str, Any]) -> Any | None:
        result, _ = await self._api_call_detail(method, payload)
        return result

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        await self._api_call("sendChatAction", {"chat_id": chat_id, "action": action})

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
        parse_mode: str | None = "HTML",
        fallback_plain_text: str | None = None,
    ) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": _truncate_text(
                text, TELEGRAM_HARD_MAX_LEN if parse_mode is None else TELEGRAM_MAX_MESSAGE_LEN
            ),
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        result, error, retryable = await self._api_call_with_retry(
            "sendMessage",
            payload,
            max_attempts=self._send_message_max_attempts,
            sleep_fn=self._send_retry_sleep,
        )
        if (
            result is None
            and not retryable
            and parse_mode == "HTML"
            and error
            and "bot not configured" not in error
        ):
            # Automatic fallback to plain text when Telegram rejects HTML markup.
            plain_payload = dict(payload)
            plain_payload.pop("parse_mode", None)
            plain_text = (
                fallback_plain_text if fallback_plain_text is not None else _strip_html_tags(text)
            )
            plain_payload["text"] = _truncate_text(plain_text, TELEGRAM_MAX_MESSAGE_LEN)
            result, _, _ = await self._api_call_with_retry(
                "sendMessage",
                plain_payload,
                max_attempts=self._send_message_max_attempts,
                sleep_fn=self._send_retry_sleep,
            )

        if isinstance(result, dict):
            msg_id = result.get("message_id")
            return int(msg_id) if msg_id is not None else None
        return None

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
        parse_mode: str | None = "HTML",
        fallback_plain_text: str | None = None,
    ) -> int | None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": _truncate_text(
                text, TELEGRAM_HARD_MAX_LEN if parse_mode is None else TELEGRAM_MAX_MESSAGE_LEN
            ),
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        result, error = await self._api_call_detail("editMessageText", payload)
        if result is None and error and "message is not modified" in error.lower():
            return message_id

        if result is None and parse_mode == "HTML" and error and "bot not configured" not in error:
            plain_payload = dict(payload)
            plain_payload.pop("parse_mode", None)
            plain_text = (
                fallback_plain_text if fallback_plain_text is not None else _strip_html_tags(text)
            )
            plain_payload["text"] = _truncate_text(plain_text, TELEGRAM_MAX_MESSAGE_LEN)
            result, err2 = await self._api_call_detail("editMessageText", plain_payload)
            if result is None and err2 and "message is not modified" in err2.lower():
                return message_id

        if isinstance(result, dict):
            msg_id = result.get("message_id")
            return int(msg_id) if msg_id is not None else message_id
        return None

    async def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        await self._api_call("answerCallbackQuery", payload)

    async def send_proactive_message(self, chat_id: int, text: str) -> bool:
        """Render Markdown to Telegram HTML and send in clean <=3900-char chunks."""
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        chunks = _render_markdown_chunks_for_telegram(cleaned, max_chunk_len=DEFAULT_CHUNK_LEN)
        delivered = False
        for chunk_html, chunk_plain in chunks:
            sent_id = await self.send_message(
                chat_id,
                chunk_html,
                parse_mode="HTML",
                fallback_plain_text=chunk_plain,
            )
            # A partially delivered message should stay on the bound channel.
            delivered = delivered or sent_id is not None
        return delivered

    async def start(self) -> None:
        if not self.is_configured:
            logger.warning("TELEGRAM_BOT_TOKEN is empty; Telegram Bot polling is disabled.")
            return
        if not self.settings.allowed_tg_ids:
            logger.warning(
                "ALLOWED_TELEGRAM_USER_IDS is empty; Telegram Bot will ignore all users."
            )
        if self._poll_task is not None and not self._poll_task.done():
            return
        self._stopping = False
        self._poll_task = asyncio.create_task(self._poll_loop(), name="telegram-bot-poll")
        logger.info("Telegram Bot long-polling started.")

    async def stop(self) -> None:
        self._stopping = True
        await self._coalescer.shutdown()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        for task in list(self._inflight_tasks):
            task.cancel()
        if self._inflight_tasks:
            await asyncio.gather(*self._inflight_tasks, return_exceptions=True)
            self._inflight_tasks.clear()
        if self._external_client is None:
            clients_to_close: dict[int, httpx.AsyncClient] = {}
            for candidate in (self._client, self._poll_client, *self._retired_clients.values()):
                if candidate is not None:
                    clients_to_close[id(candidate)] = candidate
            self._client = None
            self._poll_client = None
            self._retired_clients.clear()
            self._client_inflight.clear()
            for client in clients_to_close.values():
                await self._close_client_safely(client)

    def _spawn_update_task(self, update: dict[str, Any]) -> None:
        update_id = update.get("update_id")

        async def _runner() -> None:
            try:
                await self.handle_update(update)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error handling Telegram update %s", update_id)

        task = asyncio.create_task(_runner(), name=f"tg-update-{update_id}")
        self._inflight_tasks.add(task)
        task.add_done_callback(self._inflight_tasks.discard)

    async def _poll_loop(self) -> None:
        backoff = 1.0
        consecutive_transport_errors = 0
        while not self._stopping:
            client: httpx.AsyncClient | None = None
            try:
                payload: dict[str, Any] = {
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                }
                if self._offset is not None:
                    payload["offset"] = self._offset
                async with self._borrow_client(poll=True) as poll_client:
                    client = poll_client
                    resp = await poll_client.post(
                        self._api_url("getUpdates"),
                        json=payload,
                        timeout=httpx.Timeout(35.0, connect=15.0),
                    )
                resp.raise_for_status()
                data = resp.json()
                if not data.get("ok"):
                    logger.warning("Telegram getUpdates not ok: %s", data)
                    consecutive_transport_errors = 0
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue

                backoff = 1.0
                consecutive_transport_errors = 0
                for update in data.get("result", []):
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        self._offset = update_id + 1
                    # Dispatch asynchronously so `/stop` and concurrent updates never block polling.
                    self._spawn_update_task(update)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Telegram polling error: %s", self._format_exception(exc))
                if isinstance(
                    exc, (httpx.PoolTimeout, anyio.ClosedResourceError, anyio.BrokenResourceError)
                ):
                    await self._reset_client(failed_client=client, poll=True)
                    consecutive_transport_errors = 0
                elif isinstance(exc, _RETRYABLE_TRANSPORT_EXCEPTIONS):
                    consecutive_transport_errors += 1
                    if consecutive_transport_errors >= self._poll_reset_threshold:
                        await self._reset_client(failed_client=client, poll=True)
                        consecutive_transport_errors = 0
                else:
                    consecutive_transport_errors = 0
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update and isinstance(update["callback_query"], dict):
            await self._handle_callback_query(update["callback_query"])
            return
        if "message" in update and isinstance(update["message"], dict):
            await self._handle_message(update["message"])

    @staticmethod
    def _has_media(message: dict[str, Any]) -> bool:
        photo = message.get("photo")
        document = message.get("document")
        has_photo = isinstance(photo, list) and len(photo) > 0
        has_doc = isinstance(document, dict) and bool(document.get("file_id"))
        return has_photo or has_doc

    async def _handle_message(self, message: dict[str, Any]) -> None:
        sender = message.get("from") or {}
        user_id = sender.get("id")
        if not self.is_allowed(user_id if isinstance(user_id, int) else None):
            logger.debug("Ignoring Telegram message from unauthorized user_id=%s", user_id)
            return

        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        msg_id = message.get("message_id")
        if not isinstance(chat_id, int) or not isinstance(msg_id, int):
            return

        text = (message.get("text") or message.get("caption") or "").strip()
        entities = message.get("entities") or message.get("caption_entities") or []
        has_media = self._has_media(message)
        if not text and not entities and not has_media:
            return

        if self.plugin_manager is not None:
            reply_id = (message.get("reply_to_message") or {}).get("message_id")
            inbound = InboundMessage(
                channel="telegram",
                session_key=make_session_key("telegram", chat_id),
                sender_id=str(user_id),
                chat_id=str(chat_id),
                chat_type="private" if chat.get("type", "private") == "private" else "group",
                text=text,
                message_id=str(msg_id),
                reply_to_message_id=str(reply_id) if isinstance(reply_id, int) else None,
                urls=extract_urls(text, entities),
                raw=message,
            )
            if await self._dispatch_plugins(inbound, has_media=has_media):
                return

        # Route 2 & 3: Explicit Bot Commands (including `/note`, KB commands, and Assistant commands).
        if not has_media and text.startswith("/"):
            cmd = text.split(None, 1)[0].split("@", 1)[0].lower()
            if cmd in KNOWN_BOT_COMMANDS or self.agy_runner is None:
                await self._handle_command(
                    chat_id=chat_id,
                    user_msg_id=msg_id,
                    text=text,
                    message=message,
                )
                return

        # Route 1: Pure URL message -> fast Knowledge Base Capture (zero interactive chat latency).
        # Also keeps legacy URL capture fallback when `agy_runner is None`.
        urls = extract_urls(text, entities)
        if urls and (
            is_pure_url_message(text, entities, has_media=has_media)
            or (self.agy_runner is None and not has_media)
        ):
            for url in urls:
                await self._handle_url_capture(
                    chat_id=chat_id,
                    user_msg_id=msg_id,
                    url=url,
                )
            return

        # Route 4: Everything else -> Assistant (`agy_runner.run_turn`), or legacy annotation fallback.
        if self.agy_runner is None:
            if text:
                await self._handle_annotation_message(
                    chat_id=chat_id,
                    user_msg_id=msg_id,
                    text=text,
                    message=message,
                )
            return

        await self._submit_assistant_turn(
            chat_id=chat_id,
            user_msg_id=msg_id,
            text=text,
            message=message,
        )

    async def _dispatch_plugins(self, inbound: InboundMessage, *, has_media: bool) -> bool:
        manager = self.plugin_manager
        if manager is None:
            return False
        ctx = self.plugin_context or PluginContext(
            self.settings, ChannelRegistry(), self.service, self.agy_runner, self.scheduler
        )
        command = None if has_media else parse_command(inbound.text)
        if command is not None:
            cmd, arg = command
            result = await manager.dispatch_command(cmd[1:], arg, inbound, ctx)
            if await self._handle_plugin_result(inbound, result):
                return True

        result = await manager.dispatch_message(inbound, ctx)
        return await self._handle_plugin_result(inbound, result)

    async def _handle_plugin_result(
        self, inbound: InboundMessage, result: PluginResult | None
    ) -> bool:
        if result is None or not result.handled:
            return False
        reply = result.reply
        text = reply.text if reply is not None else result.reply_text
        if text:
            session_key = (reply.session_key if reply is not None else "") or inbound.session_key
            reply_to_message_id = inbound.message_id
            if reply is not None and reply.reply_to_message_id is not None:
                reply_to_message_id = reply.reply_to_message_id
            parse_mode = reply.parse_mode if reply is not None else None
            channel = TelegramChannel(self)
            max_len = channel.capabilities.max_message_len
            chunk_len = max_len
            chunks = split_message_chunks(text, chunk_len)
            # Escaping and formatting can grow Markdown beyond the transport's truncation limit.
            while parse_mode is None and any(
                len(markdown_to_telegram_html(chunk)) > max_len for chunk in chunks
            ):
                chunk_len //= 2
                chunks = split_message_chunks(text, chunk_len)
            for index, chunk in enumerate(chunks):
                await channel.send_message(
                    OutboundMessage(
                        session_key=session_key,
                        text=chunk,
                        reply_to_message_id=reply_to_message_id if index == 0 else None,
                        parse_mode=parse_mode,
                    )
                )
        return result.stop_propagation

    async def _download_telegram_media(
        self, message: dict[str, Any], user_msg_id: int
    ) -> Path | None:
        """Download a Telegram photo or document into `settings.agy_workspace / inbox/`."""
        file_id: str | None = None
        preferred_name: str | None = None

        photo = message.get("photo")
        document = message.get("document")
        if isinstance(photo, list) and photo:
            largest = photo[-1]
            if isinstance(largest, dict) and largest.get("file_id"):
                file_id = str(largest["file_id"])
                preferred_name = f"photo_{user_msg_id}.jpg"
        elif isinstance(document, dict) and document.get("file_id"):
            file_id = str(document["file_id"])
            raw_name = document.get("file_name")
            preferred_name = (
                str(raw_name)
                if isinstance(raw_name, str) and raw_name.strip()
                else f"doc_{user_msg_id}"
            )

        if not file_id:
            return None

        max_attempts = max(1, int(self._media_download_max_attempts))
        async with self._media_download_semaphore:
            file_meta: dict[str, Any] | None = None
            for attempt in range(1, max_attempts + 1):
                meta_res, err, retryable, retry_after = await self._api_call_raw(
                    "getFile", {"file_id": file_id}
                )
                if isinstance(meta_res, dict) and meta_res.get("file_path"):
                    file_meta = meta_res
                    break
                if retryable and attempt < max_attempts:
                    await self._media_retry_sleep(_media_retry_delay(attempt, retry_after))
                    continue
                if err:
                    raise RuntimeError(f"Telegram getFile failed: {err}")
                raise RuntimeError("Telegram getFile did not return a valid file_path")

            assert file_meta is not None
            remote_path = str(file_meta["file_path"])
            remote_name = Path(remote_path).name
            if isinstance(photo, list) and photo and remote_name:
                # Prefer extension from Telegram's remote path if present
                ext = Path(remote_name).suffix or ".jpg"
                preferred_name = f"photo_{user_msg_id}{ext}"
            elif not preferred_name or preferred_name.startswith("doc_"):
                preferred_name = remote_name or preferred_name or f"file_{user_msg_id}.bin"

            content = b""
            for attempt in range(1, max_attempts + 1):
                failed_client: httpx.AsyncClient | None = None
                try:
                    async with self._borrow_client() as client:
                        failed_client = client
                        resp = await client.get(self._file_download_url(remote_path))
                except _RETRYABLE_TRANSPORT_EXCEPTIONS as exc:
                    if failed_client is not None:
                        await self._reset_client(failed_client=failed_client)
                    if attempt < max_attempts:
                        await self._media_retry_sleep(_media_retry_delay(attempt, None))
                        continue
                    raise RuntimeError(
                        f"Telegram file download failed: {self._format_exception(exc)}"
                    ) from None
                except Exception as exc:
                    raise RuntimeError(
                        f"Telegram file download failed: {self._format_exception(exc)}"
                    ) from None

                if resp.status_code == 429 or resp.status_code >= 500:
                    if attempt < max_attempts:
                        retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                        await self._media_retry_sleep(_media_retry_delay(attempt, retry_after))
                        continue
                    raise RuntimeError(f"Telegram file download failed: HTTP {resp.status_code}")
                if resp.status_code >= 400:
                    raise RuntimeError(f"Telegram file download failed: HTTP {resp.status_code}")
                content = resp.content
                break

        inbox_dir = Path(self.settings.agy_workspace) / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(inbox_dir, 0o755)
            except OSError:
                pass

        ts = datetime.now(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
        safe_name = _sanitize_filename(preferred_name)
        target_path = inbox_dir / f"{ts}_{safe_name}"
        if target_path.exists():
            candidate = inbox_dir / f"{ts}_{user_msg_id}_{safe_name}"
            if not candidate.exists():
                target_path = candidate
            else:
                stem = Path(safe_name).stem or "attachment"
                suffix = Path(safe_name).suffix
                index = 1
                while True:
                    alt = inbox_dir / f"{ts}_{user_msg_id}_{stem}_{index}{suffix}"
                    if not alt.exists():
                        target_path = alt
                        break
                    index += 1
        target_path.write_bytes(content)
        if os.name != "nt":
            try:
                os.chmod(target_path, 0o644)
            except OSError:
                pass

        return target_path

    async def _submit_assistant_turn(
        self,
        *,
        chat_id: int,
        user_msg_id: int,
        text: str,
        message: dict[str, Any],
        force_deep: bool = False,
    ) -> None:
        assert self.agy_runner is not None
        if not is_backend_enabled(self.agy_runner):
            if force_deep:
                await self._handle_assistant_turn(
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    text=text,
                    message=message,
                    force_deep=True,
                )
            else:
                await self._handle_assistant_turn(
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    text=text,
                    message=message,
                )
            return

        session_key = make_session_key("telegram", chat_id)
        item = _TelegramTurnItem(
            chat_id=chat_id,
            user_msg_id=user_msg_id,
            text=text,
            message=message,
            force_deep=force_deep,
        )
        is_media = self._has_media(message) or bool(message.get("media_group_id"))
        await self._coalescer.submit(session_key, item, is_media=is_media)

    async def _handle_assistant_turn_batch(
        self, session_key: str, items: list[_TelegramTurnItem]
    ) -> None:
        assert self.agy_runner is not None
        anchor = items[-1]
        chat_id = anchor.chat_id
        user_msg_id = anchor.user_msg_id
        force_deep = any(item.force_deep for item in items)

        prefixes: list[str] = []
        seen_replied_articles: set[str] = set()

        # 1. Reply-to-Article card context injection (deduplicated across the batch).
        for item in items:
            reply_msg = item.message.get("reply_to_message")
            if isinstance(reply_msg, dict) and isinstance(reply_msg.get("message_id"), int):
                replied_article_id = self.storage.get_article_id_by_telegram_message(
                    reply_msg["message_id"]
                )
                if replied_article_id and replied_article_id not in seen_replied_articles:
                    seen_replied_articles.add(replied_article_id)
                    article = self.storage.get_article(replied_article_id)
                    if article is not None:
                        prefixes.append(
                            f"[上下文提示：用户正在回复知识库文章《{article.title}》"
                            f"(article_id: {article.id}, 公众号: {article.official_account})；"
                            "如需要原文请调用 wechat-kb.get_article，如需记录批注可调用 wechat-kb.add_annotation]\n\n"
                        )

        # 2. Concurrent Photo / Document downloads across all media items in the batch.
        media_items = [item for item in items if self._has_media(item.message)]
        saved_paths: list[Path] = []
        failed_errors: list[tuple[int, str]] = []
        if media_items:
            outcomes = await asyncio.gather(
                *(
                    self._download_telegram_media(item.message, item.user_msg_id)
                    for item in media_items
                ),
                return_exceptions=True,
            )
            for item, outcome in zip(media_items, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    if isinstance(outcome, asyncio.CancelledError):
                        raise outcome
                    safe_reason = self._format_media_error(outcome)
                    logger.warning(
                        "Failed to download Telegram media for msg %s: %s",
                        item.user_msg_id,
                        safe_reason,
                    )
                    failed_errors.append((item.user_msg_id, safe_reason))
                elif outcome is not None:
                    saved_paths.append(outcome)

        text_parts = [sanitize_assistant_prompt(item.text) for item in items if item.text.strip()]
        body = "\n\n".join(text_parts)

        if media_items and not saved_paths and not body:
            if len(failed_errors) == 1:
                err_html = f"❌ 文件/图片下载失败：<code>{html.escape(failed_errors[0][1])}</code>"
            elif failed_errors:
                lines = ["❌ 文件/图片下载失败："]
                for msg_id, reason in failed_errors:
                    lines.append(f"• 消息 {msg_id}：<code>{html.escape(reason)}</code>")
                err_html = "\n".join(lines)
            else:
                err_html = "❌ 未能读取有效的文件或图片。"
            await self.send_message(chat_id, err_html, reply_to_message_id=user_msg_id)
            return

        if len(saved_paths) == 1 and not failed_errors:
            prefixes.append(
                f"[用户发送了文件/图片，已保存到工作区路径：{saved_paths[0]}，"
                "请用 read_file 查看并结合用户附言回答]\n\n"
            )
        elif saved_paths or failed_errors:
            attachment_lines = [f"- {path}" for path in saved_paths]
            for msg_id, reason in failed_errors:
                attachment_lines.append(f"- 消息 {msg_id} 的附件（下载失败：{reason}）")
            if saved_paths:
                header = (
                    f"[用户发送了 {len(saved_paths)} 个文件/图片，已保存到以下工作区路径，"
                    "请用 read_file 查看并结合用户附言回答："
                )
                prefixes.append(f"{header}\n" + "\n".join(attachment_lines) + "]\n\n")
            else:
                prefixes.append(
                    "[用户发送的附件下载失败：\n" + "\n".join(attachment_lines) + "]\n\n"
                )

        # 3. Slash-command sanitization so forwarded text can never invoke internal `agy` commands.
        if not body:
            body = (
                "请查看上述文件并结合上下文回答。"
                if saved_paths
                else "用户发送了附件，但未能下载到本地工作区。"
            )
        full_prompt = sanitize_assistant_prompt("".join(prefixes) + body)

        await self._execute_assistant_turn(
            chat_id=chat_id,
            user_msg_id=user_msg_id,
            full_prompt=full_prompt,
            force_deep=force_deep,
        )

    async def _handle_assistant_turn(
        self,
        *,
        chat_id: int,
        user_msg_id: int,
        text: str,
        message: dict[str, Any],
        force_deep: bool = False,
    ) -> None:
        assert self.agy_runner is not None

        if not is_backend_enabled(self.agy_runner):
            disabled_result = await self.agy_runner.run_turn(chat_id, text, force_deep=force_deep)
            reply_text = (disabled_result.response or DISABLED_CHAT_MESSAGE).strip()
            await self.send_message(
                chat_id,
                html.escape(reply_text),
                reply_to_message_id=user_msg_id,
                fallback_plain_text=reply_text,
            )
            return

        await self._handle_assistant_turn_batch(
            make_session_key("telegram", chat_id),
            [
                _TelegramTurnItem(
                    chat_id=chat_id,
                    user_msg_id=user_msg_id,
                    text=text,
                    message=message,
                    force_deep=force_deep,
                )
            ],
        )

    async def _execute_assistant_turn(
        self,
        *,
        chat_id: int,
        user_msg_id: int,
        full_prompt: str,
        force_deep: bool = False,
    ) -> None:
        assert self.agy_runner is not None

        # 4. Mobile streaming UX: immediate typing indicator + 4s heartbeat + draft message + throttled edits.
        await self.send_chat_action(chat_id, "typing")

        async def _typing_loop() -> None:
            try:
                while True:
                    await asyncio.sleep(self._typing_interval)
                    await self.send_chat_action(chat_id, "typing")
            except asyncio.CancelledError:
                return

        typing_task = asyncio.create_task(_typing_loop(), name=f"tg-typing-{chat_id}")
        name = self._assistant_name
        safe_name = html.escape(name)
        draft_text = f"✨ {safe_name} 正在思考..."
        draft_msg_id = await self.send_message(
            chat_id,
            draft_text,
            reply_to_message_id=user_msg_id,
        )

        accumulated_text = ""
        active_tool: str | None = None
        last_edit_time = 0.0
        last_rendered_draft = draft_text
        last_edited_text_len = 0

        async def _on_stream_event(event: AgyStreamEvent) -> None:
            nonlocal accumulated_text, active_tool, last_edit_time
            nonlocal last_rendered_draft, last_edited_text_len

            if draft_msg_id is None or event.event_type != "step_update":
                return

            tool_changed = False
            if event.tool_name or event.step_type == "tool":
                if (event.state or "").upper() == "DONE":
                    if active_tool is not None:
                        active_tool = None
                        tool_changed = True
                else:
                    new_tool = event.tool_name or "工具"
                    if new_tool != active_tool:
                        active_tool = new_tool
                        tool_changed = True

            if event.text_delta:
                accumulated_text += event.text_delta

            now = time.monotonic()
            elapsed = now - last_edit_time
            text_grew = (len(accumulated_text) - last_edited_text_len) >= STREAM_EDIT_MIN_CHAR_DELTA

            if not (tool_changed or text_grew):
                return
            if last_edit_time > 0.0 and elapsed < self._stream_edit_interval:
                return

            if active_tool:
                tool_line = f"🔍 正在调用工具：{active_tool}..."
                if accumulated_text.strip():
                    budget = max(200, DRAFT_PREVIEW_MAX_LEN - len(tool_line) - 6)
                    snippet = accumulated_text[:budget]
                    if len(accumulated_text) > budget:
                        snippet += "..."
                    preview_plain = f"{tool_line}\n\n{snippet}"
                else:
                    preview_plain = tool_line
            else:
                if not accumulated_text.strip():
                    return
                preview_plain = accumulated_text[:DRAFT_PREVIEW_MAX_LEN]
                if len(accumulated_text) > DRAFT_PREVIEW_MAX_LEN:
                    preview_plain = preview_plain[: DRAFT_PREVIEW_MAX_LEN - 3] + "..."

            rendered_preview = html.escape(preview_plain, quote=False)
            if rendered_preview == last_rendered_draft:
                return

            await self.edit_message_text(
                chat_id,
                draft_msg_id,
                rendered_preview,
                fallback_plain_text=preview_plain,
            )
            last_edit_time = now
            last_rendered_draft = rendered_preview
            last_edited_text_len = len(accumulated_text)

        try:
            result: AgyTurnResult = await self.agy_runner.run_turn(
                chat_id,
                full_prompt,
                force_deep=force_deep,
                on_event=_on_stream_event,
            )
        except Exception as exc:
            logger.exception("Unhandled error during assistant turn for chat %s", chat_id)
            err_msg = f"⚠️ {safe_name} 这次遇到一点状况：<code>{html.escape(self._format_exception(exc))}</code>"
            if draft_msg_id is not None:
                await self.edit_message_text(chat_id, draft_msg_id, err_msg)
            else:
                await self.send_message(chat_id, err_msg, reply_to_message_id=user_msg_id)
            return
        finally:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass

        status_upper = (result.status or "").upper()
        response_text = (result.response or "").strip()

        if status_upper in {"INTERRUPTED", "CANCELED"}:
            final_md = response_text or "🛑 本轮回复已中断。"
        elif status_upper not in {"SUCCESS", "OK"} and not response_text:
            err_detail = result.error or result.status or "未知错误"
            final_md = f"⚠️ {name} 这次遇到一点状况：{err_detail}"
        else:
            final_md = response_text or f"（{name} 完成了处理，但没有返回文字内容。）"
            if result.upgraded_to_deep:
                deep_model = result.model or self.settings.agy_deep_model
                final_md = f"{final_md}\n\n⚡ 本轮已切换至 {deep_model}"

        chunks = _render_markdown_chunks_for_telegram(final_md, max_chunk_len=DEFAULT_CHUNK_LEN)
        for idx, (chunk_html, chunk_plain) in enumerate(chunks):
            if idx == 0 and draft_msg_id is not None:
                edited = await self.edit_message_text(
                    chat_id,
                    draft_msg_id,
                    chunk_html,
                    parse_mode="HTML",
                    fallback_plain_text=chunk_plain,
                )
                if edited is None:
                    await self.send_message(
                        chat_id,
                        chunk_html,
                        reply_to_message_id=user_msg_id,
                        parse_mode="HTML",
                        fallback_plain_text=chunk_plain,
                    )
            else:
                await self.send_message(
                    chat_id,
                    chunk_html,
                    parse_mode="HTML",
                    fallback_plain_text=chunk_plain,
                )

    async def _handle_url_capture(self, chat_id: int, user_msg_id: int, url: str) -> None:
        try:
            result = await self.service.capture_url(url, source="telegram")
        except Exception as exc:
            logger.warning("Failed to capture URL %s: %s", url, exc)
            await self.send_message(
                chat_id,
                f"❌ 收录失败：<code>{html.escape(str(exc))}</code>",
                reply_to_message_id=user_msg_id,
            )
            return

        article = result.article
        self.storage.link_telegram_message(user_msg_id, article.id)
        self._article_chat_ids[article.id] = chat_id
        web_url = self._article_web_url(article.id)

        if result.is_recapture:
            card_text = self._format_recapture_card(article, web_url)
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "打开原文", "url": web_url},
                        {"text": "重新整理", "callback_data": f"reenrich:{article.id}"},
                    ]
                ]
            }
            bot_msg_id = await self.send_message(
                chat_id,
                card_text,
                reply_to_message_id=user_msg_id,
                reply_markup=keyboard,
            )
            if bot_msg_id is not None:
                self.storage.link_telegram_message(bot_msg_id, article.id)
            return

        if result.enrichment_queued:
            confirm_text = (
                f"已永久存档：《<b>{html.escape(article.title)}</b>》\n"
                f"公众号：{html.escape(article.official_account)} | 图片 {article.image_count} 张\n"
                f"正在调用 AGY 自动整理..."
            )
        else:
            confirm_text = (
                f"已永久存档：《<b>{html.escape(article.title)}</b>》\n"
                f"公众号：{html.escape(article.official_account)} | 图片 {article.image_count} 张\n"
                "当前处于纯知识库模式（未启用 AI 自动整理），可使用 /note 追加批注。"
            )
        keyboard = {"inline_keyboard": [[{"text": "打开原文", "url": web_url}]]}
        bot_msg_id = await self.send_message(
            chat_id,
            confirm_text,
            reply_to_message_id=user_msg_id,
            reply_markup=keyboard,
        )
        if bot_msg_id is not None:
            self.storage.link_telegram_message(bot_msg_id, article.id)
        if result.enrichment_queued:
            self._pending_enrichment[article.id] = (chat_id, bot_msg_id)

    async def on_enriched(self, article: ArticleDetail) -> None:
        """Callback invoked by ArticleService when AGY Enrichment completes."""
        target = self._pending_enrichment.pop(article.id, None)
        chat_id: int | None
        if target is not None:
            chat_id, edit_msg_id = target
        else:
            chat_id = self._article_chat_ids.get(article.id)
            edit_msg_id = None

        if chat_id is None:
            return

        web_url = self._article_web_url(article.id)
        text = self._format_enriched_card(article, web_url)
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "打开原文", "url": web_url},
                    {"text": "重新整理", "callback_data": f"reenrich:{article.id}"},
                ]
            ]
        }

        msg_id: int | None = None
        if edit_msg_id is not None:
            msg_id = await self.edit_message_text(
                chat_id,
                edit_msg_id,
                text,
                reply_markup=keyboard,
            )
        if msg_id is None:
            msg_id = await self.send_message(
                chat_id,
                text,
                reply_markup=keyboard,
            )
        if msg_id is not None:
            self.storage.link_telegram_message(msg_id, article.id)

    def _format_jobs_view(self, jobs: list[ScheduledJob]) -> tuple[str, dict[str, Any] | None]:
        if not jobs:
            return (
                "⏰ <b>主动定时任务（Proactive Jobs）</b>\n\n"
                "当前还没有任何定时任务。你可以直接对我说「两小时后提醒我拉伸」或「每天晚上 9 点提醒我复盘」来创建！",
                None,
            )

        lines = ["⏰ <b>主动定时任务（Proactive Jobs）</b>"]
        keyboard_rows: list[list[dict[str, str]]] = []
        for idx, job in enumerate(jobs, start=1):
            status_icon = "✅" if job.enabled else "⏸"
            kind_label = "循环" if job.job_type == "cron" else "单次"
            next_local = _format_shanghai_time(job.next_run_at) if job.enabled else "已暂停"
            raw_targets = getattr(job, "delivery_targets", None)
            targets = (
                [str(t) for t in raw_targets if str(t).strip()]
                if isinstance(raw_targets, (list, tuple)) and raw_targets
                else ([job.target_session_key] if getattr(job, "target_session_key", "") else [])
            )
            target_suffix = (
                f" | 目标：<code>{html.escape(', '.join(targets))}</code>" if targets else ""
            )
            lines.append(
                f"\n{idx}. {status_icon} <b>{html.escape(job.name)}</b>"
                f"（{kind_label} · <code>{html.escape(job.schedule_expr)}</code>）\n"
                f"   下次触发：{html.escape(next_local)} | 模型：<code>{html.escape(job.model)}</code>"
                f"{target_suffix}"
            )
            short_name = job.name if len(job.name) <= 12 else job.name[:11] + "…"
            toggle_label = f"⏸ 暂停 {short_name}" if job.enabled else f"▶️ 启用 {short_name}"
            keyboard_rows.append(
                [
                    {"text": toggle_label, "callback_data": f"job_toggle:{job.id}"},
                    {"text": "⚡ 立即执行", "callback_data": f"job_run:{job.id}"},
                    {"text": "🗑 删除", "callback_data": f"job_del:{job.id}"},
                ]
            )

        return "\n".join(lines), {"inline_keyboard": keyboard_rows}

    async def _handle_note_command(
        self,
        chat_id: int,
        user_msg_id: int,
        arg: str,
        message: dict[str, Any],
    ) -> None:
        if not arg:
            await self.send_message(
                chat_id,
                "用法：<code>/note 你的批注内容</code>（回复文章卡片可绑定该文章，否则绑定到最近收录的文章）",
                reply_to_message_id=user_msg_id,
            )
            return

        target_article: ArticleDetail | None = None
        reply_msg = message.get("reply_to_message")
        if isinstance(reply_msg, dict) and isinstance(reply_msg.get("message_id"), int):
            replied_id = self.storage.get_article_id_by_telegram_message(reply_msg["message_id"])
            if replied_id:
                target_article = self.storage.get_article(replied_id)

        if target_article is None:
            target_article = self.storage.get_latest_captured_article(within_minutes=None)

        if target_article is None:
            await self.send_message(
                chat_id,
                "未找到可绑定的文章，请先发送文章链接或回复某篇文章卡片。",
                reply_to_message_id=user_msg_id,
            )
            return

        self.storage.add_annotation(
            article_id=target_article.id,
            content=arg,
            source="telegram",
        )
        self.storage.link_telegram_message(user_msg_id, target_article.id)
        web_url = self._article_web_url(target_article.id)
        bot_msg_id = await self.send_message(
            chat_id,
            f'📝 已追加批注到《<a href="{html.escape(web_url)}">{html.escape(target_article.title)}</a>》',
            reply_to_message_id=user_msg_id,
        )
        if bot_msg_id is not None:
            self.storage.link_telegram_message(bot_msg_id, target_article.id)

    async def _handle_command(
        self,
        chat_id: int,
        user_msg_id: int,
        text: str,
        message: dict[str, Any],
    ) -> None:
        parts = text.split(None, 1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        safe_name = html.escape(self._assistant_name)

        if cmd in ("/start", "/help"):
            help_text = (
                f"<b>🌿 {safe_name} × 微信文章知识库</b>\n\n"
                "<b>智能分流规则</b>\n"
                "• <b>直接发送纯文章链接</b>：秒级永久存档全文与图片，并由 AGY 后台自动整理摘要与标签\n"
                "• <b>/note 批注内容</b>：静默追加批注（回复文章卡片绑定该篇，否则绑定最近收录的文章）\n"
                f"• <b>发送文字 / 附言+链接 / 图片或文件 / 回复文章卡片</b>：直接与 {safe_name} 对话（回复卡片会自动带上该文章上下文）\n\n"
                f"<b>{safe_name} 助手命令</b>\n"
                "/new — 开启新对话（长期记忆 MEMORY.md 保留）\n"
                "/compact [说明] — 手动压缩整理当前对话上下文\n"
                "/model [name|reset] — 查看或切换当前对话模型\n"
                "/deep 问题 — 单轮强制使用深度思考模型（gemini-4-neon-high）\n"
                "/stop — 立即终止当前正在生成的回复\n"
                "/jobs — 查看并管理所有定时提醒与主动任务\n\n"
                "<b>知识库命令</b>\n"
                "/recent — 查看最近收录的文章\n"
                "/accounts — 查看已收录的公众号\n"
                "/search 关键词 — 检索知识库\n"
                "/reenrich — 回复文章卡片重新整理\n"
                "/weblogin — 获取网页端一次性登录链接与登录码（5 分钟有效）\n"
                f"/status — 查看知识库、{safe_name} 与后台任务状态\n"
                "/resume [篇数] — 续跑未完成的导入或待整理文章"
            )
            await self.send_message(chat_id, help_text, reply_to_message_id=user_msg_id)
            return

        if cmd == "/note":
            await self._handle_note_command(chat_id, user_msg_id, arg, message)
            return

        if cmd == "/new":
            if self.agy_runner is None:
                await self.send_message(
                    chat_id,
                    "当前未启用个人助手对话后端。",
                    reply_to_message_id=user_msg_id,
                )
                return
            if not is_backend_enabled(self.agy_runner):
                await self.send_message(
                    chat_id,
                    html.escape(DISABLED_CHAT_MESSAGE),
                    reply_to_message_id=user_msg_id,
                    fallback_plain_text=DISABLED_CHAT_MESSAGE,
                )
                return
            self._coalescer.clear_pending(make_session_key("telegram", chat_id))
            self.agy_runner.reset_session(chat_id)
            await self.send_message(
                chat_id,
                "🌱 已开启新对话，长期记忆（MEMORY.md）依然保留。",
                reply_to_message_id=user_msg_id,
            )
            return

        if cmd == "/compact":
            if self.agy_runner is None:
                await self.send_message(
                    chat_id,
                    "当前未启用个人助手对话后端。",
                    reply_to_message_id=user_msg_id,
                )
                return
            if not is_backend_enabled(self.agy_runner):
                res = (
                    await self.agy_runner.compact_session(chat_id, arg)
                    if arg
                    else await self.agy_runner.compact_session(chat_id)
                )
                reply_plain = (res.response or DISABLED_CHAT_MESSAGE).strip()
                await self.send_message(
                    chat_id,
                    html.escape(reply_plain),
                    reply_to_message_id=user_msg_id,
                    fallback_plain_text=reply_plain,
                )
                return
            notice_id = await self.send_message(
                chat_id,
                "🧹 正在压缩整理当前对话上下文...",
                reply_to_message_id=user_msg_id,
            )
            if arg:
                res = await self.agy_runner.compact_session(chat_id, arg)
            else:
                res = await self.agy_runner.compact_session(chat_id)
            status_upper = (res.status or "").upper()
            if status_upper == "NOOP":
                reply_text = f"ℹ️ {html.escape(res.response or '当前尚无活跃对话，无需压缩。')}"
            elif status_upper == "DISABLED":
                reply_text = html.escape(res.response or DISABLED_CHAT_MESSAGE)
            elif status_upper in {"SUCCESS", "OK"}:
                detail = f"\n{html.escape(res.response[:400])}" if res.response else ""
                reply_text = f"✅ 对话上下文已完成压缩整理。{detail}"
            else:
                reply_text = (
                    f"⚠️ 上下文压缩未完成：<code>{html.escape(res.error or res.status)}</code>"
                )
            if notice_id is not None:
                await self.edit_message_text(chat_id, notice_id, reply_text)
            else:
                await self.send_message(chat_id, reply_text, reply_to_message_id=user_msg_id)
            return

        if cmd == "/model":
            if self.agy_runner is None:
                await self.send_message(
                    chat_id,
                    "当前未启用个人助手对话后端。",
                    reply_to_message_id=user_msg_id,
                )
                return
            if not is_backend_enabled(self.agy_runner):
                await self.send_message(
                    chat_id,
                    html.escape(DISABLED_CHAT_MESSAGE),
                    reply_to_message_id=user_msg_id,
                    fallback_plain_text=DISABLED_CHAT_MESSAGE,
                )
                return
            if not arg:
                session = self.agy_runner.get_session(chat_id)
                model_text = (
                    f"🎛️ <b>当前对话模型</b>：<code>{html.escape(session.active_model)}</code>\n\n"
                    "<b>快捷切换选项</b>：\n"
                    "• <code>/model neon-med</code> → <code>gemini-4-neon-medium</code>（默认主力）\n"
                    "• <code>/model neon-high</code> → <code>gemini-4-neon-high</code>（深度思考）\n"
                    "• <code>/model hydrogen</code> → <code>gemini-4-hydrogen-xhigh</code>（日常/后台整理）\n"
                    "• <code>/model reset</code> → 恢复默认模型"
                )
                keyboard = {
                    "inline_keyboard": [
                        [
                            {"text": "neon-med", "callback_data": "model:neon-med"},
                            {"text": "neon-high", "callback_data": "model:neon-high"},
                            {"text": "hydrogen", "callback_data": "model:hydrogen"},
                        ],
                        [
                            {"text": "恢复默认 (reset)", "callback_data": "model:reset"},
                        ],
                    ]
                }
                await self.send_message(
                    chat_id,
                    model_text,
                    reply_to_message_id=user_msg_id,
                    reply_markup=keyboard,
                )
                return

            target = None if arg.lower() in {"reset", "default"} else arg
            new_model = self.agy_runner.set_model(chat_id, target)
            await self.send_message(
                chat_id,
                f"🎛️ 当前对话模型已切换为：<code>{html.escape(new_model)}</code>",
                reply_to_message_id=user_msg_id,
            )
            return

        if cmd == "/deep":
            if self.agy_runner is None:
                await self.send_message(
                    chat_id,
                    "当前未启用个人助手对话后端。",
                    reply_to_message_id=user_msg_id,
                )
                return
            if not is_backend_enabled(self.agy_runner):
                await self.send_message(
                    chat_id,
                    html.escape(DISABLED_CHAT_MESSAGE),
                    reply_to_message_id=user_msg_id,
                    fallback_plain_text=DISABLED_CHAT_MESSAGE,
                )
                return
            if not arg:
                await self.send_message(
                    chat_id,
                    "用法：<code>/deep 你的问题</code>（单轮强制使用 <code>gemini-4-neon-high</code> 深度思考）",
                    reply_to_message_id=user_msg_id,
                )
                return
            await self._submit_assistant_turn(
                chat_id=chat_id,
                user_msg_id=user_msg_id,
                text=arg,
                message=message,
                force_deep=True,
            )
            return

        if cmd == "/stop":
            if self.agy_runner is None:
                await self.send_message(
                    chat_id,
                    "当前未启用个人助手对话后端。",
                    reply_to_message_id=user_msg_id,
                )
                return
            if not is_backend_enabled(self.agy_runner):
                await self.send_message(
                    chat_id,
                    html.escape(DISABLED_CHAT_MESSAGE),
                    reply_to_message_id=user_msg_id,
                    fallback_plain_text=DISABLED_CHAT_MESSAGE,
                )
                return
            cleared = self._coalescer.clear_pending(make_session_key("telegram", chat_id))
            cancelled = await self.agy_runner.cancel_chat(chat_id)
            if cancelled:
                await self.send_message(
                    chat_id,
                    "🛑 已终止当前正在进行的回复。",
                    reply_to_message_id=user_msg_id,
                )
            elif cleared > 0:
                await self.send_message(
                    chat_id,
                    "🛑 已清空等待队列中的待处理消息。",
                    reply_to_message_id=user_msg_id,
                )
            else:
                await self.send_message(
                    chat_id,
                    "当前没有正在进行的回复任务。",
                    reply_to_message_id=user_msg_id,
                )
            return

        if cmd == "/jobs":
            if self.scheduler is None:
                await self.send_message(
                    chat_id,
                    "当前未启用定时主动任务调度器。",
                    reply_to_message_id=user_msg_id,
                )
                return
            jobs = self.scheduler.list_jobs()
            jobs_text, jobs_keyboard = self._format_jobs_view(jobs)
            await self.send_message(
                chat_id,
                jobs_text,
                reply_to_message_id=user_msg_id,
                reply_markup=jobs_keyboard,
            )
            return

        if cmd == "/status":
            await self._handle_status_command(chat_id, user_msg_id)
            return

        if cmd == "/weblogin":
            await self._handle_weblogin_command(chat_id, user_msg_id)
            return

        if cmd == "/brief":
            await self._handle_brief_command(chat_id, user_msg_id, arg)
            return

        if cmd == "/resume":
            await self._handle_resume_command(chat_id, user_msg_id, arg)
            return

        if cmd == "/recent":
            articles = self.storage.list_articles(sort="recent", limit=8)
            if not articles:
                await self.send_message(
                    chat_id,
                    "知识库里还没有收录任何文章，直接发送链接即可开始。",
                    reply_to_message_id=user_msg_id,
                )
                return
            lines = ["<b>最近收录</b>"]
            for idx, art in enumerate(articles, start=1):
                badge = f" 🔁×{art.capture_count}" if art.capture_count > 1 else ""
                url = self._article_web_url(art.id)
                lines.append(
                    f'{idx}. <a href="{html.escape(url)}">{html.escape(art.title)}</a>{badge}\n'
                    f"   {html.escape(art.official_account)} · {html.escape(art.status)}"
                )
            await self.send_message(chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
            return

        if cmd == "/accounts":
            accounts = self.storage.list_official_accounts()
            if not accounts:
                await self.send_message(
                    chat_id,
                    "暂无已收录的公众号。",
                    reply_to_message_id=user_msg_id,
                )
                return
            lines = ["<b>已收录公众号</b>"]
            for acc in accounts[:20]:
                lines.append(
                    f"• <b>{html.escape(acc.name)}</b> — {acc.article_count} 篇（共收录 {acc.total_captures} 次）"
                )
            await self.send_message(chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
            return

        if cmd == "/search":
            if not arg:
                await self.send_message(
                    chat_id,
                    "用法：<code>/search 关键词</code>",
                    reply_to_message_id=user_msg_id,
                )
                return
            articles = self.storage.list_articles(query=arg, limit=8)
            if not articles:
                await self.send_message(
                    chat_id,
                    f"未找到与「{html.escape(arg)}」相关的文章。",
                    reply_to_message_id=user_msg_id,
                )
                return
            lines = [f"<b>搜索结果：{html.escape(arg)}</b>"]
            for idx, art in enumerate(articles, start=1):
                badge = f" 🔁×{art.capture_count}" if art.capture_count > 1 else ""
                url = self._article_web_url(art.id)
                summary_snippet = f"\n   {html.escape(art.summary[:80])}" if art.summary else ""
                lines.append(
                    f'{idx}. <a href="{html.escape(url)}">{html.escape(art.title)}</a>{badge} '
                    f"({html.escape(art.official_account)}){summary_snippet}"
                )
            await self.send_message(chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)
            return

        if cmd == "/reenrich":
            if not self.service.enrichment_enabled:
                await self.send_message(
                    chat_id,
                    html.escape(DISABLED_ENRICHMENT_MESSAGE),
                    reply_to_message_id=user_msg_id,
                    fallback_plain_text=DISABLED_ENRICHMENT_MESSAGE,
                )
                return
            article_id: str | None = None
            reply_msg = message.get("reply_to_message")
            if isinstance(reply_msg, dict) and isinstance(reply_msg.get("message_id"), int):
                article_id = self.storage.get_article_id_by_telegram_message(
                    reply_msg["message_id"]
                )
            if not article_id and arg:
                article_id = arg

            if not article_id:
                await self.send_message(
                    chat_id,
                    "请直接回复某篇文章的消息卡片并发送 /reenrich，以触发重新整理。",
                    reply_to_message_id=user_msg_id,
                )
                return

            article = self.storage.get_article(article_id)
            if article is None:
                await self.send_message(
                    chat_id,
                    f"未找到文章 ID：<code>{html.escape(article_id)}</code>",
                    reply_to_message_id=user_msg_id,
                )
                return

            self._article_chat_ids[article.id] = chat_id
            notice_id = await self.send_message(
                chat_id,
                f"正在重新调用 AGY 整理《<b>{html.escape(article.title)}</b>》...",
                reply_to_message_id=user_msg_id,
            )
            if notice_id is not None:
                self.storage.link_telegram_message(notice_id, article.id)
            self._pending_enrichment[article.id] = (chat_id, notice_id)
            await self.service.reenrich_article(article.id)
            return

        await self.send_message(
            chat_id,
            f"未知命令：{html.escape(cmd)}。发送 /help 查看可用命令。",
            reply_to_message_id=user_msg_id,
        )

    def _read_overnight_status(self) -> dict[str, Any] | None:
        status_path = Path(self.settings.data_dir) / "overnight_status.json"
        if not status_path.is_file():
            return None
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    async def _handle_weblogin_command(self, chat_id: int, user_msg_id: int) -> None:
        if self.web_auth is None:
            await self.send_message(
                chat_id,
                "当前未启用网页一次性登录服务。",
                reply_to_message_id=user_msg_id,
            )
            return

        token, code, _expires_at = self.web_auth.create_one_time_login("telegram", ttl_seconds=300)
        login_url = f"{self.settings.normalized_base_url}/login/one-time?token={token}"
        safe_url = html.escape(login_url, quote=True)
        safe_code = html.escape(code)
        text = (
            "<b>🔐 网页知识库一次性登录</b>\n\n"
            f'• 登录链接：<a href="{safe_url}">点此确认登录知识库</a>\n'
            f"• 一次性登录码：<code>{safe_code}</code>\n\n"
            "• 有效期：<b>5 分钟</b>，仅限单次使用（在页面点击确认后才生效）\n"
            "• 登录后 <b>10 分钟</b>内，可前往 <code>/settings</code> 页面免旧密码直接重设网页密码。"
        )
        await self.send_message(
            chat_id,
            text,
            reply_to_message_id=user_msg_id,
            disable_web_page_preview=True,
        )

    async def _handle_brief_command(self, chat_id: int, user_msg_id: int, arg: str) -> None:
        store = self.briefing_store or (
            self.briefing_service.store if self.briefing_service is not None else None
        )
        if store is None:
            await self.send_message(
                chat_id,
                "每日简报服务暂不可用。",
                reply_to_message_id=user_msg_id,
                parse_mode=None,
            )
            return

        mode, target_date, page = AssistantRouter._parse_brief_args(arg)
        if mode == "help":
            usage = (
                "用法：\n"
                "• /brief · 查看今日深度简报全文\n"
                "• /brief p2 · 查看今日简报第 2 页\n"
                "• /brief YYYY-MM-DD · 查看指定日期简报\n"
                "• /brief list · 查看最近 10 期简报目录\n"
                "• /brief now · 手动触发生成今日简报（若今日已生成则直接返回）"
            )
            await self.send_message(
                chat_id, usage, reply_to_message_id=user_msg_id, parse_mode=None
            )
            return

        if mode == "list":
            items = store.list_briefings(limit=10)
            if not items:
                await self.send_message(
                    chat_id,
                    "还没有已归档的每日简报。可以发送 /brief now 立即生成今日简报。",
                    reply_to_message_id=user_msg_id,
                    parse_mode=None,
                )
                return
            lines = ["<b>📰 最近归档的每日深度简报</b>"]
            for item in items:
                url = f"{self.settings.normalized_base_url}/briefings/{item.date}"
                topic_suffix = (
                    f" · 知识：{html.escape(item.knowledge_topic)}" if item.knowledge_topic else ""
                )
                lines.append(
                    f'• <a href="{html.escape(url, quote=True)}">{html.escape(item.date)}｜'
                    f"{html.escape(item.title)}</a>（约 {item.reading_minutes} 分钟{topic_suffix}）"
                )
            await self.send_message(
                chat_id,
                "\n".join(lines),
                reply_to_message_id=user_msg_id,
                disable_web_page_preview=True,
            )
            return

        today = shanghai_today_str()
        if mode == "now":
            existing = store.get_briefing(today)
            if existing is not None:
                await self.send_message(
                    chat_id,
                    f"今日深度简报（{today}）已经生成，每天仅保留一篇无需重复生成。\n\n{existing.teaser}",
                    reply_to_message_id=user_msg_id,
                    parse_mode=None,
                )
                return
            service = self.briefing_service
            if service is None:
                await self.send_message(
                    chat_id,
                    "每日简报生成服务暂不可用。",
                    reply_to_message_id=user_msg_id,
                    parse_mode=None,
                )
                return
            if self.agy_runner is not None and not is_backend_enabled(self.agy_runner):
                await self.send_message(
                    chat_id,
                    DISABLED_CHAT_MESSAGE,
                    reply_to_message_id=user_msg_id,
                    parse_mode=None,
                )
                return
            if service.is_generating(today):
                await self.send_message(
                    chat_id,
                    f"今日深度简报（{today}）正在生成中，请稍候片刻再发 /brief 查看。",
                    reply_to_message_id=user_msg_id,
                    parse_mode=None,
                )
                return

            await self.send_message(
                chat_id,
                f"⏳ 正在联网检索并撰写今日深度简报（{today}），预计需要 2–4 分钟，完成后会自动发给你导读。",
                reply_to_message_id=user_msg_id,
                parse_mode=None,
            )
            gen = await service.generate_for_date(
                target_session_key=make_session_key("telegram", chat_id),
                date=today,
            )
            if gen.status in {"generated", "generated_fallback_saved", "already_exists"}:
                await self.send_message(
                    chat_id, gen.teaser, reply_to_message_id=user_msg_id, parse_mode=None
                )
            elif gen.status == "disabled":
                await self.send_message(
                    chat_id, DISABLED_CHAT_MESSAGE, reply_to_message_id=user_msg_id, parse_mode=None
                )
            else:
                await self.send_message(
                    chat_id,
                    f"今日深度简报（{today}）生成失败，请稍后重试 /brief now。"
                    + (f"\n原因：{gen.error}" if gen.error else ""),
                    reply_to_message_id=user_msg_id,
                    parse_mode=None,
                )
            return

        lookup_date = target_date or today
        briefing = store.get_briefing(lookup_date)
        if briefing is None:
            latest = store.get_latest_briefing()
            if target_date is None and latest is not None:
                text = (
                    f"今日深度简报（{today}）尚未生成。\n"
                    f"可以发送 /brief now 立即生成，或发送 /brief {latest.date} 查看最近一期。"
                )
            elif target_date is None:
                text = f"今日深度简报（{today}）尚未生成，可以发送 /brief now 立即生成。"
            else:
                text = f"未找到 {lookup_date} 的每日简报归档。可发送 /brief list 查看已有期数。"
            await self.send_message(chat_id, text, reply_to_message_id=user_msg_id, parse_mode=None)
            return

        chunks, _resolved_page, _total_pages = paginate_briefing_for_channel(
            briefing.body_markdown,
            date=briefing.date,
            title=briefing.title,
            max_chunk_len=DEFAULT_CHUNK_LEN,
            max_chunks_per_page=8,
            allow_plain_urls=True,
            supports_markdown=True,
            page=page,
        )
        for idx, chunk in enumerate(chunks):
            await self.send_message(
                chat_id,
                markdown_to_telegram_html(chunk),
                reply_to_message_id=user_msg_id if idx == 0 else None,
                parse_mode="HTML",
                fallback_plain_text=chunk,
                disable_web_page_preview=True,
            )

    async def _handle_status_command(self, chat_id: int, user_msg_id: int) -> None:
        accounts = self.storage.list_official_accounts()
        total_articles = sum(acc.article_count for acc in accounts)
        remaining_unenriched = len(self.storage.list_unenriched(limit=2000))
        st = self._read_overnight_status()

        lines = [
            "<b>📊 知识库与后台任务状态</b>",
            f"• 知识库总计：<b>{total_articles}</b> 篇文章 / <b>{len(accounts)}</b> 个公众号",
            f"• 当前待整理：<b>{remaining_unenriched}</b> 篇",
        ]

        if self.agy_runner is not None:
            backend_name = get_backend_name(self.agy_runner, default="agy")
            lines.append(f"\n<b>🌿 {html.escape(self._assistant_name)} 助手状态</b>")
            if is_backend_enabled(self.agy_runner):
                session = self.agy_runner.get_session(chat_id)
                lines.append(f"• AI 后端：<code>{html.escape(backend_name)}</code>")
                lines.append(f"• 当前模型：<code>{html.escape(session.active_model)}</code>")
                lines.append(
                    f"• 当前会话：{session.turn_count} 轮 | 上轮输入 {session.last_input_tokens} tokens"
                )
            else:
                lines.append(f"• AI 后端：<code>{html.escape(backend_name)}</code>（纯知识库模式）")
            if self.scheduler is not None:
                jobs = self.scheduler.list_jobs()
                enabled_cnt = sum(1 for j in jobs if j.enabled)
                lines.append(f"• 主动定时任务：{enabled_cnt}/{len(jobs)} 项启用中（/jobs 管理）")

        if st is None:
            lines.append("\n• 后台批量任务：暂无记录")
        else:
            pid = st.get("pid")
            running = _is_pid_running(pid) and st.get("phase") not in ("completed", "paused")
            phase_map = {
                "phase1_archiving": "Phase 1 · 抓取存档中",
                "phase2_enriching": "Phase 2 · AGY 自动整理中",
                "phase2_waiting_quota_reset": "Phase 2 · 额度休眠等待重置中",
                "completed": "已完成",
                "paused": "已暂停",
            }
            phase_label = phase_map.get(str(st.get("phase")), str(st.get("phase")))
            run_tag = f"运行中 (PID {pid})" if running else "未运行"
            lines.append(f"\n<b>后台任务</b>：{run_tag} · {html.escape(phase_label)}")
            total_rec = int(st.get("total_records") or 0)
            if total_rec > 0:
                lines.append(
                    f"• 存档进度：{st.get('archive_processed', 0)}/{total_rec}"
                    f"（新存 {st.get('archived_new', 0)} / 重收 {st.get('recaptured', 0)} / 失败 {st.get('archive_failed', 0)}）"
                )
            enrich_total = int(st.get("enrich_total") or 0)
            if enrich_total > 0 or int(st.get("enriched_ok") or 0) > 0:
                lines.append(
                    f"• 本轮整理：{st.get('enriched_ok', 0)}/{enrich_total}（失败 {st.get('enrich_failed', 0)}）"
                )
            if st.get("enrich_paused_reason"):
                lines.append(f"• 状态说明：{html.escape(str(st['enrich_paused_reason']))}")
            if st.get("last_article"):
                lines.append(f"• 最近处理：{html.escape(str(st['last_article']))}")
            if not running and (
                remaining_unenriched > 0
                or (total_rec > 0 and int(st.get("archive_processed") or 0) < total_rec)
            ):
                lines.append("\n💡 发送 /resume 即可从断点继续执行。")

        await self.send_message(chat_id, "\n".join(lines), reply_to_message_id=user_msg_id)

    async def _handle_resume_command(self, chat_id: int, user_msg_id: int, arg: str) -> None:
        st = self._read_overnight_status()
        if st is not None:
            pid = st.get("pid")
            if _is_pid_running(pid) and st.get("phase") not in ("completed", "paused"):
                await self.send_message(
                    chat_id,
                    f"⏳ 后台任务正在运行中（PID <code>{pid}</code>），无需重复启动。\n发送 /status 查看实时进度。",
                    reply_to_message_id=user_msg_id,
                )
                return

        enrich_limit = 0
        if arg:
            try:
                enrich_limit = max(0, int(arg.strip()))
            except ValueError:
                await self.send_message(
                    chat_id,
                    "用法：<code>/resume</code>（续跑全部）或 <code>/resume 30</code>（仅整理 30 篇）",
                    reply_to_message_id=user_msg_id,
                )
                return

        script_path = Path(__file__).resolve().parent.parent / "scripts" / "overnight_import.py"
        if not script_path.is_file():
            await self.send_message(
                chat_id,
                "❌ 未找到后台续跑脚本 <code>scripts/overnight_import.py</code>。",
                reply_to_message_id=user_msg_id,
            )
            return

        resume_batch_file: Path | None = None
        if st is not None:
            total_rec = int(st.get("total_records") or 0)
            proc_rec = int(st.get("archive_processed") or 0)
            raw_input = str(st.get("input_file") or "").strip()
            if total_rec > 0 and proc_rec < total_rec and raw_input and Path(raw_input).is_file():
                resume_batch_file = Path(raw_input)

        remaining_unenriched = len(self.storage.list_unenriched(limit=2000))
        if resume_batch_file is None and remaining_unenriched == 0:
            await self.send_message(
                chat_id,
                "✅ 所有已收录文章均已整理完毕，当前没有待续跑的任务！",
                reply_to_message_id=user_msg_id,
            )
            return

        cmd = [
            sys.executable,
            str(script_path),
            "--enrich-delay",
            "4.0",
            "--enrich-limit",
            str(enrich_limit),
            "--quota-wait-minutes",
            "125",
            "--max-quota-waits",
            "6",
        ]
        if resume_batch_file is not None:
            assert st is not None  # A batch file is selected only from a loaded status.
            cmd.extend(["--input", str(resume_batch_file)])
            mode_desc = f"断点续跑未完成的存档批次（剩余约 {int(st.get('total_records', 0)) - int(st.get('archive_processed', 0))} 条）+ AGY 整理"
        else:
            cmd.append("--enrich-only")
            count_text = (
                f"最多 {enrich_limit} 篇" if enrich_limit > 0 else f"全部 {remaining_unenriched} 篇"
            )
            mode_desc = f"继续用 AGY 整理待整理文章（{count_text}，满额自动休眠 2 小时续跑）"

        log_path = Path(self.settings.data_dir) / "overnight_import.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log_fp:
            proc = subprocess.Popen(
                cmd,
                cwd=str(script_path.parent.parent),
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        await self.send_message(
            chat_id,
            f"▶️ <b>已启动后台续跑任务</b>（PID <code>{proc.pid}</code>）\n• 模式：{html.escape(mode_desc)}\n• 随时发 /status 查看进度，完成后会自动推送汇报。",
            reply_to_message_id=user_msg_id,
        )

    async def _handle_annotation_message(
        self,
        chat_id: int,
        user_msg_id: int,
        text: str,
        message: dict[str, Any],
    ) -> None:
        reply_msg = message.get("reply_to_message")
        reply_to_tg_msg_id: int | None = None
        if isinstance(reply_msg, dict) and isinstance(reply_msg.get("message_id"), int):
            reply_to_tg_msg_id = reply_msg["message_id"]

        article, annotation = self.service.add_annotation_by_reply_or_window(
            content=text,
            reply_to_tg_msg_id=reply_to_tg_msg_id,
            source="telegram",
        )
        if article is None or annotation is None:
            await self.send_message(
                chat_id,
                (
                    "未找到可绑定的文章（当前不在最近收录时间窗口内，且未回复文章卡片）。\n"
                    "请直接<b>回复任意一篇文章卡片</b>追加批注，或发送 /recent 查看最近文章。"
                ),
                reply_to_message_id=user_msg_id,
            )
            return

        self.storage.link_telegram_message(user_msg_id, article.id)
        web_url = self._article_web_url(article.id)
        bot_msg_id = await self.send_message(
            chat_id,
            f'📝 已追加批注到《<a href="{html.escape(web_url)}">{html.escape(article.title)}</a>》',
            reply_to_message_id=user_msg_id,
        )
        if bot_msg_id is not None:
            self.storage.link_telegram_message(bot_msg_id, article.id)

    async def _handle_callback_query(self, callback_query: dict[str, Any]) -> None:
        sender = callback_query.get("from") or {}
        user_id = sender.get("id")
        if not self.is_allowed(user_id if isinstance(user_id, int) else None):
            logger.debug("Ignoring Telegram callback_query from unauthorized user_id=%s", user_id)
            return

        cb_id = str(callback_query.get("id") or "")
        data = str(callback_query.get("data") or "")
        msg = callback_query.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        msg_id = msg.get("message_id")

        if data.startswith("reenrich:"):
            if not self.service.enrichment_enabled:
                if cb_id:
                    await self.answer_callback_query(cb_id, "当前未启用 AI 自动整理后端")
                if isinstance(chat_id, int):
                    await self.send_message(
                        chat_id,
                        html.escape(DISABLED_ENRICHMENT_MESSAGE),
                        fallback_plain_text=DISABLED_ENRICHMENT_MESSAGE,
                    )
                return
            article_id = data.split(":", 1)[1].strip()
            article = self.storage.get_article(article_id)
            if article is None:
                if cb_id:
                    await self.answer_callback_query(cb_id, "文章不存在或已被删除")
                return
            if cb_id:
                await self.answer_callback_query(cb_id, "已加入 AGY 重新整理队列")
            if isinstance(chat_id, int):
                self._article_chat_ids[article.id] = chat_id
                notice_id = await self.send_message(
                    chat_id,
                    f"正在重新调用 AGY 整理《<b>{html.escape(article.title)}</b>》...",
                )
                if notice_id is not None:
                    self.storage.link_telegram_message(notice_id, article.id)
                self._pending_enrichment[article.id] = (chat_id, notice_id)
            await self.service.reenrich_article(article.id)
            return

        if data.startswith("model:"):
            if self.agy_runner is None or not is_backend_enabled(self.agy_runner):
                if cb_id:
                    await self.answer_callback_query(cb_id, "当前未启用 AI 后端")
                return
            choice = data.split(":", 1)[1].strip()
            if isinstance(chat_id, int):
                target = None if choice.lower() in {"reset", "default"} else choice
                new_model = self.agy_runner.set_model(chat_id, target)
                if cb_id:
                    await self.answer_callback_query(cb_id, f"已切换至 {new_model}")
                await self.send_message(
                    chat_id,
                    f"🎛️ 当前对话模型已切换为：<code>{html.escape(new_model)}</code>",
                )
            return

        if data.startswith("job_toggle:"):
            if self.scheduler is None:
                if cb_id:
                    await self.answer_callback_query(cb_id, "调度器未启用")
                return
            job_id = data.split(":", 1)[1].strip()
            updated = self.scheduler.toggle_job(job_id)
            if updated is None:
                if cb_id:
                    await self.answer_callback_query(cb_id, "任务不存在或已被删除")
                return
            if cb_id:
                status_text = "已启用" if updated.enabled else "已暂停"
                await self.answer_callback_query(cb_id, f"{updated.name}：{status_text}")
            if isinstance(chat_id, int) and isinstance(msg_id, int):
                jobs_text, keyboard = self._format_jobs_view(self.scheduler.list_jobs())
                await self.edit_message_text(chat_id, msg_id, jobs_text, reply_markup=keyboard)
            return

        if data.startswith("job_del:"):
            if self.scheduler is None:
                if cb_id:
                    await self.answer_callback_query(cb_id, "调度器未启用")
                return
            job_id = data.split(":", 1)[1].strip()
            deleted = self.scheduler.delete_job(job_id)
            if cb_id:
                await self.answer_callback_query(
                    cb_id, "🗑 已删除定时任务" if deleted else "任务不存在或已被删除"
                )
            if isinstance(chat_id, int) and isinstance(msg_id, int):
                jobs_text, keyboard = self._format_jobs_view(self.scheduler.list_jobs())
                await self.edit_message_text(chat_id, msg_id, jobs_text, reply_markup=keyboard)
            return

        if data.startswith("job_run:"):
            if self.scheduler is None:
                if cb_id:
                    await self.answer_callback_query(cb_id, "调度器未启用")
                return
            if self.agy_runner is not None and not is_backend_enabled(self.agy_runner):
                if cb_id:
                    await self.answer_callback_query(cb_id, "当前未启用 AI 后端，已跳过执行")
                return
            job_id = data.split(":", 1)[1].strip()
            job = self.scheduler.get_job(job_id)
            if job is None:
                if cb_id:
                    await self.answer_callback_query(cb_id, "任务不存在或已被删除")
                return
            if cb_id:
                await self.answer_callback_query(cb_id, f"⚡ 正在立即执行：{job.name}")
            try:
                output = await self.scheduler.run_job_now(job_id)
            except Exception as exc:
                logger.warning("Manual job_run failed for %s: %s", job_id, exc)
                if isinstance(chat_id, int):
                    await self.send_message(
                        chat_id,
                        f"❌ 执行任务「{html.escape(job.name)}」失败：<code>{html.escape(str(exc))}</code>",
                    )
                return

            if isinstance(chat_id, int):
                cleaned = (output or "").strip()
                if (
                    not cleaned
                    or cleaned.strip("`\"'").rstrip(".。!！").strip().upper() == "HEARTBEAT_OK"
                ):
                    await self.send_message(
                        chat_id,
                        f"✅ 任务「{html.escape(job.name)}」已执行完毕（无需要推送的新内容）。",
                    )
                elif (
                    self.scheduler.notify_callback is None
                    and self.scheduler.notify_session_callback is None
                    and getattr(self.scheduler, "notify_targets_callback", None) is None
                ):
                    await self.send_proactive_message(chat_id, cleaned)

    def _format_recapture_card(self, article: ArticleDetail, web_url: str) -> str:
        lines = [
            f"🔁 <b>第 {article.capture_count} 次收录（高共鸣）</b>：《<b>{html.escape(article.title)}</b>》",
            f"公众号：{html.escape(article.official_account)}",
        ]
        if article.summary:
            lines.append(f"\n<b>摘要</b>：{html.escape(article.summary)}")
        if article.tags:
            tags_str = " ".join(f"#{html.escape(t)}" for t in article.tags)
            lines.append(f"<b>标签</b>：{tags_str}")
        if article.annotations:
            lines.append("\n<b>近期批注</b>：")
            for ann in article.annotations[-3:]:
                lines.append(f"• {html.escape(ann.content)}")
        lines.append(
            f'\n回复本消息可与 {html.escape(self._assistant_name)} 讨论或用 /note 追加批注 · <a href="{html.escape(web_url)}">在知识库中阅读</a>'
        )
        return "\n".join(lines)

    def _format_enriched_card(self, article: ArticleDetail, web_url: str) -> str:
        badge = f" 🔁×{article.capture_count}" if article.capture_count > 1 else ""
        lines = [
            f"📚 《<b>{html.escape(article.title)}</b>》{badge}",
            f"公众号：{html.escape(article.official_account)}",
        ]
        if article.status != "enriched":
            err = format_enrichment_error_for_chat(article.enrichment_error)
            lines.append(
                f"\n⚠️ 原文与图片已永久存档，但本次自动整理未完成（{html.escape(err)}）。可点击下方按钮重试。"
            )
            lines.append(f'<a href="{html.escape(web_url)}">在知识库中阅读</a>')
            return "\n".join(lines)

        if article.summary:
            lines.append(f"\n<b>摘要</b>：{html.escape(article.summary)}")
        if article.key_takeaways:
            lines.append("\n<b>核心要点</b>：")
            for item in article.key_takeaways:
                lines.append(f"• {html.escape(item)}")
        if article.tags:
            tags_str = " ".join(f"#{html.escape(t)}" for t in article.tags)
            lines.append(f"\n<b>标签</b>：{tags_str}")
        if article.reuse_contexts:
            lines.append("\n<b>复用场景</b>：")
            for ctx in article.reuse_contexts:
                lines.append(f"• {html.escape(ctx)}")
        lines.append(
            f'\n<a href="{html.escape(web_url)}">打开知识库阅读原文</a>（回复本消息可与 {html.escape(self._assistant_name)} 讨论，或用 /note 静默批注）'
        )
        return "\n".join(lines)
