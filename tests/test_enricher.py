from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.config import Settings
from app.enricher import ENRICHMENT_SCHEMA, AgyEnricher, CodexEnricher, EnrichmentError
from app.models import ArticleDetail, EnrichmentResult
from app.scraper import ArticleScraper
from app.service import ArticleService
from app.storage import ArticleStorage

_MODEL_MARKER = "PRIVATE_MODEL_OUTPUT_25"
_VALID_PAYLOAD = {
    "summary": f" {_MODEL_MARKER} ",
    "key_takeaways": [" 要点 ", " "],
    "tags": [" AbA ", "aba", " "],
    "reuse_contexts": [" 复用场景 "],
    "topic": " 主题 ",
}
_VALID_JSON = json.dumps(_VALID_PAYLOAD, ensure_ascii=False)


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

    with pytest.raises(EnrichmentError, match="AGY status: ERROR") as caught:
        await AgyEnricher(settings, runner=envelope_error_runner).enrich(article)
    assert "quota exceeded" not in str(caught.value)


@pytest.mark.parametrize(
    "response",
    [
        _VALID_JSON,
        f"```json\n{_VALID_JSON}\n```",
        f"```\n{_VALID_JSON}\n```\n注：共3条标签。",
        f"```JsOn\r\n{_VALID_JSON}\r\n1. 已提取要点\r\n```\r\n注：共3条标签。",
        f"{_VALID_JSON}\n1. 已提取要点",
        f"{_VALID_JSON}\n注：共3条标签。",
        f"{_VALID_JSON}\n注：共3条，见 123 页。",
        f"{_VALID_JSON}\n注：[草稿]（可复用）",
        f"{_VALID_JSON}\n注：{{note}}",
    ],
)
async def test_agy_accepts_single_object_with_optional_prose(response: str) -> None:
    output = json.dumps({"status": "SUCCESS", "response": response})
    result = await AgyEnricher(Settings(), runner=lambda prompt: output).enrich(
        _make_sample_article()
    )
    assert result == EnrichmentResult(
        summary=_MODEL_MARKER,
        key_takeaways=["要点"],
        tags=["AbA"],
        reuse_contexts=["复用场景"],
        topic="主题",
    )


@pytest.mark.parametrize(
    "response, reason",
    [
        (f"说明\n{_VALID_JSON}", "Expecting value at line 1 column 1, char 0"),
        (f"{{bad}}\n{_VALID_JSON}", "Expecting property name enclosed in double quotes"),
        (f"[1]\n{_VALID_JSON}", "Response JSON must be an object"),
        (f"null\n{_VALID_JSON}", "Response JSON must be an object"),
        ("   ", "Empty response"),
        ("```JSON\n```", "Empty response"),
        (f"```json\n{_VALID_JSON}", "Unclosed response fence"),
    ],
)
async def test_agy_requires_a_valid_first_response_object(response: str, reason: str) -> None:
    enricher = AgyEnricher(Settings(), runner=lambda prompt: {"response": response})
    with pytest.raises(EnrichmentError) as caught:
        await enricher.enrich(_make_sample_article())
    assert reason in str(caught.value)
    assert _MODEL_MARKER not in str(caught.value)


@pytest.mark.parametrize(
    "shape",
    [
        "direct",
        "envelope_dict",
        "envelope_string",
        "tail_recovery",
        "fenced_string",
        "fenced_tail_recovery",
    ],
)
@pytest.mark.parametrize(
    "payload, reason",
    [
        ({}, "missing field summary"),
        ({k: v for k, v in _VALID_PAYLOAD.items() if k != "topic"}, "missing field topic"),
        ({**_VALID_PAYLOAD, "response": "unexpected model content"}, "unexpected fields"),
        ({**_VALID_PAYLOAD, "summary": None}, "summary must be a string"),
        ({**_VALID_PAYLOAD, "topic": 12}, "topic must be a string"),
        ({**_VALID_PAYLOAD, "tags": "AbA"}, "tags must be a list of strings"),
        ({**_VALID_PAYLOAD, "key_takeaways": [True]}, "key_takeaways must be a list of strings"),
        ({**_VALID_PAYLOAD, "reuse_contexts": None}, "reuse_contexts must be a list of strings"),
    ],
)
async def test_agy_validates_exact_schema_in_all_response_shapes(
    shape: str, payload: dict, reason: str
) -> None:
    if shape == "direct":
        output = payload
    elif shape == "envelope_dict":
        output = {"response": payload}
    else:
        response = json.dumps(payload)
        if shape.startswith("fenced_"):
            response = f"```json\n{response}\n```"
        if shape.endswith("tail_recovery"):
            response += "\n注：已整理。"
        output = {"response": response}

    with pytest.raises(EnrichmentError) as caught:
        await AgyEnricher(Settings(), runner=lambda prompt: output).enrich(_make_sample_article())
    assert f"Schema invalid: {reason}" in str(caught.value)
    assert _MODEL_MARKER not in str(caught.value)
    assert "unexpected model content" not in str(caught.value)


