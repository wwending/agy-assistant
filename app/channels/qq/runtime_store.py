"""SQLite-backed encrypted Channel Runtime Config store for the QQ Channel (ADR-0010)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import secrets
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import Settings

QQ_CHANNEL_NAME = "qq"
_KDF_SALT = b"agy-channel-runtime-config-v1"
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_AESGCM_NONCE_LEN = 12
_AESGCM_TAG_LEN = 16


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _normalize_openids(openids: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in openids:
        cleaned = str(raw or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def mask_secret(secret: str) -> str:
    """Return a safe, redacted display label for an AppSecret."""
    cleaned = (secret or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) >= 4:
        return f"已配置（尾号 {cleaned[-4:]}）"
    return "已配置"


def _derive_key(session_secret: str) -> bytes:
    return hashlib.scrypt(
        session_secret.encode("utf-8"),
        salt=_KDF_SALT,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )


def _encrypt_secret(plaintext: str, key: bytes) -> str:
    cleaned = plaintext.strip()
    if not cleaned:
        return ""
    nonce = secrets.token_bytes(_AESGCM_NONCE_LEN)
    ciphertext = AESGCM(key).encrypt(nonce, cleaned.encode("utf-8"), None)
    return base64.b64encode(nonce + ciphertext).decode("ascii")


def _decrypt_secret(encoded: str, key: bytes) -> tuple[str, bool]:
    """Decrypt a stored AES-GCM secret. Returns (plaintext, decryption_error)."""
    cleaned = (encoded or "").strip()
    if not cleaned:
        return "", False
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (ValueError, binascii.Error):
        return "", True
    if len(raw) < _AESGCM_NONCE_LEN + _AESGCM_TAG_LEN:
        return "", True
    nonce = raw[:_AESGCM_NONCE_LEN]
    ciphertext = raw[_AESGCM_NONCE_LEN:]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, None).decode("utf-8")
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return "", True
    return plaintext, False


@dataclass(frozen=True)
class QQEffectiveConfig:
    """Effective QQ Channel Runtime Config resolved from SQLite override or `.env` defaults."""

    source: Literal["env", "sqlite"]
    has_override: bool
    enabled: bool
    app_id: str
    app_secret: str = field(repr=False)
    has_secret: bool = False
    has_stored_secret: bool = False
    secret_decryption_error: bool = False
    sandbox: bool = False
    allowed_user_openids: tuple[str, ...] = ()
    allow_outbound_urls: bool = False
    enable_markdown: bool = False
    updated_at: str | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.app_id.strip() and self.app_secret.strip())

    def to_settings(self, base_settings: Settings) -> Settings:
        """Return a Settings copy updated with this effective QQ Channel configuration."""
        return base_settings.model_copy(
            update={
                "qq_bot_app_id": self.app_id,
                "qq_bot_app_secret": self.app_secret,
                "qq_bot_sandbox": self.sandbox,
                "allowed_qq_user_openids": ",".join(self.allowed_user_openids),
                "qq_allow_outbound_urls": self.allow_outbound_urls,
                "qq_enable_markdown": self.enable_markdown,
            }
        )


class QQRuntimeStore:
    """Thread-safe SQLite store for QQ Channel Runtime Config with full-override semantics."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db_path: Path = Path(settings.db_path)
        self._lock = threading.RLock()
        self._initialized = False
        self._cached_key_secret: str | None = None
        self._cached_key: bytes | None = None

    def _get_encryption_key(self) -> bytes:
        secret = self.settings.session_secret or ""
        with self._lock:
            if self._cached_key is not None and self._cached_key_secret == secret:
                return self._cached_key
            key = _derive_key(secret)
            self._cached_key_secret = secret
            self._cached_key = key
            return key

    @contextmanager
    def _connect(
        self,
        *,
        isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None = "DEFERRED",
    ) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=isolation_level,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
            if isolation_level is not None:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create the `channel_runtime_configs` table in WAL mode."""
        with self._lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_runtime_configs (
                        channel TEXT PRIMARY KEY,
                        config_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
            self._initialized = True

    def _ensure_initialized(self) -> None:
        if not self._initialized or not self.db_path.is_file():
            self.init_db()

    def _materialize_base_payload(self) -> dict[str, Any]:
        """Materialize `.env` bootstrap defaults into the SQLite JSON payload schema."""
        base_secret = self.settings.qq_bot_app_secret.strip()
        secret_enc = _encrypt_secret(base_secret, self._get_encryption_key()) if base_secret else ""
        return {
            "enabled": True,
            "app_id": self.settings.qq_bot_app_id.strip(),
            "app_secret_enc": secret_enc,
            "sandbox": bool(self.settings.qq_bot_sandbox),
            "allowed_user_openids": _normalize_openids(
                self.settings.allowed_qq_user_openids.split(",")
            ),
            "allow_outbound_urls": bool(self.settings.qq_allow_outbound_urls),
            "enable_markdown": bool(self.settings.qq_enable_markdown),
        }

    def _read_raw_row_locked(self) -> tuple[dict[str, Any], str] | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT config_json, updated_at FROM channel_runtime_configs WHERE channel = ?",
                (QQ_CHANNEL_NAME,),
            ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(str(row["config_json"]))
        except (TypeError, ValueError):
            parsed = {}
        payload = parsed if isinstance(parsed, dict) else {}
        return payload, str(row["updated_at"])

    def _write_payload_locked(self, payload: dict[str, Any]) -> str:
        self._ensure_initialized()
        updated_at = _utc_now_iso()
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channel_runtime_configs (channel, config_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    config_json = excluded.config_json,
                    updated_at = excluded.updated_at
                """,
                (QQ_CHANNEL_NAME, serialized, updated_at),
            )
        return updated_at

    def _load_or_materialize_payload_locked(self) -> dict[str, Any]:
        existing = self._read_raw_row_locked()
        if existing is not None:
            payload = dict(existing[0])
            payload.setdefault("enabled", True)
            payload.setdefault("app_id", "")
            payload.setdefault("app_secret_enc", "")
            payload.setdefault("sandbox", False)
            payload.setdefault("allowed_user_openids", [])
            payload.setdefault("allow_outbound_urls", False)
            payload.setdefault("enable_markdown", False)
            return payload
        return self._materialize_base_payload()

    def load_effective(self) -> QQEffectiveConfig:
        """Load effective QQ Channel Runtime Config from SQLite or fall back to `.env`."""
        with self._lock:
            existing = self._read_raw_row_locked()
            if existing is None:
                base_app_id = self.settings.qq_bot_app_id.strip()
                base_secret = self.settings.qq_bot_app_secret.strip()
                base_users = tuple(
                    _normalize_openids(self.settings.allowed_qq_user_openids.split(","))
                )
                return QQEffectiveConfig(
                    source="env",
                    has_override=False,
                    enabled=True,
                    app_id=base_app_id,
                    app_secret=base_secret,
                    has_secret=bool(base_secret),
                    has_stored_secret=False,
                    secret_decryption_error=False,
                    sandbox=bool(self.settings.qq_bot_sandbox),
                    allowed_user_openids=base_users,
                    allow_outbound_urls=bool(self.settings.qq_allow_outbound_urls),
                    enable_markdown=bool(self.settings.qq_enable_markdown),
                    updated_at=None,
                )

            payload, updated_at = existing
            enc_secret = str(payload.get("app_secret_enc") or "").strip()
            if enc_secret:
                app_secret, decryption_error = _decrypt_secret(
                    enc_secret, self._get_encryption_key()
                )
                has_stored_secret = True
                has_secret = bool(app_secret) and not decryption_error
            else:
                app_secret = ""
                decryption_error = False
                has_stored_secret = False
                has_secret = False

            raw_users = payload.get("allowed_user_openids")
            users_iter: Iterable[str] = raw_users if isinstance(raw_users, list) else ()
            return QQEffectiveConfig(
                source="sqlite",
                has_override=True,
                enabled=bool(payload.get("enabled", True)),
                app_id=str(payload.get("app_id") or "").strip(),
                app_secret=app_secret,
                has_secret=has_secret,
                has_stored_secret=has_stored_secret,
                secret_decryption_error=decryption_error,
                sandbox=bool(payload.get("sandbox", False)),
                allowed_user_openids=tuple(_normalize_openids(users_iter)),
                allow_outbound_urls=bool(payload.get("allow_outbound_urls", False)),
                enable_markdown=bool(payload.get("enable_markdown", False)),
                updated_at=updated_at,
            )

    def save_config(
        self,
        *,
        app_id: str | None = None,
        app_secret: str | None = None,
        clear_secret: bool = False,
        sandbox: bool | None = None,
        enabled: bool | None = None,
        allowed_user_openids: Iterable[str] | None = None,
        allow_outbound_urls: bool | None = None,
        enable_markdown: bool | None = None,
    ) -> QQEffectiveConfig:
        """Persist QQ runtime configuration in SQLite, materializing `.env` defaults on first write."""
        with self._lock:
            payload = self._load_or_materialize_payload_locked()
            if app_id is not None:
                payload["app_id"] = app_id.strip()
            if clear_secret:
                payload["app_secret_enc"] = ""
            elif app_secret is not None and app_secret.strip():
                payload["app_secret_enc"] = _encrypt_secret(
                    app_secret.strip(), self._get_encryption_key()
                )
            if sandbox is not None:
                payload["sandbox"] = bool(sandbox)
            if enabled is not None:
                payload["enabled"] = bool(enabled)
            if allowed_user_openids is not None:
                payload["allowed_user_openids"] = _normalize_openids(allowed_user_openids)
            if allow_outbound_urls is not None:
                payload["allow_outbound_urls"] = bool(allow_outbound_urls)
            if enable_markdown is not None:
                payload["enable_markdown"] = bool(enable_markdown)

            self._write_payload_locked(payload)
            return self.load_effective()

    def save_qr_onboarding(
        self,
        *,
        app_id: str,
        app_secret: str,
        owner_openid: str | None = None,
        sandbox: bool = False,
        enabled: bool = True,
    ) -> QQEffectiveConfig:
        """Persist credentials and optional owner OpenID from official QQ QR onboarding."""
        cleaned_app_id = app_id.strip()
        cleaned_secret = app_secret.strip()
        if not cleaned_app_id or not cleaned_secret:
            raise ValueError("app_id 和 app_secret 不能为空。")
        with self._lock:
            payload = self._load_or_materialize_payload_locked()
            payload["app_id"] = cleaned_app_id
            payload["app_secret_enc"] = _encrypt_secret(cleaned_secret, self._get_encryption_key())
            payload["sandbox"] = bool(sandbox)
            payload["enabled"] = bool(enabled)

            raw_users = payload.get("allowed_user_openids")
            users = _normalize_openids(raw_users if isinstance(raw_users, list) else ())
            cleaned_owner = (owner_openid or "").strip()
            if cleaned_owner and cleaned_owner not in users:
                users.append(cleaned_owner)
            payload["allowed_user_openids"] = users

            self._write_payload_locked(payload)
            return self.load_effective()

    def add_allowed_user(self, openid: str) -> QQEffectiveConfig:
        """Add a C2C user_openid to the persisted Allowlist (materializing `.env` on first write)."""
        cleaned = (openid or "").strip()
        if not cleaned:
            raise ValueError("user_openid 不能为空。")
        with self._lock:
            payload = self._load_or_materialize_payload_locked()
            raw_users = payload.get("allowed_user_openids")
            users = _normalize_openids(raw_users if isinstance(raw_users, list) else ())
            if cleaned not in users:
                users.append(cleaned)
            payload["allowed_user_openids"] = users
            self._write_payload_locked(payload)
            return self.load_effective()

    def remove_allowed_user(self, openid: str) -> QQEffectiveConfig:
        """Remove a C2C user_openid from the persisted Allowlist (materializing `.env` on first write)."""
        cleaned = (openid or "").strip()
        if not cleaned:
            raise ValueError("user_openid 不能为空。")
        with self._lock:
            payload = self._load_or_materialize_payload_locked()
            raw_users = payload.get("allowed_user_openids")
            users = [
                uid
                for uid in _normalize_openids(raw_users if isinstance(raw_users, list) else ())
                if uid != cleaned
            ]
            payload["allowed_user_openids"] = users
            self._write_payload_locked(payload)
            return self.load_effective()

    def set_enabled(self, enabled: bool) -> QQEffectiveConfig:
        """Toggle whether the QQ Channel is enabled."""
        return self.save_config(enabled=enabled)

    def reset_to_env(self) -> QQEffectiveConfig:
        """Delete the SQLite override row so effective config reverts to `.env` defaults."""
        with self._lock:
            self._ensure_initialized()
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM channel_runtime_configs WHERE channel = ?",
                    (QQ_CHANNEL_NAME,),
                )
            return self.load_effective()
