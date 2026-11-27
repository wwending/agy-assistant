from __future__ import annotations

from pathlib import Path

import yaml

from app.models import EnrichmentResult
from app.storage import ArticleStorage, canonicalize_url


def test_canonicalize_url_wechat_short_and_long_forms() -> None:
    short_a = (
        "http://mp.weixin.qq.com/s/AbCdEf12345"
        "?chksm=deadbeef&scene=126&mpshare=1&srcid=0101&sharer_sharetime=1700000000"
        "&poc_token=xyz&from=singlemessage&isappinstalled=0&utm_source=wechat#rd"
    )
    short_b = "https://mp.weixin.qq.com/s/AbCdEf12345/"
    assert canonicalize_url(short_a) == "https://mp.weixin.qq.com/s/AbCdEf12345"
    assert canonicalize_url(short_b) == "https://mp.weixin.qq.com/s/AbCdEf12345"

    long_a = (
        "https://mp.weixin.qq.com/s?__biz=MzA123==&mid=265001&idx=1&sn=abcdef012345"
        "&chksm=99999&scene=21&mpshare=1&utm_medium=social#wechat_redirect"
    )
    long_b = (
        "http://mp.weixin.qq.com/s?sn=abcdef012345&idx=1&mid=265001&__biz=MzA123=="
        "&from=timeline&isappinstalled=0"
    )
    expected_long = "https://mp.weixin.qq.com/s?__biz=MzA123%3D%3D&mid=265001&idx=1&sn=abcdef012345"
    assert canonicalize_url(long_a) == expected_long
    assert canonicalize_url(long_b) == expected_long


def test_recapture_increments_count_without_duplicating_and_groups_accounts(tmp_path: Path) -> None:
    storage = ArticleStorage(tmp_path / "data")
    storage.init_db()

    url_v1 = "https://mp.weixin.qq.com/s/SameArticle1?chksm=111&scene=126"
    url_v2 = "https://mp.weixin.qq.com/s/SameArticle1?chksm=222&mpshare=1&from=singlemessage"

    art1, is_recap1 = storage.upsert_captured_article(
        canonical_url=url_v1,
        original_url=url_v1,
        title="深入理解分布式共识",
        official_account="架构师笔记",
        markdown_content="# 深入理解分布式共识\n\n原文正文内容保持不变。",
        publish_time="2026-01-10T10:00:00+08:00",
        image_count=2,
    )
    assert is_recap1 is False
    assert art1.capture_count == 1

    # Upserting same canonical URL with different tracking params records a Re-capture
    art2, is_recap2 = storage.upsert_captured_article(
        canonical_url=url_v2,
        original_url=url_v2,
        title="不应覆盖的标题",
        official_account="架构师笔记",
        markdown_content="不应覆盖的正文",
        image_count=0,
    )
    assert is_recap2 is True
    assert art2.id == art1.id
    assert art2.capture_count == 2
    assert art2.markdown_content == art1.markdown_content

    # Direct record_recapture also increments count
    art3 = storage.record_recapture(art1.id, source="web")
    assert art3.capture_count == 3

    # Add a second article under same Official Account and a third under another
    storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/SecondArticle2",
        original_url="https://mp.weixin.qq.com/s/SecondArticle2",
        title="SQLite FTS5 实战指南",
        official_account="架构师笔记",
        markdown_content="SQLite trigram 分词与中文全文检索实践。",
    )
    storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/ThirdArticle3",
        original_url="https://mp.weixin.qq.com/s/ThirdArticle3",
        title="产品复盘方法论",
        official_account="产品沉思录",
        markdown_content="复盘的核心在于区分运气与能力。",
    )

    all_articles = storage.list_articles(limit=20)
    assert len(all_articles) == 3

    accounts = storage.list_official_accounts()
    assert len(accounts) == 2
    by_name = {acc.name: acc for acc in accounts}
    assert by_name["架构师笔记"].article_count == 2
    assert by_name["架构师笔记"].total_captures == 4  # 3 + 1
    assert by_name["产品沉思录"].article_count == 1
    assert by_name["产品沉思录"].total_captures == 1

    # Resonance sort places capture_count=3 first; min_captures=2 filters properly
    by_resonance = storage.list_articles(sort="resonance")
    assert by_resonance[0].id == art1.id
    assert by_resonance[0].capture_count == 3

    only_resonant = storage.list_articles(min_captures=2)
    assert [a.id for a in only_resonant] == [art1.id]


