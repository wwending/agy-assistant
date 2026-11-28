"""Channel lifecycle and single-target proactive delivery."""

from __future__ import annotations

import logging

from .base import Channel, normalize_session_key, parse_session_key, sanitize_outbound_urls

logger = logging.getLogger(__name__)


class ChannelRegistry:
    def __init__(self) -> None:
        self._channels: dict[str, Channel] = {}

    def register(self, channel: Channel) -> None:
        name = channel.name.strip().lower()
        if not name or name in self._channels:
            raise ValueError(f"Empty or duplicate channel name: {channel.name!r}")
        self._channels[name] = channel

    def unregister(self, name: str) -> Channel | None:
        return self._channels.pop(name.strip().lower(), None)

    def get(self, name: str) -> Channel | None:
        return self._channels.get(name.strip().lower())

    def list_channels(self) -> list[Channel]:
        return list(self._channels.values())

    async def start_all(self) -> None:
        for channel in self.list_channels():
            try:
                await channel.start()
            except Exception:
                logger.exception("Could not start channel %s", channel.name)

    async def stop_all(self) -> None:
        for channel in reversed(self.list_channels()):
            try:
                await channel.stop()
            except Exception:
                logger.exception("Could not stop channel %s", channel.name)

    async def _try_proactive(self, name: str, session_key: str, text: str) -> bool:
        channel = self.get(name)
        if channel is None or not channel.capabilities.supports_proactive_push:
            return False
        if not channel.capabilities.allows_plain_urls:
            text = sanitize_outbound_urls(text)
        try:
            return await channel.send_proactive(session_key, text)
        except Exception:
            logger.exception("Proactive delivery failed on channel %s", name)
            return False

    async def send_proactive(
        self,
        session_key: str,
        text: str,
        *,
        fallback_session_key: str | None = None,
    ) -> tuple[bool, str]:
        primary_key = normalize_session_key(session_key)
        primary_name, primary_scope, primary_target = parse_session_key(primary_key)
        if await self._try_proactive(primary_name, primary_key, text):
            return True, primary_key

        if fallback_session_key is not None:
            fallback_key = normalize_session_key(fallback_session_key)
            name, scope, target = parse_session_key(fallback_key)
            same_destination = (name.strip().lower(), scope, target) == (
                primary_name.strip().lower(),
                primary_scope,
                primary_target,
            )
            if not same_destination:
                fallback_text = f"[Fallback from {primary_name}] {text}"
                if await self._try_proactive(name, fallback_key, fallback_text):
                    return True, fallback_key
        return False, primary_key
