from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.channels import AssistantRouter, ChannelRegistry, InboundMessage, QQChannel
from app.config import Settings
from app.main import create_app
from app.web import SESSION_COOKIE_NAME, _create_session_token
from app.web_auth import WebAuthStore

_CODE_RE = re.compile(r"\b[A-Z2-9]{4}-[A-Z2-9]{4}\b")
_TOKEN_URL_RE = re.compile(r"https?://[^\s)\"<>]+/login/one-time\?token=([A-Za-z0-9_\-]+)")


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "data_dir": tmp_path / "data",
        "plugins_dir": tmp_path / "plugins",
        "public_base_url": "https://kb.example.com",
        "web_password": "initial-strong-password",
        "session_secret": "super-secret-session-key",
        "mcp_bearer_token": "super-secret-mcp-token",
        "telegram_bot_token": "",
        "allowed_telegram_user_ids": "42",
        "agy_user": "",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_web_auth_store_scrypt_precedence_default_and_blank_guards(tmp_path: Path) -> None:
    # 1. Default weak password detection
    default_cfg = _make_settings(tmp_path / "default", web_password="change-me")
    default_store = WebAuthStore(default_cfg)
    default_store.init_db()
    assert default_store.is_using_default_password() is True
    assert default_store.has_custom_password() is False
    assert default_store.verify_password("change-me") is True
    assert default_store.verify_password("wrong") is False
    assert default_store.get_session_version() == 1

    # Short or whitespace-only password rejected
    with pytest.raises(ValueError):
        default_store.set_password("short7!")
    with pytest.raises(ValueError):
        default_store.set_password("        ")

    # Setting a custom password stores salted scrypt hash in SQLite, overrides .env, increments sv
    new_sv = default_store.set_password("my-new-secure-pass")
    assert new_sv == 2
    assert default_store.get_session_version() == 2
    assert default_store.has_custom_password() is True
    assert default_store.is_using_default_password() is False
    assert default_store.verify_password("my-new-secure-pass") is True
    assert default_store.verify_password("change-me") is False

    # Verify DB does not store plaintext password and uses unique salts on update
    with sqlite3.connect(str(default_cfg.db_path)) as conn:
        row1 = conn.execute(
            "SELECT password_hash, password_salt FROM web_auth_state WHERE id = 1"
        ).fetchone()
    assert row1 is not None
    assert "my-new-secure-pass" not in row1[0]
    assert len(bytes.fromhex(row1[1])) == 16

    sv3 = default_store.set_password("my-new-secure-pass")
    assert sv3 == 3
    with sqlite3.connect(str(default_cfg.db_path)) as conn:
        row2 = conn.execute(
            "SELECT password_hash, password_salt FROM web_auth_state WHERE id = 1"
        ).fetchone()
    assert row2 is not None
    assert row2[1] != row1[1]
    assert row2[0] != row1[0]

    # Survives container rebuild even if .env WEB_PASSWORD changes back to default
    rebuilt_cfg = _make_settings(tmp_path / "default", web_password="change-me-after-rebuild")
    rebuilt_store = WebAuthStore(rebuilt_cfg)
    rebuilt_store.init_db()
    assert rebuilt_store.has_custom_password() is True
    assert rebuilt_store.is_using_default_password() is False
    assert rebuilt_store.verify_password("my-new-secure-pass") is True
    assert rebuilt_store.verify_password("change-me-after-rebuild") is False

    # 2. Blank .env WEB_PASSWORD + no DB hash refuses all password logins
    blank_cfg = _make_settings(tmp_path / "blank", web_password="   ")
    blank_store = WebAuthStore(blank_cfg)
    blank_store.init_db()
    assert blank_store.is_password_login_configured() is False
    assert blank_store.is_using_default_password() is False
    assert blank_store.verify_password("") is False
    assert blank_store.verify_password("   ") is False
    assert blank_store.verify_password("anything") is False


