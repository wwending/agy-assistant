"""SQLite FTS5 + transparent local Markdown/image storage for the Knowledge Base."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml

from app.enrichment_diagnostics import sanitize_enrichment_error
from app.models import AccountSummary, Annotation, ArticleDetail, ArticleSummary, EnrichmentResult

_WECHAT_EPHEMERAL_PARAMS = {
    "chksm",
    "scene",
    "mpshare",
    "srcid",
    "sharer_sharetime",
    "sharer_shareid",
    "poc_token",
    "from",
    "isappinstalled",
    "subscene",
    "clicktime",
    "enterid",
    "sessionid",
    "ascene",
    "fasttmpl_type",
    "fasttmpl_fullversion",
    "fasttmpl_flag",
    "exportkey",
    "pass_ticket",
    "wx_header",
    "key",
    "uin",
    "devicetype",
    "version",
    "lang",
    "nettype",
    "abtest_cookie",
    "fontscale",
    "wx_co",
    "rd",
}

_WECHAT_IDENTITY_PARAMS = ("__biz", "mid", "idx", "sn")

_GENERIC_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "spm",
    "from",
    "isappinstalled",
    "ref",
    "igshid",
    "mc_cid",
    "mc_eid",
}


def utc_now_iso() -> str:
    """Return current UTC timestamp as an ISO-8601 string."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def canonicalize_url(url: str) -> str:
    """Canonicalize WeChat Official Account URLs and generic web URLs.

    For `mp.weixin.qq.com`:
    - Normalizes scheme to `https`, strips fragments and ephemeral parameters
      (`chksm`, `scene`, `mpshare`, `srcid`, `sharer_sharetime`, `poc_token`,
      `from`, `isappinstalled`, `utm_*`, etc.).
    - Preserves `/s/<short_id>` cleanly or canonical `(__biz, mid, idx, sn)` on `/s`.
    """
    raw = url.strip()
    parts = urlsplit(raw)
    scheme = (parts.scheme or "https").lower()
    hostname = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{hostname}:{port}"
    else:
        netloc = hostname

    path = parts.path or ""
    query_pairs = parse_qsl(parts.query, keep_blank_values=False)

    if hostname == "mp.weixin.qq.com":
        scheme = "https"
        netloc = "mp.weixin.qq.com"
        stripped_path = path.rstrip("/")
        if stripped_path == "/s":
            param_map = dict(query_pairs)
            kept = [
                (k, param_map[k])
                for k in _WECHAT_IDENTITY_PARAMS
                if k in param_map and param_map[k] != ""
            ]
            if not kept:
                kept = sorted(
                    (k, v)
                    for k, v in query_pairs
                    if k.lower() not in _WECHAT_EPHEMERAL_PARAMS
                    and not k.lower().startswith("utm_")
                )
            return urlunsplit((scheme, netloc, "/s", urlencode(kept), ""))

        if stripped_path.startswith("/s/") and len(stripped_path) > 3:
            kept = [
                (k, v)
                for k, v in query_pairs
                if k.lower() not in _WECHAT_EPHEMERAL_PARAMS and not k.lower().startswith("utm_")
            ]
            # Order known WeChat identity params first if somehow present alongside short path
            kept.sort(
                key=lambda item: (
                    _WECHAT_IDENTITY_PARAMS.index(item[0])
                    if item[0] in _WECHAT_IDENTITY_PARAMS
                    else 99,
                    item[0],
                )
            )
            return urlunsplit((scheme, netloc, stripped_path, urlencode(kept), ""))

        kept = sorted(
            (k, v)
            for k, v in query_pairs
            if k.lower() not in _WECHAT_EPHEMERAL_PARAMS and not k.lower().startswith("utm_")
        )
        return urlunsplit((scheme, netloc, stripped_path or "/", urlencode(kept), ""))

    # Generic web URL canonicalization
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    kept = sorted(
        (k, v)
        for k, v in query_pairs
        if k.lower() not in _GENERIC_TRACKING_PARAMS and not k.lower().startswith("utm_")
    )
    return urlunsplit((scheme, netloc, path, urlencode(kept), ""))


