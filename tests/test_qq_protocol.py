import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.channels import (
    QQAuthError,
    QQGatewayClient,
    QQMessageSender,
    QQSendError,
    QQTokenManager,
)

API = "https://api.sgroup.qq.com"
WSS = "wss://gateway.example"
SECRET = "fake-app-secret"
TOKEN = "fake-access-token"


def http_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_token_cache_refresh_and_concurrent_fetch():
    now = 0.0
    calls = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def respond(request):
        nonlocal calls
        assert str(request.url) == "https://bots.qq.com/app/getAppAccessToken"
        assert request.method == "POST"
        assert json.loads(request.content) == {"appId": "app", "clientSecret": SECRET}
        calls += 1
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"access_token": f"token-{calls}", "expires_in": "7200"})

    async with http_client(respond) as client:
        tokens = QQTokenManager("app", SECRET, http_client=client, clock=lambda: now)
        pending = asyncio.gather(*(tokens.get_token() for _ in range(15)))
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        assert await pending == ["token-1"] * 15
        assert calls == 1
        now = 7139.9
        assert await tokens.authorization_header() == "QQBot token-1"
        now = 7140
        assert await tokens.get_token() == "token-2"
        tokens.invalidate()
        assert await tokens.get_token() == "token-3"
        assert await tokens.get_token(force_refresh=True) == "token-4"
        await tokens.aclose()
        assert not client.is_closed


async def test_conditional_token_invalidation_normalizes_authorization():
    def respond(request):
        return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})

    async with http_client(respond) as client:
        tokens = QQTokenManager("app", SECRET, http_client=client)
        await tokens.get_token()
        expires_at = tokens._expires_at
        tokens.invalidate(" QQBot stale-token ")
        assert (tokens._token, tokens._expires_at) == (TOKEN, expires_at)
        tokens.invalidate(f"  qQbOt   {TOKEN}  ")
        assert (tokens._token, tokens._expires_at) == (None, 0.0)


@pytest.mark.parametrize(
    "status, body",
    [
        (403, {"error": SECRET}),
        (200, {"access_token": TOKEN}),
        (200, {"access_token": "", "expires_in": 7200}),
        (200, {"access_token": TOKEN, "expires_in": 0}),
        (200, {"access_token": TOKEN, "expires_in": True}),
        (200, {"access_token": TOKEN, "expires_in": "NaN"}),
        (200, f"invalid JSON: {SECRET} {TOKEN}"),
        (None, None),
    ],
    ids=[
        "http",
        "missing-expiry",
        "empty-token",
        "zero-expiry",
        "bool-expiry",
        "nan",
        "json",
        "network",
    ],
)
async def test_auth_errors_hide_response_and_transport_details(status, body, caplog):
    caplog.set_level("DEBUG")

    def respond(request):
        if status is None:
            raise httpx.ConnectError(f"{SECRET} {TOKEN}", request=request)
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    async with http_client(respond) as client:
        tokens = QQTokenManager("app", SECRET, http_client=client)
        with pytest.raises(QQAuthError) as failure:
            await tokens.get_token()
    assert SECRET not in str(failure.value) + caplog.text
    assert TOKEN not in str(failure.value) + caplog.text


async def test_sender_uses_correct_payloads_and_bounded_sequence_cache():
    now = 0.0
    messages = []

    def respond(request):
        if request.url.host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"QQBot {TOKEN}"
        messages.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": len(messages)})

    async with http_client(respond) as client:
        sender = QQMessageSender(
            token_manager=QQTokenManager("app", SECRET, http_client=client),
            api_base_url=API,
            http_client=client,
            seq_ttl_seconds=5,
            seq_max_entries=2,
            clock=lambda: now,
        )
        for index in range(1, 4):
            assert await sender.send_c2c_message("person", "part", msg_id="a") == str(index)
        await sender.send_group_message("group", "group part", msg_id="b", msg_seq=7)
        await sender.send_c2c_message("person", "again", msg_id="a")
        await sender.send_c2c_message("person", "new", msg_id="c")
        await sender.send_group_message("group", "b was evicted", msg_id="b")
        now = 5
        await sender.send_group_message("group", "b expired", msg_id="b")
        assert await sender.send_proactive_c2c("person", "scheduled")
        assert await sender.send_proactive_group("group", "scheduled")
        await sender.aclose()
        assert not client.is_closed

    assert [payload["msg_seq"] for _, payload in messages[:8]] == [1, 2, 3, 7, 4, 1, 1, 1]
    assert messages[0] == (
        "/v2/users/person/messages",
        {"content": "part", "msg_type": 0, "msg_id": "a", "msg_seq": 1},
    )
    assert messages[3] == (
        "/v2/groups/group/messages",
        {"content": "group part", "msg_type": 0, "msg_id": "b", "msg_seq": 7},
    )
    assert messages[-2:] == [
        ("/v2/users/person/messages", {"content": "scheduled", "msg_type": 0}),
        ("/v2/groups/group/messages", {"content": "scheduled", "msg_type": 0}),
    ]


