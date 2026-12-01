"""SQLite + local Markdown archive storage and formatting helpers for Daily Briefings (ADR-0011)."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.channels.base import (
    markdown_to_plain_text,
    sanitize_outbound_urls,
    split_message_chunks,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*#*\s*$", re.MULTILINE)
_TEASER_MAX_LEN = 1200


def utc_now_iso(now_utc: datetime | None = None) -> str:
    ref = datetime.now(UTC) if now_utc is None else now_utc.astimezone(UTC)
    return ref.isoformat(timespec="seconds")


def shanghai_today_str(now_utc: datetime | None = None) -> str:
    """Return today's calendar date (`YYYY-MM-DD`) in Asia/Shanghai (`UTC+8`)."""
    ref = datetime.now(UTC) if now_utc is None else now_utc
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    return ref.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")


def validate_briefing_date(raw: str) -> str:
    """Validate and return a canonical `YYYY-MM-DD` briefing date string."""
    cleaned = (raw or "").strip()
    if not _DATE_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid briefing date (expected YYYY-MM-DD): {raw!r}")
    try:
        datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid calendar date: {raw!r}") from exc
    return cleaned


def estimate_reading_minutes(body_markdown: str) -> int:
    """Estimate reading duration in minutes (~480 non-whitespace chars/min for Chinese tech prose)."""
    compact_len = len(re.sub(r"\s+", "", body_markdown or ""))
    if compact_len <= 0:
        return 1
    return max(1, int(math.ceil(compact_len / 480.0)))


def extract_markdown_toc(body_markdown: str) -> list[dict[str, Any]]:
    """Extract H2/H3 section headings from Markdown for Web UI reading navigation."""
    items: list[dict[str, Any]] = []
    for idx, match in enumerate(_HEADING_RE.finditer(body_markdown or ""), start=1):
        level = len(match.group(1))
        title = match.group(2).strip()
        if title:
            items.append({"id": f"sec-{idx}", "level": level, "title": title})
    return items


def build_safe_teaser(
    text: str,
    *,
    date: str,
    title: str = "",
    max_len: int = _TEASER_MAX_LEN,
) -> str:
    """Ensure a Daily Briefing teaser fits comfortably within a single QQ proactive message."""
    limit = max(200, int(max_len))
    cleaned = (text or "").strip()
    footer = f"\n\n回复 /brief 查看完整版（{date}）"

    if not cleaned:
        header = title.strip() or f"每日晨间简报｜{date}"
        cleaned = f"☀️ {header}\n今日深度简报已归档就绪。"

    has_brief_hint = "/brief" in cleaned
    suffix = "" if has_brief_hint else footer

    if len(cleaned) + len(suffix) <= limit:
        return f"{cleaned}{suffix}"

    budget = max(80, limit - len(suffix) - 2)
    cut = cleaned[:budget]
    # Prefer breaking on a paragraph or line boundary when possible.
    for sep in ("\n\n", "\n", "。", "；", " "):
        idx = cut.rfind(sep)
        if idx >= budget // 2:
            cut = cut[: idx + (len(sep) if sep in {"。", "；"} else 0)]
            break
    cut = cut.rstrip()
    return f"{cut}…{suffix}"


