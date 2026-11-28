"""Integration tests for /settings/qq Web UI, CSRF/auth isolation, and QQChannelManager wiring."""

from __future__ import annotations

import base64
import json
import re
import secrets
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from app.channels.qq.gateway import QQGatewayClient
from app.channels.qq.onboarding import (
    CREATE_BIND_TASK_URL,
    POLL_BIND_RESULT_URL,
    QQOnboardingService,
)
from app.channels.qq.runtime_store import QQRuntimeStore
from app.channels.qq.sender import QQShareLink
from app.config import Settings
from app.main import create_app

_CSRF_RE = re.compile(r'data-csrf="([^"]+)"')


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "data_dir": tmp_path / "data",
        "plugins_dir": tmp_path / "plugins",
        "public_base_url": "https://kb.example.com",
        "web_password": "test-strong-password",
        "session_secret": "test-qq-web-session-secret",
        "mcp_bearer_token": "test-mcp-bearer-token",
        "telegram_bot_token": "",
        "allowed_telegram_user_ids": "42",
        "qq_bot_app_id": "",
        "qq_bot_app_secret": "",
        "qq_bot_sandbox": False,
        "allowed_qq_user_openids": "",
        "agy_user": "",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


def _login_client(app) -> tuple[TestClient, str]:
    client = TestClient(app)
    resp = client.post(
        "/login",
        data={"password": "test-strong-password"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = client.get("/settings/qq")
    assert page.status_code == 200
    match = _CSRF_RE.search(page.text)
    assert match is not None
    return client, match.group(1)


def test_create_app_with_empty_env_wires_qq_manager_and_lifespan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_settings(tmp_path)
    app = create_app(settings=cfg)

    assert app.state.qq_manager is not None
    assert app.state.qq_channel is None
    assert app.state.channel_registry.get("qq") is None

    tg_start = AsyncMock()
    tg_stop = AsyncMock()
    monkeypatch.setattr(app.state.telegram_bot, "start", tg_start)
    monkeypatch.setattr(app.state.telegram_bot, "stop", tg_stop)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert app.state.qq_channel is None

    tg_start.assert_awaited_once_with()
    tg_stop.assert_awaited_once_with()


def test_qq_settings_auth_and_mcp_bearer_rejection(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    app = create_app(settings=cfg)
    anon = TestClient(app)
    bearer_headers = {"Authorization": "Bearer test-mcp-bearer-token"}

    # Unauthenticated HTML routes redirect 303 to /login
    get_resp = anon.get("/settings/qq", follow_redirects=False)
    assert get_resp.status_code == 303
    assert get_resp.headers["location"].startswith("/login")

    for post_path in (
        "/settings/qq/config",
        "/settings/qq/reset",
        "/settings/qq/reconnect",
        "/settings/qq/toggle",
        "/settings/qq/allowlist/approve",
        "/settings/qq/allowlist/remove",
    ):
        resp = anon.post(post_path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login")

    # Even with valid MCP Bearer token, /settings/qq and /api/settings/qq/* MUST reject
    assert (
        anon.get("/settings/qq", headers=bearer_headers, follow_redirects=False).status_code == 303
    )
    assert anon.get("/api/settings/qq/status", headers=bearer_headers).status_code == 401
    for api_post in (
        "/api/settings/qq/qr-bind/start",
        "/api/settings/qq/qr-bind/poll",
        "/api/settings/qq/pairing/start",
        "/api/settings/qq/pairing/cancel",
    ):
        assert anon.post(api_post).status_code == 401
        assert anon.post(api_post, headers=bearer_headers).status_code == 401


def test_qq_settings_csrf_enforced_across_all_mutating_routes(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    app = create_app(settings=cfg)
    browser_a, csrf_a = _login_client(app)
    browser_b, _csrf_b = _login_client(app)

    html_mutators = [
        ("/settings/qq/config", {"app_id": "1020001"}),
        ("/settings/qq/reset", {}),
        ("/settings/qq/reconnect", {}),
        ("/settings/qq/toggle", {"enabled": "1"}),
        ("/settings/qq/allowlist/approve", {"openid": "USER_1"}),
        ("/settings/qq/allowlist/remove", {"openid": "USER_1"}),
    ]
    for path, data in html_mutators:
        # Missing CSRF
        assert browser_a.post(path, data=data, follow_redirects=False).status_code == 403
        # Invalid CSRF
        assert (
            browser_a.post(
                path,
                data={**data, "csrf_token": "not-a-valid-token"},
                follow_redirects=False,
            ).status_code
            == 403
        )
        # Cross-session CSRF (Browser A's token submitted by Browser B)
        assert (
            browser_b.post(
                path,
                data={**data, "csrf_token": csrf_a},
                follow_redirects=False,
            ).status_code
            == 403
        )

    api_mutators = [
        "/api/settings/qq/qr-bind/start",
        "/api/settings/qq/qr-bind/poll",
        "/api/settings/qq/pairing/start",
        "/api/settings/qq/pairing/cancel",
    ]
    for path in api_mutators:
        assert browser_a.post(path).status_code == 403
        assert browser_a.post(path, headers={"X-CSRF-Token": "invalid"}).status_code == 403
        assert browser_b.post(path, headers={"X-CSRF-Token": csrf_a}).status_code == 403
    assert browser_a.get("/api/settings/qq/qr-bind/poll").status_code == 405


def test_manual_config_save_blank_secret_preservation_hot_reload_toggle_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw_start = AsyncMock()
    gw_stop = AsyncMock()
    monkeypatch.setattr(QQGatewayClient, "start", gw_start)
    monkeypatch.setattr(QQGatewayClient, "stop", gw_stop)

    cfg = _make_settings(
        tmp_path,
        qq_bot_app_id="1020001",
        qq_bot_app_secret="env-secret-1111",
        allowed_qq_user_openids="ENV_USER_1",
    )
    app = create_app(settings=cfg)
    client, csrf = _login_client(app)

    # Initial /settings overview reflects live .env QQ status and links to /settings/qq
    overview = client.get("/settings")
    assert overview.status_code == 200
    assert 'href="/settings/qq"' in overview.text
    assert "配置与配对 QQ 通道" in overview.text
    assert ".env 初始配置" in overview.text
    assert "env-secret-1111" not in overview.text

    # Save new manual credentials with sandbox=True & flags
    save_resp = client.post(
        "/settings/qq/config",
        data={
            "csrf_token": csrf,
            "app_id": "1029999",
            "app_secret": "manual-secret-9876",
            "sandbox": "1",
            "enabled": "1",
            "allow_outbound_urls": "1",
            "enable_markdown": "1",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303
    assert save_resp.headers["location"] == "/settings/qq?saved=1"
    assert app.state.qq_channel is not None
    assert app.state.channel_registry.get("qq") is app.state.qq_channel
    assert gw_start.await_count == 1

    # Verify status JSON and HTML never expose plaintext secret
    status_json = client.get("/api/settings/qq/status").json()
    assert status_json["config"]["source"] == "sqlite"
    assert status_json["config"]["app_id"] == "1029999"
    assert status_json["config"]["sandbox"] is True
    assert status_json["config"]["allow_outbound_urls"] is True
    assert status_json["config"]["enable_markdown"] is True
    assert status_json["config"]["secret_masked"] == "已配置（尾号 9876）"
    assert "manual-secret-9876" not in json.dumps(status_json, ensure_ascii=False)

    qq_page = client.get("/settings/qq?saved=1")
    assert qq_page.status_code == 200
    assert "SQLite 运行时配置" in qq_page.text
    assert "已配置（尾号 9876）" in qq_page.text
    assert "manual-secret-9876" not in qq_page.text
    # Idle live status polling is wired with hidden-tab skip and 401 stop guard
    assert "scheduleStatusPoll" in qq_page.text
    assert "document.hidden" in qq_page.text
    assert "r.status === 401" in qq_page.text

    # /settings overview now reflects live SQLite source & sandbox badge
    overview_after = client.get("/settings")
    assert "SQLite 运行时配置" in overview_after.text
    assert "沙箱" in overview_after.text

    # Blank app_secret preserves stored secret while updating flags
    preserve_resp = client.post(
        "/settings/qq/config",
        data={
            "csrf_token": csrf,
            "app_id": "1029999",
            "app_secret": "",
            "sandbox": "",
            "enabled": "1",
            "allow_outbound_urls": "",
            "enable_markdown": "",
        },
        follow_redirects=False,
    )
    assert preserve_resp.status_code == 303
    eff = app.state.qq_manager.store.load_effective()
    assert eff.app_secret == "manual-secret-9876"
    assert eff.sandbox is False
    assert eff.allow_outbound_urls is False
    assert gw_start.await_count == 2
    assert gw_stop.await_count == 1

    # Reconnect triggers hot reload
    rec_resp = client.post(
        "/settings/qq/reconnect",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert rec_resp.status_code == 303
    assert rec_resp.headers["location"] == "/settings/qq?reconnected=1"
    assert gw_start.await_count == 3
    assert gw_stop.await_count == 2

    # Toggle disable stops and clears app.state.qq_channel
    off_resp = client.post(
        "/settings/qq/toggle",
        data={"csrf_token": csrf, "enabled": "0"},
        follow_redirects=False,
    )
    assert off_resp.status_code == 303
    assert app.state.qq_channel is None
    assert app.state.channel_registry.get("qq") is None
    assert gw_stop.await_count == 3

    # Reset to .env restores env defaults and starts QQ channel again
    reset_resp = client.post(
        "/settings/qq/reset",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert reset_resp.status_code == 303
    assert reset_resp.headers["location"] == "/settings/qq?reset=1"
    assert app.state.qq_channel is not None
    assert app.state.qq_manager.store.load_effective().source == "env"
    assert app.state.qq_manager.store.load_effective().app_id == "1020001"
    assert gw_start.await_count == 4


def test_secret_decryption_error_banner_after_session_secret_rotation(tmp_path: Path) -> None:
    cfg_v1 = _make_settings(tmp_path, session_secret="old-session-secret")
    store_v1 = QQRuntimeStore(cfg_v1)
    store_v1.save_config(app_id="1020001", app_secret="rotated-secret-5555")

    cfg_v2 = _make_settings(tmp_path, session_secret="new-rotated-session-secret")
    app = create_app(settings=cfg_v2)
    client, _csrf = _login_client(app)

    page = client.get("/settings/qq")
    assert page.status_code == 200
    assert "AppSecret 无法解密" in page.text
    assert "rotated-secret-5555" not in page.text


def test_qr_bind_start_poll_happy_path_and_upstream_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw_start = AsyncMock()
    gw_stop = AsyncMock()
    monkeypatch.setattr(QQGatewayClient, "start", gw_start)
    monkeypatch.setattr(QQGatewayClient, "stop", gw_stop)

    saved_keys: list[bytes] = []
    poll_statuses = [1, 2]
    fail_mode = {"fail_start": False, "fail_poll": False}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if str(request.url) == CREATE_BIND_TASK_URL:
            if fail_mode["fail_start"]:
                return httpx.Response(503, text="upstream down")
            saved_keys.append(base64.b64decode(body["key"]))
            return httpx.Response(200, json={"retcode": 0, "data": {"task_id": "qr-web-1"}})
        assert str(request.url) == POLL_BIND_RESULT_URL
        if fail_mode["fail_poll"]:
            return httpx.Response(200, json={"retcode": 50001, "data": {}})
        st = poll_statuses.pop(0)
        if st == 2:
            nonce = secrets.token_bytes(12)
            ct = AESGCM(saved_keys[-1]).encrypt(nonce, b"qr-super-secret-7777", None)
            enc = base64.b64encode(nonce + ct).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {
                        "status": 2,
                        "bot_appid": "102777888",
                        "bot_encrypt_secret": enc,
                        "user_openid": "QR_WEB_OWNER",
                    },
                },
            )
        return httpx.Response(200, json={"retcode": 0, "data": {"status": st}})

    cfg = _make_settings(tmp_path)
    app = create_app(settings=cfg)
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app.state.qq_manager._onboarding = QQOnboardingService(http_client=http_client)

    client, csrf = _login_client(app)
    poll_path = "/api/settings/qq/qr-bind/poll"
    poll_data = {"task_id": "qr-web-1"}
    csrf_header = {"X-CSRF-Token": csrf}

    # Error path on start -> 502 sanitized JSON
    fail_mode["fail_start"] = True
    err_start = client.post("/api/settings/qq/qr-bind/start", headers={"X-CSRF-Token": csrf})
    assert err_start.status_code == 502
    assert "error" in err_start.json()

    # Happy path start
    fail_mode["fail_start"] = False
    start_resp = client.post("/api/settings/qq/qr-bind/start", headers={"X-CSRF-Token": csrf})
    assert start_resp.status_code == 200
    start_data = start_resp.json()
    assert start_data["task_id"] == "qr-web-1"
    assert "qr-web-1" in start_data["connect_url"]
    assert start_data["qr_svg"].startswith("<svg")
    assert start_data["expires_at"]

    # Poll pending
    poll1 = client.post(poll_path, data=poll_data, headers=csrf_header)
    assert poll1.status_code == 200
    assert poll1.json()["status"] == "pending"

    # Poll error path -> 502
    fail_mode["fail_poll"] = True
    poll_err = client.post(poll_path, data=poll_data, headers=csrf_header)
    assert poll_err.status_code == 502
    assert poll_err.json()["status"] == "error"

    # Poll completed -> saves credentials + owner OpenID, hot-reloads, NEVER leaks app_secret
    fail_mode["fail_poll"] = False
    poll2 = client.post(poll_path, data=poll_data, headers=csrf_header)
    assert poll2.status_code == 200
    poll2_body = poll2.json()
    assert poll2_body == {
        "status": "completed",
        "app_id": "102777888",
        "user_openid": "QR_WEB_OWNER",
        "error": None,
    }
    assert "qr-super-secret-7777" not in poll2.text

    status_after = client.get("/api/settings/qq/status").json()
    assert status_after["config"]["app_id"] == "102777888"
    assert status_after["config"]["secret_masked"] == "已配置（尾号 7777）"
    assert "QR_WEB_OWNER" in status_after["allowed_c2c_openids"]
    assert "qr-super-secret-7777" not in json.dumps(status_after, ensure_ascii=False)
    assert app.state.qq_channel is not None
    assert gw_start.await_count == 1


@pytest.mark.parametrize("has_callback", [True, False])
def test_pairing_start_cancel_blocked_attempt_approval_and_allowlist_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_callback: bool
) -> None:
    cfg = _make_settings(
        tmp_path,
        qq_bot_app_id="1020001",
        qq_bot_app_secret="env-secret-1234",
        allowed_qq_user_openids="ENV_USER_A",
    )
    app = create_app(settings=cfg)
    assert app.state.qq_channel is not None
    monkeypatch.setattr(
        app.state.qq_channel,
        "generate_share_url",
        AsyncMock(
            return_value=QQShareLink(
                "https://qun.qq.com/qunpro/robot/share?cb=ok", has_callback=has_callback
            )
        ),
    )

    client, csrf = _login_client(app)

    # Start pairing session returns code + share_url + inline SVG QR
    pair_start = client.post("/api/settings/qq/pairing/start", headers={"X-CSRF-Token": csrf})
    assert pair_start.status_code == 200
    pair_data = pair_start.json()
    assert len(pair_data["code"]) == 6
    assert pair_data["share_url"] == "https://qun.qq.com/qunpro/robot/share?cb=ok"
    assert pair_data["qr_svg"].startswith("<svg")
    assert pair_data["expires_at"]
    assert pair_data["can_pair_from_qr"] is has_callback
    page = client.get("/settings/qq")
    assert ('id="pairing-hint-auto" hidden' in page.text) is not has_callback
    assert ('id="pairing-hint-manual" hidden' in page.text) is has_callback

    # Cancel pairing session
    pair_cancel = client.post("/api/settings/qq/pairing/cancel", headers={"X-CSRF-Token": csrf})
    assert pair_cancel.status_code == 200
    assert pair_cancel.json() == {"ok": True}
    idle = client.get("/api/settings/qq/status").json()
    assert idle["pairing"] is None
    assert "暂无未授权拦截记录" in idle["blocked_attempts_html"]

    # Record C2C and Group blocked attempts
    app.state.qq_manager.pairing.record_blocked_attempt("c2c", "BLOCKED_C2C_1")
    app.state.qq_manager.pairing.record_blocked_attempt("group", "BLOCKED_GROUP_1")

    fragment = client.get("/api/settings/qq/status").json()["blocked_attempts_html"]
    assert 'value="BLOCKED_C2C_1"' in fragment
    assert 'name="csrf_token"' in fragment
    assert "一键允许" in fragment
    assert "BLOCKED_GROUP_1" in fragment
    assert 'value="BLOCKED_GROUP_1"' not in fragment

    page = client.get("/settings/qq")
    assert page.status_code == 200
    assert "BLOCKED_C2C_1" in page.text
    assert "BLOCKED_GROUP_1" in page.text
    assert "一键允许" in page.text
    assert "只读（群聊暂不开放）" in page.text

    # Group blocked attempt MUST NOT be approved (neither with kind=group nor forged kind=c2c)
    reject_group_1 = client.post(
        "/settings/qq/allowlist/approve",
        data={"csrf_token": csrf, "openid": "BLOCKED_GROUP_1", "kind": "group"},
        follow_redirects=False,
    )
    assert reject_group_1.status_code == 303
    assert "error=" in reject_group_1.headers["location"]

    reject_group_2 = client.post(
        "/settings/qq/allowlist/approve",
        data={"csrf_token": csrf, "openid": "BLOCKED_GROUP_1", "kind": "c2c"},
        follow_redirects=False,
    )
    assert reject_group_2.status_code == 303
    assert "error=" in reject_group_2.headers["location"]
    assert (
        "BLOCKED_GROUP_1" not in client.get("/api/settings/qq/status").json()["allowed_c2c_openids"]
    )

    # C2C blocked attempt approves cleanly & disappears from blocked attempts
    approve_c2c = client.post(
        "/settings/qq/allowlist/approve",
        data={"csrf_token": csrf, "openid": "BLOCKED_C2C_1", "kind": "c2c"},
        follow_redirects=False,
    )
    assert approve_c2c.status_code == 303
    assert approve_c2c.headers["location"] == "/settings/qq?approved=1"

    st = client.get("/api/settings/qq/status").json()
    assert st["allowed_c2c_openids"] == ["ENV_USER_A", "BLOCKED_C2C_1"]
    assert [a["openid"] for a in st["blocked_attempts"]] == ["BLOCKED_GROUP_1"]
    assert "BLOCKED_C2C_1" not in st["blocked_attempts_html"]

    # Remove .env-originated OpenID persists under SQLite full-override semantics
    remove_resp = client.post(
        "/settings/qq/allowlist/remove",
        data={"csrf_token": csrf, "openid": "ENV_USER_A"},
        follow_redirects=False,
    )
    assert remove_resp.status_code == 303
    assert remove_resp.headers["location"] == "/settings/qq?removed=1"
    st_after = client.get("/api/settings/qq/status").json()
    assert st_after["allowed_c2c_openids"] == ["BLOCKED_C2C_1"]
