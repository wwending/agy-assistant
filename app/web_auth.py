"""SQLite-backed salted scrypt Web UI authentication and one-time recovery tokens."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from app.config import Settings

MIN_PASSWORD_LENGTH = 8
DEFAULT_ONE_TIME_TTL_SECONDS = 300
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

# Unambiguous uppercase alphanumeric characters (no 0/O or 1/I/L).
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_SEP_RE = re.compile(r"[\s\-_]+")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _normalize_code(raw: str) -> str:
    return _CODE_SEP_RE.sub("", (raw or "").strip()).upper()


def _hash_password(password: str, salt: bytes) -> str:
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    return derived.hex()


def _generate_human_code() -> str:
    chars = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


class WebAuthStore:
    """Thread-safe SQLite store for Web UI password hashes, session versions, and /weblogin tokens."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db_path: Path = Path(settings.db_path)
        self._lock = threading.RLock()
        self._initialized = False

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
        """Create Web UI authentication tables in WAL mode."""
        with self._lock:
            now_iso = _to_iso(_utc_now())
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS web_auth_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        password_hash TEXT,
                        password_salt TEXT,
                        session_version INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT
                    );

                    CREATE TABLE IF NOT EXISTS web_one_time_tokens (
                        token_hash TEXT PRIMARY KEY,
                        code_hash TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        consumed_at TEXT,
                        created_at TEXT NOT NULL,
                        source_channel TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_web_one_time_tokens_code_hash
                        ON web_one_time_tokens(code_hash);
                    CREATE INDEX IF NOT EXISTS idx_web_one_time_tokens_expires_at
                        ON web_one_time_tokens(expires_at);
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO web_auth_state (id, session_version, updated_at)
                    VALUES (1, 1, ?)
                    """,
                    (now_iso,),
                )
            self._initialized = True

    def _ensure_initialized(self) -> None:
        if not self._initialized or not self.db_path.is_file():
            self.init_db()

    def _read_state_row(self) -> tuple[str | None, str | None, int]:
        self._ensure_initialized()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT password_hash, password_salt, session_version FROM web_auth_state WHERE id = 1"
            ).fetchone()
            if row is None:
                now_iso = _to_iso(_utc_now())
                conn.execute(
                    "INSERT OR IGNORE INTO web_auth_state (id, session_version, updated_at) VALUES (1, 1, ?)",
                    (now_iso,),
                )
                return None, None, 1
            raw_hash = row["password_hash"]
            raw_salt = row["password_salt"]
            password_hash = str(raw_hash).strip() if raw_hash else None
            password_salt = str(raw_salt).strip() if raw_salt else None
            return password_hash, password_salt, int(row["session_version"])

    def has_custom_password(self) -> bool:
        """Return True when a SQLite-persisted password hash overrides `.env` WEB_PASSWORD."""
        password_hash, password_salt, _ = self._read_state_row()
        return bool(password_hash and password_salt)

    def is_password_login_configured(self) -> bool:
        """Return True if either a SQLite password hash or a non-blank `.env` WEB_PASSWORD exists."""
        if self.has_custom_password():
            return True
        return bool((self.settings.web_password or "").strip())

    def is_using_default_password(self) -> bool:
        """Return True when using the default weak `change-me*` bootstrap password without DB override."""
        if self.has_custom_password():
            return False
        env_password = (self.settings.web_password or "").strip().lower()
        return env_password.startswith("change-me")

    def verify_password(self, candidate: str) -> bool:
        """Verify candidate password with constant-time comparison.

        Precedence:
        1. SQLite salted scrypt hash if configured (ignores `.env` WEB_PASSWORD).
        2. `.env` WEB_PASSWORD fallback ONLY when non-blank.
        3. Blank/empty passwords are always rejected.
        """
        if not candidate or not candidate.strip():
            return False

        password_hash, password_salt, _ = self._read_state_row()
        if password_hash and password_salt:
            try:
                salt_bytes = bytes.fromhex(password_salt)
            except ValueError:
                return False
            derived = _hash_password(candidate, salt_bytes)
            return hmac.compare_digest(derived, password_hash)

        env_password = self.settings.web_password or ""
        if not env_password.strip():
            return False
        return hmac.compare_digest(candidate, env_password)

    def get_session_version(self) -> int:
        """Return the active Web UI session version integer."""
        _, _, session_version = self._read_state_row()
        return session_version

    def set_password(self, new_password: str) -> int:
        """Validate, hash with salted scrypt, persist in SQLite, and increment session_version."""
        if not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"密码长度至少为 {MIN_PASSWORD_LENGTH} 位。")
        if not new_password.strip():
            raise ValueError("密码不能仅包含空白字符。")

        salt = secrets.token_bytes(16)
        password_hash = _hash_password(new_password, salt)
        password_salt = salt.hex()
        now_iso = _to_iso(_utc_now())

        self._ensure_initialized()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE web_auth_state
                SET password_hash = ?,
                    password_salt = ?,
                    session_version = session_version + 1,
                    updated_at = ?
                WHERE id = 1
                """,
                (password_hash, password_salt, now_iso),
            )
            row = conn.execute("SELECT session_version FROM web_auth_state WHERE id = 1").fetchone()
            return int(row["session_version"]) if row is not None else 2

    def revoke_all_sessions(self) -> int:
        """Increment session_version so all existing browser sessions become invalid."""
        now_iso = _to_iso(_utc_now())
        self._ensure_initialized()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE web_auth_state
                SET session_version = session_version + 1,
                    updated_at = ?
                WHERE id = 1
                """,
                (now_iso,),
            )
            row = conn.execute("SELECT session_version FROM web_auth_state WHERE id = 1").fetchone()
            return int(row["session_version"]) if row is not None else 2

    def create_one_time_login(
        self,
        source_channel: str,
        ttl_seconds: int = DEFAULT_ONE_TIME_TTL_SECONDS,
    ) -> tuple[str, str, str]:
        """Create a single-use login token and paired 8-char human-friendly code."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        channel = (source_channel or "unknown").strip().lower() or "unknown"
        now = _utc_now()
        expires_at = _to_iso(now + timedelta(seconds=ttl_seconds))
        created_at = _to_iso(now)
        prune_before = _to_iso(now - timedelta(hours=24))

        token = secrets.token_urlsafe(32)
        code = _generate_human_code()
        token_hash = _sha256_hex(token)
        code_hash = _sha256_hex(_normalize_code(code))

        self._ensure_initialized()
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM web_one_time_tokens WHERE expires_at < ?",
                (prune_before,),
            )
            conn.execute(
                """
                INSERT INTO web_one_time_tokens
                    (token_hash, code_hash, expires_at, consumed_at, created_at, source_channel)
                VALUES (?, ?, ?, NULL, ?, ?)
                """,
                (token_hash, code_hash, expires_at, created_at, channel),
            )
        return token, code, expires_at

    def peek_one_time_token(self, token: str) -> bool:
        """Check whether a URL token is valid, unconsumed, and unexpired WITHOUT consuming it."""
        cleaned = (token or "").strip()
        if not cleaned:
            return False
        token_hash = _sha256_hex(cleaned)
        now = _utc_now()

        self._ensure_initialized()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT expires_at, consumed_at
                FROM web_one_time_tokens
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
        if row is None or row["consumed_at"] is not None:
            return False
        try:
            return _parse_iso(str(row["expires_at"])) > now
        except ValueError:
            return False

    def consume_one_time_token(self, token_or_code: str) -> bool:
        """Atomically consume a one-time login token or human-friendly code (single-use)."""
        cleaned = (token_or_code or "").strip()
        if not cleaned:
            return False
        token_hash = _sha256_hex(cleaned)
        normalized_code = _normalize_code(cleaned)
        code_hash = _sha256_hex(normalized_code) if normalized_code else ""
        now = _utc_now()
        now_iso = _to_iso(now)

        self._ensure_initialized()
        with self._lock, self._connect(isolation_level=None) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT token_hash, expires_at, consumed_at
                    FROM web_one_time_tokens
                    WHERE (token_hash = ? OR (code_hash = ? AND ? != ''))
                      AND consumed_at IS NULL
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (token_hash, code_hash, code_hash),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT;")
                    return False

                try:
                    expires_dt = _parse_iso(str(row["expires_at"]))
                except ValueError:
                    conn.execute("COMMIT;")
                    return False

                if expires_dt <= now:
                    conn.execute("COMMIT;")
                    return False

                cur = conn.execute(
                    """
                    UPDATE web_one_time_tokens
                    SET consumed_at = ?
                    WHERE token_hash = ? AND consumed_at IS NULL
                    """,
                    (now_iso, str(row["token_hash"])),
                )
                conn.execute("COMMIT;")
                return cur.rowcount == 1
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
