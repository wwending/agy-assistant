"""Send QQ Official Bot v2 plain-text and native Markdown messages."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from ..base import markdown_to_plain_text
from .auth import QQAuthError, QQTokenManager

logger = logging.getLogger(__name__)


class QQSendError(RuntimeError):
    """QQ did not accept a message."""


class QQMessageSender:
    def __init__(
        self,
        *,
        token_manager: QQTokenManager,
        api_base_url: str,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
        seq_ttl_seconds: float = 300.0,
        seq_max_entries: int = 2048,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if seq_ttl_seconds <= 0 or seq_max_entries <= 0:
            raise ValueError("QQ sequence cache TTL and size must be positive")
        self._tokens = token_manager
        self._api_base_url = api_base_url.rstrip("/")
        self._http = http_client
        self._owns_http = http_client is None
        self._timeout = timeout
        self._seq_ttl = seq_ttl_seconds
        self._seq_max_entries = seq_max_entries
        self._clock = clock
        self._sequences: OrderedDict[str, tuple[int, float]] = OrderedDict()

    def _reserve_seq(self, msg_id: str, explicit_seq: int | None) -> int:
        now = self._clock()
        while self._sequences:
            oldest_id = next(iter(self._sequences))
            if now - self._sequences[oldest_id][1] < self._seq_ttl:
                break
            self._sequences.popitem(last=False)
        next_seq, _ = self._sequences.pop(msg_id, (1, now))
        seq = next_seq if explicit_seq is None else explicit_seq
        self._sequences[msg_id] = (max(next_seq, seq + 1), now)
        if len(self._sequences) > self._seq_max_entries:
            self._sequences.popitem(last=False)
        return seq

    async def _post(
        self, scope: str, openid: str, payload: dict[str, Any]
    ) -> dict[str, object] | None:
        if not openid or openid in {".", ".."}:
            raise QQSendError("Invalid QQ message destination")
        try:
            url = f"{self._api_base_url}/v2/{scope}/{quote(openid, safe='')}/messages"
            if self._http is None:
                self._http = httpx.AsyncClient()
            authorization = await self._tokens.authorization_header()
            response = await self._http.post(
                url, headers={"Authorization": authorization}, json=payload, timeout=self._timeout
            )
            if response.status_code == 401:
                self._tokens.invalidate(authorization)
                authorization = await self._tokens.authorization_header()
                response = await self._http.post(
                    url,
                    headers={"Authorization": authorization},
                    json=payload,
                    timeout=self._timeout,
                )
        except QQAuthError:
            raise QQSendError("QQ message authentication failed") from None
        except Exception:
            raise QQSendError("QQ message request failed") from None
        if not response.is_success:
            raise QQSendError(f"QQ message request returned HTTP {response.status_code}")
        try:
            body = response.json()
        except (ValueError, RecursionError):
            return None
        if not isinstance(body, dict):
            return None
        code = body.get("code")
        if type(code) is int and code != 0:
            raise QQSendError(f"QQ message request returned error code {code}")
        return body

    async def _send_message(
        self,
        scope: str,
        openid: str,
        text: str,
        msg_id: str | None,
        msg_seq: int | None,
        *,
        markdown: bool = False,
    ) -> str | None:
        payload: dict[str, Any] = (
            {"msg_type": 2, "markdown": {"content": text}}
            if markdown
            else {"content": text, "msg_type": 0}
        )
        if msg_id:
            payload.update(msg_id=msg_id, msg_seq=self._reserve_seq(msg_id, msg_seq))
        try:
            result = await self._post(scope, openid, payload)
        except QQSendError as error:
            if not markdown or "authentication failed" in str(error):
                raise
            logger.warning("QQ native markdown send failed, falling back to plain text: %s", error)
            fallback_payload: dict[str, Any] = {
                "content": markdown_to_plain_text(text),
                "msg_type": 0,
            }
            if msg_id:
                fallback_payload.update(msg_id=msg_id, msg_seq=self._reserve_seq(msg_id, None))
            result = await self._post(scope, openid, fallback_payload)
        message_id = result.get("id") if result is not None else None
        return str(message_id) if message_id is not None else None

    async def send_c2c_message(
        self,
        openid: str,
        text: str,
        *,
        msg_id: str | None = None,
        msg_seq: int | None = None,
        markdown: bool = False,
    ) -> str | None:
        return await self._send_message("users", openid, text, msg_id, msg_seq, markdown=markdown)

    async def send_group_message(
        self,
        group_openid: str,
        text: str,
        *,
        msg_id: str | None = None,
        msg_seq: int | None = None,
        markdown: bool = False,
    ) -> str | None:
        return await self._send_message(
            "groups", group_openid, text, msg_id, msg_seq, markdown=markdown
        )

    async def _send_proactive(
        self, scope: str, openid: str, text: str, *, markdown: bool = False
    ) -> bool:
        payload: dict[str, Any] = (
            {"msg_type": 2, "markdown": {"content": text}}
            if markdown
            else {"content": text, "msg_type": 0}
        )
        try:
            await self._post(scope, openid, payload)
        except QQSendError as error:
            if markdown and "authentication failed" not in str(error):
                logger.warning(
                    "QQ proactive markdown delivery failed, falling back to plain text: %s",
                    error,
                )
                try:
                    await self._post(
                        scope,
                        openid,
                        {"content": markdown_to_plain_text(text), "msg_type": 0},
                    )
                    return True
                except QQSendError as fallback_error:
                    logger.warning("QQ proactive delivery failed: %s", fallback_error)
                    return False
            logger.warning("QQ proactive delivery failed: %s", error)
            return False
        return True

    async def send_proactive_c2c(self, openid: str, text: str, *, markdown: bool = False) -> bool:
        return await self._send_proactive("users", openid, text, markdown=markdown)

    async def send_proactive_group(
        self, group_openid: str, text: str, *, markdown: bool = False
    ) -> bool:
        return await self._send_proactive("groups", group_openid, text, markdown=markdown)

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None