def test_one_time_token_peek_single_use_expiry_and_concurrency(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    store = WebAuthStore(cfg)
    store.init_db()

    token, code, _expires_at = store.create_one_time_login("telegram", ttl_seconds=300)
    assert len(token) >= 32
    assert _CODE_RE.fullmatch(code) is not None

    # Raw token and code are NEVER stored in plaintext in SQLite
    with sqlite3.connect(str(cfg.db_path)) as conn:
        rows = conn.execute("SELECT token_hash, code_hash FROM web_one_time_tokens").fetchall()
    assert len(rows) == 1
    assert rows[0][0] != token
    assert rows[0][1] != code

    # Peek does not consume the token
    assert store.peek_one_time_token(token) is True
    assert store.peek_one_time_token(token) is True

    # Consuming via normalized code (lowercase without dash) works and invalidates paired token
    normalized_input = code.replace("-", "").lower()
    assert store.consume_one_time_token(normalized_input) is True
    assert store.peek_one_time_token(token) is False
    assert store.consume_one_time_token(token) is False
    assert store.consume_one_time_token(code) is False

    # Expired token cannot be peeked or consumed
    exp_token, exp_code, _ = store.create_one_time_login("qq", ttl_seconds=1)
    with sqlite3.connect(str(cfg.db_path)) as conn:
        conn.execute("UPDATE web_one_time_tokens SET expires_at = '2020-01-01T00:00:00+00:00'")
        conn.commit()
    assert store.peek_one_time_token(exp_token) is False
    assert store.consume_one_time_token(exp_token) is False
    assert store.consume_one_time_token(exp_code) is False

    # Concurrent consumption race: exactly one thread wins
    race_token, race_code, _ = store.create_one_time_login("telegram", ttl_seconds=300)
    inputs = [race_token, race_code, race_token, race_code, race_token, race_code]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(store.consume_one_time_token, inputs))
    assert results.count(True) == 1
    assert results.count(False) == 5