@pytest.mark.parametrize("retry_status", [200, 401])
async def test_sender_retries_unauthorized_once_with_same_sequence(retry_status, caplog):
    token_requests = 0
    requests = []

    def respond(request):
        nonlocal token_requests
        if request.url.host == "bots.qq.com":
            token_requests += 1
            return httpx.Response(
                200, json={"access_token": f"{TOKEN}-{token_requests}", "expires_in": 7200}
            )
        requests.append((request.headers["Authorization"], json.loads(request.content)))
        return httpx.Response(
            401 if len(requests) == 1 else retry_status, json={"id": "sent", "error": SECRET}
        )

    async with http_client(respond) as client:
        sender = QQMessageSender(
            token_manager=QQTokenManager("app", SECRET, http_client=client),
            api_base_url=API,
            http_client=client,
        )
        if retry_status == 401:
            with pytest.raises(QQSendError, match="HTTP 401"):
                await sender.send_c2c_message("person", "hello", msg_id="in")
        else:
            assert await sender.send_c2c_message("person", "hello", msg_id="in") == "sent"
    payload = {"content": "hello", "msg_type": 0, "msg_id": "in", "msg_seq": 1}
    assert requests == [(f"QQBot {TOKEN}-1", payload), (f"QQBot {TOKEN}-2", payload)]
    assert token_requests == 2
    assert SECRET not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("late_path", ["/gateway", "/v2/users/person/messages"])
async def test_delayed_401_reuses_token_refreshed_by_concurrent_request(late_path):
    token_requests = 0
    late_request_started = asyncio.Event()
    release_late_request = asyncio.Event()
    headers = {}

    async def respond(request):
        nonlocal token_requests
        if request.url.path == "/app/getAppAccessToken":
            token_requests += 1
            return httpx.Response(
                200, json={"access_token": f"{TOKEN}-{token_requests}", "expires_in": 7200}
            )
        path = request.url.path
        authorization = request.headers["Authorization"]
        headers.setdefault(path, []).append(authorization)
        if authorization == f"QQBot {TOKEN}-1":
            if path == late_path:
                late_request_started.set()
                await release_late_request.wait()
            return httpx.Response(401)
        return httpx.Response(200, json={"url": WSS} if path == "/gateway" else {"id": "sent"})

    async def dispatch(event, payload):
        pass

    async with http_client(respond) as client:
        tokens = QQTokenManager("app", SECRET, http_client=client)
        gateway = QQGatewayClient(
            token_manager=tokens,
            api_base_url=API,
            http_client=client,
            intents=0,
            on_dispatch=dispatch,
        )
        sender = QQMessageSender(token_manager=tokens, api_base_url=API, http_client=client)
        operations = {
            "/gateway": (gateway._discover, WSS),
            "/v2/users/person/messages": (
                lambda: sender.send_c2c_message("person", "hello"),
                "sent",
            ),
        }
        late_operation, late_result = operations.pop(late_path)
        early_operation, early_result = next(iter(operations.values()))
        async with asyncio.TaskGroup() as tasks:
            late = tasks.create_task(late_operation())
            await asyncio.wait_for(late_request_started.wait(), 2)
            assert await asyncio.wait_for(early_operation(), 2) == early_result
            release_late_request.set()
            assert await asyncio.wait_for(late, 2) == late_result

    assert token_requests == 2
    assert len(headers) == 2
    assert all(values == [f"QQBot {TOKEN}-1", f"QQBot {TOKEN}-2"] for values in headers.values())


@pytest.mark.parametrize("code", [0, True, "123", 123])
async def test_sender_checks_integer_api_error_codes_in_success_response(code):
    def respond(request):
        if request.url.host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        return httpx.Response(200, json={"id": "sent", "code": code, "message": SECRET})

    async with http_client(respond) as client:
        sender = QQMessageSender(
            token_manager=QQTokenManager("app", SECRET, http_client=client),
            api_base_url=API,
            http_client=client,
        )
        if type(code) is int and code != 0:
            with pytest.raises(QQSendError, match="123") as failure:
                await sender.send_c2c_message("person", "hello")
            assert SECRET not in str(failure.value)
        else:
            assert await sender.send_c2c_message("person", "hello") == "sent"