def paginate_briefing_for_channel(
    body_markdown: str,
    *,
    date: str,
    title: str,
    max_chunk_len: int = 1800,
    max_chunks_per_page: int = 4,
    allow_plain_urls: bool = False,
    supports_markdown: bool = False,
    page: int = 1,
) -> tuple[list[str], int, int]:
    """Format and paginate a Daily Briefing into channel-safe reply chunks.

    Returns `(chunks_for_page, resolved_page, total_pages)` where every page has
    at most `max_chunks_per_page` chunks (protecting QQ's 4-reply passive limit).
    """
    header = f"# {title}\n\n" if title and not body_markdown.lstrip().startswith("#") else ""
    raw = f"{header}{body_markdown.strip()}"
    if not allow_plain_urls:
        raw = sanitize_outbound_urls(raw)
    if not supports_markdown:
        raw = markdown_to_plain_text(raw)

    # Reserve a small margin on each chunk so pagination footers never overflow max_chunk_len.
    effective_chunk_len = max(200, max_chunk_len - 80)
    all_chunks = split_message_chunks(raw, effective_chunk_len)
    if not all_chunks:
        all_chunks = [title or f"每日晨间简报｜{date}"]

    per_page = max(1, int(max_chunks_per_page))
    pages = [all_chunks[i : i + per_page] for i in range(0, len(all_chunks), per_page)]
    total_pages = len(pages)
    resolved_page = max(1, min(page, total_pages))
    selected = list(pages[resolved_page - 1])

    if total_pages > 1:
        if resolved_page < total_pages:
            hint = f"\n\n—— 第 {resolved_page}/{total_pages} 页，回复 /brief {date} p{resolved_page + 1} 继续阅读 ——"
        else:
            hint = f"\n\n—— 第 {resolved_page}/{total_pages} 页（完） ——"
        if len(selected[-1]) + len(hint) <= max_chunk_len:
            selected[-1] = selected[-1] + hint
        else:
            selected[-1] = selected[-1][: max(1, max_chunk_len - len(hint) - 1)] + "…" + hint

    return selected, resolved_page, total_pages


class DailyBriefingSummary(BaseModel):
    """Metadata summary of one archived Daily Briefing edition."""

    date: str
    title: str
    teaser: str
    knowledge_topic: str = ""
    topics: list[str] = Field(default_factory=list)
    char_count: int = 0
    reading_minutes: int = 1
    model: str = ""
    created_at: str
    updated_at: str


class DailyBriefingDetail(DailyBriefingSummary):
    """Full archived Daily Briefing edition including its Markdown body."""

    body_markdown: str
    markdown_path: str