def generate_article_id(canonical_url: str) -> str:
    """Derive a deterministic, filesystem-safe 16-char hex ID from a canonical URL."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]


def _escape_like(token: str) -> str:
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class ArticleStorage:
    """SQLite WAL + FTS5 storage paired with transparent local Markdown files."""

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / "kb.sqlite3"
        self.articles_dir = self.data_dir / "articles"
        self._lock = threading.RLock()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create tables, indexes, and FTS5 trigram virtual table in WAL mode."""
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.articles_dir.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS articles (
                        id TEXT PRIMARY KEY,
                        canonical_url TEXT UNIQUE NOT NULL,
                        original_url TEXT NOT NULL,
                        title TEXT NOT NULL,
                        official_account TEXT NOT NULL,
                        publish_time TEXT,
                        source_type TEXT NOT NULL DEFAULT 'wechat',
                        summary TEXT NOT NULL DEFAULT '',
                        key_takeaways_json TEXT NOT NULL DEFAULT '[]',
                        tags_json TEXT NOT NULL DEFAULT '[]',
                        reuse_contexts_json TEXT NOT NULL DEFAULT '[]',
                        topic TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'unenriched',
                        enrichment_error TEXT,
                        capture_count INTEGER NOT NULL DEFAULT 1,
                        first_captured_at TEXT NOT NULL,
                        last_captured_at TEXT NOT NULL,
                        markdown_content TEXT NOT NULL DEFAULT '',
                        markdown_path TEXT NOT NULL DEFAULT '',
                        image_count INTEGER NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS annotations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        article_id TEXT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                        content TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'telegram',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS capture_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        article_id TEXT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                        source TEXT NOT NULL DEFAULT 'telegram',
                        captured_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS telegram_links (
                        tg_message_id INTEGER PRIMARY KEY,
                        article_id TEXT NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_articles_last_captured
                        ON articles(last_captured_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_articles_account
                        ON articles(official_account);
                    CREATE INDEX IF NOT EXISTS idx_articles_status
                        ON articles(status);
                    CREATE INDEX IF NOT EXISTS idx_annotations_article
                        ON annotations(article_id, created_at);
                    CREATE INDEX IF NOT EXISTS idx_capture_events_article
                        ON capture_events(article_id, captured_at);

                    CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
                        article_id UNINDEXED,
                        title,
                        official_account,
                        summary,
                        tags_text,
                        reuse_text,
                        markdown_content,
                        annotations_text,
                        tokenize='trigram'
                    );
                    """
                )

    def _row_to_summary(
        self, row: sqlite3.Row, annotations_count: int | None = None
    ) -> ArticleSummary:
        count = annotations_count
        if count is None:
            count = int(row["annotations_count"]) if "annotations_count" in row.keys() else 0
        return ArticleSummary(
            id=row["id"],
            canonical_url=row["canonical_url"],
            original_url=row["original_url"],
            title=row["title"],
            official_account=row["official_account"],
            publish_time=row["publish_time"],
            source_type=row["source_type"],
            summary=row["summary"],
            key_takeaways=json.loads(row["key_takeaways_json"] or "[]"),
            tags=json.loads(row["tags_json"] or "[]"),
            reuse_contexts=json.loads(row["reuse_contexts_json"] or "[]"),
            topic=row["topic"],
            status=row["status"],
            capture_count=int(row["capture_count"]),
            first_captured_at=row["first_captured_at"],
            last_captured_at=row["last_captured_at"],
            annotations_count=count,
        )

    def _load_detail(self, conn: sqlite3.Connection, row: sqlite3.Row) -> ArticleDetail:
        article_id = row["id"]
        ann_rows = conn.execute(
            "SELECT id, article_id, content, source, created_at FROM annotations "
            "WHERE article_id = ? ORDER BY created_at ASC, id ASC",
            (article_id,),
        ).fetchall()
        annotations = [
            Annotation(
                id=int(r["id"]),
                article_id=r["article_id"],
                content=r["content"],
                source=r["source"],
                created_at=r["created_at"],
            )
            for r in ann_rows
        ]
        tg_rows = conn.execute(
            "SELECT tg_message_id FROM telegram_links WHERE article_id = ? ORDER BY tg_message_id ASC",
            (article_id,),
        ).fetchall()
        tg_ids = [int(r["tg_message_id"]) for r in tg_rows]

        return ArticleDetail(
            id=row["id"],
            canonical_url=row["canonical_url"],
            original_url=row["original_url"],
            title=row["title"],
            official_account=row["official_account"],
            publish_time=row["publish_time"],
            source_type=row["source_type"],
            summary=row["summary"],
            key_takeaways=json.loads(row["key_takeaways_json"] or "[]"),
            tags=json.loads(row["tags_json"] or "[]"),
            reuse_contexts=json.loads(row["reuse_contexts_json"] or "[]"),
            topic=row["topic"],
            status=row["status"],
            capture_count=int(row["capture_count"]),
            first_captured_at=row["first_captured_at"],
            last_captured_at=row["last_captured_at"],
            annotations_count=len(annotations),
            markdown_content=row["markdown_content"],
            markdown_path=row["markdown_path"],
            image_count=int(row["image_count"]),
            annotations=annotations,
            telegram_message_ids=tg_ids,
            enrichment_error=row["enrichment_error"],
        )

    def _sync_fts(self, conn: sqlite3.Connection, article_id: str) -> None:
        row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
        conn.execute("DELETE FROM articles_fts WHERE article_id = ?", (article_id,))
        if row is None:
            return
        tags = json.loads(row["tags_json"] or "[]")
        reuse_contexts = json.loads(row["reuse_contexts_json"] or "[]")
        ann_rows = conn.execute(
            "SELECT content FROM annotations WHERE article_id = ? ORDER BY id ASC",
            (article_id,),
        ).fetchall()
        annotations_text = "\n".join(r["content"] for r in ann_rows)
        conn.execute(
            """
            INSERT INTO articles_fts (
                article_id, title, official_account, summary,
                tags_text, reuse_text, markdown_content, annotations_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                article_id,
                row["title"],
                row["official_account"],
                row["summary"],
                " ".join(tags),
                " ".join(reuse_contexts),
                row["markdown_content"],
                annotations_text,
            ),
        )

    def write_markdown_file(self, article: ArticleDetail) -> Path:
        """Write YAML frontmatter + immutable original Markdown body to disk.

        Updating frontmatter (enrichment, annotations, capture_count) NEVER alters
        `article.markdown_content`.
        """
        article_dir = self.articles_dir / article.id
        article_dir.mkdir(parents=True, exist_ok=True)
        md_path = article_dir / "article.md"

        frontmatter = {
            "id": article.id,
            "title": article.title,
            "official_account": article.official_account,
            "publish_time": article.publish_time,
            "source_type": article.source_type,
            "canonical_url": article.canonical_url,
            "original_url": article.original_url,
            "status": article.status,
            "capture_count": article.capture_count,
            "first_captured_at": article.first_captured_at,
            "last_captured_at": article.last_captured_at,
            "topic": article.topic,
            "tags": article.tags,
            "summary": article.summary,
            "key_takeaways": article.key_takeaways,
            "reuse_contexts": article.reuse_contexts,
            "image_count": article.image_count,
            "annotations": [
                {
                    "id": ann.id,
                    "source": ann.source,
                    "created_at": ann.created_at,
                    "content": ann.content,
                }
                for ann in article.annotations
            ],
        }
        yaml_header = yaml.safe_dump(
            frontmatter,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        full_text = f"---\n{yaml_header}---\n\n{article.markdown_content}"
        tmp_path = article_dir / "article.md.tmp"
        tmp_path.write_text(full_text, encoding="utf-8")
        os.replace(tmp_path, md_path)
        return md_path

    def get_article(self, article_id: str) -> ArticleDetail | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
            if row is None:
                return None
            return self._load_detail(conn, row)

    def get_article_by_url(self, url: str) -> ArticleDetail | None:
        canonical = canonicalize_url(url)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM articles WHERE canonical_url = ?",
                (canonical,),
            ).fetchone()
            if row is None:
                return None
            return self._load_detail(conn, row)

    def upsert_captured_article(
        self,
        canonical_url: str,
        original_url: str,
        title: str,
        official_account: str,
        markdown_content: str,
        publish_time: str | None = None,
        source_type: str = "wechat",
        image_count: int = 0,
        source: str = "telegram",
        article_id: str | None = None,
        force_refresh: bool = False,
        captured_at: str | None = None,
    ) -> tuple[ArticleDetail, bool]:
        """Insert a newly captured Article or record a Re-capture if already archived.

        Returns `(article_detail, is_recapture)`.
        """
        canonical = canonicalize_url(canonical_url)
        now = captured_at or utc_now_iso()

        with self._lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT * FROM articles WHERE canonical_url = ?",
                    (canonical,),
                ).fetchone()

                if existing is not None:
                    aid = existing["id"]
                    if force_refresh:
                        conn.execute(
                            """
                            UPDATE articles
                            SET original_url = ?,
                                title = ?,
                                official_account = ?,
                                publish_time = COALESCE(?, publish_time),
                                source_type = ?,
                                markdown_content = ?,
                                image_count = ?,
                                capture_count = capture_count + 1,
                                last_captured_at = ?
                            WHERE id = ?
                            """,
                            (
                                original_url,
                                title,
                                official_account,
                                publish_time,
                                source_type,
                                markdown_content,
                                image_count,
                                now,
                                aid,
                            ),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE articles
                            SET capture_count = capture_count + 1,
                                last_captured_at = ?
                            WHERE id = ?
                            """,
                            (now, aid),
                        )
                    conn.execute(
                        "INSERT INTO capture_events (article_id, source, captured_at) VALUES (?, ?, ?)",
                        (aid, source, now),
                    )
                    self._sync_fts(conn, aid)
                    updated_row = conn.execute(
                        "SELECT * FROM articles WHERE id = ?", (aid,)
                    ).fetchone()
                    detail = self._load_detail(conn, updated_row)
                    is_recapture = True
                else:
                    aid = article_id or generate_article_id(canonical)
                    md_path = str(self.articles_dir / aid / "article.md")
                    conn.execute(
                        """
                        INSERT INTO articles (
                            id, canonical_url, original_url, title, official_account,
                            publish_time, source_type, summary, key_takeaways_json,
                            tags_json, reuse_contexts_json, topic, status, enrichment_error,
                            capture_count, first_captured_at, last_captured_at,
                            markdown_content, markdown_path, image_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '[]', '[]', '[]', '', 'unenriched', NULL, 1, ?, ?, ?, ?, ?)
                        """,
                        (
                            aid,
                            canonical,
                            original_url,
                            title,
                            official_account,
                            publish_time,
                            source_type,
                            now,
                            now,
                            markdown_content,
                            md_path,
                            image_count,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO capture_events (article_id, source, captured_at) VALUES (?, ?, ?)",
                        (aid, source, now),
                    )
                    self._sync_fts(conn, aid)
                    inserted_row = conn.execute(
                        "SELECT * FROM articles WHERE id = ?", (aid,)
                    ).fetchone()
                    detail = self._load_detail(conn, inserted_row)
                    is_recapture = False

            self.write_markdown_file(detail)
            return detail, is_recapture

    def record_recapture(
        self,
        article_id: str,
        source: str = "telegram",
        captured_at: str | None = None,
    ) -> ArticleDetail:
        """Record a Re-capture of an existing Article without mutating its body."""
        now = captured_at or utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE articles
                    SET capture_count = capture_count + 1,
                        last_captured_at = ?
                    WHERE id = ?
                    """,
                    (now, article_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(f"Article not found: {article_id}")
                conn.execute(
                    "INSERT INTO capture_events (article_id, source, captured_at) VALUES (?, ?, ?)",
                    (article_id, source, now),
                )
                row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
                detail = self._load_detail(conn, row)
            self.write_markdown_file(detail)
            return detail

    def update_enrichment(
        self,
        article_id: str,
        result: EnrichmentResult | None,
        status: str,
        error: str | None = None,
    ) -> ArticleDetail:
        """Persist Enrichment results (or failure state) and update YAML frontmatter."""
        error = sanitize_enrichment_error(error)
        with self._lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT * FROM articles WHERE id = ?", (article_id,)
                ).fetchone()
                if existing is None:
                    raise KeyError(f"Article not found: {article_id}")

                if result is not None:
                    conn.execute(
                        """
                        UPDATE articles
                        SET summary = ?,
                            key_takeaways_json = ?,
                            tags_json = ?,
                            reuse_contexts_json = ?,
                            topic = ?,
                            status = ?,
                            enrichment_error = ?
                        WHERE id = ?
                        """,
                        (
                            result.summary,
                            json.dumps(result.key_takeaways, ensure_ascii=False),
                            json.dumps(result.tags, ensure_ascii=False),
                            json.dumps(result.reuse_contexts, ensure_ascii=False),
                            result.topic,
                            status,
                            error,
                            article_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE articles
                        SET status = ?,
                            enrichment_error = ?
                        WHERE id = ?
                        """,
                        (status, error, article_id),
                    )
                self._sync_fts(conn, article_id)
                row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
                detail = self._load_detail(conn, row)
            self.write_markdown_file(detail)
            return detail

    def update_metadata(
        self,
        article_id: str,
        summary: str | None = None,
        key_takeaways: list[str] | None = None,
        tags: list[str] | None = None,
        reuse_contexts: list[str] | None = None,
        topic: str | None = None,
    ) -> ArticleDetail:
        """Partially update Enrichment metadata (e.g. from MCP or Web UI) without touching body."""
        with self._lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT * FROM articles WHERE id = ?", (article_id,)
                ).fetchone()
                if existing is None:
                    raise KeyError(f"Article not found: {article_id}")

                updates: list[str] = []
                params: list[object] = []

                if summary is not None:
                    updates.append("summary = ?")
                    params.append(summary)
                if key_takeaways is not None:
                    updates.append("key_takeaways_json = ?")
                    params.append(json.dumps(key_takeaways, ensure_ascii=False))
                if tags is not None:
                    updates.append("tags_json = ?")
                    params.append(json.dumps(tags, ensure_ascii=False))
                if reuse_contexts is not None:
                    updates.append("reuse_contexts_json = ?")
                    params.append(json.dumps(reuse_contexts, ensure_ascii=False))
                if topic is not None:
                    updates.append("topic = ?")
                    params.append(topic)

                if updates:
                    if existing["status"] in ("unenriched", "failed", "enriching"):
                        updates.append("status = 'enriched'")
                        updates.append("enrichment_error = NULL")
                    params.append(article_id)
                    conn.execute(
                        f"UPDATE articles SET {', '.join(updates)} WHERE id = ?",
                        params,
                    )
                    self._sync_fts(conn, article_id)

                row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
                detail = self._load_detail(conn, row)
            self.write_markdown_file(detail)
            return detail

    def add_annotation(
        self,
        article_id: str,
        content: str,
        source: str = "telegram",
    ) -> Annotation:
        """Attach a new Annotation to an Article and sync FTS5 + Markdown frontmatter."""
        now = utc_now_iso()
        text = content.strip()
        with self._lock:
            with self._connect() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM articles WHERE id = ?", (article_id,)
                ).fetchone()
                if exists is None:
                    raise KeyError(f"Article not found: {article_id}")

                cur = conn.execute(
                    """
                    INSERT INTO annotations (article_id, content, source, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (article_id, text, source, now),
                )
                ann_id = cur.lastrowid
                assert ann_id is not None  # A successful INSERT into this rowid table sets it.
                self._sync_fts(conn, article_id)
                row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
                detail = self._load_detail(conn, row)
            self.write_markdown_file(detail)
            return Annotation(
                id=ann_id,
                article_id=article_id,
                content=text,
                source=source,
                created_at=now,
            )

    def link_telegram_message(self, tg_message_id: int, article_id: str) -> None:
        """Associate a Telegram message ID (user or bot message) with an Article."""
        now = utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO telegram_links (tg_message_id, article_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (int(tg_message_id), article_id, now),
                )

    def get_article_id_by_telegram_message(self, tg_message_id: int) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT article_id FROM telegram_links WHERE tg_message_id = ?",
                (int(tg_message_id),),
            ).fetchone()
            return str(row["article_id"]) if row is not None else None

    def get_latest_captured_article(
        self, within_minutes: int | None = None
    ) -> ArticleDetail | None:
        """Return the most recently captured Article, optionally bounded by a time window."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM articles ORDER BY last_captured_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            if within_minutes is not None:
                last_dt = datetime.fromisoformat(row["last_captured_at"])
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=UTC)
                cutoff = datetime.now(UTC) - timedelta(minutes=within_minutes)
                if last_dt < cutoff:
                    return None
            return self._load_detail(conn, row)

    def list_official_accounts(self) -> list[AccountSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    official_account AS name,
                    COUNT(*) AS article_count,
                    SUM(capture_count) AS total_captures,
                    MAX(last_captured_at) AS latest_captured_at
                FROM articles
                GROUP BY official_account
                ORDER BY article_count DESC, total_captures DESC, latest_captured_at DESC
                """
            ).fetchall()
            return [
                AccountSummary(
                    name=row["name"],
                    article_count=int(row["article_count"]),
                    total_captures=int(row["total_captures"]),
                    latest_captured_at=row["latest_captured_at"],
                )
                for row in rows
            ]

    def list_tags_with_counts(self) -> list[tuple[str, int]]:
        """Return `(tag, count)` pairs sorted by frequency desc, then name asc."""
        counter: Counter[str] = Counter()
        with self._connect() as conn:
            rows = conn.execute("SELECT tags_json FROM articles").fetchall()
            for row in rows:
                for tag in json.loads(row["tags_json"] or "[]"):
                    cleaned = str(tag).strip()
                    if cleaned:
                        counter[cleaned] += 1
        return sorted(counter.items(), key=lambda item: (-item[1], item[0]))

    def list_all_tags(self) -> list[str]:
        return [tag for tag, _ in self.list_tags_with_counts()]

    def list_articles(
        self,
        query: str | None = None,
        account: str | None = None,
        tag: str | None = None,
        status: str | None = None,
        sort: str = "recent",
        limit: int = 20,
        offset: int = 0,
        min_captures: int | None = None,
    ) -> list[ArticleSummary]:
        """Search and list Articles with FTS5 trigram + short-query LIKE fallback."""
        base_clauses: list[str] = []
        base_params: list[object] = []

        if account:
            base_clauses.append("a.official_account = ?")
            base_params.append(account)
        if tag:
            base_clauses.append(
                "EXISTS (SELECT 1 FROM json_each(a.tags_json) WHERE json_each.value = ?)"
            )
            base_params.append(tag)
        if status:
            base_clauses.append("a.status = ?")
            base_params.append(status)
        if min_captures is not None:
            base_clauses.append("a.capture_count >= ?")
            base_params.append(int(min_captures))

        order_by = (
            "a.capture_count DESC, a.last_captured_at DESC"
            if sort == "resonance"
            else "a.last_captured_at DESC, a.first_captured_at DESC"
        )

        tokens = [t for t in (query or "").strip().split() if t]

        def _run_query(
            extra_clauses: list[str], extra_params: list[object]
        ) -> list[ArticleSummary]:
            where_parts = base_clauses + extra_clauses
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            sql = f"""
                SELECT
                    a.*,
                    (SELECT COUNT(*) FROM annotations an WHERE an.article_id = a.id) AS annotations_count
                FROM articles a
                {where_sql}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
            """
            params = [*base_params, *extra_params, int(limit), int(offset)]
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_summary(r) for r in rows]

        if not tokens:
            return _run_query([], [])

        # FTS5 trigram requires every token to be at least 3 characters.
        use_fts = all(len(tok) >= 3 for tok in tokens)
        if use_fts:
            fts_expr = " AND ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)
            try:
                return _run_query(
                    ["a.id IN (SELECT article_id FROM articles_fts WHERE articles_fts MATCH ?)"],
                    [fts_expr],
                )
            except sqlite3.OperationalError:
                pass

        # Safe SQL LIKE fallback for 1-2 char Chinese/English queries or punctuation
        like_clauses: list[str] = []
        like_params: list[object] = []
        for tok in tokens:
            pattern = f"%{_escape_like(tok)}%"
            like_clauses.append(
                "("
                "a.title LIKE ? ESCAPE '\\' OR "
                "a.official_account LIKE ? ESCAPE '\\' OR "
                "a.summary LIKE ? ESCAPE '\\' OR "
                "a.tags_json LIKE ? ESCAPE '\\' OR "
                "a.reuse_contexts_json LIKE ? ESCAPE '\\' OR "
                "a.topic LIKE ? ESCAPE '\\' OR "
                "a.markdown_content LIKE ? ESCAPE '\\' OR "
                "EXISTS (SELECT 1 FROM annotations an WHERE an.article_id = a.id AND an.content LIKE ? ESCAPE '\\')"
                ")"
            )
            like_params.extend([pattern] * 8)

        return _run_query(like_clauses, like_params)

    def list_unenriched(self, limit: int = 20) -> list[ArticleSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    a.*,
                    (SELECT COUNT(*) FROM annotations an WHERE an.article_id = a.id) AS annotations_count
                FROM articles a
                WHERE a.status IN ('unenriched', 'failed')
                ORDER BY a.last_captured_at DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [self._row_to_summary(r) for r in rows]

    def delete_article(self, article_id: str) -> bool:
        """Delete an Article from SQLite, FTS5, and its local Markdown/images directory."""
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM articles WHERE id = ?", (article_id,))
                if cur.rowcount == 0:
                    return False
                conn.execute("DELETE FROM articles_fts WHERE article_id = ?", (article_id,))

            article_dir = self.articles_dir / article_id
            if article_dir.exists():
                shutil.rmtree(article_dir, ignore_errors=True)
            return True
