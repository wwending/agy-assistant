"""Core orchestration service for Capture, Re-capture, Enrichment, and Annotations."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.backends import EnrichmentBackend, EnrichmentDisabledError, is_backend_enabled
from app.config import Settings
from app.enricher import CodexEnricher, EnrichmentError
from app.enrichment_diagnostics import ENRICHMENT_FAILED, sanitize_enrichment_error
from app.models import Annotation, ArticleDetail, CaptureResult
from app.scraper import ArticleScraper
from app.storage import ArticleStorage, canonicalize_url, generate_article_id

logger = logging.getLogger(__name__)

OnEnrichedCallback = Callable[[ArticleDetail], Awaitable[None]]


class ArticleService:
    """Coordinates scraping, storage, serialized Enrichment worker, and Annotation binding."""

    def __init__(
        self,
        settings: Settings,
        storage: ArticleStorage,
        scraper: ArticleScraper,
        enricher: EnrichmentBackend | CodexEnricher,
        on_enriched: OnEnrichedCallback | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.scraper = scraper
        self.enricher = enricher
        self._callbacks: list[OnEnrichedCallback] = []
        if on_enriched is not None:
            self._callbacks.append(on_enriched)

        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._queued_ids: set[str] = set()
        self._worker_task: asyncio.Task[None] | None = None

    @property
    def on_enriched(self) -> OnEnrichedCallback | None:
        return self._callbacks[0] if self._callbacks else None

    @on_enriched.setter
    def on_enriched(self, callback: OnEnrichedCallback | None) -> None:
        self._callbacks = [callback] if callback is not None else []

    def add_on_enriched_callback(self, callback: OnEnrichedCallback) -> None:
        """Register an async listener invoked whenever an Article finishes Enrichment."""
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    @property
    def enrichment_enabled(self) -> bool:
        """Return True when the configured enrichment backend is enabled."""
        return is_backend_enabled(self.enricher)

    @property
    def worker_running(self) -> bool:
        return self._worker_task is not None and not self._worker_task.done()

    def start_worker(self) -> None:
        """Initialize the database and launch the serialized background Enrichment worker."""
        self.storage.init_db()
        if self.worker_running:
            return
        self._worker_task = asyncio.create_task(
            self._enrichment_worker(),
            name="article-enrichment-worker",
        )

    async def stop_worker(self) -> None:
        """Gracefully stop the background Enrichment worker."""
        task = self._worker_task
        self._worker_task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _enqueue_enrichment(self, article_id: str) -> None:
        if article_id in self._queued_ids:
            return
        self._queued_ids.add(article_id)
        self._queue.put_nowait(article_id)

    async def _enrichment_worker(self) -> None:
        """Process Enrichment jobs strictly one at a time to protect VPS memory."""
        logger.info("Background Enrichment worker started.")
        while True:
            article_id = await self._queue.get()
            try:
                self._queued_ids.discard(article_id)
                await self.enrich_article_now(article_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "Unexpected error in Enrichment worker for %s: %s", article_id, exc
                )
            finally:
                self._queue.task_done()

    async def _notify_enriched(self, article: ArticleDetail) -> None:
        for cb in list(self._callbacks):
            try:
                await cb(article)
            except Exception as exc:
                logger.warning("on_enriched callback failed for article %s: %s", article.id, exc)

    async def enrich_article_now(self, article_id: str) -> ArticleDetail:
        """Run AI Enrichment immediately for `article_id`.

        On failure, leaves the Article safely persisted in `unenriched` status with
        `enrichment_error` recorded (ADR-0002). When the Enrichment backend is disabled,
        skips cleanly without mutating the Article into a failed state.
        """
        article = self.storage.get_article(article_id)
        if article is None:
            raise KeyError(f"Article not found: {article_id}")

        if not self.enrichment_enabled:
            logger.info(
                "Skipping enrichment for article %s: AI enrichment backend is disabled.",
                article_id,
            )
            return article

        self.storage.update_enrichment(article_id, None, status="enriching", error=None)
        try:
            existing_tags = self.storage.list_all_tags()
            result = await self.enricher.enrich(article, existing_tags=existing_tags)
            updated = self.storage.update_enrichment(
                article_id,
                result,
                status="enriched",
                error=None,
            )
        except EnrichmentDisabledError:
            logger.info(
                "Skipping enrichment for article %s: AI enrichment backend reported disabled.",
                article_id,
            )
            return self.storage.update_enrichment(
                article_id,
                None,
                status="unenriched",
                error=None,
            )
        except Exception as exc:
            stage, error_type, error = "service", type(exc).__name__, ENRICHMENT_FAILED
            if isinstance(exc, EnrichmentError):
                stage = exc.stage
                error_type = exc.error_type
                error = sanitize_enrichment_error(str(exc)) or ENRICHMENT_FAILED
            logger.warning(
                "Enrichment failed for article %s [stage=%s, type=%s]: %s",
                article_id,
                stage,
                error_type,
                error,
            )
            updated = self.storage.update_enrichment(
                article_id,
                None,
                status="unenriched",
                error=error,
            )

        await self._notify_enriched(updated)
        return updated

    async def capture_url(
        self,
        url: str,
        source: str = "telegram",
        force_refresh: bool = False,
    ) -> CaptureResult:
        """Capture a new Article or record a Re-capture for an already-archived Article."""
        canonical = canonicalize_url(url)
        existing = self.storage.get_article_by_url(canonical)

        if existing is not None and not force_refresh:
            updated = self.storage.record_recapture(existing.id, source=source)
            enrichment_queued = False
            if updated.status != "enriched" and self.enrichment_enabled:
                self._enqueue_enrichment(updated.id)
                enrichment_queued = True
            return CaptureResult(
                article=updated,
                is_recapture=True,
                enrichment_queued=enrichment_queued,
            )

        article_id = existing.id if existing is not None else generate_article_id(canonical)
        scraped = await self.scraper.fetch_article(url, article_id=article_id)
        article, is_recapture = self.storage.upsert_captured_article(
            canonical_url=scraped.canonical_url,
            original_url=scraped.original_url,
            title=scraped.title,
            official_account=scraped.official_account,
            markdown_content=scraped.markdown_content,
            publish_time=scraped.publish_time,
            source_type=scraped.source_type,
            image_count=scraped.image_count,
            source=source,
            article_id=article_id,
            force_refresh=force_refresh,
        )
        enrichment_queued = False
        if self.enrichment_enabled:
            self._enqueue_enrichment(article.id)
            enrichment_queued = True
        return CaptureResult(
            article=article,
            is_recapture=is_recapture,
            enrichment_queued=enrichment_queued,
        )

    async def reenrich_article(
        self,
        article_id: str,
        run_immediately: bool = False,
    ) -> ArticleDetail:
        """Queue an Article for Enrichment (or run immediately if worker is not running)."""
        article = self.storage.get_article(article_id)
        if article is None:
            raise KeyError(f"Article not found: {article_id}")

        if not self.enrichment_enabled:
            logger.info(
                "Skipping re-enrichment for article %s: AI enrichment backend is disabled.",
                article_id,
            )
            return article

        if run_immediately or not self.worker_running:
            return await self.enrich_article_now(article_id)

        self._enqueue_enrichment(article_id)
        return article

    def add_annotation_by_reply_or_window(
        self,
        content: str,
        reply_to_tg_msg_id: int | None = None,
        source: str = "telegram",
    ) -> tuple[ArticleDetail | None, Annotation | None]:
        """Bind a personal Annotation via Telegram reply target or recent Capture window.

        Priority:
        1. If `reply_to_tg_msg_id` is provided, resolve exact linked Article via
           `telegram_links` (works for historical Articles even after newer Captures).
        2. Otherwise, bind to the latest captured Article within
           `settings.annotation_window_minutes`.
        3. If neither matches, return `(None, None)`.
        """
        cleaned = content.strip()
        if not cleaned:
            return None, None

        target_article_id: str | None = None
        if reply_to_tg_msg_id is not None:
            target_article_id = self.storage.get_article_id_by_telegram_message(reply_to_tg_msg_id)
            if target_article_id is None:
                return None, None
        else:
            latest = self.storage.get_latest_captured_article(
                within_minutes=self.settings.annotation_window_minutes
            )
            if latest is None:
                return None, None
            target_article_id = latest.id

        annotation = self.storage.add_annotation(
            article_id=target_article_id,
            content=cleaned,
            source=source,
        )
        updated_article = self.storage.get_article(target_article_id)
        return updated_article, annotation
