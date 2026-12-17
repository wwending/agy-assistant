"""Channel lifecycle and single/multi-target proactive delivery."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from .base import Channel, normalize_session_key, parse_session_key, sanitize_outbound_urls

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProactiveDeliveryResult:
    """Outcome summary for delivering a Proactive Job across one or more target sessions."""

    delivered: list[str]
    failed: list[str]
    fallback_delivered: str | None = None


def _canonical_target(session_key: str) -> tuple[str, str | None, str]:
    name, scope, target = parse_session_key(session_key)
    return (name.strip().lower(), scope.strip().lower() if scope else None, target)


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

    async def _try_proactive(
        self, name: str, session_key: str, text: str, *, article_id: str | None = None
    ) -> bool:
        channel = self.get(name)
        if channel is None or not channel.capabilities.supports_proactive_push:
            return False
        if not channel.capabilities.allows_plain_urls:
            text = sanitize_outbound_urls(text)
        try:
            if article_id is not None:
                params = inspect.signature(channel.send_proactive).parameters
                if "article_id" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    return bool(
                        await cast(Any, channel).send_proactive(
                            session_key, text, article_id=article_id
                        )
                    )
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
        article_id: str | None = None,
    ) -> tuple[bool, str]:
        primary_key = normalize_session_key(session_key)
        primary_name, primary_scope, primary_target = parse_session_key(primary_key)
        if await self._try_proactive(primary_name, primary_key, text, article_id=article_id):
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

    async def send_proactive_many(
        self,
        session_keys: Sequence[str],
        text: str,
        *,
        fallback_session_key: str | None = None,
    ) -> ProactiveDeliveryResult:
        """Deliver identical proactive output to explicit targets, falling back only if all fail."""
        targets: list[str] = []
        seen: set[tuple[str, str | None, str]] = set()
        for raw_key in session_keys:
            normalized = normalize_session_key(raw_key)
            canon = _canonical_target(normalized)
            if canon not in seen:
                seen.add(canon)
                targets.append(normalized)

        delivered: list[str] = []
        failed: list[str] = []
        for target_key in targets:
            channel_name, _, _ = parse_session_key(target_key)
            if await self._try_proactive(channel_name, target_key, text):
                delivered.append(target_key)
            else:
                failed.append(target_key)

        fallback_delivered: str | None = None
        if not delivered and failed and fallback_session_key is not None:
            fallback_key = normalize_session_key(fallback_session_key)
            fallback_canon = _canonical_target(fallback_key)
            if fallback_canon not in seen:
                first_failed_channel = parse_session_key(failed[0])[0]
                fb_name, _, _ = parse_session_key(fallback_key)
                fallback_text = f"[Fallback from {first_failed_channel}] {text}"
                if await self._try_proactive(fb_name, fallback_key, fallback_text):
                    fallback_delivered = fallback_key

        return ProactiveDeliveryResult(
            delivered=delivered,
            failed=failed,
            fallback_delivered=fallback_delivered,
        )
