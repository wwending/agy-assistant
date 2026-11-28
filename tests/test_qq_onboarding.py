"""Unit tests for Tencent QQ official QR onboarding service and SVG renderer."""

from __future__ import annotations

import base64
import json
import logging
import secrets
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.channels.qq.onboarding import (
    CREATE_BIND_TASK_URL,
    POLL_BIND_RESULT_URL,
    QQOnboardingError,
    QQOnboardingService,
    render_qr_svg,
)


def _encrypt_for_bind(key: bytes, secret: str) -> str:
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, secret.encode("utf-8"), None)
    return base64.b64encode(nonce + ct).decode("ascii")


def test_render_qr_svg_valid_and_rejects_empty() -> None:
    svg = render_qr_svg("https://q.qq.com/qqbot/openclaw/connect.html?task_id=abc&_wv=2")
    assert svg.startswith("<svg")
    assert svg.endswith("</svg>")
    assert "<?xml" not in svg

    with pytest.raises(ValueError):
        render_qr_svg("   ")


async def test_qr_bind_full_flow_direct_dict_and_key_wipe(caplog: pytest.LogCaptureFixture) -> None:
    captured_keys: list[bytes] = []
    captured_key_b64s: list[str] = []
    poll_statuses = [0, 1, 2]
    plain_secret = "bot-secret-ultra-private-9999"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if str(request.url) == CREATE_BIND_TASK_URL:
            key_b64 = body["key"]
            raw_key = base64.b64decode(key_b64)
            assert len(raw_key) == 32
            captured_keys.append(raw_key)
            captured_key_b64s.append(key_b64)
            return httpx.Response(200, json={"retcode": 0, "data": {"task_id": "task-abc-123"}})

        if str(request.url) == POLL_BIND_RESULT_URL:
            assert body == {"task_id": "task-abc-123"}
            status = poll_statuses.pop(0)
            if status == 2:
                enc = _encrypt_for_bind(captured_keys[-1], plain_secret)
                return httpx.Response(
                    200,
                    json={
                        "retcode": 0,
                        "data": {
                            "status": 2,
                            "bot_appid": "102123456",
                            "bot_encrypt_secret": enc,
                            "user_openid": "OWNER_OPENID_88",
                        },
                    },
                )
            return httpx.Response(200, json={"retcode": 0, "data": {"status": status}})

        raise AssertionError(f"Unexpected URL: {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        service = QQOnboardingService(http_client=client)
        with caplog.at_level(logging.DEBUG):
            view = await service.start_bind_task()
            assert view.task_id == "task-abc-123"
            assert (
                view.connect_url
                == "https://q.qq.com/qqbot/openclaw/connect.html?task_id=task-abc-123&_wv=2"
            )
            assert view.qr_svg.startswith("<svg")

            res0 = await service.poll_bind_task(view.task_id)
            assert res0.status == "none"

            res1 = await service.poll_bind_task(view.task_id)
            assert res1.status == "pending"

            res2 = await service.poll_bind_task(view.task_id)
            assert res2.status == "completed"
            assert res2.bot_appid == "102123456"
            assert res2.bot_secret == plain_secret
            assert res2.user_openid == "OWNER_OPENID_88"
            assert plain_secret not in repr(res2)

            # Second poll after completion must treat task as consumed/expired without calling API.
            res3 = await service.poll_bind_task(view.task_id)
            assert res3.status == "expired"

    # Secrets and local keys must never appear in logs.
    log_text = caplog.text
    assert plain_secret not in log_text
    assert captured_key_b64s[0] not in log_text


async def test_qr_bind_handles_list_wrapped_credentials() -> None:
    saved_key: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if str(request.url) == CREATE_BIND_TASK_URL:
            saved_key.append(base64.b64decode(body["key"]))
            return httpx.Response(200, json={"retcode": 0, "data": {"task_id": "task-list-1"}})
        enc = _encrypt_for_bind(saved_key[0], "list-bot-secret")
        return httpx.Response(
            200,
            json={
                "retcode": 0,
                "data": {
                    "status": 2,
                    "user_openid": "OUTER_OPENID",
                    "bots": [
                        {
                            "bot_appid": "102777777",
                            "bot_encrypt_secret": enc,
                        }
                    ],
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = QQOnboardingService(http_client=client)
        view = await service.start_bind_task()
        result = await service.poll_bind_task(view.task_id)
        assert result.status == "completed"
        assert result.bot_appid == "102777777"
        assert result.bot_secret == "list-bot-secret"
        assert result.user_openid == "OUTER_OPENID"


async def test_qr_bind_local_ttl_expiry_and_remote_expired() -> None:
    now = [1000.0]
    remote_calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CREATE_BIND_TASK_URL:
            return httpx.Response(
                200,
                json={"retcode": 0, "data": {"task_id": f"task-{remote_calls[0]}"}},
            )
        remote_calls[0] += 1
        return httpx.Response(200, json={"retcode": 0, "data": {"status": 3}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = QQOnboardingService(http_client=client, ttl_seconds=60, clock=lambda: now[0])

        # Unknown task returns expired without hitting network.
        unknown = await service.poll_bind_task("nonexistent")
        assert unknown.status == "expired"
        assert remote_calls[0] == 0

        # Remote status=3 marks expired and wipes local task.
        v1 = await service.start_bind_task()
        r1 = await service.poll_bind_task(v1.task_id)
        assert r1.status == "expired"
        assert remote_calls[0] == 1

        # Local TTL expiry returns expired without hitting network.
        v2 = await service.start_bind_task()
        now[0] += 61.0
        r2 = await service.poll_bind_task(v2.task_id)
        assert r2.status == "expired"
        assert remote_calls[0] == 1


async def test_qr_bind_errors_and_bad_decryption() -> None:
    def make_client(responses: list[dict[str, Any] | int]) -> httpx.AsyncClient:
        queue = list(responses)

        def handler(request: httpx.Request) -> httpx.Response:
            nxt = queue.pop(0)
            if isinstance(nxt, int):
                return httpx.Response(nxt, text="error")
            return httpx.Response(200, json=nxt)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    # Non-zero retcode on create
    async with make_client([{"retcode": -1, "msg": "denied"}]) as client:
        service = QQOnboardingService(http_client=client)
        with pytest.raises(QQOnboardingError, match="retcode=-1"):
            await service.start_bind_task()

    # HTTP 502 error
    async with make_client([502]) as client:
        service = QQOnboardingService(http_client=client)
        with pytest.raises(QQOnboardingError, match="502"):
            await service.start_bind_task()

    # Wrong key decryption fails with sanitized error
    wrong_key = secrets.token_bytes(32)
    bad_ct = _encrypt_for_bind(wrong_key, "never-reveal-this-secret")
    async with make_client(
        [
            {"retcode": 0, "data": {"task_id": "t-bad"}},
            {
                "retcode": 0,
                "data": {
                    "status": 2,
                    "bot_appid": "1021",
                    "bot_encrypt_secret": bad_ct,
                },
            },
        ]
    ) as client:
        service = QQOnboardingService(http_client=client)
        view = await service.start_bind_task()
        with pytest.raises(QQOnboardingError) as exc_info:
            await service.poll_bind_task(view.task_id)
        assert "never-reveal-this-secret" not in str(exc_info.value)
        assert bad_ct not in str(exc_info.value)