def _escape_like(token: str) -> str:
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class BriefingStore:
    """SQLite-indexed, local-Markdown-backed archive for Daily Briefings."""

    def __init__(self, db_path: Path, briefings_dir: Path) -> None:
        self.db_path = db_path
        self.briefings_dir = briefings_dir
        self._lock = threading.RLock()
        self._initialized = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Initialize the `daily_briefings` table and ensure `briefings_dir` exists."""
        with self._lock:
            self.briefings_dir.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_briefings (
                        date TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        teaser TEXT NOT NULL,
                        knowledge_topic TEXT NOT NULL DEFAULT '',
                        topics_json TEXT NOT NULL DEFAULT '[]',
                        body_markdown TEXT NOT NULL,
                        markdown_path TEXT NOT NULL,
                        char_count INTEGER NOT NULL DEFAULT 0,
                        reading_minutes INTEGER NOT NULL DEFAULT 1,
                        model TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_daily_briefings_date_desc
                    ON daily_briefings(date DESC);
                    """
                )
            self._initialized = True

    def _ensure_db(self) -> None:
        if not self._initialized:
            self.init_db()

    @staticmethod
    def _parse_topics(raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        return [str(item).strip() for item in data if str(item).strip()]

    @classmethod
    def _row_to_summary(cls, row: sqlite3.Row) -> DailyBriefingSummary:
        return DailyBriefingSummary(
            date=str(row["date"]),
            title=str(row["title"]),
            teaser=str(row["teaser"]),
            knowledge_topic=str(row["knowledge_topic"] or ""),
            topics=cls._parse_topics(row["topics_json"]),
            char_count=int(row["char_count"] or 0),
            reading_minutes=int(row["reading_minutes"] or 1),
            model=str(row["model"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @classmethod
    def _row_to_detail(cls, row: sqlite3.Row) -> DailyBriefingDetail:
        summary = cls._row_to_summary(row)
        return DailyBriefingDetail(
            **summary.model_dump(),
            body_markdown=str(row["body_markdown"]),
            markdown_path=str(row["markdown_path"]),
        )

    def _write_markdown_file(
        self,
        *,
        date: str,
        title: str,
        teaser: str,
        knowledge_topic: str,
        topics: list[str],
        body_markdown: str,
        char_count: int,
        reading_minutes: int,
        model: str,
        created_at: str,
        updated_at: str,
    ) -> Path:
        self.briefings_dir.mkdir(parents=True, exist_ok=True)
        md_path = self.briefings_dir / f"{date}.md"
        frontmatter: dict[str, Any] = {
            "date": date,
            "title": title,
            "knowledge_topic": knowledge_topic,
            "topics": topics,
            "char_count": char_count,
            "reading_minutes": reading_minutes,
            "model": model,
            "created_at": created_at,
            "updated_at": updated_at,
            "teaser": teaser,
        }
        yaml_text = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).strip()
        content = f"---\n{yaml_text}\n---\n\n{body_markdown.strip()}\n"
        tmp_path = md_path.with_suffix(".md.tmp")
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, md_path)
        return md_path

    def has_briefing(self, date: str) -> bool:
        """Return True if an archived Daily Briefing exists for `date` (`YYYY-MM-DD`)."""
        canonical_date = validate_briefing_date(date)
        self._ensure_db()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM daily_briefings WHERE date = ?",
                    (canonical_date,),
                ).fetchone()
        return row is not None

    def get_briefing(self, date: str) -> DailyBriefingDetail | None:
        """Fetch a single Daily Briefing by date (`YYYY-MM-DD`), or None if absent."""
        canonical_date = validate_briefing_date(date)
        self._ensure_db()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM daily_briefings WHERE date = ?",
                    (canonical_date,),
                ).fetchone()
        return self._row_to_detail(row) if row is not None else None

    def get_latest_briefing(self) -> DailyBriefingDetail | None:
        """Return the most recent archived Daily Briefing, or None if archive is empty."""
        self._ensure_db()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM daily_briefings ORDER BY date DESC LIMIT 1"
                ).fetchone()
        return self._row_to_detail(row) if row is not None else None

    def get_adjacent_dates(self, date: str) -> tuple[str | None, str | None]:
        """Return `(previous_older_date, next_newer_date)` around `date`."""
        canonical_date = validate_briefing_date(date)
        self._ensure_db()
        with self._lock:
            with self._connect() as conn:
                prev_row = conn.execute(
                    "SELECT date FROM daily_briefings WHERE date < ? ORDER BY date DESC LIMIT 1",
                    (canonical_date,),
                ).fetchone()
                next_row = conn.execute(
                    "SELECT date FROM daily_briefings WHERE date > ? ORDER BY date ASC LIMIT 1",
                    (canonical_date,),
                ).fetchone()
        return (
            str(prev_row["date"]) if prev_row is not None else None,
            str(next_row["date"]) if next_row is not None else None,
        )

    def count_briefings(self) -> int:
        """Return the total number of archived Daily Briefings."""
        self._ensure_db()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM daily_briefings").fetchone()
        return int(row["cnt"]) if row is not None else 0

    def list_briefings(
        self,
        *,
        limit: int = 30,
        query: str | None = None,
    ) -> list[DailyBriefingSummary]:
        """List archived Daily Briefings newest-first, optionally filtered by keyword."""
        self._ensure_db()
        safe_limit = max(1, min(int(limit), 200))
        cleaned_query = (query or "").strip()

        with self._lock:
            with self._connect() as conn:
                if not cleaned_query:
                    rows = conn.execute(
                        """
                        SELECT date, title, teaser, knowledge_topic, topics_json,
                               char_count, reading_minutes, model, created_at, updated_at
                        FROM daily_briefings
                        ORDER BY date DESC
                        LIMIT ?
                        """,
                        (safe_limit,),
                    ).fetchall()
                else:
                    like = f"%{_escape_like(cleaned_query)}%"
                    rows = conn.execute(
                        """
                        SELECT date, title, teaser, knowledge_topic, topics_json,
                               char_count, reading_minutes, model, created_at, updated_at
                        FROM daily_briefings
                        WHERE date LIKE ? ESCAPE '\\'
                           OR title LIKE ? ESCAPE '\\'
                           OR teaser LIKE ? ESCAPE '\\'
                           OR knowledge_topic LIKE ? ESCAPE '\\'
                           OR topics_json LIKE ? ESCAPE '\\'
                           OR body_markdown LIKE ? ESCAPE '\\'
                        ORDER BY date DESC
                        LIMIT ?
                        """,
                        (like, like, like, like, like, like, safe_limit),
                    ).fetchall()
        return [self._row_to_summary(row) for row in rows]

    def save_briefing(
        self,
        *,
        date: str,
        title: str,
        teaser: str,
        body_markdown: str,
        knowledge_topic: str = "",
        topics: list[str] | None = None,
        model: str = "",
        overwrite: bool = False,
    ) -> tuple[DailyBriefingDetail, bool]:
        """Persist a Daily Briefing edition to SQLite and `data/briefings/YYYY-MM-DD.md`.

        By default (`overwrite=False`), strictly enforces one edition per calendar day
        (ADR-0011): if an edition already exists for `date`, returns `(existing, False)`
        without modifying disk or SQLite.
        """
        canonical_date = validate_briefing_date(date)
        cleaned_body = (body_markdown or "").strip()
        if not cleaned_body:
            raise ValueError("Daily Briefing body_markdown must not be empty")

        cleaned_title = (title or "").strip() or f"每日晨间简报｜{canonical_date}"
        cleaned_teaser = build_safe_teaser(
            teaser or cleaned_body,
            date=canonical_date,
            title=cleaned_title,
        )
        cleaned_topic = (knowledge_topic or "").strip()
        cleaned_topics: list[str] = []
        seen_topics: set[str] = set()
        for item in topics or []:
            token = str(item).strip()
            if token and token.lower() not in seen_topics:
                seen_topics.add(token.lower())
                cleaned_topics.append(token)
        cleaned_model = (model or "").strip()

        self._ensure_db()
        with self._lock:
            existing = self.get_briefing(canonical_date)
            if existing is not None and not overwrite:
                return existing, False

            now_iso = utc_now_iso()
            created_at = existing.created_at if existing is not None else now_iso
            char_count = len(re.sub(r"\s+", "", cleaned_body))
            reading_minutes = estimate_reading_minutes(cleaned_body)

            md_path = self._write_markdown_file(
                date=canonical_date,
                title=cleaned_title,
                teaser=cleaned_teaser,
                knowledge_topic=cleaned_topic,
                topics=cleaned_topics,
                body_markdown=cleaned_body,
                char_count=char_count,
                reading_minutes=reading_minutes,
                model=cleaned_model,
                created_at=created_at,
                updated_at=now_iso,
            )

            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO daily_briefings (
                        date, title, teaser, knowledge_topic, topics_json,
                        body_markdown, markdown_path, char_count, reading_minutes,
                        model, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(date) DO UPDATE SET
                        title = excluded.title,
                        teaser = excluded.teaser,
                        knowledge_topic = excluded.knowledge_topic,
                        topics_json = excluded.topics_json,
                        body_markdown = excluded.body_markdown,
                        markdown_path = excluded.markdown_path,
                        char_count = excluded.char_count,
                        reading_minutes = excluded.reading_minutes,
                        model = excluded.model,
                        updated_at = excluded.updated_at
                    """,
                    (
                        canonical_date,
                        cleaned_title,
                        cleaned_teaser,
                        cleaned_topic,
                        json.dumps(cleaned_topics, ensure_ascii=False),
                        cleaned_body,
                        str(md_path),
                        char_count,
                        reading_minutes,
                        cleaned_model,
                        created_at,
                        now_iso,
                    ),
                )

            saved = self.get_briefing(canonical_date)
            assert saved is not None
            return saved, True