@pytest.mark.parametrize("failure", ["auth", "http", "network"])
async def test_proactive_failures_return_false_without_logging_credentials(failure, caplog):
    def respond(request):
        if request.url.host == "bots.qq.com":
            if failure == "auth":
                return httpx.Response(400, text=SECRET)
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if failure == "network":
            raise httpx.ConnectError(TOKEN, request=request)
        return httpx.Response(429, text=TOKEN)

    async with http_client(respond) as client:
        sender = QQMessageSender(
            token_manager=QQTokenManager("app", SECRET, http_client=client),
            api_base_url=API,
            http_client=client,
        )
        assert not await sender.send_proactive_c2c("person", "message")
    assert "QQ proactive delivery failed" in caplog.text
    assert SECRET not in caplog.text and TOKEN not in caplog.text


async def test_sender_native_markdown_falls_back_to_plain_text_on_api_rejection(caplog):
    payloads = []

    def respond(request):
        if request.url.host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        body = json.loads(request.content)
        payloads.append(body)
        if body.get("msg_type") == 2:
            return httpx.Response(403, json={"code": 40054005, "message": "markdown not allowed"})
        return httpx.Response(200, json={"id": "fallback-id"})

    async with http_client(respond) as client:
        sender = QQMessageSender(
            token_manager=QQTokenManager("app", SECRET, http_client=client),
            api_base_url=API,
            http_client=client,
        )
        sent_id = await sender.send_c2c_message("person", "**栖夏**", msg_id="in", markdown=True)
        proactive_ok = await sender.send_proactive_c2c("person", "**早报**", markdown=True)

    assert sent_id == "fallback-id"
    assert proactive_ok is True
    assert payloads == [
        {"msg_type": 2, "markdown": {"content": "**栖夏**"}, "msg_id": "in", "msg_seq": 1},
        {"content": "栖夏", "msg_type": 0, "msg_id": "in", "msg_seq": 2},
        {"msg_type": 2, "markdown": {"content": "**早报**"}},
        {"content": "早报", "msg_type": 0},
    ]
    assert "falling back to plain text" in caplog.text


class FakeWebSocket:
    def __init__(self, send_hello=True):
        self.inbound = asyncio.Queue()
        self.outbound = asyncio.Queue()
        self.closed = asyncio.Event()
        self.close_code = None
        if send_hello:
            self.feed(10, d={"heartbeat_interval": 10000})

    def feed(self, op, **fields):
        self.inbound.put_nowait(json.dumps({"op": op, **fields}))

    async def recv(self):
        frame = await self.inbound.get()
        if frame is None:
            raise OSError(f"socket closed: {TOKEN}")
        if isinstance(frame, Exception):
            raise frame
        return frame

    async def send(self, payload):
        await self.outbound.put(json.loads(payload))

    async def close(self):
        self.closed.set()
        self.inbound.put_nowait(None)

    async def sent(self):
        return await asyncio.wait_for(self.outbound.get(), 2)


class GatewayHarness:
    def __init__(self, client, handler, **gateway_options):
        self.connections = asyncio.Queue()
        self.heartbeat_timers = asyncio.Queue()
        self.backoffs = asyncio.Queue()
        self.send_hello = True
        self.gateway = QQGatewayClient(
            token_manager=QQTokenManager("app", SECRET, http_client=client),
            api_base_url=API,
            http_client=client,
            intents=1 << 25,
            on_dispatch=handler,
            ws_connect=self.connect,
            sleep=self.sleep,
            initial_backoff_seconds=1,
            max_backoff_seconds=3,
            jitter_ratio=0.25,
            rng=lambda: 0.5,
            **gateway_options,
        )

    @asynccontextmanager
    async def connect(self, url):
        assert url == WSS
        ws = FakeWebSocket(self.send_hello)
        await self.connections.put(ws)
        yield ws

    async def sleep(self, delay):
        wake = asyncio.Event()
        queue = self.heartbeat_timers if delay == 10 else self.backoffs
        await queue.put((delay, wake))
        await wake.wait()

    async def connection(self):
        return await asyncio.wait_for(self.connections.get(), 2)

    async def tick(self):
        _, wake = await asyncio.wait_for(self.heartbeat_timers.get(), 2)
        wake.set()

    async def advance_backoff(self):
        delay, wake = await asyncio.wait_for(self.backoffs.get(), 2)
        wake.set()
        return delay


