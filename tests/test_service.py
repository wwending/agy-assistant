from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.config import Settings
from app.enricher import CodexEnricher
from app.models import ArticleDetail
from app.scraper import ArticleScraper, ScrapedArticle
from app.service import ArticleService
from app.storage import ArticleStorage, canonicalize_url


class FakeScraper(ArticleScraper):
    def __init__(self, data_dir: Path) -> None:
        super().__init__(data_dir)
        self.fetch_calls: list[str] = []

    async def fetch_article(self, url: str, article_id: str) -> ScrapedArticle:
        self.fetch_calls.append(url)
        canonical = canonicalize_url(url)
        slug = canonical.rsplit("/", 1)[-1]
        return ScrapedArticle(
            title=f"文章标题-{slug}",
            official_account="深度技术社",
            publish_time="2026-04-01T09:00:00+08:00",
            source_type="wechat",
            markdown_content=f"# {slug}\n\n完整正文内容 {slug}。",
            image_count=1,
            canonical_url=canonical,
            original_url=url,
        )


async def test_capture_enrichment_worker_and_recapture_resonance(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, annotation_window_minutes=10)
    storage = ArticleStorage(data_dir)
    storage.init_db()
    scraper = FakeScraper(data_dir)

    enriched_events: list[ArticleDetail] = []
    done_event = asyncio.Event()

    async def mock_runner(prompt: str) -> dict:
        return {
            "summary": "自动化整理摘要",
            "key_takeaways": ["要点一", "要点二"],
            "tags": ["架构", "实践"],
            "reuse_contexts": ["技术分享参考"],
            "topic": "系统架构",
        }

    async def on_enriched(article: ArticleDetail) -> None:
        enriched_events.append(article)
        done_event.set()

    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=scraper,
        enricher=CodexEnricher(settings, runner=mock_runner),
        on_enriched=on_enriched,
    )
    service.start_worker()
    try:
        res1 = await service.capture_url(
            "https://mp.weixin.qq.com/s/Resonance01?chksm=aaa&scene=126",
            source="telegram",
        )
        assert res1.is_recapture is False
        assert res1.enrichment_queued is True
        assert res1.article.capture_count == 1
        assert len(scraper.fetch_calls) == 1

        await asyncio.wait_for(done_event.wait(), timeout=5.0)
        assert len(enriched_events) == 1
        assert enriched_events[0].status == "enriched"
        assert enriched_events[0].summary == "自动化整理摘要"

        # Re-capture with different WeChat ephemeral params: no re-scrape, count increments
        res2 = await service.capture_url(
            "https://mp.weixin.qq.com/s/Resonance01?chksm=bbb&mpshare=1",
            source="telegram",
        )
        assert res2.is_recapture is True
        assert res2.enrichment_queued is False
        assert res2.article.id == res1.article.id
        assert res2.article.capture_count == 2
        assert len(scraper.fetch_calls) == 1
    finally:
        await service.stop_worker()


async def test_annotation_binding_reply_historical_window_and_outside_window(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, annotation_window_minutes=10)
    storage = ArticleStorage(data_dir)
    storage.init_db()
    scraper = FakeScraper(data_dir)
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=scraper,
        enricher=CodexEnricher(
            settings,
            runner=lambda p: {
                "summary": "",
                "key_takeaways": [],
                "tags": [],
                "reuse_contexts": [],
                "topic": "",
            },
        ),
    )

    # Capture Article A and link Telegram message IDs 101 (user) and 102 (bot)
    cap_a = await service.capture_url("https://mp.weixin.qq.com/s/ArticleA", source="telegram")
    storage.link_telegram_message(101, cap_a.article.id)
    storage.link_telegram_message(102, cap_a.article.id)

    # Ensure Article B has a strictly newer timestamp
    await asyncio.sleep(0.05)
    cap_b = await service.capture_url("https://mp.weixin.qq.com/s/ArticleB", source="telegram")
    storage.link_telegram_message(201, cap_b.article.id)
    storage.link_telegram_message(202, cap_b.article.id)

    # 1) Reply to historical Article A's Telegram message MUST bind to Article A (NOT Article B!)
    bound_a, ann_a = service.add_annotation_by_reply_or_window(
        "补充关于文章A的历史思考",
        reply_to_tg_msg_id=102,
        source="telegram",
    )
    assert bound_a is not None and ann_a is not None
    assert bound_a.id == cap_a.article.id
    assert ann_a.article_id == cap_a.article.id
    assert ann_a.content == "补充关于文章A的历史思考"

    # Replying to an unknown Telegram message ID must NOT accidentally bind to latest article
    unknown_art, unknown_ann = service.add_annotation_by_reply_or_window(
        "回复了一条无关消息",
        reply_to_tg_msg_id=999999,
        source="telegram",
    )
    assert unknown_art is None and unknown_ann is None

    # 2) Pure text within 10-minute window binds to the latest captured Article (Article B)
    # Force Article B's last_captured_at to be strictly later than Article A in case same second
    future_iso = (datetime.now(UTC) + timedelta(seconds=2)).isoformat(timespec="seconds")
    with sqlite3.connect(str(storage.db_path)) as conn:
        conn.execute(
            "UPDATE articles SET last_captured_at = ? WHERE id = ?", (future_iso, cap_b.article.id)
        )
        conn.commit()

    bound_b, ann_b = service.add_annotation_by_reply_or_window(
        "刚看完这篇文章B的即时想法",
        reply_to_tg_msg_id=None,
        source="telegram",
    )
    assert bound_b is not None and ann_b is not None
    assert bound_b.id == cap_b.article.id
    assert ann_b.content == "刚看完这篇文章B的即时想法"

    # 3) Outside 10-minute window -> unbound (None, None)
    old_iso = (datetime.now(UTC) - timedelta(minutes=25)).isoformat(timespec="seconds")
    with sqlite3.connect(str(storage.db_path)) as conn:
        conn.execute("UPDATE articles SET last_captured_at = ?", (old_iso,))
        conn.commit()

    unbound_art, unbound_ann = service.add_annotation_by_reply_or_window(
        "25分钟后的随手发消息",
        reply_to_tg_msg_id=None,
        source="telegram",
    )
    assert unbound_art is None and unbound_ann is None

    # Even outside the 10-minute window, replying directly to Article A still binds cleanly!
    bound_a_again, ann_a2 = service.add_annotation_by_reply_or_window(
        "过期后通过 Reply 绑定到 A",
        reply_to_tg_msg_id=101,
        source="telegram",
    )
    assert bound_a_again is not None and ann_a2 is not None
    assert bound_a_again.id == cap_a.article.id
