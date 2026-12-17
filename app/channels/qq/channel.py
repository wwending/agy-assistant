"""Adapt QQ group mentions and direct messages to the shared Assistant router."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

import httpx

from ..base import (
    Channel,
    ChannelCapabilities,
    ChatType,
    InboundMessage,
    MediaAttachment,
    OutboundMessage,
    make_session_key,
    markdown_to_plain_text,
    parse_session_key,
    sanitize_outbound_urls,
    split_message_chunks,
)
from ..router import extract_urls
from .auth import QQTokenManager
from .gateway import QQGatewayClient, QQGatewayStatus, WebSocketConnector
from .message_store import QQMessageContextStore
from .sender import QQMessageSender, QQShareLink

if TYPE_CHECKING:
    from app.config import Settings

    from ..router import AssistantRouter

logger = logging.getLogger(__name__)
_LEADING_MENTION = re.compile(r"^(?:<@!?[^<>\s]+>|@[^\s]+(?:\s+|$))\s*")
_TARGET = re.compile(r"[^\s:/\\?#%\x00-\x1f\x7f]+")
_SHANGHAI_TZ = timezone(timedelta(hours=8))
_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MiB
_MAX_MEDIA_REDIRECTS = 3
_MEDIA_DOWNLOAD_TIMEOUT = 30.0
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")
_ALLOWED_MEDIA_HOST_SUFFIXES = (
    "qq.com",
    "qq.com.cn",
    "qpic.cn",
    "qlogo.cn",
    "gtimg.cn",
    "myqcloud.com",
    "qcloud.com",
    "tencentcos.cn",
    "tencent.com",
)
_CONTENT_TYPE_EXTENSIONS: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
}


def _identifier(value: object) -> str:
    return str(value).strip() if type(value) in (str, int) else ""


def _redact_openid(openid: str) -> str:
    return hashlib.sha256(openid.encode()).hexdigest()[:12] if openid else "<empty>"


def _destination(session_key: str) -> tuple[str, str]:
    channel, scope, openid = parse_session_key(session_key)
    scope = (scope or "").lower()
    if (
        channel.lower() != "qq"
        or scope not in ("c2c", "group")
        or not _TARGET.fullmatch(openid)
        or openid in {".", ".."}
    ):
        raise ValueError("Invalid QQ session key")
    return scope, openid


def _is_allowed_media_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname.rstrip(".").lower()
    return any(
        host == suffix or host.endswith(f".{suffix}") for suffix in _ALLOWED_MEDIA_HOST_SUFFIXES
    )


def _infer_extension(content_type: str) -> str:
    mime = content_type.split(";", 1)[0].strip().lower()
    if not mime:
        return ""
    if mime in _CONTENT_TYPE_EXTENSIONS:
        return _CONTENT_TYPE_EXTENSIONS[mime]
    guessed = mimetypes.guess_extension(mime) or ""
    if guessed == ".jpe":
        return ".jpg"
    return guessed


def _sanitize_filename(name: str, content_type: str = "", fallback: str = "attachment.bin") -> str:
    base = Path(name or "").name.strip()
    if not base:
        base = "attachment"
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = "attachment"
    ext = Path(cleaned).suffix
    if not ext:
        inferred = _infer_extension(content_type)
        if inferred:
            cleaned = f"{cleaned}{inferred}"
        elif cleaned == "attachment":
            cleaned = fallback
    if len(cleaned) > 80:
        stem = Path(cleaned).stem[:64].rstrip("._") or "file"
        suffix = Path(cleaned).suffix[:15]
        cleaned = f"{stem}{suffix}"
    return cleaned


def _allocate_inbox_path(inbox_dir: Path, safe_name: str) -> Path:
    ts = datetime.now(_SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
    candidate = inbox_dir / f"{ts}_{safe_name}"
    if not candidate.exists():
        return candidate
    stem = Path(safe_name).stem or "attachment"
    suffix = Path(safe_name).suffix
    index = 1
    while True:
        alt = inbox_dir / f"{ts}_{stem}_{index}{suffix}"
        if not alt.exists():
            return alt
        index += 1


def _attachments(value: object) -> list[MediaAttachment]:
    attachments = []
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            url = _identifier(item.get("url"))
            if url.startswith("//"):
                url = f"https:{url}"
            attachments.append(
                MediaAttachment(
                    filename=_identifier(item.get("filename") or item.get("file_name"))
                    or "attachment",
                    content_type=_identifier(item.get("content_type"))
                    or "application/octet-stream",
                    url=url or None,
                )
            )
    return attachments


def _extract_message_reference(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    ref = payload.get("message_reference")
    if not isinstance(ref, dict):
        return None, None
    ref_id = _identifier(ref.get("message_id")) or None
    raw_content = ref.get("content")
    ref_content = str(raw_content).strip() if isinstance(raw_content, str) else ""
    return ref_id, (ref_content or None)


def _inbound_cache_summary(text: str, attachments: list[MediaAttachment]) -> str:
    clean = text.strip()
    if clean:
        return clean
    if attachments:
        names = "、".join(att.filename for att in attachments[:5] if att.filename)
        return f"[附件：{names}]" if names else "[附件消息]"
    return ""


class QQChannel(Channel):
    name = "qq"

    def __init__(
        self,
        settings: Settings,
        router: AssistantRouter,
        *,
        token_manager: QQTokenManager | None = None,
        sender: QQMessageSender | None = None,
        gateway: QQGatewayClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        ws_connect: WebSocketConnector | None = None,
        dedup_ttl_seconds: float = 300.0,
        dedup_max_entries: int = 2048,
        clock: Callable[[], float] = time.monotonic,
        pairing_code_handler: Callable[[str, str], Awaitable[bool]] | None = None,
        friend_add_handler: Callable[[str, str | None], Awaitable[bool]] | None = None,
        blocked_attempt_handler: Callable[[str, str], None] | None = None,
        allowlist_provider: Callable[[], tuple[set[str], set[str], bool]] | None = None,
        message_store: QQMessageContextStore | None = None,
    ) -> None:
        if dedup_ttl_seconds <= 0 or dedup_max_entries <= 0:
            raise ValueError("QQ message deduplication TTL and size must be positive")
        self._settings = settings
        self._router = router
        self._dedup_ttl = dedup_ttl_seconds
        self._dedup_max_entries = dedup_max_entries
        self._clock = clock
        self._pairing_code_handler = pairing_code_handler
        self._friend_add_handler = friend_add_handler
        self._blocked_attempt_handler = blocked_attempt_handler
        self._allowlist_provider = allowlist_provider
        self._message_store = (
            message_store
            if message_store is not None
            else QQMessageContextStore(settings.assistant_db_path)
        )
        self._seen_message_ids: OrderedDict[str, float] = OrderedDict()
        self._active_reply: ContextVar[tuple[str, str | None] | None] = ContextVar(
            "qq_active_reply", default=None
        )
        self._owns_media_http = http_client is None
        self._media_http = http_client
        self._owns_tokens = token_manager is None
        self._tokens = token_manager or QQTokenManager(
            settings.qq_bot_app_id.strip(),
            settings.qq_bot_app_secret.strip(),
            http_client=http_client,
        )
        self._owns_sender = sender is None
        self._sender = sender or QQMessageSender(
            token_manager=self._tokens,
            api_base_url=settings.qq_api_base_url,
            http_client=http_client,
        )
        self._gateway = gateway or QQGatewayClient(
            token_manager=self._tokens,
            api_base_url=settings.qq_api_base_url,
            intents=settings.qq_gateway_intents,
            on_dispatch=self.handle_gateway_event,
            http_client=http_client,
            ws_connect=ws_connect,
            sandbox=settings.qq_bot_sandbox,
        )

    def status(self) -> QQGatewayStatus:
        return self._gateway.status()

    def record_outbound_message(
        self,
        session_key: str,
        message_id: str | None,
        text: str,
        *,
        article_id: str | None = None,
    ) -> None:
        if message_id:
            self._message_store.record(
                message_id,
                session_key,
                "assistant",
                text,
                article_id=article_id,
            )

    async def generate_share_url(self, callback_data: str | None = None) -> QQShareLink:
        return await self._sender.generate_url_link(callback_data=callback_data)

    def _resolve_allowlist(self) -> tuple[set[str], set[str], bool]:
        if self._allowlist_provider is not None:
            return self._allowlist_provider()
        return (
            self._settings.allowed_qq_users,
            self._settings.allowed_qq_groups,
            self._settings.qq_allow_group_chat,
        )

    @property
    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(
            supports_stream_edit=False,
            allows_plain_urls=self._settings.qq_allow_outbound_urls,
            supports_markdown=self._settings.qq_enable_markdown,
            supports_proactive_push=True,
            supports_typing_indicator=False,
            supports_media_attachments=True,
            max_message_len=1800,
        )

    async def start(self) -> None:
        if self._settings.qq_bot_configured:
            await self._gateway.start()

    async def stop(self) -> None:
        try:
            await self._gateway.stop()
        finally:
            try:
                if self._owns_sender:
                    await self._sender.aclose()
            finally:
                try:
                    if self._owns_media_http and self._media_http is not None:
                        await self._media_http.aclose()
                        self._media_http = None
                finally:
                    if self._owns_tokens:
                        await self._tokens.aclose()

    def _ensure_media_http(self) -> httpx.AsyncClient:
        if self._media_http is None:
            self._media_http = httpx.AsyncClient(
                timeout=_MEDIA_DOWNLOAD_TIMEOUT,
                follow_redirects=False,
                trust_env=False,
            )
        return self._media_http

    async def _fetch_media_bytes(self, url: str, *, with_auth: bool) -> tuple[bytes, str] | None:
        """Download bytes from an allowed QQ/Tencent CDN URL with manual redirect checks.

        Returns `(data, content_type)`, or `None` if the server denied access (`401`/`403`)
        before auth was attached so the caller can retry with `Authorization: QQBot ...`.
        """
        client = self._ensure_media_http()
        current_url = url
        auth_header: str | None = None
        if with_auth and urlsplit(current_url).scheme == "https":
            auth_header = await self._tokens.authorization_header()

        retried_401 = False
        for hop in range(_MAX_MEDIA_REDIRECTS + 1):
            if not _is_allowed_media_url(current_url):
                raise ValueError("Redirected to non-QQ media host")
            headers: dict[str, str] = {}
            if hop == 0 and auth_header and urlsplit(current_url).scheme == "https":
                headers["Authorization"] = auth_header

            async with client.stream(
                "GET", current_url, headers=headers, timeout=_MEDIA_DOWNLOAD_TIMEOUT
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location or hop >= _MAX_MEDIA_REDIRECTS:
                        raise RuntimeError("Too many or invalid media redirects")
                    current_url = urljoin(current_url, location)
                    continue

                if resp.status_code in (401, 403) and not with_auth:
                    return None

                if resp.status_code == 401 and with_auth and not retried_401 and hop == 0:
                    self._tokens.invalidate(auth_header)
                    auth_header = await self._tokens.authorization_header()
                    retried_401 = True
                    continue

                resp.raise_for_status()

                content_length = resp.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > _MAX_ATTACHMENT_BYTES:
                            raise ValueError("QQ attachment exceeds size limit")
                    except ValueError as exc:
                        if "exceeds size limit" in str(exc):
                            raise

                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > _MAX_ATTACHMENT_BYTES:
                        raise ValueError("QQ attachment exceeds size limit")
                if not buf:
                    raise ValueError("QQ attachment payload is empty")
                return bytes(buf), resp.headers.get("content-type", "")

        raise RuntimeError("Exceeded maximum media redirect hops")

    async def _download_attachment(self, attachment: MediaAttachment) -> Path | None:
        if not attachment.url:
            return None
        if not _is_allowed_media_url(attachment.url):
            host = urlsplit(attachment.url).hostname or "<empty>"
            logger.warning("Skipping QQ attachment download from non-QQ host: %s", host)
            return None

        fetched = await self._fetch_media_bytes(attachment.url, with_auth=False)
        if fetched is None:
            if not self._settings.qq_bot_configured:
                return None
            fetched = await self._fetch_media_bytes(attachment.url, with_auth=True)
            if fetched is None:
                return None

        data, resp_content_type = fetched
        inbox_dir = Path(self._settings.agy_workspace) / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(inbox_dir, 0o755)
            except OSError:
                pass

        effective_ct = attachment.content_type or resp_content_type
        if effective_ct == "application/octet-stream" and resp_content_type:
            effective_ct = resp_content_type
        safe_name = _sanitize_filename(attachment.filename, content_type=effective_ct)
        target_path = _allocate_inbox_path(inbox_dir, safe_name)
        target_path.write_bytes(data)
        if os.name != "nt":
            try:
                os.chmod(target_path, 0o644)
            except OSError:
                pass
        return target_path

    async def _localize_attachments(
        self, attachments: list[MediaAttachment]
    ) -> list[MediaAttachment]:
        for attachment in attachments:
            if attachment.local_path is not None or not attachment.url:
                continue
            try:
                attachment.local_path = await self._download_attachment(attachment)
            except Exception as exc:
                attachment.error = type(exc).__name__
                logger.warning(
                    "Failed to download QQ attachment %s (%s)",
                    attachment.filename,
                    type(exc).__name__,
                )
        return attachments

    def _is_duplicate(self, message_id: str) -> bool:
        now = self._clock()
        seen = self._seen_message_ids
        while seen and now - next(iter(seen.values())) >= self._dedup_ttl:
            seen.popitem(last=False)
        duplicate = seen.pop(message_id, None) is not None
        seen[message_id] = now
        if len(seen) > self._dedup_max_entries:
            seen.popitem(last=False)
        return duplicate

    async def handle_gateway_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if event_type == "FRIEND_ADD":
            openid = str(payload.get("openid") or "").strip()
            scene_param = payload.get("scene_param")
            if openid and self._friend_add_handler is not None:
                paired = await self._friend_add_handler(
                    openid, str(scene_param) if scene_param is not None else None
                )
                if paired:
                    logger.info("QQ user paired via FRIEND_ADD (user_openid=%s)", openid)
            return

        users, allowed_groups, allow_group_chat = self._resolve_allowlist()
        author = payload.get("author")
        if not isinstance(author, dict):
            author = {}
        raw_text = str(payload.get("content") or "")
        text = raw_text.strip()
        message_id = _identifier(payload.get("id"))
        chat_type: ChatType
        if event_type == "C2C_MESSAGE_CREATE":
            sender_id = _identifier(author.get("user_openid")) or _identifier(author.get("id"))
            if not sender_id or sender_id not in users:
                if sender_id and self._pairing_code_handler is not None:
                    paired = await self._pairing_code_handler(sender_id, raw_text)
                    if paired:
                        if message_id:
                            self._is_duplicate(message_id)
                        logger.info(
                            "QQ user paired via C2C pairing code (user_openid=%s)", sender_id
                        )
                        try:
                            await self._sender.send_c2c_message(
                                sender_id,
                                "配对成功！你现在可以直接向助手发消息了。",
                                msg_id=message_id or None,
                                msg_seq=1,
                            )
                        except Exception:
                            logger.warning(
                                "QQ pairing confirmation send failed (user_openid=%s)",
                                sender_id,
                            )
                        return
                if sender_id and self._blocked_attempt_handler is not None:
                    self._blocked_attempt_handler("c2c", sender_id)
                logger.warning(
                    "QQ C2C message ignored: sender not in ALLOWED_QQ_USER_OPENIDS (user_openid=%s)",
                    sender_id or "<empty>",
                )
                return
            scope, chat_id, chat_type = "c2c", sender_id, "private"
        elif event_type == "GROUP_AT_MESSAGE_CREATE":
            group_id = _identifier(payload.get("group_openid") or payload.get("group_id"))
            if not allow_group_chat:
                if group_id and self._blocked_attempt_handler is not None:
                    self._blocked_attempt_handler("group", group_id)
                logger.warning(
                    "QQ group message ignored: group chat disabled (group_openid=%s)",
                    _redact_openid(group_id),
                )
                return
            if not group_id or group_id not in allowed_groups:
                if group_id and self._blocked_attempt_handler is not None:
                    self._blocked_attempt_handler("group", group_id)
                logger.warning(
                    "QQ group message ignored: group not in allowlist (group_openid=%s)",
                    _redact_openid(group_id),
                )
                return
            sender_id = _identifier(author.get("member_openid")) or _identifier(author.get("id"))
            allowed_group_members = self._settings.allowed_qq_users
            if allowed_group_members and sender_id not in allowed_group_members:
                if self._blocked_attempt_handler is not None:
                    self._blocked_attempt_handler("group", group_id)
                logger.warning(
                    "QQ group message ignored: member not in allowlist "
                    "(group_openid=%s, member_openid=%s)",
                    _redact_openid(group_id),
                    _redact_openid(sender_id),
                )
                return
            scope, chat_id, chat_type = "group", group_id, "group"
            text = _LEADING_MENTION.sub("", text, count=1)
        else:
            return

        if message_id and self._is_duplicate(message_id):
            return
        attachments = await self._localize_attachments(_attachments(payload.get("attachments")))
        session_key = make_session_key(self.name, chat_id, scope)
        reply_to_message_id, ref_content = _extract_message_reference(payload)
        metadata: dict[str, Any] = {}
        if reply_to_message_id:
            quoted = self._message_store.get(reply_to_message_id, session_key=session_key)
            if quoted is not None:
                metadata["quoted_message"] = {
                    "message_id": quoted.message_id,
                    "role": quoted.role,
                    "text": quoted.text,
                    "article_id": quoted.article_id,
                }
                if quoted.article_id:
                    metadata["quoted_article_id"] = quoted.article_id
            elif ref_content:
                metadata["quoted_message"] = {
                    "message_id": reply_to_message_id,
                    "role": "unknown",
                    "text": ref_content,
                    "article_id": None,
                }
            else:
                metadata["quoted_message_missing"] = True

        if message_id:
            summary = _inbound_cache_summary(text, attachments)
            if summary:
                self._message_store.record(message_id, session_key, "user", summary)

        inbound = InboundMessage(
            channel=self.name,
            session_key=session_key,
            sender_id=sender_id,
            chat_id=chat_id,
            chat_type=chat_type,
            text=text,
            message_id=message_id or None,
            reply_to_message_id=reply_to_message_id,
            attachments=attachments,
            urls=extract_urls(text),
            raw=payload,
            metadata=metadata,
        )
        token = self._active_reply.set((inbound.session_key, inbound.message_id))
        try:
            await self._router.handle_message(inbound)
        finally:
            self._active_reply.reset(token)

    def _chunks(self, text: str) -> list[str]:
        caps = self.capabilities
        if not caps.allows_plain_urls:
            text = sanitize_outbound_urls(text)
        if not caps.supports_markdown:
            text = markdown_to_plain_text(text)
        return split_message_chunks(text, caps.max_message_len)

    async def send_message(self, msg: OutboundMessage) -> str | None:
        try:
            scope, openid = _destination(msg.session_key)
        except (TypeError, ValueError):
            return None
        msg_id = msg.reply_to_message_id
        active = self._active_reply.get()
        if not msg_id and active is not None and active[0] == msg.session_key:
            msg_id = active[1]
        send = self._sender.send_c2c_message if scope == "c2c" else self._sender.send_group_message
        use_markdown = self._settings.qq_enable_markdown
        article_id = str(msg.metadata.get("article_id") or "").strip() or None
        sent_id = None
        for chunk in self._chunks(msg.text):
            chunk_id = await send(openid, chunk, msg_id=msg_id, markdown=use_markdown)
            if chunk_id is not None:
                sent_id = chunk_id
                self.record_outbound_message(
                    msg.session_key, chunk_id, chunk, article_id=article_id
                )
        return sent_id

    async def send_proactive(
        self, session_key: str, text: str, *, article_id: str | None = None
    ) -> bool:
        try:
            scope, openid = _destination(session_key)
        except (TypeError, ValueError):
            return False
        allowed_users, allowed_groups, allow_group_chat = self._resolve_allowlist()
        if scope == "c2c":
            allowed = openid in allowed_users
        else:
            allowed = allow_group_chat and openid in allowed_groups
        if not allowed:
            logger.warning("QQ proactive delivery denied by %s allowlist settings", scope)
            return False
        try:
            chunks = self._chunks(text)
        except (TypeError, ValueError):
            return False
        send = (
            self._sender.send_proactive_c2c if scope == "c2c" else self._sender.send_proactive_group
        )
        use_markdown = self._settings.qq_enable_markdown
        clean_article_id = (article_id or "").strip() or None
        use_capture = isinstance(self._sender, QQMessageSender) and (
            getattr(type(self._sender), "capture_proactive_ids", None)
            is QQMessageSender.capture_proactive_ids
        )
        cm: AbstractContextManager[list[str | None]] = (
            self._sender.capture_proactive_ids() if use_capture else nullcontext([])
        )
        with cm as captured_ids:
            for chunk in chunks:
                seen_len = len(captured_ids) if isinstance(captured_ids, list) else 0
                try:
                    if not await send(openid, chunk, markdown=use_markdown):
                        return False
                except Exception:
                    logger.warning("QQ proactive delivery failed")
                    return False
                if isinstance(captured_ids, list) and len(captured_ids) > seen_len:
                    chunk_id = captured_ids[-1]
                    if chunk_id is not None:
                        self.record_outbound_message(
                            session_key, chunk_id, chunk, article_id=clean_article_id
                        )
        return True