def test_settings_password_change_session_revocation_and_mcp_isolation(tmp_path: Path) -> None:
    cfg = _make_settings(
        tmp_path,
        web_password="change-me",
        telegram_bot_token="12345:secret-tg-token",
        qq_bot_app_id="qq-app-id",
        qq_bot_app_secret="super-secret-qq-secret",
    )
    app = create_app(settings=cfg)
    app.state.ai_backend_name = "claude"

    # Unauthenticated access to /settings routes redirects to /login
    anon = TestClient(app)
    for path in ("/settings",):
        resp = anon.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login")
    for post_path in ("/settings/password", "/settings/logout-others"):
        resp = anon.post(post_path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login")

    # Log in two separate browsers with default weak password
    browser_a = TestClient(app)
    browser_b = TestClient(app)
    assert (
        browser_a.post("/login", data={"password": "change-me"}, follow_redirects=False).status_code
        == 303
    )
    assert (
        browser_b.post("/login", data={"password": "change-me"}, follow_redirects=False).status_code
        == 303
    )

    # Weak default password banner appears on / and /settings
    home_a = browser_a.get("/")
    assert home_a.status_code == 200
    assert "默认弱密码" in home_a.text
    assert 'href="/settings"' in home_a.text

    settings_a = browser_a.get("/settings")
    assert settings_a.status_code == 200
    assert "修改网页密码" in settings_a.text
    assert "会话安全" in settings_a.text
    assert "系统运行概览" in settings_a.text
    assert "claude" in settings_a.text
    assert "Telegram" in settings_a.text
    assert "QQ" in settings_a.text
    # Ensure NO secrets ever appear on /settings
    for secret in (
        "super-secret-session-key",
        "super-secret-mcp-token",
        "12345:secret-tg-token",
        "super-secret-qq-secret",
    ):
        assert secret not in settings_a.text

    # Reject wrong current password, short password, mismatched confirmation
    assert (
        browser_a.post(
            "/settings/password",
            data={
                "current_password": "wrong",
                "new_password": "new-strong-password",
                "confirm_password": "new-strong-password",
            },
        ).status_code
        == 400
    )
    assert (
        browser_a.post(
            "/settings/password",
            data={
                "current_password": "change-me",
                "new_password": "short",
                "confirm_password": "short",
            },
        ).status_code
        == 400
    )
    assert (
        browser_a.post(
            "/settings/password",
            data={
                "current_password": "change-me",
                "new_password": "new-strong-password",
                "confirm_password": "different-password",
            },
        ).status_code
        == 400
    )

    # Valid password change: Browser A stays logged in, Browser B is kicked out!
    change_resp = browser_a.post(
        "/settings/password",
        data={
            "current_password": "change-me",
            "new_password": "new-strong-password",
            "confirm_password": "new-strong-password",
        },
        follow_redirects=False,
    )
    assert change_resp.status_code == 303
    assert change_resp.headers["location"] == "/settings?notice=password_updated"

    # Browser A still authenticated and default-password banner is gone
    home_a_after = browser_a.get("/")
    assert home_a_after.status_code == 200
    assert "默认弱密码" not in home_a_after.text

    # Browser B's old cookie is now rejected
    assert browser_b.get("/", follow_redirects=False).status_code == 303

    # Old password no longer works; new password works
    assert (
        browser_b.post("/login", data={"password": "change-me"}, follow_redirects=False).status_code
        == 401
    )
    assert (
        browser_b.post(
            "/login", data={"password": "new-strong-password"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert browser_b.get("/").status_code == 200

    # Logout others: Browser A stays logged in, Browser B is kicked out again
    revoke_resp = browser_a.post("/settings/logout-others", follow_redirects=False)
    assert revoke_resp.status_code == 303
    assert browser_a.get("/settings").status_code == 200
    assert browser_b.get("/", follow_redirects=False).status_code == 303

    # MCP and Bearer API endpoints remain completely unaffected by password change & session revocation
    mcp_resp = anon.post(
        "/mcp",
        headers={"Authorization": "Bearer super-secret-mcp-token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert mcp_resp.status_code == 200
    api_status_resp = anon.get(
        "/api/import/status",
        headers={"Authorization": "Bearer super-secret-mcp-token"},
    )
    assert api_status_resp.status_code == 200


def test_one_time_link_preview_safe_and_passwordless_recovery_window(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path, web_password="")
    app = create_app(settings=cfg)
    client = TestClient(app)

    # Blank password login must fail
    assert client.post("/login", data={"password": ""}, follow_redirects=False).status_code == 401

    token, code, _ = app.state.web_auth.create_one_time_login("telegram", ttl_seconds=300)

    # Repeated GET /login/one-time (e.g., chat link previewers) MUST NOT consume token
    for _ in range(3):
        preview = client.get(f"/login/one-time?token={token}")
        assert preview.status_code == 200
        assert "确认登录知识库" in preview.text
        assert f'value="{token}"' in preview.text
    assert app.state.web_auth.peek_one_time_token(token) is True

    # POST /login/one-time consumes token, sets recovery session cookie, redirects to /
    confirm = client.post("/login/one-time", data={"token": token}, follow_redirects=False)
    assert confirm.status_code == 303
    assert confirm.headers["location"] == "/"

    # Replay fails (both token and paired code)
    assert client.post("/login/one-time", data={"token": token}).status_code == 401
    other = TestClient(app)
    assert other.post("/login/code", data={"code": code}).status_code == 401

    # Home page shows recovery banner and user can browse right away
    home = client.get("/")
    assert home.status_code == 200
    assert "免旧密码重设新密码" in home.text

    # /settings omits current_password and allows passwordless reset inside 10-minute window
    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert 'name="current_password"' not in settings_page.text
    assert "免输旧密码直接重设新密码" in settings_page.text

    reset_resp = client.post(
        "/settings/password",
        data={
            "new_password": "recovered-password-99",
            "confirm_password": "recovered-password-99",
        },
        follow_redirects=False,
    )
    assert reset_resp.status_code == 303

    # Recovery window is cleared after password update -> current_password required again
    settings_after = client.get("/settings")
    assert settings_after.status_code == 200
    assert 'name="current_password"' in settings_after.text

    # Expired recovery_until cookie still authenticates session but requires current_password
    expired_recovery_cookie = _create_session_token(
        cfg,
        session_version=app.state.web_auth.get_session_version(),
        recovery_until=int(time.time()) - 60,
    )
    expired_client = TestClient(app)
    expired_client.cookies.set(SESSION_COOKIE_NAME, expired_recovery_cookie)
    assert expired_client.get("/settings").status_code == 200
    assert 'name="current_password"' in expired_client.get("/settings").text
    assert (
        expired_client.post(
            "/settings/password",
            data={
                "new_password": "another-password-123",
                "confirm_password": "another-password-123",
            },
        ).status_code
        == 400
    )


def test_login_via_plain_text_code(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path, web_password="")
    app = create_app(settings=cfg)
    client = TestClient(app)

    token, code, _ = app.state.web_auth.create_one_time_login("qq", ttl_seconds=300)

    # Invalid code returns 401 and opens recovery panel
    bad = client.post("/login/code", data={"code": "WRONG-CODE"})
    assert bad.status_code == 401
    assert "一次性登录码无效" in bad.text

    # Valid code (case/dash insensitive) logs in with recovery window and invalidates URL token
    ok = client.post(
        "/login/code",
        data={"code": code.lower().replace("-", " "), "next": "/settings"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/settings"
    assert app.state.web_auth.peek_one_time_token(token) is False

    # Can reset password directly without current_password
    assert (
        client.post(
            "/settings/password",
            data={
                "new_password": "code-recovered-pass",
                "confirm_password": "code-recovered-pass",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert app.state.web_auth.verify_password("code-recovered-pass") is True


async def test_telegram_weblogin_command_and_allowlist(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_settings(
        tmp_path,
        web_password="secret-permanent-password",
        allowed_telegram_user_ids="42",
    )
    app = create_app(settings=cfg)
    bot = app.state.telegram_bot
    sent: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def fake_send(*args: object, **kwargs: object) -> int:
        sent.append((args, kwargs))
        return len(sent)

    monkeypatch.setattr(bot, "send_message", fake_send)

    # Unauthorized user is ignored
    await bot._handle_message(
        {"from": {"id": 999}, "chat": {"id": 999}, "message_id": 1, "text": "/weblogin"}
    )
    assert sent == []

    # Help includes /weblogin
    await bot._handle_message(
        {"from": {"id": 42}, "chat": {"id": 42}, "message_id": 2, "text": "/help"}
    )
    assert "/weblogin" in str(sent[-1][0][1])

    # Authorized /weblogin returns clickable link + plain-text code, never permanent password
    await bot._handle_message(
        {"from": {"id": 42}, "chat": {"id": 42}, "message_id": 3, "text": "/weblogin"}
    )
    msg_text = str(sent[-1][0][1])
    assert sent[-1][1].get("disable_web_page_preview", True) is True
    assert "secret-permanent-password" not in msg_text
    assert "5 分钟" in msg_text
    assert "/settings" in msg_text

    url_match = _TOKEN_URL_RE.search(msg_text)
    code_match = _CODE_RE.search(msg_text)
    assert url_match is not None
    assert code_match is not None

    # End-to-end verification against FastAPI Web UI
    client = TestClient(app)
    token = url_match.group(1)
    assert client.get(f"/login/one-time?token={token}").status_code == 200
    assert (
        client.post("/login/one-time", data={"token": token}, follow_redirects=False).status_code
        == 303
    )
    assert client.get("/").status_code == 200


@pytest.mark.parametrize(
    ("allow_urls", "enable_md"),
    [(False, False), (True, False), (True, True)],
)
async def test_qq_weblogin_respects_outbound_url_and_markdown_settings(
    tmp_path: Path, allow_urls: bool, enable_md: bool
) -> None:
    cfg = _make_settings(
        tmp_path,
        web_password="secret-permanent-password",
        qq_bot_app_id="app-id",
        qq_bot_app_secret="app-secret",
        allowed_qq_user_openids="user-open-1",
        qq_allow_outbound_urls=allow_urls,
        qq_enable_markdown=enable_md,
    )
    web_auth = WebAuthStore(cfg)
    web_auth.init_db()
    registry = ChannelRegistry()
    router = AssistantRouter(settings=cfg, channel_registry=registry, web_auth=web_auth)
    sender = AsyncMock()
    sender.send_c2c_message.return_value = "qq-msg-1"
    qq = QQChannel(settings=cfg, router=router, sender=sender, token_manager=AsyncMock())
    registry.register(qq)

    # /help includes /weblogin
    help_replies = await router.handle_message(
        InboundMessage(
            channel="qq",
            session_key="qq:c2c:user-open-1",
            sender_id="user-open-1",
            chat_id="user-open-1",
            text="/help",
            message_id="m0",
        )
    )
    assert "/weblogin" in help_replies[0].text

    replies = await router.handle_message(
        InboundMessage(
            channel="qq",
            session_key="qq:c2c:user-open-1",
            sender_id="user-open-1",
            chat_id="user-open-1",
            text="/weblogin",
            message_id="m1",
        )
    )
    assert len(replies) == 1
    body = replies[0].text
    assert "secret-permanent-password" not in body
    code_match = _CODE_RE.search(body)
    assert code_match is not None

    if allow_urls:
        assert "https://kb.example.com/login/one-time?token=" in body
        if enable_md:
            assert "[点此确认登录知识库](https://kb.example.com/login/one-time?token=" in body
        else:
            assert "[点此确认登录知识库](" not in body
    else:
        assert "http://" not in body
        assert "https://" not in body
        assert "kb[.]example" not in body

    # Plain-text code works to authenticate
    assert web_auth.consume_one_time_token(code_match.group(0)) is True


def test_offline_cli_set_password_stdin_and_interactive(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    data_dir = tmp_path / "data"
    env = os.environ.copy()
    env["DATA_DIR"] = str(data_dir)
    env["WEB_PASSWORD"] = "change-me"

    # 1. Subprocess --password-stdin updates SQLite and never echoes password
    proc = subprocess.run(
        [sys.executable, "-m", "app.cli", "set-password", "--password-stdin"],
        input="cli-reset-password-2026\n",
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "cli-reset-password-2026" not in proc.stdout
    assert "cli-reset-password-2026" not in proc.stderr
    assert "网页登录密码已更新" in proc.stdout

    store = WebAuthStore(_make_settings(tmp_path, web_password="change-me"))
    assert store.verify_password("cli-reset-password-2026") is True
    assert store.verify_password("change-me") is False
    assert store.get_session_version() == 2

    # 2. Subprocess rejects short password
    bad_proc = subprocess.run(
        [sys.executable, "-m", "app.cli", "set-password", "--password-stdin"],
        input="short\n",
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    assert bad_proc.returncode == 1
    assert "至少" in bad_proc.stderr

    # 3. Interactive getpass mode (mismatch fails, matching succeeds)
    from app import cli

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    answers = iter(["first-pass-123", "second-pass-456"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: next(answers))
    assert cli.main(["set-password"]) == 1
    assert "不一致" in capsys.readouterr().err

    answers_ok = iter(["interactive-pass-99", "interactive-pass-99"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: next(answers_ok))
    assert cli.main(["set-password"]) == 0
    out = capsys.readouterr().out
    assert "interactive-pass-99" not in out
    assert store.verify_password("interactive-pass-99") is True
    assert store.get_session_version() == 3