@pytest.mark.parametrize(
    "response",
    [
        f'{_VALID_JSON}\n{{"extra": true}}',
        f"{_VALID_JSON}\n{json.dumps({**_VALID_PAYLOAD, 'topic': '另一个主题'})}",
        f"{_VALID_JSON}\n{_VALID_JSON}",
        f"{_VALID_JSON}\n附录：\n```JSON\n{_VALID_JSON}\n```",
        f"{_VALID_JSON}\n附录：\n```\ntrue\n```",
        f'{_VALID_JSON}\n附录：{{"extra": true}}，结束。',
        f"{_VALID_JSON}\n附录：[1]，结束。",
        f"{_VALID_JSON}\n{{尚未关闭",
        f"{_VALID_JSON}\n```text\n附录\n```",
        f"```json\n{_VALID_JSON}\ntrue\n```\n注：已整理。",
        f"```json\n{_VALID_JSON}\n注：已整理。\n```\n123",
        f"```json\n{_VALID_JSON}\n{_VALID_JSON}\n```\n注：已整理。",
        *[f"{_VALID_JSON}\n{value}" for value in ("true", "false", "123", '"ok"', "null", "[1]")],
        f"{_VALID_JSON}\ntrue\n说明",
        f"{_VALID_JSON}\nfalse\n说明",
        f"{_VALID_JSON}\nnull\n说明",
        f"{_VALID_JSON}\n123\n说明",
        f'{_VALID_JSON}\n"ok"\n说明',
        f'{_VALID_JSON}\n"ok" 说明',
        f"{_VALID_JSON}\n说明\n123",
        f"{_VALID_JSON}\n说明\ntrue",
        f"{_VALID_JSON}\n说明：\n```txt\n123\n```",
        f"{_VALID_JSON}\n说明：\n```txt\ntrue\n说明\n```",
        f"{_VALID_JSON}\n说明：\n```txt\ntrue 说明\n```",
    ],
)
async def test_ambiguous_response_preserves_archive_and_can_be_retried(
    response: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(data_dir=tmp_path)
    storage = ArticleStorage(tmp_path)
    storage.init_db()
    article, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/AmbiguousResponse",
        original_url="https://mp.weixin.qq.com/s/AmbiguousResponse",
        title="待整理文章",
        official_account="测试公众号",
        markdown_content="完整原文",
        image_count=1,
    )
    archive_path = Path(article.markdown_path)
    image_path = archive_path.parent / "images" / "img_001.png"
    image_path.parent.mkdir()
    image_path.write_bytes(b"archived image")

    responses = iter([response, _VALID_JSON, response])
    enricher = AgyEnricher(settings, runner=lambda prompt: {"response": next(responses)})
    service = ArticleService(settings, storage, ArticleScraper(tmp_path), enricher)

    rejected = await service.enrich_article_now(article.id)
    assert rejected.status == "unenriched"
    assert rejected.summary == ""
    assert rejected.enrichment_error is not None
    assert "Extra data at line" in rejected.enrichment_error
    assert _MODEL_MARKER not in rejected.enrichment_error
    assert "preview=" not in rejected.enrichment_error
    assert [item.id for item in storage.list_unenriched()] == [article.id]
    assert rejected.markdown_content == article.markdown_content
    assert archive_path.read_text(encoding="utf-8").endswith("\n\n" + article.markdown_content)
    assert image_path.read_bytes() == b"archived image"
    assert article.id in caplog.text
    assert "stage=response_tail, type=JSONDecodeError" in caplog.text
    assert rejected.enrichment_error in caplog.text
    assert _MODEL_MARKER not in caplog.text

    retried = await service.enrich_article_now(article.id)
    assert retried.status == "enriched"
    assert retried.summary == _MODEL_MARKER
    assert retried.enrichment_error is None

    failed_again = await service.enrich_article_now(article.id)
    assert failed_again.status == "unenriched"
    for field in _VALID_PAYLOAD:
        assert getattr(failed_again, field) == getattr(retried, field)
    assert failed_again.markdown_content == article.markdown_content
    assert image_path.read_bytes() == b"archived image"


