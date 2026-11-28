"""Telegram transport for the shared channel registry and router."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .base import Channel, ChannelCapabilities, OutboundMessage, extract_legacy_telegram_chat_id

if TYPE_CHECKING:
    from app.telegram_bot import TelegramBot

logger = logging.getLogger(__name__)


class TelegramChannel(Channel):
    name = "telegram"
    capabilities = ChannelCapabilities(
        supports_stream_edit=True,
        allows_plain_urls=True,
        supports_markdown=True,
        supports_proactive_push=True,
        supports_typing_indicator=True,
        supports_media_attachments=True,
        max_message_len=4000,
    )

    def __init__(self, bot: TelegramBot) -> None:
        self.bot = bot

    async def start(self) -> None:
        await self.bot.start()

    async def stop(self) -> None:
        await self.bot.stop()

    async def send_message(self, msg: OutboundMessage) -> str | None:
        from app.telegram_bot import markdown_to_telegram_html

        chat_id = extract_legacy_telegram_chat_id(msg.session_key)
        if chat_id is None:
            return None

        reply_id = None
        if msg.reply_to_message_id is not None:
            try:
                reply_id = int(msg.reply_to_message_id)
            except ValueError:
                pass

        if msg.parse_mode is None:
            sent_id = await self.bot.send_message(
                chat_id,
                markdown_to_telegram_html(msg.text),
                reply_to_message_id=reply_id,
                parse_mode="HTML",
                fallback_plain_text=msg.text,
            )
        else:
            sent_id = await self.bot.send_message(
                chat_id, msg.text, reply_to_message_id=reply_id, parse_mode=msg.parse_mode
            )
        return str(sent_id) if sent_id is not None else None

    async def edit_message(
        self, session_key: str, message_id: str, text: str, *, parse_mode: str | None = None
    ) -> str | None:
        from app.telegram_bot import markdown_to_telegram_html

        chat_id = extract_legacy_telegram_chat_id(session_key)
        if chat_id is None:
            return None
        try:
            telegram_message_id = int(message_id)
        except ValueError:
            return None
        if parse_mode is None:
            edited_id = await self.bot.edit_message_text(
                chat_id,
                telegram_message_id,
                markdown_to_telegram_html(text),
                parse_mode="HTML",
                fallback_plain_text=text,
            )
        else:
            edited_id = await self.bot.edit_message_text(
                chat_id, telegram_message_id, text, parse_mode=parse_mode
            )
        return str(edited_id) if edited_id is not None else None

    async def send_proactive(self, session_key: str, text: str) -> bool:
        chat_id = extract_legacy_telegram_chat_id(session_key)
        if chat_id is None or (not self.bot.is_configured and self.bot._external_client is None):
            return False
        try:
            return await self.bot.send_proactive_message(chat_id, text) is not False
        except Exception:
            logger.exception("Could not deliver proactive Telegram message to %s", session_key)
            return False

    async def send_typing(self, session_key: str) -> None:
        chat_id = extract_legacy_telegram_chat_id(session_key)
        if chat_id is not None:
            await self.bot.send_chat_action(chat_id, "typing")