@pytest.fixture
async def gateway_harness():
    dispatches = asyncio.Queue()
    slow_started = asyncio.Event()
    slow_cancelled = asyncio.Event()
    discovery_headers = []
    token_requests = 0

    def respond(request):
        nonlocal token_requests
        if request.url.host == "bots.qq.com":
            token_requests += 1
            return httpx.Response(
                200, json={"access_token": f"{TOKEN}-{token_requests}", "expires_in": 7200}
            )
        assert str(request.url) == f"{API}/gateway"
        discovery_headers.append(request.headers["Authorization"])
        if len(discovery_headers) == 1:
            return httpx.Response(401)
        return httpx.Response(200, json={"url": WSS})

    async def handle(event, payload):
        await dispatches.put((event, payload))
        if event == "SLOW":
            slow_started.set()
            try:
                await asyncio.Future()
            finally:
                slow_cancelled.set()
        elif event == "FAIL":
            raise RuntimeError(f"{SECRET} {TOKEN}")

    async with http_client(respond) as client:
        harness = GatewayHarness(client, handle)
        await harness.gateway.start()
        try:
            yield harness, dispatches, slow_started, slow_cancelled, discovery_headers
        finally:
            await harness.gateway.stop()
            assert not client.is_closed


async def test_gateway_dispatch_heartbeat_and_shutdown_are_isolated(gateway_harness, caplog):
    harness, events, slow_started, slow_cancelled, headers = gateway_harness
    await harness.gateway.start()
    ws = await harness.connection()
    identify = await ws.sent()
    assert identify["op"] == 2
    assert identify["d"]["token"] == f"QQBot {TOKEN}-2"
    assert identify["d"]["shard"] == [0, 1]
    assert identify["d"]["intents"] == 1 << 25
    assert identify["d"]["properties"]
    assert headers == [f"QQBot {TOKEN}-1", f"QQBot {TOKEN}-2"]
    ws.feed(0, t="READY", s=0, d={"session_id": "session"})
    ws.feed(0, t="SLOW", s=1, d={"content": "slow content"})
    ws.feed(0, t="FAIL", s=None, d={})
    ws.feed(1)
    assert await ws.sent() == {"op": 1, "d": 1}
    await asyncio.wait_for(slow_started.wait(), 2)
    assert [await asyncio.wait_for(events.get(), 2) for _ in range(3)] == [
        ("READY", {"session_id": "session"}),
        ("SLOW", {"content": "slow content"}),
        ("FAIL", {}),
    ]
    # Synchronize each ACK through the receive loop before advancing the clock.
    for seq in range(2, 5):
        ws.feed(11)
        ws.feed(0, t="ADVANCE", s=seq, d={})
        assert await asyncio.wait_for(events.get(), 2) == ("ADVANCE", {})
        await harness.tick()
        assert await ws.sent() == {"op": 1, "d": seq}
    assert "QQ gateway dispatch handler failed" in caplog.text
    assert SECRET not in caplog.text and TOKEN not in caplog.text
    await harness.gateway.stop()
    assert ws.closed.is_set() and slow_cancelled.is_set()
    assert len(headers) == 2
    assert not harness.gateway._dispatch_tasks
    assert harness.gateway._heartbeat_task is None


async def test_gateway_zombie_reconnects_and_resumes(gateway_harness, caplog):
    harness, *_ = gateway_harness
    ws = await harness.connection()
    assert (await ws.sent())["op"] == 2
    ws.feed(0, t="READY", s=9, d={"session_id": "session"})
    ws.feed(1)
    assert await ws.sent() == {"op": 1, "d": 9}
    await harness.tick()
    assert await ws.sent() == {"op": 1, "d": 9}
    await harness.tick()
    await asyncio.wait_for(ws.closed.wait(), 2)
    assert "heartbeat ACKs missing" in caplog.text
    assert await harness.advance_backoff() == 1.125
    resumed = await harness.connection()
    assert await resumed.sent() == {
        "op": 6,
        "d": {"token": f"QQBot {TOKEN}-2", "session_id": "session", "seq": 9},
    }