@pytest.mark.parametrize("outer", [False, True], ids=["response", "outer"])
async def test_decode_failure_retains_safe_location_in_database_and_logs(
    outer: bool, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(data_dir=tmp_path)
    storage = ArticleStorage(tmp_path)
    storage.init_db()
    article, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/BrokenJson",
        original_url="https://mp.weixin.qq.com/s/BrokenJson",
        title="异常整理",
        official_account="测试公众号",
        markdown_content="完整原文",
    )
    invalid = '{\n"summary": "' + _MODEL_MARKER + '",\n}'
    output = invalid if outer else json.dumps({"response": invalid})
    enricher = AgyEnricher(settings, runner=lambda prompt: output)
    service = ArticleService(settings, storage, ArticleScraper(tmp_path), enricher)

    rejected = await service.enrich_article_now(article.id)
    # CPython 3.13 reports a trailing comma at the comma instead of the next token.
    with pytest.raises(json.JSONDecodeError) as caught:
        json.loads(invalid)
    exc = caught.value
    expected = f"{exc.msg} at line {exc.lineno} column {exc.colno}, char {exc.pos}"
    prefix = "Outer JSON: " if outer else ""
    assert rejected.enrichment_error == f"整理结果格式无效（{prefix}{expected}）"
    with closing(sqlite3.connect(storage.db_path)) as conn:
        assert conn.execute(
            "SELECT enrichment_error FROM articles WHERE id = ?", (article.id,)
        ).fetchone() == (rejected.enrichment_error,)
    assert rejected.enrichment_error in caplog.text
    assert article.id in caplog.text
    stage = "outer_json" if outer else "response_json"
    assert f"stage={stage}, type=JSONDecodeError" in caplog.text
    assert _MODEL_MARKER not in caplog.text
    assert "preview=" not in caplog.text


@pytest.mark.parametrize(
    "output, reason",
    [
        (f"{_VALID_JSON}\n附录", "Outer JSON: Extra data at line 2"),
        ("[1]", "Outer JSON must be an object"),
        ({"status": _MODEL_MARKER, "error": _MODEL_MARKER}, "AGY status: ERROR"),
        ({"response": [_MODEL_MARKER]}, "Unsupported response type"),
    ],
)
async def test_outer_envelope_errors_are_strict_and_safe(output: str | dict, reason: str) -> None:
    with pytest.raises(EnrichmentError) as caught:
        await AgyEnricher(Settings(), runner=lambda prompt: output).enrich(_make_sample_article())
    assert reason in str(caught.value)
    assert _MODEL_MARKER not in str(caught.value)


@pytest.mark.parametrize("mode", ["exit", "timeout", "launch", "missing", "empty"])
async def test_agy_cli_failures_do_not_include_process_output(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = Mock(returncode=7 if mode == "exit" else 0)
    secret = _MODEL_MARKER.encode()
    process.communicate = AsyncMock(
        return_value=(secret if mode == "exit" else b"", secret),
    )
    launch = AsyncMock(return_value=process)
    if mode == "timeout":
        process.communicate.side_effect = [TimeoutError(_MODEL_MARKER), (secret, secret)]
    if mode == "launch":
        launch.side_effect = RuntimeError(_MODEL_MARKER)
    if mode == "missing":
        launch.side_effect = FileNotFoundError(_MODEL_MARKER)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    with pytest.raises(EnrichmentError) as caught:
        await AgyEnricher(Settings(agy_turn_timeout_seconds=30)).enrich(_make_sample_article())
    expected = {
        "exit": "AGY exit code: 7",
        "timeout": "AGY wait: 45s",
        "launch": "AGY launch failed",
        "missing": "AGY binary missing",
        "empty": "Empty response",
    }
    assert expected[mode] in str(caught.value)
    assert _MODEL_MARKER not in str(caught.value)
    assert "preview=" not in str(caught.value)
    if mode == "timeout":
        process.kill.assert_called_once_with()
        assert process.communicate.await_count == 2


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
assert "-p" not in args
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


async def test_enricher_failure_leaves_article_safely_unenriched(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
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
    assert updated.enrichment_error == "自动整理失败（Runner failed）"
    assert "stage=runner, type=RuntimeError" in caplog.text
    assert "agy auth expired" not in caplog.text
    assert updated.markdown_content == "完整原文应当安全保留。"
    assert Path(updated.markdown_path).is_file()
    assert [a.id for a in storage.list_unenriched()] == [art.id]
