from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from app.config import Settings
from app.enricher import ENRICHMENT_SCHEMA, AgyEnricher, CodexEnricher, EnrichmentError
from app.models import ArticleDetail
from app.scraper import ArticleScraper
from app.service import ArticleService
from app.storage import ArticleStorage


def _make_sample_article() -> ArticleDetail:
    return ArticleDetail(
        id="art_enrich_01",
        canonical_url="https://mp.weixin.qq.com/s/EnrichTest01",
        original_url="https://mp.weixin.qq.com/s/EnrichTest01",
        title="超长深度文章：从零构建个人知识库",
        official_account="工程实践录",
        publish_time="2026-03-01T12:00:00+08:00",
        source_type="wechat",
        first_captured_at="2026-03-01T12:05:00+00:00",
        last_captured_at="2026-03-01T12:05:00+00:00",
        markdown_content="# 正文\n\n这里包含非常丰富的架构细节与十多个可落地的实践要点。",
        markdown_path="/tmp/article.md",
    )


def test_codex_enricher_is_backwards_compatible_alias_for_agy_enricher() -> None:
    assert CodexEnricher is AgyEnricher


def test_enrichment_schema_has_no_artificial_count_caps() -> None:
    props = ENRICHMENT_SCHEMA["properties"]
    assert ENRICHMENT_SCHEMA["additionalProperties"] is False
    for field in ("key_takeaways", "tags", "reuse_contexts"):
        assert "minItems" not in props[field]
        assert "maxItems" not in props[field]


