"""QQ Gateway discovery, WebSocket session recovery, and event dispatch."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import sys
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect

from .auth import QQAuthError, QQTokenManager

logger = logging.getLogger(__name__)

# WebSocket DEBUG logs can include the Identify and Resume frames containing credentials.
_wire_logger = logging.Logger("qq.gateway.wire")
_wire_logger.addHandler(logging.NullHandler())

_IP_ALLOWLIST_ERROR_CODES = frozenset({11298, 40023002})


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _extract_error_code(data: object) -> int | None:
    if not isinstance(data, dict):
        return None
    code = data.get("code")
    if type(code) is int and code != 0:
        return code
    return None


def _format_discovery_error_code(code: int) -> str:
    if code in _IP_ALLOWLIST_ERROR_CODES:
        return f"code {code}: server egress IP is not in QQ IP allowlist"
    return f"code {code}"


class QQGatewayError(RuntimeError):
    """QQ gateway discovery or protocol handling failed."""


@dataclass(frozen=True, slots=True)
class QQGatewayStatus:
    state: str  # "stopped" | "connecting" | "connected" | "reconnecting" | "error"
    connected_at: str | None = None
    last_event_at: str | None = None
    last_disconnect_at: str | None = None
    last_close_code: int | None = None
    last_error: str | None = None
    reconnect_count: int = 0
    session_id_present: bool = False
    sandbox: bool = False


class _WebSocket(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


WebSocketConnector = Callable[[str], AbstractAsyncContextManager[_WebSocket]]


def _connect(url: str) -> AbstractAsyncContextManager[_WebSocket]:
    return connect(url, logger=_wire_logger, proxy=None)


class QQGatewayClient:
    def __init__(
        self,
        *,
        token_manager: QQTokenManager,
        api_base_url: str,
        intents: int,
        on_dispatch: Callable[[str, dict[str, Any]], Awaitable[None]],
        ws_connect: WebSocketConnector | None = None,
        http_client: httpx.AsyncClient | None = None,
        initial_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        jitter_ratio: float = 0.25,
        max_missed_acks: int = 2,
        hello_timeout_seconds: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        shard: tuple[int, int] = (0, 1),
        sandbox: bool | None = None,
        discovery_error_threshold: int = 3,
    ) -> None:
        self._tokens = token_manager
        self._gateway_url = f"{api_base_url.rstrip('/')}/gateway"
        self._intents = intents
        self._on_dispatch = on_dispatch
        self._ws_connect = ws_connect or _connect
        self._http = http_client
        self._owns_http = http_client is None
        self._initial_backoff = initial_backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._backoff = self._initial_backoff
        self._jitter = jitter_ratio
        self._max_missed_acks = max_missed_acks
        self._hello_timeout_seconds = hello_timeout_seconds
        self._sleep = sleep
        self._rng = rng
        self._shard = shard
        self._sandbox = ("sandbox." in api_base_url.lower()) if sandbox is None else sandbox
        self._discovery_error_threshold = max(1, discovery_error_threshold)
        self._lifecycle_lock = asyncio.Lock()
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._dispatch_tasks: set[asyncio.Task[None]] = set()
        self._ws: _WebSocket | None = None
        self._session_id: str | None = None
        self._last_seq: int | None = None
        self._awaiting_ack = False
        self._missed_acks = 0
        self._state = "stopped"
        self._connected_at: str | None = None
        self._last_event_at: str | None = None
        self._last_disconnect_at: str | None = None
        self._last_close_code: int | None = None
        self._last_error: str | None = None
        self._reconnect_count = 0
        self._consecutive_discovery_failures = 0

    def status(self) -> QQGatewayStatus:
        return QQGatewayStatus(
            state=self._state,
            connected_at=self._connected_at,
            last_event_at=self._last_event_at,
            last_disconnect_at=self._last_disconnect_at,
            last_close_code=self._last_close_code,
            last_error=self._last_error,
            reconnect_count=self._reconnect_count,
            session_id_present=bool(self._session_id),
            sandbox=self._sandbox,
        )

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._task is not None and not self._task.done():
                return
            self._stopping.clear()
            self._backoff = self._initial_backoff
            self._state = "connecting"
            self._connected_at = None
            self._last_close_code = None
            self._last_error = None
            self._reconnect_count = 0
            self._consecutive_discovery_failures = 0
            self._task = asyncio.create_task(self._run(), name="qq-gateway")

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._stopping.set()
            tasks = list(self._dispatch_tasks)
            if self._task is not None:
                tasks.append(self._task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._task = None
            self._session_id = None
            self._last_seq = None
            self._state = "stopped"
            if self._owns_http and self._http is not None:
                await self._http.aclose()
                self._http = None

    async def _discover(self) -> str:
        try:
            if self._http is None:
                self._http = httpx.AsyncClient(timeout=15.0, trust_env=False)
            authorization = await self._tokens.authorization_header()
            response = await self._http.get(
                self._gateway_url, headers={"Authorization": authorization}
            )
            if response.status_code == 401:
                self._tokens.invalidate(authorization)
                authorization = await self._tokens.authorization_header()
                response = await self._http.get(
                    self._gateway_url, headers={"Authorization": authorization}
                )
        except QQAuthError as error:
            raise QQGatewayError(f"QQ gateway authentication failed: {error}") from None
        except Exception:
            raise QQGatewayError("QQ gateway discovery request failed") from None
        if not response.is_success:
            error_code: int | None = None
            try:
                error_code = _extract_error_code(response.json())
            except (ValueError, TypeError, RecursionError):
                error_code = None
            if error_code is not None:
                raise QQGatewayError(
                    f"QQ gateway discovery returned HTTP {response.status_code} "
                    f"({_format_discovery_error_code(error_code)})"
                )
            raise QQGatewayError(f"QQ gateway discovery returned HTTP {response.status_code}")
        try:
            body = response.json()
        except (TypeError, ValueError, RecursionError):
            raise QQGatewayError("QQ gateway discovery returned an invalid WSS URL") from None
        error_code = _extract_error_code(body)
        if error_code is not None:
            raise QQGatewayError(
                f"QQ gateway discovery returned error ({_format_discovery_error_code(error_code)})"
            )
        if isinstance(body, dict):
            url = body.get("url")
            if isinstance(url, str):
                try:
                    parsed = urlsplit(url)
                    if parsed.scheme == "wss" and parsed.hostname and parsed.username is None:
                        return url
                except ValueError:
                    pass
        raise QQGatewayError("QQ gateway discovery returned an invalid WSS URL")

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                url = await self._discover()
            except QQGatewayError as error:
                self._last_error = str(error)
                self._last_disconnect_at = _utc_now()
                self._consecutive_discovery_failures += 1
                if self._consecutive_discovery_failures >= self._discovery_error_threshold:
                    self._state = "error"
                else:
                    self._state = "reconnecting"
                self._reconnect_count += 1
                logger.warning("QQ gateway discovery failed: %s", error)
            else:
                self._consecutive_discovery_failures = 0
                ws: _WebSocket | None = None
                close_code = None
                reconnect_immediately = False
                interrupted = False
                try:
                    async with self._ws_connect(url) as socket:
                        ws = socket
                        reconnect_immediately = await self._run_connection(ws)
                except Exception as exc:
                    interrupted = True
                    close_code = getattr(getattr(exc, "rcvd", None), "code", None) or getattr(
                        exc, "code", None
                    )
                    if not isinstance(close_code, int):
                        logger.warning("QQ gateway connection interrupted")
                close_code = close_code or getattr(ws, "close_code", None)
                if self._stopping.is_set():
                    break
                self._last_disconnect_at = _utc_now()
                if isinstance(close_code, int):
                    self._last_close_code = close_code
                    if close_code in (4914, 4915):
                        logger.error("QQ gateway closed with terminal code %d", close_code)
                        self._state = "error"
                        self._last_error = f"QQ gateway closed with terminal code {close_code}"
                        self._stopping.set()
                        break
                    if close_code in (4006, 4007) or 4900 <= close_code <= 4913:
                        logger.warning(
                            "QQ gateway disconnected with close code %d (session invalidated)",
                            close_code,
                        )
                        self._last_error = f"QQ gateway disconnected with close code {close_code}"
                        self._session_id = None
                        self._last_seq = None
                    else:
                        logger.warning("QQ gateway disconnected with close code %d", close_code)
                        self._last_error = f"QQ gateway disconnected with close code {close_code}"
                elif interrupted and self._last_error is None:
                    self._last_error = "QQ gateway connection interrupted"
                self._state = "reconnecting"
                self._reconnect_count += 1
                if reconnect_immediately:
                    continue  # Op 7 requests an immediate reconnect.
            if not self._stopping.is_set():
                delay = min(self._max_backoff, self._backoff * (1 + self._jitter * self._rng()))
                self._backoff = min(self._max_backoff, self._backoff * 2)
                await self._sleep(delay)

    async def _run_connection(self, ws: _WebSocket) -> bool:
        self._ws = ws
        self._awaiting_ack = False
        self._missed_acks = 0
        clock = asyncio.get_running_loop().time
        hello_deadline = clock() + self._hello_timeout_seconds
        try:
            while not self._stopping.is_set():
                if self._heartbeat_task is None:
                    try:
                        message = await asyncio.wait_for(
                            ws.recv(), timeout=hello_deadline - clock()
                        )
                    except TimeoutError:
                        self._last_error = "QQ gateway timed out waiting for Hello"
                        logger.warning("QQ gateway timed out waiting for Hello")
                        return False
                else:
                    message = await ws.recv()
                frame = json.loads(message)
                op = frame["op"]
                data = frame.get("d")
                if op == 10 and self._heartbeat_task is None:
                    await self._hello(ws, data)
                elif op == 0:
                    self._dispatch(frame)
                elif op == 1:
                    await self._send_heartbeat(ws)
                elif op == 11:
                    self._awaiting_ack = False
                    self._missed_acks = 0
                elif op == 7:
                    logger.info("QQ gateway received Op 7 Reconnect")
                    return True
                elif op == 9:
                    resumable = bool(data)
                    logger.warning(
                        "QQ gateway received Op 9 Invalid Session (resumable=%s)", resumable
                    )
                    self._last_error = f"QQ gateway invalid session (resumable={resumable})"
                    if not resumable:
                        self._session_id = None
                        self._last_seq = None
                    return False
            return False
        finally:
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                await asyncio.gather(self._heartbeat_task, return_exceptions=True)
                self._heartbeat_task = None
            await self._close_socket(ws)

    async def _hello(self, ws: _WebSocket, data: Any) -> None:
        interval = float(data["heartbeat_interval"]) / 1000
        if interval <= 0 or not math.isfinite(interval):
            raise QQGatewayError("QQ gateway sent an invalid heartbeat interval")
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat(ws, interval), name="qq-heartbeat"
        )
        token = await self._tokens.authorization_header()
        if self._session_id is not None and self._last_seq is not None:
            await ws.send(
                json.dumps(
                    {
                        "op": 6,
                        "d": {
                            "token": token,
                            "session_id": self._session_id,
                            "seq": self._last_seq,
                        },
                    }
                )
            )
        else:
            await ws.send(
                json.dumps(
                    {
                        "op": 2,
                        "d": {
                            "token": token,
                            "intents": self._intents,
                            "shard": list(self._shard),
                            "properties": {
                                "$os": sys.platform,
                                "$browser": "agy-assistant",
                                "$device": "agy-assistant",
                            },
                        },
                    }
                )
            )

    def _dispatch(self, frame: dict[str, Any]) -> None:
        now = _utc_now()
        self._last_event_at = now
        seq = frame.get("s")
        if isinstance(seq, int):
            self._last_seq = seq
        event = frame.get("t")
        data = frame.get("d")
        payload = data if isinstance(data, dict) else {}
        if event == "READY":
            session_id = payload.get("session_id")
            if isinstance(session_id, str) and session_id:
                self._session_id = session_id
            self._backoff = self._initial_backoff
            self._state = "connected"
            self._connected_at = now
            self._last_error = None
            self._consecutive_discovery_failures = 0
            logger.info(
                "QQ gateway READY (session_id_present=%s, sandbox=%s)",
                bool(self._session_id),
                self._sandbox,
            )
        elif event == "RESUMED":
            self._backoff = self._initial_backoff
            self._state = "connected"
            self._connected_at = now
            self._last_error = None
            self._consecutive_discovery_failures = 0
            logger.info(
                "QQ gateway RESUMED (seq=%s, sandbox=%s)",
                self._last_seq,
                self._sandbox,
            )
        if isinstance(event, str):
            task = asyncio.create_task(self._deliver(event, payload), name="qq-dispatch")
            self._dispatch_tasks.add(task)
            task.add_done_callback(self._dispatch_done)

    async def _deliver(self, event: str, payload: dict[str, Any]) -> None:
        await self._on_dispatch(event, payload)

    def _dispatch_done(self, task: asyncio.Task[None]) -> None:
        self._dispatch_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            # Callback exceptions may carry request details containing credentials.
            logger.warning("QQ gateway dispatch handler failed")

    async def _send_heartbeat(self, ws: _WebSocket) -> None:
        self._awaiting_ack = True
        await ws.send(json.dumps({"op": 1, "d": self._last_seq}))

    async def _heartbeat(self, ws: _WebSocket, interval: float) -> None:
        try:
            while True:
                await self._sleep(interval)
                if self._awaiting_ack:
                    self._missed_acks += 1
                    if self._missed_acks >= self._max_missed_acks:
                        self._last_error = "QQ gateway heartbeat ACKs missing"
                        logger.warning("QQ gateway heartbeat ACKs missing, closing connection")
                        break
                await self._send_heartbeat(ws)
        except Exception:
            logger.warning("QQ gateway heartbeat failed")
        await self._close_socket(ws)

    async def _close_socket(self, ws: _WebSocket) -> None:
        if self._ws is ws:
            self._ws = None
            try:
                await ws.close()
            except Exception:
                logger.warning("QQ gateway WebSocket close failed")
