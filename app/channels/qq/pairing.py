"""In-memory Pairing Session and Blocked Attempt manager for the QQ Channel (ADR-0010)."""

from __future__ import annotations

import hmac
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

PAIRING_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
PAIRING_CODE_LENGTH = 6
DEFAULT_PAIRING_TTL_SECONDS = 300
MAX_BLOCKED_ATTEMPTS = 20

BlockedKind = Literal["c2c", "group"]

_PAIR_COMMAND_RE = re.compile(r"^/pair\s+(\S+)$", re.IGNORECASE)
_BARE_TOKEN_RE = re.compile(r"^\S+$")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class PairingSession:
    """Single active time-limited QQ C2C Pairing Session."""

    code: str
    created_at: str
    expires_at: str
    share_url: str | None = None
    qr_svg: str | None = None
    can_pair_from_qr: bool = False


@dataclass(frozen=True)
class BlockedAttempt:
    """Redacted summary of an unauthorized inbound attempt (never stores message content)."""

    kind: BlockedKind
    openid: str
    first_seen_at: str
    last_seen_at: str
    count: int


def _extract_pairing_candidate(text: str) -> str | None:
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    pair_match = _PAIR_COMMAND_RE.match(cleaned)
    if pair_match is not None:
        return pair_match.group(1).upper()
    if _BARE_TOKEN_RE.match(cleaned):
        return cleaned.upper()
    return None


class QQPairingManager:
    """Thread-safe in-memory manager for QQ Pairing Sessions and Blocked Attempts."""

    def __init__(
        self,
        *,
        max_blocked_attempts: int = MAX_BLOCKED_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if max_blocked_attempts <= 0:
            raise ValueError("max_blocked_attempts must be positive")
        self._max_blocked_attempts = max_blocked_attempts
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._active_session: PairingSession | None = None
        self._active_expires_mono: float = 0.0
        self._blocked: OrderedDict[tuple[BlockedKind, str], BlockedAttempt] = OrderedDict()

    @staticmethod
    def generate_code() -> str:
        """Generate a 6-character unambiguous uppercase pairing code."""
        return "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))

    def _clear_if_expired_locked(self) -> PairingSession | None:
        if self._active_session is None:
            return None
        if self._clock() >= self._active_expires_mono:
            self._active_session = None
            self._active_expires_mono = 0.0
            return None
        return self._active_session

    def start_session(
        self,
        ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
        share_url: str | None = None,
        qr_svg: str | None = None,
        *,
        code: str | None = None,
        can_pair_from_qr: bool = False,
    ) -> PairingSession:
        """Start a new single-use Pairing Session, replacing any previously active session."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        resolved_code = (code or "").strip().upper() or self.generate_code()
        now_wall = self._wall_clock()
        expires_wall = now_wall + timedelta(seconds=ttl_seconds)
        session = PairingSession(
            code=resolved_code,
            created_at=_to_iso(now_wall),
            expires_at=_to_iso(expires_wall),
            share_url=(share_url or "").strip() or None,
            qr_svg=(qr_svg or "").strip() or None,
            can_pair_from_qr=can_pair_from_qr,
        )
        with self._lock:
            self._active_session = session
            self._active_expires_mono = self._clock() + ttl_seconds
        return session

    def get_active_session(self) -> PairingSession | None:
        """Return the active Pairing Session, auto-clearing if expired."""
        with self._lock:
            return self._clear_if_expired_locked()

    def cancel_session(self) -> None:
        """Cancel any active Pairing Session."""
        with self._lock:
            self._active_session = None
            self._active_expires_mono = 0.0

    def consume_code(self, openid: str, text: str) -> bool:
        """Atomically verify and consume a C2C pairing code (`<code>` or `/pair <code>`)."""
        if not (openid or "").strip():
            return False
        candidate = _extract_pairing_candidate(text)
        if candidate is None:
            return False
        with self._lock:
            session = self._clear_if_expired_locked()
            if session is None:
                return False
            if not candidate.isascii() or not hmac.compare_digest(candidate, session.code):
                return False
            self._active_session = None
            self._active_expires_mono = 0.0
            return True

    def consume_friend_add(self, openid: str, scene_param: str | None) -> bool:
        """Atomically verify and consume a FRIEND_ADD scene_param matching the active code."""
        if not (openid or "").strip() or not scene_param:
            return False
        candidate = scene_param.strip().upper()
        if not candidate:
            return False
        with self._lock:
            session = self._clear_if_expired_locked()
            if session is None:
                return False
            if not candidate.isascii() or not hmac.compare_digest(candidate, session.code):
                return False
            self._active_session = None
            self._active_expires_mono = 0.0
            return True

    def record_blocked_attempt(self, kind: str, openid: str) -> None:
        """Record a redacted blocked attempt in a bounded 20-entry ring buffer."""
        norm_kind = (kind or "").strip().lower()
        norm_openid = (openid or "").strip()
        if norm_kind not in ("c2c", "group") or not norm_openid:
            return
        typed_kind: BlockedKind = "c2c" if norm_kind == "c2c" else "group"
        now_iso = _to_iso(self._wall_clock())
        key = (typed_kind, norm_openid)
        with self._lock:
            existing = self._blocked.get(key)
            if existing is not None:
                self._blocked[key] = BlockedAttempt(
                    kind=typed_kind,
                    openid=norm_openid,
                    first_seen_at=existing.first_seen_at,
                    last_seen_at=now_iso,
                    count=existing.count + 1,
                )
                self._blocked.move_to_end(key)
            else:
                self._blocked[key] = BlockedAttempt(
                    kind=typed_kind,
                    openid=norm_openid,
                    first_seen_at=now_iso,
                    last_seen_at=now_iso,
                    count=1,
                )
                while len(self._blocked) > self._max_blocked_attempts:
                    self._blocked.popitem(last=False)

    def list_blocked_attempts(self) -> list[BlockedAttempt]:
        """Return recorded blocked attempts ordered newest-first."""
        with self._lock:
            return list(reversed(self._blocked.values()))

    def remove_blocked_attempt(self, kind: str, openid: str) -> None:
        """Remove a specific blocked attempt entry if present."""
        norm_kind = (kind or "").strip().lower()
        norm_openid = (openid or "").strip()
        if norm_kind not in ("c2c", "group") or not norm_openid:
            return
        typed_kind: BlockedKind = "c2c" if norm_kind == "c2c" else "group"
        with self._lock:
            self._blocked.pop((typed_kind, norm_openid), None)