async def test_enricher_allows_arbitrary_length_takeaways_and_tags() -> None:
    settings = Settings()
    captured_prompts: list[str] = []

    long_takeaways = [f"深度要点 {i}" for i in range(1, 13)]  # 12 takeaways
    many_tags = [f"标签{i}" for i in range(1, 11)]  # 10 tags

    async def mock_runner(prompt: str, schema: dict) -> str:
        captured_prompts.append(prompt)
        assert schema == ENRICHMENT_SCHEMA
        payload = {
            "summary": "一篇涵盖 12 个核心要点的长文总结。",
            "key_takeaways": long_takeaways,
            "tags": many_tags,
            "reuse_contexts": ["写作架构复盘", "设计知识库方案", "选型评审参考"],
            "topic": "知识管理",
        }
        # Also verify fenced JSON is accepted cleanly
        return f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```"

    enricher = AgyEnricher(settings, runner=mock_runner)
    article = _make_sample_article()
    result = await enricher.enrich(article, existing_tags=["AI工程", "SQLite"])

    assert len(result.key_takeaways) == 12
    assert result.key_takeaways == long_takeaways
    assert len(result.tags) == 10
    assert result.tags == many_tags
    assert result.topic == "知识管理"

    # Prompt includes full original markdown and soft-reference existing tags
    assert article.markdown_content in captured_prompts[0]
    assert "AI工程" in captured_prompts[0]
    assert "SQLite" in captured_prompts[0]

    # Also verify minimal 1-takeaway / 1-tag short article works without min cap via CodexEnricher alias
    async def short_runner(prompt: str) -> dict:
        return {
            "summary": "短文一句话总结。",
            "key_takeaways": ["唯一要点"],
            "tags": ["随笔"],
            "reuse_contexts": [],
            "topic": "随想",
        }

    short_enricher = CodexEnricher(settings, runner=short_runner)
    short_result = await short_enricher.enrich(article)
    assert short_result.key_takeaways == ["唯一要点"]
    assert short_result.tags == ["随笔"]


async def test_agy_enricher_unwraps_agy_json_envelope_and_handles_envelope_errors() -> None:
    settings = Settings()
    article = _make_sample_article()

    inner_payload = {
        "summary": "来自 agy --output-format json 信封的结构化总结。",
        "key_takeaways": ["要点 A", "要点 B"],
        "tags": ["Antigravity", "MCP", "mcp"],  # case-insensitive dedup check
        "reuse_contexts": ["部署个人助手时复查"],
        "topic": "AI工程",
    }

    # 1. Standard `agy --output-format json` wrapper with stringified JSON `response`
    async def envelope_str_runner(prompt: str, schema: dict) -> str:
        return json.dumps(
            {
                "conversation_id": "conv-enrich-123",
                "status": "SUCCESS",
                "response": json.dumps(inner_payload, ensure_ascii=False),
                "usage": {"input_tokens": 1200, "output_tokens": 300},
            },
            ensure_ascii=False,
        )

    res1 = await AgyEnricher(settings, runner=envelope_str_runner).enrich(article)
    assert res1.summary == inner_payload["summary"]
    assert res1.key_takeaways == ["要点 A", "要点 B"]
    assert res1.tags == ["Antigravity", "MCP"]
    assert res1.topic == "AI工程"

    # 2. Envelope with fenced JSON inside `response`
    async def envelope_fenced_runner(prompt: str) -> dict:
        return {
            "status": "SUCCESS",
            "response": f"```json\n{json.dumps(inner_payload, ensure_ascii=False)}\n```",
        }

    res2 = await AgyEnricher(settings, runner=envelope_fenced_runner).enrich(article)
    assert res2.summary == inner_payload["summary"]

    # 3. Envelope with dict `response`
    async def envelope_dict_runner(prompt: str) -> dict:
        return {"status": "SUCCESS", "response": inner_payload}

    res3 = await AgyEnricher(settings, runner=envelope_dict_runner).enrich(article)
    assert res3.topic == "AI工程"

    # 4. Envelope reporting ERROR status must raise EnrichmentError
    async def envelope_error_runner(prompt: str) -> str:
        return json.dumps(
            {
                "status": "ERROR",
                "error": "quota exceeded",
                "response": "",
            }
        )

    with pytest.raises(EnrichmentError, match="quota exceeded"):
        await AgyEnricher(settings, runner=envelope_error_runner).enrich(article)


async def test_agy_enricher_cli_command_and_subprocess_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999:SECRET_TG_TOKEN")
    monkeypatch.setenv("WEB_PASSWORD", "super-secret-web-pw")
    monkeypatch.setenv("SESSION_SECRET", "super-secret-session")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "super-secret-mcp")

    fake_agy = tmp_path / "fake_agy_enrich.py"
    fake_agy.write_text(
        """
import json, os, sys
from pathlib import Path

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")

args = sys.argv[1:]
prompt_stdin = sys.stdin.read()

schema_idx = args.index("--json-schema") + 1
schema_data = json.loads(Path(args[schema_idx]).read_text(encoding="utf-8"))
assert schema_data["additionalProperties"] is False
assert "--output-format" in args and args[args.index("--output-format") + 1] == "json"
assert "--disable-slash-commands" in args
assert "--model" in args and args[args.index("--model") + 1] == "gemini-3.8-flash-medium"

# Verify secrets were strictly stripped from child process env
for forbidden in ("TELEGRAM_BOT_TOKEN", "WEB_PASSWORD", "SESSION_SECRET", "MCP_BEARER_TOKEN"):
    assert forbidden not in os.environ, f"Secret leaked: {forbidden}"
assert os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true"
assert "127.0.0.1" in os.environ.get("NO_PROXY", "")
assert os.environ.get("HTTP_PROXY") == "http://127.0.0.1:7890"
assert "超长深度文章" in prompt_stdin

inner = {
    "summary": "子进程 AGY 成功整理。",
    "key_takeaways": ["隔离环境变量验证通过"],
    "tags": ["AGY"],
    "reuse_contexts": ["回归测试"],
    "topic": "工程安全",
}
print(json.dumps({"status": "SUCCESS", "response": json.dumps(inner, ensure_ascii=False)}, ensure_ascii=False))
""".strip()
        + "\n",
        encoding="utf-8",
    )

    settings = Settings(
        data_dir=tmp_path / "data",
        agy_bin=sys.executable,
        agy_user="",
        agy_routine_model="gemini-3.8-flash-medium",
        http_proxy="http://127.0.0.1:7890",
        agy_turn_timeout_seconds=30,
    )
    sem = asyncio.Semaphore(1)
    enricher = AgyEnricher(settings, semaphore=sem)

    orig_build = enricher._build_cli_command

    def _wrapped_cmd(schema_path: Path, timeout_seconds: int) -> list[str]:
        raw = orig_build(schema_path, timeout_seconds)
        return [sys.executable, str(fake_agy), *raw[1:]]

    monkeypatch.setattr(enricher, "_build_cli_command", _wrapped_cmd)

    res = await enricher.enrich(_make_sample_article(), existing_tags=["安全"])
    assert res.summary == "子进程 AGY 成功整理。"
    assert res.tags == ["AGY"]
    assert res.topic == "工程安全"


async def test_enricher_failure_leaves_article_safely_unenriched(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir)
    storage = ArticleStorage(data_dir)
    storage.init_db()

    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/FailEnrich01",
        original_url="https://mp.weixin.qq.com/s/FailEnrich01",
        title="整理失败容错测试",
        official_account="测试公众号",
        markdown_content="完整原文应当安全保留。",
    )

    async def failing_runner(prompt: str) -> str:
        raise RuntimeError("agy auth expired")

    enricher = AgyEnricher(settings, runner=failing_runner)

    with pytest.raises(EnrichmentError):
        await enricher.enrich(art)

    # Through ArticleService, failure must NOT crash and must leave article in `unenriched` state
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=ArticleScraper(data_dir),
        enricher=enricher,
    )
    updated = await service.enrich_article_now(art.id)
    assert updated.status == "unenriched"
    assert updated.enrichment_error is not None
    assert "agy auth expired" in updated.enrichment_error
    assert updated.markdown_content == "完整原文应当安全保留。"
    assert Path(updated.markdown_path).is_file()
    assert [a.id for a in storage.list_unenriched()] == [art.id]
