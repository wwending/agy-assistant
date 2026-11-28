"""Unit tests for QQChannelManager (hot reload, QR onboarding, pairing, live allowlist)."""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.channels.base import Channel, ChannelCapabilities, OutboundMessage
from app.channels.qq.manager import QQChannelManager
from app.channels.qq.onboarding import (
    CREATE_BIND_TASK_URL,
    POLL_BIND_RESULT_URL,
    QQOnboardingService,
)
from app.channels.qq.pairing import QQPairingManager
from app.channels.qq.runtime_store import QQRuntimeStore
from app.channels.qq.sender import QQShareLink
from app.channels.registry import ChannelRegistry
from app.channels.router import AssistantRouter
from app.config import Settings


@dataclass(frozen=True, slots=True)
class FakeGatewayStatus:
    state: str
    connected_at: str | None = None
    last_event_at: str | None = None
    last_disconnect_at: str | None = None
    last_close_code: int | None = None
    last_error: str | None = None
    reconnect_count: int = 0
    session_id_present: bool = False
    sandbox: bool = False


class FakeQQChannel(Channel):
    name = "qq"

    def __init__(
        self,
        *,
        settings: Settings,
        router: AssistantRouter,
        pairing_code_handler: Callable[[str, str], Awaitable[bool]],
        friend_add_handler: Callable[[str, str | None], Awaitable[bool]],
        blocked_attempt_handler: Callable[[str, str], None],
        allowlist_provider: Callable[[], tuple[set[str], set[str], bool]],
        share_url_error: Exception | None = None,
    ) -> None:
        self.settings = settings
        self.router = router
        self.pairing_code_handler = pairing_code_handler
        self.friend_add_handler = friend_add_handler
        self.blocked_attempt_handler = blocked_attempt_handler
        self.allowlist_provider = allowlist_provider
        self.share_url_error = share_url_error
        self.started = 0
        self.stopped = 0
        self.share_callbacks: list[str | None] = []
        self._state = "stopped"

    @property
    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(
            allows_plain_urls=self.settings.qq_allow_outbound_urls,
            supports_markdown=self.settings.qq_enable_markdown,
        )

    async def start(self) -> None:
        self.started += 1
        self._state = "connected"

    async def stop(self) -> None:
        self.stopped += 1
        self._state = "stopped"

    async def send_message(self, msg: OutboundMessage) -> str | None:
        return "msg-1"

    async def send_proactive(self, session_key: str, text: str) -> bool:
        return True

    def status(self) -> FakeGatewayStatus:
        return FakeGatewayStatus(
            state=self._state,
            connected_at="2026-11-28T12:00:00+00:00" if self._state == "connected" else None,
            session_id_present=self._state == "connected",
            sandbox=self.settings.qq_bot_sandbox,
        )

    async def generate_share_url(self, callback_data: str | None = None) -> QQShareLink:
        self.share_callbacks.append(callback_data)
        if self.share_url_error is not None:
            raise self.share_url_error
        return QQShareLink(
            f"https://qun.qq.com/qunpro/robot/share?cb={callback_data or ''}",
            has_callback=bool(callback_data),
        )


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "data_dir": tmp_path,
        "session_secret": "manager-test-session-secret",
        "qq_bot_app_id": "",
        "qq_bot_app_secret": "",
        "allowed_qq_user_openids": "",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


