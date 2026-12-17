"""Send QQ Official Bot v2 plain-text and native Markdown messages."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from ..base import markdown_to_plain_text
from .auth import QQAuthError, QQTokenManager

logger = logging.getLogger(__name__)


def _valid_http_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        return url
    return None


class QQSendError(RuntimeError):
    """QQ did not accept a message."""


@dataclass(frozen=True)
class QQShareLink:
    url: str
    has_callback: bool = False


class QQMessageSender:
    def __init__(
        self,
        *,
        token_manager: QQTokenManager,
        api_base_url: str,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
        seq_ttl_seconds: float = 3600.0,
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
        self._proactive_id_sink: ContextVar[list[str | None] | None] = ContextVar(
            "qq_proactive_id_sink", default=None
        )

    @contextmanager
    def capture_proactive_ids(self) -> Iterator[list[str | None]]:
        sink: list[str | None] = []
        token = self._proactive_id_sink.set(sink)
        try:
            yield sink
        finally:
            self._proactive_id_sink.reset(token)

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

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(trust_env=False)
        return self._http

    async def _post(
        self, scope: str, openid: str, payload: dict[str, Any]
    ) -> dict[str, object] | None:
        if not openid or openid in {".", ".."}:
            raise QQSendError("Invalid QQ message destination")
        try:
            url = f"{self._api_base_url}/v2/{scope}/{quote(openid, safe='')}/messages"
            client = self._ensure_http()
            authorization = await self._tokens.authorization_header()
            response = await client.post(
                url, headers={"Authorization": authorization}, json=payload, timeout=self._timeout
            )
            if response.status_code == 401:
                self._tokens.invalidate(authorization)
                authorization = await self._tokens.authorization_header()
                response = await client.post(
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

    async def generate_url_link(self, callback_data: str | None = None) -> QQShareLink:
        """Generate a bot C2C share URL via /v2/generate_url_link, falling back to /users/@me."""
        payload: dict[str, Any] = {}
        if callback_data is not None:
            cleaned = callback_data.strip()
            if cleaned:
                payload["callback_data"] = cleaned[:32]

        client = self._ensure_http()
        link_url = f"{self._api_base_url}/v2/generate_url_link"
        try:
            authorization = await self._tokens.authorization_header()
            response = await client.post(
                link_url,
                headers={"Authorization": authorization},
                json=payload,
                timeout=self._timeout,
            )
            if response.status_code == 401:
                self._tokens.invalidate(authorization)
                authorization = await self._tokens.authorization_header()
                response = await client.post(
                    link_url,
                    headers={"Authorization": authorization},
                    json=payload,
                    timeout=self._timeout,
                )
            if response.is_success:
                body = response.json()
                if isinstance(body, dict):
                    code = body.get("code")
                    if not (type(code) is int and code != 0):
                        data = body.get("data")
                        url = _valid_http_url(data.get("url")) if isinstance(data, dict) else None
                        url = url or _valid_http_url(body.get("url"))
                        if url is not None:
                            return QQShareLink(url, has_callback="callback_data" in payload)
        except Exception:
            logger.warning("QQ generate_url_link failed, falling back to /users/@me")

        me_url = f"{self._api_base_url}/users/@me"
        try:
            authorization = await self._tokens.authorization_header()
            response = await client.get(
                me_url,
                headers={"Authorization": authorization},
                timeout=self._timeout,
            )
            if response.status_code == 401:
                self._tokens.invalidate(authorization)
                authorization = await self._tokens.authorization_header()
                response = await client.get(
                    me_url,
                    headers={"Authorization": authorization},
                    timeout=self._timeout,
                )
            if response.is_success:
                body = response.json()
                if isinstance(body, dict):
                    code = body.get("code")
                    if not (type(code) is int and code != 0):
                        url = _valid_http_url(body.get("share_url"))
                        if url is None and isinstance(body.get("data"), dict):
                            url = _valid_http_url(body["data"].get("share_url"))
                        if url is not None:
                            return QQShareLink(url)
        except Exception:
            pass

        raise QQSendError("Unable to obtain QQ bot share URL")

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
        result: dict[str, object] | None = None
        try:
            result = await self._post(scope, openid, payload)
        except QQSendError as error:
            if markdown and "authentication failed" not in str(error):
                logger.warning(
                    "QQ proactive markdown delivery failed, falling back to plain text: %s",
                    error,
                )
                try:
                    result = await self._post(
                        scope,
                        openid,
                        {"content": markdown_to_plain_text(text), "msg_type": 0},
                    )
                except QQSendError as fallback_error:
                    logger.warning("QQ proactive delivery failed: %s", fallback_error)
                    return False
            else:
                logger.warning("QQ proactive delivery failed: %s", error)
                return False
        sink = self._proactive_id_sink.get()
        if sink is not None:
            message_id = result.get("id") if result is not None else None
            sink.append(str(message_id) if message_id is not None else None)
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
