"""Adapt QQ group mentions and direct messages to the shared Assistant router."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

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
from .sender import QQMessageSender, QQShareLink

if TYPE_CHECKING:
    import httpx

    from app.config import Settings

    from ..router import AssistantRouter

logger = logging.getLogger(__name__)
_LEADING_MENTION = re.compile(r"^(?:<@!?[^<>\s]+>|@[^\s]+(?:\s+|$))\s*")
_TARGET = re.compile(r"[^\s:/\\?#%\x00-\x1f\x7f]+")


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
        self._seen_message_ids: OrderedDict[str, float] = OrderedDict()
        self._active_reply: ContextVar[tuple[str, str | None] | None] = ContextVar(
            "qq_active_reply", default=None
        )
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
                if self._owns_tokens:
                    await self._tokens.aclose()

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
        inbound = InboundMessage(
            channel=self.name,
            session_key=make_session_key(self.name, chat_id, scope),
            sender_id=sender_id,
            chat_id=chat_id,
            chat_type=chat_type,
            text=text,
            message_id=message_id or None,
            attachments=_attachments(payload.get("attachments")),
            urls=extract_urls(text),
            raw=payload,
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
        sent_id = None
        for chunk in self._chunks(msg.text):
            chunk_id = await send(openid, chunk, msg_id=msg_id, markdown=use_markdown)
            if chunk_id is not None:
                sent_id = chunk_id
        return sent_id

    async def send_proactive(self, session_key: str, text: str) -> bool:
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
        for chunk in chunks:
            try:
                if not await send(openid, chunk, markdown=use_markdown):
                    return False
            except Exception:
                logger.warning("QQ proactive delivery failed")
                return False
        return True