async def test_manager_lifecycle_manual_save_toggle_reconnect_and_reset(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        qq_bot_app_id="1020001",
        qq_bot_app_secret="env-secret-1111",
        allowed_qq_user_openids="ENV_USER",
    )
    store = QQRuntimeStore(settings)
    registry = ChannelRegistry()
    created: list[FakeQQChannel] = []

    def factory(**kwargs: Any) -> Channel:
        ch = FakeQQChannel(**kwargs)
        created.append(ch)
        return ch

    manager = QQChannelManager(
        base_settings=settings,
        store=store,
        registry=registry,
        router=cast(AssistantRouter, object()),
        channel_factory=factory,
    )

    # Initial start uses .env defaults.
    eff = await manager.start_initial()
    assert eff.source == "env"
    assert len(created) == 1
    assert created[0].started == 1
    assert registry.get("qq") is created[0]

    # Manual save hot-reloads channel (stops old, starts new).
    await manager.save_manual_config(
        app_id="1020002",
        app_secret="manual-secret-2222",
        sandbox=True,
        enabled=True,
        allow_outbound_urls=True,
        enable_markdown=True,
    )
    assert len(created) == 2
    assert created[0].stopped == 1
    assert created[1].started == 1
    assert created[1].settings.qq_bot_app_id == "1020002"
    assert created[1].settings.qq_bot_sandbox is True
    assert registry.get("qq") is created[1]

    # Reconnect stops old and starts a new instance with same settings.
    await manager.reconnect()
    assert len(created) == 3
    assert created[1].stopped == 1
    assert created[2].started == 1

    # Disable stops and unregisters channel.
    await manager.set_enabled(False)
    assert created[2].stopped == 1
    assert registry.get("qq") is None
    assert manager.active_channel is None

    # Enable restarts channel.
    await manager.set_enabled(True)
    assert len(created) == 4
    assert created[3].started == 1

    # Reset to env deletes override and hot-reloads env config.
    eff_reset = await manager.reset_to_env()
    assert eff_reset.source == "env"
    assert len(created) == 5
    assert created[3].stopped == 1
    assert created[4].settings.qq_bot_app_id == "1020001"

    await manager.stop()
    assert created[4].stopped == 1
    assert registry.get("qq") is None