@pytest.mark.parametrize("code", [4006, 4007, 4900, 4913])
async def test_gateway_close_code_invalidates_session(gateway_harness, code):
    harness, *_ = gateway_harness
    ws = await harness.connection()
    assert (await ws.sent())["op"] == 2
    ws.feed(0, t="READY", s=9, d={"session_id": "session"})
    if code == 4900:
        ws.close_code = code
        ws.feed(7)
    else:
        ws.inbound.put_nowait(ConnectionClosedError(Close(code, ""), None))
        await harness.advance_backoff()
    next_ws = await harness.connection()
    assert (await next_ws.sent())["op"] == 2
    assert harness.gateway._session_id is None and harness.gateway._last_seq is None


@pytest.mark.parametrize("code", [4914, 4915])
async def test_gateway_terminal_close_code_stops_reconnecting(gateway_harness, code, caplog):
    harness, *_ = gateway_harness
    ws = await harness.connection()
    assert (await ws.sent())["op"] == 2
    ws.inbound.put_nowait(ConnectionClosedError(Close(code, ""), None))
    await asyncio.wait_for(asyncio.shield(harness.gateway._task), 2)
    assert harness.gateway._stopping.is_set()
    assert harness.connections.empty() and harness.backoffs.empty()
    assert any(
        record.levelname == "ERROR" and str(code) in record.message for record in caplog.records
    )


async def test_gateway_hello_timeout_closes_socket_and_reconnects(caplog):
    def respond(request):
        if request.url.path == "/gateway":
            return httpx.Response(200, json={"url": WSS})
        return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})

    async def dispatch(event, payload):
        pass

    async with http_client(respond) as client:
        harness = GatewayHarness(client, dispatch, hello_timeout_seconds=0.05)
        harness.send_hello = False
        await harness.gateway.start()
        try:
            stalled = await harness.connection()
            stalled.feed(11)
            await asyncio.wait_for(stalled.closed.wait(), 2)
            assert stalled.outbound.empty()
            assert "Hello" in caplog.text
            harness.send_hello = True
            await harness.advance_backoff()
            restarted = await harness.connection()
            assert (await restarted.sent())["op"] == 2
        finally:
            await harness.gateway.stop()


async def test_gateway_reconnect_invalid_session_and_backoff_reset(gateway_harness):
    harness, *_ = gateway_harness
    ws = await harness.connection()
    assert (await ws.sent())["op"] == 2
    ws.feed(0, t="READY", s=0, d={"session_id": "session"})
    ws.feed(7)
    resumed = await harness.connection()
    assert ws.closed.is_set()
    assert await resumed.sent() == {
        "op": 6,
        "d": {"token": f"QQBot {TOKEN}-2", "session_id": "session", "seq": 0},
    }
    resumed.feed(9, d=True)
    assert await harness.advance_backoff() == 1.125
    resumed = await harness.connection()
    assert (await resumed.sent())["op"] == 6
    resumed.feed(0, t="RESUMED", s=1, d={})
    for delay in (1.125, 2.25, 3, 3):
        resumed.feed(9, d=False)
        assert await harness.advance_backoff() == delay
        assert resumed.closed.is_set()
        resumed = await harness.connection()
        assert (await resumed.sent())["op"] == 2
    resumed.feed(0, t="READY", s=5, d={"session_id": "new"})
    await resumed.close()
    assert await harness.advance_backoff() == 1.125


async def test_gateway_sender_and_token_manager_close_owned_clients(monkeypatch):
    def respond(request):
        if request.url.host == "bots.qq.com":
            return httpx.Response(200, json={"access_token": TOKEN, "expires_in": 7200})
        if request.url.path == "/gateway":
            return httpx.Response(200, json={"url": WSS})
        return httpx.Response(204)

    clients = []
    async_client = httpx.AsyncClient

    def client_factory(**kwargs):
        client = async_client(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    tokens = QQTokenManager("app", SECRET)
    sender = QQMessageSender(token_manager=tokens, api_base_url=API)
    ws = FakeWebSocket()

    @asynccontextmanager
    async def connector(url):
        assert url == WSS
        yield ws

    async def dispatch(event, data):
        pass

    gateway = QQGatewayClient(
        token_manager=tokens,
        api_base_url=API,
        intents=0,
        on_dispatch=dispatch,
        ws_connect=connector,
    )
    try:
        await gateway.start()
        assert (await ws.sent())["op"] == 2
        assert await sender.send_proactive_c2c("person", "hello")
        assert len(clients) == 3
        assert all(not client.is_closed for client in clients)
    finally:
        await gateway.stop()
        await sender.aclose()
        await tokens.aclose()
    assert ws.closed.is_set()
    assert all(client.is_closed for client in clients)
