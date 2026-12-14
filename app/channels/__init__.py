"""Public API for messaging transports and Assistant routing."""

from __future__ import annotations

from .base import (
    Channel,
    ChannelCapabilities,
    ChatType,
    InboundMessage,
    MediaAttachment,
    OutboundMessage,
    extract_legacy_telegram_chat_id,
    make_session_key,
    markdown_to_plain_text,
    normalize_session_key,
    parse_session_key,
    sanitize_outbound_urls,
    split_message_chunks,
)
from .coalescer import InboundCoalescer
from .qq import (
    QQAuthError,
    QQChannel,
    QQGatewayClient,
    QQGatewayError,
    QQMessageSender,
    QQSendError,
    QQTokenManager,
)
from .registry import ChannelRegistry
from .router import (
    ArticleServiceProtocol,
    AssistantRouter,
    RunnerProtocol,
    SchedulerProtocol,
    extract_urls,
    is_pure_url_message,
    parse_command,
    sanitize_assistant_prompt,
)
from .telegram import TelegramChannel

__all__ = [
    "ArticleServiceProtocol",
    "AssistantRouter",
    "Channel",
    "ChannelCapabilities",
    "ChannelRegistry",
    "ChatType",
    "InboundCoalescer",
    "InboundMessage",
    "MediaAttachment",
    "OutboundMessage",
    "QQAuthError",
    "QQChannel",
    "QQGatewayClient",
    "QQGatewayError",
    "QQMessageSender",
    "QQSendError",
    "QQTokenManager",
    "RunnerProtocol",
    "SchedulerProtocol",
    "TelegramChannel",
    "extract_legacy_telegram_chat_id",
    "extract_urls",
    "is_pure_url_message",
    "make_session_key",
    "markdown_to_plain_text",
    "normalize_session_key",
    "parse_command",
    "parse_session_key",
    "sanitize_assistant_prompt",
    "sanitize_outbound_urls",
    "split_message_chunks",
]