async def test_manager_qr_onboarding_persists_owner_and_hot_reloads(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = QQRuntimeStore(settings)
    registry = ChannelRegistry()
    created: list[FakeQQChannel] = []
    saved_key: list[bytes] = []
    statuses = [1, 2]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if str(request.url) == CREATE_BIND_TASK_URL:
            saved_key.append(base64.b64decode(body["key"]))
            return httpx.Response(200, json={"retcode": 0, "data": {"task_id": "qr-task-1"}})
        assert str(request.url) == POLL_BIND_RESULT_URL
        status = statuses.pop(0)
        if status == 2:
            nonce = secrets.token_bytes(12)
            ct = AESGCM(saved_key[0]).encrypt(nonce, b"qr-bot-secret-8888", None)
            enc = base64.b64encode(nonce + ct).decode("ascii")
            return httpx.Response(
                200,
                json={
                    "retcode": 0,
                    "data": {
                        "status": 2,
                        "bot_appid": "102999888",
                        "bot_encrypt_secret": enc,
                        "user_openid": "QR_OWNER_OPENID",
                    },
                },
            )
        return httpx.Response(200, json={"retcode": 0, "data": {"status": status}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        onboarding = QQOnboardingService(http_client=client)
        manager = QQChannelManager(
            base_settings=settings,
            store=store,
            registry=registry,
            router=cast(AssistantRouter, object()),
            onboarding=onboarding,
            channel_factory=lambda **kw: created.append(FakeQQChannel(**kw)) or created[-1],
        )

        await manager.start_initial()
        assert len(created) == 0

        # Pre-seed a blocked attempt for the owner to ensure QR onboarding clears it.
        manager.pairing.record_blocked_attempt("c2c", "QR_OWNER_OPENID")

        task = await manager.start_qr_onboarding()
        assert task.task_id == "qr-task-1"

        pending = await manager.poll_qr_onboarding(task.task_id)
        assert pending.status == "pending"
        assert len(created) == 0

        completed = await manager.poll_qr_onboarding(task.task_id)
        assert completed.status == "completed"
        assert len(created) == 1
        assert created[0].started == 1
        assert created[0].settings.qq_bot_app_id == "102999888"
        assert created[0].settings.qq_bot_app_secret == "qr-bot-secret-8888"
        assert store.load_effective().allowed_user_openids == ("QR_OWNER_OPENID",)
        assert manager.pairing.list_blocked_attempts() == []


async def test_manager_pairing_hooks_and_live_allowlist_without_restart(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        qq_bot_app_id="1020001",
        qq_bot_app_secret="secret-abcd",
        allowed_qq_user_openids="ENV_GROUP_MEMBER",
    )
    store = QQRuntimeStore(settings)
    registry = ChannelRegistry()
    created: list[FakeQQChannel] = []
    share_err: list[Exception | None] = [None]

    def factory(**kwargs: Any) -> Channel:
        ch = FakeQQChannel(share_url_error=share_err[0], **kwargs)
        created.append(ch)
        return ch

    manager = QQChannelManager(
        base_settings=settings,
        store=store,
        registry=registry,
        router=cast(AssistantRouter, object()),
        pairing=QQPairingManager(),
        channel_factory=factory,
    )
    await manager.start_initial()
    assert len(created) == 1
    ch = created[0]

    # Blocked attempt callback records redacted attempt.
    ch.blocked_attempt_handler("c2c", "PAIR_USER_1")
    ch.blocked_attempt_handler("group", "GROUP_1")
    assert len(manager.pairing.list_blocked_attempts()) == 2

    # Start pairing session generates share URL + QR SVG.
    session1 = await manager.start_pairing_session()
    assert session1.share_url == f"https://qun.qq.com/qunpro/robot/share?cb={session1.code}"
    assert session1.qr_svg is not None and session1.qr_svg.startswith("<svg")
    assert session1.can_pair_from_qr
    assert ch.share_callbacks[-1] == session1.code

    # Pairing via C2C code persists Allowlist & clears blocked attempt WITHOUT restarting gateway.
    assert await ch.pairing_code_handler("PAIR_USER_1", f"/pair {session1.code}") is True
    assert len(created) == 1
    assert ch.stopped == 0
    users, _, _ = ch.allowlist_provider()
    assert "PAIR_USER_1" in users
    assert all(a.openid != "PAIR_USER_1" for a in manager.pairing.list_blocked_attempts())

    # Pairing via FRIEND_ADD scene_param works even if share_url API fails on next session.
    ch.share_url_error = RuntimeError("QQ API unavailable")
    session2 = await manager.start_pairing_session()
    assert session2.share_url is None
    assert session2.qr_svg is None
    assert await ch.friend_add_handler("FRIEND_USER_2", session2.code.lower()) is True
    users, _, _ = ch.allowlist_provider()
    assert {"PAIR_USER_1", "FRIEND_USER_2"}.issubset(users)
    assert len(created) == 1  # Still zero restarts!

    # Approve / remove C2C OpenIDs live without restarting gateway.
    ch.blocked_attempt_handler("c2c", "MANUAL_USER_3")
    await manager.approve_c2c_openid("MANUAL_USER_3")
    users, _, _ = ch.allowlist_provider()
    assert "MANUAL_USER_3" in users
    assert all(a.openid != "MANUAL_USER_3" for a in manager.pairing.list_blocked_attempts())

    await manager.remove_c2c_openid("PAIR_USER_1")
    users, _, _ = ch.allowlist_provider()
    assert "PAIR_USER_1" not in users
    assert len(created) == 1

    await manager.remove_c2c_openid("ENV_GROUP_MEMBER")
    await manager.reload()
    reloaded = created[-1]
    assert "ENV_GROUP_MEMBER" not in reloaded.allowlist_provider()[0]
    assert reloaded.settings.allowed_qq_users == {"ENV_GROUP_MEMBER"}


async def test_manager_status_view_is_redacted_and_serialized(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        qq_bot_app_id="1020001",
        qq_bot_app_secret="super-secret-value-9999",
    )
    store = QQRuntimeStore(settings)
    registry = ChannelRegistry()
    created: list[FakeQQChannel] = []

    manager = QQChannelManager(
        base_settings=settings,
        store=store,
        registry=registry,
        router=cast(AssistantRouter, object()),
        channel_factory=lambda **kw: created.append(FakeQQChannel(**kw)) or created[-1],
    )
    await manager.start_initial()
    await manager.start_pairing_session()
    manager.pairing.record_blocked_attempt("c2c", "UNAUTH_USER")

    view = manager.get_status_view()
    serialized = json.dumps(view, ensure_ascii=False)
    assert "super-secret-value-9999" not in serialized
    assert view["config"]["source"] == "env"
    assert view["config"]["secret_masked"] == "已配置（尾号 9999）"
    assert view["config"]["secret_decryption_error"] is False
    assert view["gateway"]["state"] == "connected"
    assert view["pairing"] is not None
    assert len(view["blocked_attempts"]) == 1
    assert view["allowed_c2c_openids"] == []

    # Concurrent reloads serialize cleanly through asyncio.Lock.
    await asyncio.gather(manager.reload(), manager.reload(), manager.reconnect())
    assert manager.active_channel is registry.get("qq")
    assert manager.active_channel is created[-1]
    assert sum(1 for c in created if c.stopped == 0) == 1
