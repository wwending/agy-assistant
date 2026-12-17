"""Bounded local persistence for recent QQ message context and article-card links."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class QQMessageRecord:
    """Cached metadata for an inbound or outbound QQ message."""

    message_id: str
    session_key: str
    role: str
    text: str
    article_id: str | None = None
    created_at: str = ""


class QQMessageContextStore:
    """Thread-safe bounded SQLite store (with in-memory fallback) for QQ quoted-reply lookup."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        max_entries: int = 2000,
        max_text_chars: int = 1200,
    ) -> None:
        if max_entries <= 0 or max_text_chars <= 0:
            raise ValueError("QQ message context cache limits must be positive")
        self.db_path = Path(db_path) if db_path is not None else None
        self.max_entries = max_entries
        self.max_text_chars = max_text_chars
        self._lock = threading.RLock()
        self._initialized = False
        self._fallback: OrderedDict[tuple[str, str], QQMessageRecord] = OrderedDict()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        assert self.db_path is not None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_db(self, conn: sqlite3.Connection) -> None:
        if self._initialized:
            return
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS qq_message_history (
                message_id TEXT PRIMARY KEY,
                session_key TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                article_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_qq_message_history_session_created
                ON qq_message_history(session_key, created_at DESC);
            """
        )
        self._initialized = True

    def _record_fallback(self, record: QQMessageRecord) -> None:
        key = (record.session_key, record.message_id)
        self._fallback.pop(key, None)
        self._fallback[key] = record
        while len(self._fallback) > self.max_entries:
            self._fallback.popitem(last=False)

    def record(
        self,
        message_id: str,
        session_key: str,
        role: str,
        text: str,
        *,
        article_id: str | None = None,
    ) -> None:
        clean_id = (message_id or "").strip()
        clean_session = (session_key or "").strip()
        if not clean_id or not clean_session:
            return
        clean_role = (role or "unknown").strip() or "unknown"
        clean_text = (text or "").strip()[: self.max_text_chars]
        clean_article_id = (article_id or "").strip() or None
        record = QQMessageRecord(
            message_id=clean_id,
            session_key=clean_session,
            role=clean_role,
            text=clean_text,
            article_id=clean_article_id,
            created_at=_utc_now_iso(),
        )

        with self._lock:
            if self.db_path is None:
                self._record_fallback(record)
                return
            try:
                with self._connect() as conn:
                    self._ensure_db(conn)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO qq_message_history (
                            message_id, session_key, role, text, article_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record.message_id,
                            record.session_key,
                            record.role,
                            record.text,
                            record.article_id,
                            record.created_at,
                        ),
                    )
                    conn.execute(
                        """
                        DELETE FROM qq_message_history
                        WHERE message_id NOT IN (
                            SELECT message_id FROM qq_message_history
                            ORDER BY created_at DESC, rowid DESC
                            LIMIT ?
                        )
                        """,
                        (self.max_entries,),
                    )
            except (OSError, sqlite3.Error):
                logger.warning("Falling back to in-memory QQ message context cache", exc_info=True)
                self._record_fallback(record)

    def get(self, message_id: str, *, session_key: str) -> QQMessageRecord | None:
        clean_id = (message_id or "").strip()
        clean_session = (session_key or "").strip()
        if not clean_id or not clean_session:
            return None

        with self._lock:
            fallback_hit = self._fallback.get((clean_session, clean_id))
            if self.db_path is None:
                return fallback_hit
            try:
                with self._connect() as conn:
                    self._ensure_db(conn)
                    row = conn.execute(
                        """
                        SELECT message_id, session_key, role, text, article_id, created_at
                        FROM qq_message_history
                        WHERE message_id = ? AND session_key = ?
                        """,
                        (clean_id, clean_session),
                    ).fetchone()
            except (OSError, sqlite3.Error):
                logger.warning(
                    "Failed to query QQ message context cache; checking fallback", exc_info=True
                )
                return fallback_hit

        if row is None:
            return fallback_hit
        return QQMessageRecord(
            message_id=str(row["message_id"]),
            session_key=str(row["session_key"]),
            role=str(row["role"]),
            text=str(row["text"]),
            article_id=str(row["article_id"]) if row["article_id"] else None,
            created_at=str(row["created_at"]),
        )
