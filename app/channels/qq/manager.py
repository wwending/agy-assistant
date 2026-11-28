"""Hot-reloadable lifecycle coordinator for the QQ Channel, Runtime Config, QR onboarding, and pairing."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.channels.base import Channel
from app.channels.registry import ChannelRegistry

from .channel import QQChannel
from .onboarding import (
    QQOnboardingService,
    QRBindPollResult,
    QRBindTaskView,
    render_qr_svg,
)
from .pairing import (
    DEFAULT_PAIRING_TTL_SECONDS,
    PairingSession,
    QQPairingManager,
)
from .runtime_store import QQEffectiveConfig, QQRuntimeStore, mask_secret
from .sender import QQShareLink

if TYPE_CHECKING:
    from app.channels.router import AssistantRouter
    from app.config import Settings

logger = logging.getLogger(__name__)

ChannelFactory = Callable[..., Channel]


def _default_channel_factory(
    *,
    settings: Settings,
    router: AssistantRouter,
    pairing_code_handler: Callable[[str, str], Awaitable[bool]],
    friend_add_handler: Callable[[str, str | None], Awaitable[bool]],
    blocked_attempt_handler: Callable[[str, str], None],
    allowlist_provider: Callable[[], tuple[set[str], set[str], bool]],
) -> Channel:
    """Construct QQChannel with live pairing, blocked-attempt, and allowlist hooks."""
    return QQChannel(
        settings=settings,
        router=router,
        pairing_code_handler=pairing_code_handler,
        friend_add_handler=friend_add_handler,
        blocked_attempt_handler=blocked_attempt_handler,
        allowlist_provider=allowlist_provider,
    )


def _status_to_dict(raw_status: Any, *, sandbox_fallback: bool) -> dict[str, Any]:
    if raw_status is None:
        return {
            "state": "stopped",
            "connected_at": None,
            "last_event_at": None,
            "last_disconnect_at": None,
            "last_close_code": None,
            "last_error": None,
            "reconnect_count": 0,
            "session_id_present": False,
            "sandbox": sandbox_fallback,
        }
    if isinstance(raw_status, dict):
        return {
            "state": str(raw_status.get("state", "stopped")),
            "connected_at": raw_status.get("connected_at"),
            "last_event_at": raw_status.get("last_event_at"),
            "last_disconnect_at": raw_status.get("last_disconnect_at"),
            "last_close_code": raw_status.get("last_close_code"),
            "last_error": raw_status.get("last_error"),
            "reconnect_count": int(raw_status.get("reconnect_count", 0)),
            "session_id_present": bool(raw_status.get("session_id_present", False)),
            "sandbox": bool(raw_status.get("sandbox", sandbox_fallback)),
        }
    return {
        "state": str(getattr(raw_status, "state", "stopped")),
        "connected_at": getattr(raw_status, "connected_at", None),
        "last_event_at": getattr(raw_status, "last_event_at", None),
        "last_disconnect_at": getattr(raw_status, "last_disconnect_at", None),
        "last_close_code": getattr(raw_status, "last_close_code", None),
        "last_error": getattr(raw_status, "last_error", None),
        "reconnect_count": int(getattr(raw_status, "reconnect_count", 0)),
        "session_id_present": bool(getattr(raw_status, "session_id_present", False)),
        "sandbox": bool(getattr(raw_status, "sandbox", sandbox_fallback)),
    }


class QQChannelManager:
    """Coordinates QQ Channel hot-reloading, runtime config persistence, QR onboarding, and pairing."""

    def __init__(
        self,
        *,
        base_settings: Settings,
        store: QQRuntimeStore,
        registry: ChannelRegistry,
        router: AssistantRouter,
        pairing: QQPairingManager | None = None,
        onboarding: QQOnboardingService | None = None,
        channel_factory: ChannelFactory | None = None,
        on_channel_changed: Callable[[Channel | None], None] | None = None,
    ) -> None:
        self._base_settings = base_settings
        self._store = store
        self._registry = registry
        self._router = router
        self._pairing = pairing or QQPairingManager()
        self._onboarding = onboarding or QQOnboardingService()
        self._channel_factory = channel_factory or _default_channel_factory
        self._on_channel_changed = on_channel_changed
        self._lock = asyncio.Lock()
        self._active_channel: Channel | None = None
        self._active_started = False
        self._prepared_config: QQEffectiveConfig | None = None

    def _set_active_channel(self, channel: Channel | None) -> None:
        self._active_channel = channel
        if self._on_channel_changed is not None:
            self._on_channel_changed(channel)

    @property
    def active_channel(self) -> Channel | None:
        return self._active_channel

    @property
    def store(self) -> QQRuntimeStore:
        return self._store

    @property
    def pairing(self) -> QQPairingManager:
        return self._pairing

    @property
    def onboarding(self) -> QQOnboardingService:
        return self._onboarding

    def _get_allowlist_snapshot(self) -> tuple[set[str], set[str], bool]:
        effective = self._store.load_effective()
        return (
            set(effective.allowed_user_openids),
            set(self._base_settings.allowed_qq_groups),
            bool(self._base_settings.qq_allow_group_chat),
        )

    async def _handle_pairing_code(self, openid: str, text: str) -> bool:
        if not self._pairing.consume_code(openid, text):
            return False
        cleaned = openid.strip()
        self._store.add_allowed_user(cleaned)
        self._pairing.remove_blocked_attempt("c2c", cleaned)
        logger.info("QQ C2C user paired via pairing code (user_openid=%s)", cleaned)
        return True

    async def _handle_friend_add(self, openid: str, scene_param: str | None) -> bool:
        if not self._pairing.consume_friend_add(openid, scene_param):
            return False
        cleaned = openid.strip()
        self._store.add_allowed_user(cleaned)
        self._pairing.remove_blocked_attempt("c2c", cleaned)
        logger.info("QQ C2C user paired via FRIEND_ADD callback (user_openid=%s)", cleaned)
        return True

    def _create_channel(self, effective_settings: Settings) -> Channel:
        return self._channel_factory(
            settings=effective_settings,
            router=self._router,
            pairing_code_handler=self._handle_pairing_code,
            friend_add_handler=self._handle_friend_add,
            blocked_attempt_handler=self._pairing.record_blocked_attempt,
            allowlist_provider=self._get_allowlist_snapshot,
        )

    def _effective_settings(self, effective: QQEffectiveConfig) -> Settings:
        if not effective.has_override:
            return self._base_settings
        return effective.to_settings(self._base_settings)

    def prepare_initial(self, *, init_db: bool = True) -> QQEffectiveConfig | None:
        """Synchronously instantiate and register QQChannel before lifespan startup."""
        if init_db:
            self._store.init_db()
            effective = self._store.load_effective()
        elif self._store.db_path.is_file():
            effective = self._store.load_effective()
        else:
            if not self._base_settings.qq_bot_configured:
                self._set_active_channel(None)
                self._active_started = False
                self._prepared_config = None
                return None
            new_channel = self._create_channel(self._base_settings)
            self._registry.unregister("qq")
            self._registry.register(new_channel)
            self._set_active_channel(new_channel)
            self._active_started = False
            self._prepared_config = None
            return None

        self._registry.unregister("qq")
        if not effective.enabled or not effective.is_configured:
            self._set_active_channel(None)
            self._active_started = False
            self._prepared_config = effective
            return effective

        new_channel = self._create_channel(self._effective_settings(effective))
        self._registry.register(new_channel)
        self._set_active_channel(new_channel)
        self._active_started = False
        self._prepared_config = effective
        return effective

    async def _stop_active_locked(self) -> None:
        old = self._active_channel
        was_started = self._active_started
        self._active_started = False
        self._prepared_config = None
        self._set_active_channel(None)
        registered = self._registry.unregister("qq")
        target = old or registered
        if target is not None and (was_started or old is None):
            try:
                await target.stop()
            except Exception:
                logger.exception("Error while stopping active QQ channel")

    async def _reload_locked(self) -> QQEffectiveConfig:
        await self._stop_active_locked()
        effective = self._store.load_effective()
        if not effective.enabled or not effective.is_configured:
            return effective

        effective_settings = self._effective_settings(effective)
        new_channel = self._create_channel(effective_settings)
        self._registry.register(new_channel)
        self._set_active_channel(new_channel)
        try:
            await new_channel.start()
            self._active_started = True
        except Exception:
            self._registry.unregister("qq")
            self._set_active_channel(None)
            self._active_started = False
            try:
                await new_channel.stop()
            except Exception:
                logger.exception("Error cleaning up failed QQ channel start")
            raise
        return effective

    async def start_initial(self) -> QQEffectiveConfig:
        """Initialize the runtime config store and start the QQ Channel if configured and enabled."""
        self._store.init_db()
        async with self._lock:
            try:
                effective = self._store.load_effective()
                if (
                    self._active_channel is not None
                    and not self._active_started
                    and effective.enabled
                    and effective.is_configured
                    and (
                        self._prepared_config == effective
                        or (self._prepared_config is None and not effective.has_override)
                    )
                ):
                    channel = self._active_channel
                    try:
                        await channel.start()
                        self._active_started = True
                        self._prepared_config = None
                        return effective
                    except Exception:
                        self._registry.unregister("qq")
                        self._set_active_channel(None)
                        self._active_started = False
                        self._prepared_config = None
                        try:
                            await channel.stop()
                        except Exception:
                            logger.exception("Error cleaning up failed QQ channel start")
                        raise
                return await self._reload_locked()
            except Exception:
                logger.exception("Initial QQ channel startup failed")
                return self._store.load_effective()

    async def stop(self) -> None:
        """Stop the active QQ Channel and clear transient pairing/onboarding state."""
        async with self._lock:
            await self._stop_active_locked()
            self._pairing.cancel_session()
            self._onboarding.clear_tasks()

    async def reload(self) -> QQEffectiveConfig:
        """Hot-reload the QQ Channel using the current effective runtime configuration."""
        async with self._lock:
            return await self._reload_locked()

    async def reconnect(self) -> QQEffectiveConfig:
        """Restart the active QQ Channel connection without changing persisted config."""
        return await self.reload()

    async def save_manual_config(
        self,
        *,
        app_id: str,
        app_secret: str | None = None,
        sandbox: bool = False,
        enabled: bool = True,
        allow_outbound_urls: bool = False,
        enable_markdown: bool = False,
        clear_secret: bool = False,
    ) -> QQEffectiveConfig:
        """Persist manual QQ Bot credentials/flags in SQLite and hot-reload the channel."""
        async with self._lock:
            self._store.save_config(
                app_id=app_id,
                app_secret=app_secret,
                clear_secret=clear_secret,
                sandbox=sandbox,
                enabled=enabled,
                allow_outbound_urls=allow_outbound_urls,
                enable_markdown=enable_markdown,
            )
            return await self._reload_locked()

    async def start_qr_onboarding(self) -> QRBindTaskView:
        """Start Tencent official QR onboarding bind task."""
        return await self._onboarding.start_bind_task()

    async def poll_qr_onboarding(self, task_id: str) -> QRBindPollResult:
        """Poll QR onboarding status; on completion, persist credentials + owner OpenID and reload."""
        result = await self._onboarding.poll_bind_task(task_id)
        if result.status == "completed" and result.bot_appid and result.bot_secret:
            async with self._lock:
                self._store.save_qr_onboarding(
                    app_id=result.bot_appid,
                    app_secret=result.bot_secret,
                    owner_openid=result.user_openid,
                    sandbox=False,
                    enabled=True,
                )
                if result.user_openid:
                    self._pairing.remove_blocked_attempt("c2c", result.user_openid)
                await self._reload_locked()
        return result

    async def reset_to_env(self) -> QQEffectiveConfig:
        """Remove SQLite runtime config override and hot-reload `.env` defaults."""
        async with self._lock:
            self._store.reset_to_env()
            return await self._reload_locked()

    async def set_enabled(self, enabled: bool) -> QQEffectiveConfig:
        """Enable or disable the QQ Channel in SQLite and hot-reload immediately."""
        async with self._lock:
            self._store.set_enabled(enabled)
            return await self._reload_locked()

    async def start_pairing_session(
        self,
        ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
    ) -> PairingSession:
        """Start a 5-minute C2C Pairing Session, best-effort fetching a share URL QR code."""
        code = QQPairingManager.generate_code()
        share_url: str | None = None
        qr_svg: str | None = None
        can_pair_from_qr = False

        channel = self._active_channel
        gen_share = getattr(channel, "generate_share_url", None) if channel is not None else None
        if callable(gen_share):
            try:
                share_link = await gen_share(callback_data=code)
                if isinstance(share_link, QQShareLink):
                    share_url = share_link.url
                    qr_svg = render_qr_svg(share_url)
                    can_pair_from_qr = share_link.has_callback
            except Exception as exc:
                logger.warning(
                    "Could not generate QQ bot share URL for pairing session (%s)",
                    type(exc).__name__,
                )
                share_url = None
                qr_svg = None

        return self._pairing.start_session(
            ttl_seconds=ttl_seconds,
            share_url=share_url,
            qr_svg=qr_svg,
            code=code,
            can_pair_from_qr=can_pair_from_qr,
        )

    async def cancel_pairing_session(self) -> None:
        """Cancel the currently active Pairing Session."""
        self._pairing.cancel_session()

    async def approve_c2c_openid(self, openid: str) -> QQEffectiveConfig:
        """Approve a C2C user_openid into the Allowlist without restarting the gateway."""
        cleaned = (openid or "").strip()
        effective = self._store.add_allowed_user(cleaned)
        self._pairing.remove_blocked_attempt("c2c", cleaned)
        return effective

    async def remove_c2c_openid(self, openid: str) -> QQEffectiveConfig:
        """Remove a C2C user_openid from the Allowlist without restarting the gateway."""
        cleaned = (openid or "").strip()
        return self._store.remove_allowed_user(cleaned)

    def get_status_view(self) -> dict[str, Any]:
        """Return a redacted, JSON-serializable status snapshot for the Web UI."""
        effective = self._store.load_effective()
        channel = self._active_channel
        raw_status: Any = None
        if channel is not None:
            status_fn = getattr(channel, "status", None)
            if callable(status_fn):
                raw_status = status_fn()

        gateway_dict = _status_to_dict(raw_status, sandbox_fallback=effective.sandbox)

        active_pairing = self._pairing.get_active_session()
        pairing_dict: dict[str, Any] | None = None
        if active_pairing is not None:
            pairing_dict = {
                "code": active_pairing.code,
                "created_at": active_pairing.created_at,
                "expires_at": active_pairing.expires_at,
                "share_url": active_pairing.share_url,
                "qr_svg": active_pairing.qr_svg,
                "can_pair_from_qr": active_pairing.can_pair_from_qr,
            }

        blocked_list = [
            {
                "kind": attempt.kind,
                "openid": attempt.openid,
                "first_seen_at": attempt.first_seen_at,
                "last_seen_at": attempt.last_seen_at,
                "count": attempt.count,
            }
            for attempt in self._pairing.list_blocked_attempts()
        ]

        return {
            "config": {
                "source": effective.source,
                "has_override": effective.has_override,
                "enabled": effective.enabled,
                "configured": effective.is_configured,
                "app_id": effective.app_id,
                "has_secret": effective.has_secret,
                "has_stored_secret": effective.has_stored_secret,
                "secret_masked": mask_secret(effective.app_secret),
                "secret_decryption_error": effective.secret_decryption_error,
                "sandbox": effective.sandbox,
                "allow_outbound_urls": effective.allow_outbound_urls,
                "enable_markdown": effective.enable_markdown,
                "updated_at": effective.updated_at,
            },
            "gateway": gateway_dict,
            "pairing": pairing_dict,
            "blocked_attempts": blocked_list,
            "allowed_c2c_openids": list(effective.allowed_user_openids),
            "group_chat_enabled": bool(self._base_settings.qq_allow_group_chat),
        }