def test_chinese_fts5_trigram_and_short_query_fallback(tmp_path: Path) -> None:
    storage = ArticleStorage(tmp_path / "data")
    storage.init_db()

    art_ai, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/AiAgent001",
        original_url="https://mp.weixin.qq.com/s/AiAgent001",
        title="构建生产级智能体工作流",
        official_account="AI工程周刊",
        markdown_content="本文详细探讨多智能体协作编排与工具调用稳定性设计。",
    )
    storage.update_enrichment(
        art_ai.id,
        EnrichmentResult(
            summary="介绍如何通过确定性编排提升大语言模型智能体可靠性。",
            key_takeaways=["拆分状态机与工具调用", "保留人工回退路径"],
            tags=["智能体", "AI工程", "工作流"],
            reuse_contexts=["设计自动化研发流水线时参考"],
            topic="AI工程",
        ),
        status="enriched",
    )
    storage.add_annotation(art_ai.id, "特别值得在下周架构评审中引用这段容错设计", source="telegram")

    art_db, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/Sqlite002",
        original_url="https://mp.weixin.qq.com/s/Sqlite002",
        title="单机数据库的优雅边界",
        official_account="系统底层",
        markdown_content="WAL 模式让单机读并发能力大幅提升。",
    )
    storage.update_enrichment(
        art_db.id,
        EnrichmentResult(
            summary="讨论单机 SQLite 在中小型服务中的工程上限。",
            key_takeaways=["开启 WAL 减少读写锁竞争"],
            tags=["数据库", "SQLite"],
            reuse_contexts=["评估是否需要独立 Postgres 集群时参考"],
            topic="系统架构",
        ),
        status="enriched",
    )

    # 3+ char Chinese query -> FTS5 trigram path
    hits_trigram_body = storage.list_articles(query="工具调用稳定性")
    assert [a.id for a in hits_trigram_body] == [art_ai.id]

    hits_trigram_annotation = storage.list_articles(query="下周架构评审")
    assert [a.id for a in hits_trigram_annotation] == [art_ai.id]

    hits_trigram_reuse = storage.list_articles(query="研发流水线")
    assert [a.id for a in hits_trigram_reuse] == [art_ai.id]

    # 1-2 char Chinese / English query -> SQL LIKE fallback path
    hits_2char_cn = storage.list_articles(query="单机")
    assert [a.id for a in hits_2char_cn] == [art_db.id]

    hits_2char_en = storage.list_articles(query="AI")
    assert [a.id for a in hits_2char_en] == [art_ai.id]

    hits_1char = storage.list_articles(query="容")
    assert [a.id for a in hits_1char] == [art_ai.id]

    # Combined filters: account & tag
    assert [a.id for a in storage.list_articles(account="系统底层")] == [art_db.id]
    assert [a.id for a in storage.list_articles(tag="智能体")] == [art_ai.id]


def test_markdown_yaml_frontmatter_persistence_preserves_original_body(tmp_path: Path) -> None:
    storage = ArticleStorage(tmp_path / "data")
    storage.init_db()

    original_body = (
        "# 原始标题\n\n"
        "第一段文字包含 **加粗** 与 ![配图](/media/abc/img_001.png)。\n\n"
        "```python\nprint('immutable body')\n```"
    )
    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/ImmutableBody1",
        original_url="https://mp.weixin.qq.com/s/ImmutableBody1",
        title="保持原文不可变",
        official_account="长期主义",
        markdown_content=original_body,
        image_count=1,
    )

    md_file = Path(art.markdown_path)
    assert md_file.is_file()

    # Enrich, re-capture, and annotate; then verify frontmatter updated & body untouched
    storage.update_enrichment(
        art.id,
        EnrichmentResult(
            summary="强调原始正文不可变性。",
            key_takeaways=["原文与元数据分离", "YAML frontmatter 透明可读"],
            tags=["知识管理", "Markdown"],
            reuse_contexts=["迁移知识库格式时直接复用"],
            topic="知识管理",
        ),
        status="enriched",
    )
    storage.record_recapture(art.id, source="telegram")
    storage.add_annotation(art.id, "这是我的个人批注", source="telegram")

    raw_text = md_file.read_text(encoding="utf-8")
    assert raw_text.startswith("---\n")
    _, fm_raw, body = raw_text.split("---\n", 2)
    fm = yaml.safe_load(fm_raw)

    assert fm["id"] == art.id
    assert fm["title"] == "保持原文不可变"
    assert fm["official_account"] == "长期主义"
    assert fm["status"] == "enriched"
    assert fm["capture_count"] == 2
    assert fm["tags"] == ["知识管理", "Markdown"]
    assert fm["summary"] == "强调原始正文不可变性。"
    assert len(fm["annotations"]) == 1
    assert fm["annotations"][0]["content"] == "这是我的个人批注"

    # Body after leading separator newline must be byte-for-byte identical to original_body
    assert body.lstrip("\n") == original_body

    # Deleting the article cleans up DB, FTS, and disk files
    assert storage.delete_article(art.id) is True
    assert storage.get_article(art.id) is None
    assert not md_file.parent.exists()
    assert storage.list_articles(query="原始标题") == []
