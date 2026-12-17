from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
from contextlib import closing
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app import enricher as enricher_module
from app.config import Settings
from app.enricher import ENRICHMENT_SCHEMA, AgyEnricher, CodexEnricher, EnrichmentError, _CliOutcome
from app.enrichment_diagnostics import sanitize_enrichment_error
from app.main import create_app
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
_SOFT_DENIAL_SIGNALS = (
    'Print mode: soft-denying tool confirmation "ReadFile", CancelCascadeInvocation requested'
)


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


def test_prompt_uses_inline_markdown_and_forbids_tools_and_file_reads() -> None:
    article = _make_sample_article()
    prompt = AgyEnricher(Settings()).build_prompt(article, ["SQLite"])

    for text in (
        article.markdown_content,
        article.title,
        article.official_account,
        article.publish_time,
        article.source_type,
        "SQLite",
        "仅从标准输入（stdin）内联提供的文章 Markdown",
        "除内置 `finish` 工具外，严禁调用任何其他工具或 MCP 服务器",
        "严禁执行 Shell 命令",
        "严禁读取本地文件或访问 `/media/...` 图片链接",
        "严禁读取 `schema.json`",
    ):
        assert text in prompt


def test_cli_command_accepts_two_arguments_and_explicit_settings(tmp_path: Path) -> None:
    enricher = AgyEnricher(Settings(agy_bin="agy", agy_routine_model="test-model"))
    schema_path = tmp_path / "schema.json"
    default_command = enricher._build_cli_command(schema_path, 30)
    assert default_command == [
        "agy",
        "--json-schema",
        str(schema_path),
        "--output-format",
        "json",
        "--disable-slash-commands",
        "--model",
        "test-model",
        "--print-timeout",
        "30s",
    ]

    explicit_settings = tmp_path / "custom settings.json"
    assert enricher._build_cli_command(schema_path, 30, settings_path=explicit_settings) == [
        *default_command,
        "--settings",
        str(explicit_settings),
    ]


def test_cli_command_ignores_settings_file_next_to_schema(tmp_path: Path) -> None:
    enricher = AgyEnricher(Settings())
    (tmp_path / "settings.json").touch()
    assert "--settings" not in enricher._build_cli_command(tmp_path / "schema.json", 30)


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

    # 3b. Envelope with `structured_output` takes precedence even when `response` has duplicated JSON
    async def envelope_structured_with_duplicated_response(prompt: str) -> dict:
        dup = json.dumps(inner_payload, ensure_ascii=False)
        return {
            "status": "SUCCESS",
            "response": f"{dup}\n\n{dup}\n",
            "structured_output": inner_payload,
        }

    res3b = await AgyEnricher(settings, runner=envelope_structured_with_duplicated_response).enrich(
        article
    )
    assert res3b.summary == inner_payload["summary"]
    assert res3b.topic == "AI工程"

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
        "structured_output",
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
        ({**_VALID_PAYLOAD, "summary": "  \n"}, "summary must not be empty"),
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
    elif shape == "structured_output":
        output = {"status": "SUCCESS", "response": "", "structured_output": payload}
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
    if shape == "structured_output":
        assert "; AGY status: SUCCESS" in str(caught.value)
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
        "exit": ("自动整理失败（AGY exit code: 7）", "exit", "EnrichmentError"),
        "timeout": ("自动整理超时（AGY wait: 45s）", "communicate", "TimeoutError"),
        "launch": ("自动整理失败（AGY launch failed）", "launch", "RuntimeError"),
        "missing": ("自动整理失败（AGY binary missing）", "launch", "FileNotFoundError"),
        "empty": ("整理结果格式无效（Empty response）", "stdout", "EnrichmentError"),
    }
    error = caught.value
    assert (str(error), error.stage, error.error_type) == expected[mode]
    assert _MODEL_MARKER not in str(caught.value)
    assert "preview=" not in str(caught.value)
    if mode == "timeout":
        process.kill.assert_called_once_with()
        assert process.communicate.await_count == 2


async def test_agy_cli_cancellation_kills_process_and_cleans_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = Mock(communicate=AsyncMock(side_effect=[asyncio.CancelledError(), (b"", b"")]))
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    with pytest.raises(asyncio.CancelledError):
        await AgyEnricher(Settings(agy_user="")).enrich(_make_sample_article())

    process.kill.assert_called_once_with()
    assert process.communicate.await_count == 2
    assert not Path(launch.await_args.kwargs["cwd"]).exists()


@pytest.mark.parametrize(
    "legacy, expected",
    [
        (
            "AGY CLI JSON envelope contained an empty 'response' (status=SUCCESS, stderr: "
            f"{_SOFT_DENIAL_SIGNALS}, noise: private-stderr).; preview=private-model-error",
            f"整理结果格式无效（Empty response; AGY status: SUCCESS; signals: {_SOFT_DENIAL_SIGNALS}）",
        ),
        (
            "AGY CLI JSON envelope contained an empty 'response' (status=missing, stderr: noise: private-stderr).",
            "整理结果格式无效（Empty response; AGY status: MISSING）",
        ),
        (
            "AGY CLI completed without producing any output: Permission denied, noise: private-stderr.",
            "整理结果格式无效（Empty response; signals: denied, permission）",
        ),
        (
            "AGY CLI failed (exit -9): soft-denying tool confirmation, noise: private-stderr; preview=error",
            "自动整理失败（AGY exit code: -9; signals: soft-denying tool confirmation）",
        ),
        (
            "AGY CLI returned failure status=CANCELLED: quota error (stderr: CancelCascadeInvocation requested, noise: private-stderr)",
            "自动整理失败（AGY status: CANCELLED; signals: CancelCascadeInvocation requested）",
        ),
        (
            "AGY CLI returned failure status=private-model-status: private-model-error",
            "自动整理失败（AGY status: ERROR）",
        ),
        (
            "Required binary not found for AGY enrichment: 'private-binary'",
            "自动整理失败（AGY binary missing）",
        ),
        ("Failed to launch AGY CLI: private-exception", "自动整理失败（AGY launch failed）"),
        ("Enrichment runner raised an error: private-exception", "自动整理失败（Runner failed）"),
        (
            "Unsupported 'response' field type in AGY JSON envelope: private-type",
            "整理结果格式无效（Unsupported response type）",
        ),
        ("Failed to validate EnrichmentResult: private-exception", "整理结果格式无效"),
        (
            "自动整理失败（AGY exit code: 2; signals: denied）; preview=private-model-error",
            "自动整理失败（AGY exit code: 2; signals: denied）",
        ),
        ("自动整理失败（AGY exit code: 2; signals: denied, private-model-error）", "自动整理失败"),
        (
            "整理结果格式无效（Empty response; AGY status: private-model-status）",
            "整理结果格式无效",
        ),
    ],
)
def test_sanitize_enrichment_error_normalizes_legacy_diagnostics(
    legacy: str, expected: str
) -> None:
    assert sanitize_enrichment_error(legacy) == expected
    assert sanitize_enrichment_error(expected) == expected


def _valid_structured_output() -> dict:
    return {
        "summary": "来自结构化输出",
        "key_takeaways": ["结构化要点"],
        "tags": ["AGY"],
        "reuse_contexts": [],
        "topic": "测试",
    }


@pytest.mark.parametrize("response", ["", "  \n", "```json\n```", None, {}])
@pytest.mark.parametrize("status", ["SUCCESS", ""])
async def test_enricher_falls_back_to_structured_output(
    response: str | dict | None, status: str
) -> None:
    payload = {
        "status": status,
        "response": response,
        "structured_output": _valid_structured_output(),
    }
    enricher = AgyEnricher(Settings(), runner=lambda prompt: payload)
    result = await enricher.enrich(_make_sample_article())
    assert result.summary == "来自结构化输出"
    assert result.key_takeaways == ["结构化要点"]


@pytest.mark.parametrize("metadata", [{}, {"status": "SUCCESS"}])
def test_envelope_missing_response_accepts_valid_structured_output(metadata: dict) -> None:
    output = _valid_structured_output()
    assert (
        enricher_module._unwrap_agy_json_envelope({**metadata, "structured_output": output})
        == output
    )


@pytest.mark.parametrize(
    "output, reason",
    [
        (None, "Empty response"),
        ([], "Empty response"),
        ({}, "Schema invalid: missing field summary"),
        ({"summary": "partial"}, "Schema invalid: missing field key_takeaways"),
        (
            {**_valid_structured_output(), "summary": "  \n"},
            "Schema invalid: summary must not be empty",
        ),
        ({**_valid_structured_output(), "summary": 12}, "Schema invalid: summary must be a string"),
        ({**_valid_structured_output(), "topic": None}, "Schema invalid: topic must be a string"),
        (
            {**_valid_structured_output(), "key_takeaways": "a single string"},
            "Schema invalid: key_takeaways must be a list of strings",
        ),
        (
            {**_valid_structured_output(), "tags": ["AGY", 12]},
            "Schema invalid: tags must be a list of strings",
        ),
        (
            {**_valid_structured_output(), "reuse_contexts": [{}]},
            "Schema invalid: reuse_contexts must be a list of strings",
        ),
        (
            {**_valid_structured_output(), "extra": "unexpected"},
            "Schema invalid: unexpected fields",
        ),
    ],
)
def test_envelope_missing_response_rejects_invalid_structured_output(
    output: object, reason: str
) -> None:
    data = {"status": "SUCCESS", "structured_output": output}
    with pytest.raises(EnrichmentError) as caught:
        enricher_module._unwrap_agy_json_envelope(data, stderr_text="Permission denied")
    error = caught.value
    assert (
        str(error)
        == f"整理结果格式无效（{reason}; AGY status: SUCCESS; signals: denied, permission）"
    )
    assert error.stage == ("schema" if isinstance(output, dict) else "envelope")


@pytest.mark.parametrize(
    "status",
    [
        "ERROR",
        "CANCELED",
        "CANCELLED",
        "INTERRUPTED",
        "INVALID",
        "WAITING",
        "RUNNING",
        "OTHER",
        None,
        "SUCCESS",
    ],
)
def test_failure_envelope_reports_error_and_stderr(status: str | None) -> None:
    data = {"error": "quota exceeded", "structured_output": _valid_structured_output()}
    if status is not None:
        data["status"] = status
    with pytest.raises(EnrichmentError) as caught:
        enricher_module._unwrap_agy_json_envelope(data, stderr_text="Permission denied")
    safe_status = "ERROR" if status in {"OTHER", None, "SUCCESS"} else status
    assert (
        str(caught.value)
        == f"自动整理失败（AGY status: {safe_status}; signals: denied, permission）"
    )
    assert caught.value.stage == "envelope"


@pytest.mark.parametrize("status", ["WAITING", "RUNNING"])
def test_in_progress_envelope_rejects_structured_output_even_without_error(status: str) -> None:
    data = {"status": status, "response": "", "structured_output": _valid_structured_output()}
    with pytest.raises(EnrichmentError, match=rf"自动整理失败（AGY status: {status}）"):
        enricher_module._unwrap_agy_json_envelope(data)


def _use_fake_agy(enricher: AgyEnricher, fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_build = enricher._build_cli_command

    def _wrapped_cmd(
        schema_path: Path, timeout_seconds: int, *, settings_path: Path | None = None
    ) -> list[str]:
        raw = orig_build(schema_path, timeout_seconds, settings_path=settings_path)
        return [sys.executable, str(fake_agy), *raw[1:]]

    monkeypatch.setattr(enricher, "_build_cli_command", _wrapped_cmd)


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
import json, os, shlex, subprocess, sys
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
assert "--model" in args and args[args.index("--model") + 1] == "gemini-4-hydrogen-xhigh"
session = Path.cwd().resolve()
settings_path = Path(args[args.index("--settings") + 1])
assert settings_path.resolve() == session / "settings.json"
settings = json.loads(settings_path.read_text(encoding="utf-8"))
assert settings["agentMode"] == "accept-edits"
assert settings["allowNonWorkspaceAccess"] is False
assert settings["enableTerminalSandbox"] is True
permissions = settings["permissions"]
assert permissions["allow"] == [
    f"read_file({(session / 'schema.json').as_posix()})",
    f"read_file({(session / 'work').as_posix()}/)",
    f"write_file({(session / 'work').as_posix()}/)",
]
assert permissions["ask"] == []
assert permissions["deny"] == [
    "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)", "unsandboxed(*)",
    *(f"{action}_file(/{directory}/)" for directory in ("root", "etc", "app", "home", "proc")
      for action in ("read", "write")),
    f"write_file({(session / '.agents').as_posix()}/)",
    f"write_file({(session / 'settings.json').as_posix()})",
    f"write_file({(session / 'schema.json').as_posix()})",
]
for list_name in ("allow", "ask", "deny"):
    for rule in permissions[list_name]:
        if rule.startswith(("read_file(", "write_file(")) and rule.endswith(")"):
            target = rule.split("(", 1)[1][:-1]
            assert target == "*" or target.startswith("/") or Path(target).is_absolute(), rule
assert (session / "work").is_dir()
hooks = json.loads((session / ".agents" / "hooks.json").read_text(encoding="utf-8"))
group, = next(iter(hooks.values()))["PreToolUse"]
assert group["matcher"] == "*"
hook, = group["hooks"]
assert hook["type"] == "command" and hook["timeout"] == 10
guard = session / ".agents" / "hooks" / "enrichment_guard.py"
assert guard.is_file()
command = hook["command"]
expected = [sys.executable, str(guard)]
if os.name == "nt":
    assert command == subprocess.list2cmdline(expected)
else:
    assert shlex.split(command) == expected
    command = shlex.split(command)
guard_result = subprocess.run(
    command,
    input=json.dumps({"toolCall": {"name": "ReadFile", "args": {"Path": "/app/data/article.md"}}}),
    text=True,
    capture_output=True,
    timeout=10,
    check=True,
)
assert json.loads(guard_result.stdout)["decision"] == "deny"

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
        agy_routine_model="gemini-4-hydrogen-xhigh",
        http_proxy="http://127.0.0.1:7890",
        agy_turn_timeout_seconds=30,
    )
    sem = asyncio.Semaphore(1)
    enricher = AgyEnricher(settings, semaphore=sem)
    _use_fake_agy(enricher, fake_agy, monkeypatch)

    res = await enricher.enrich(_make_sample_article(), existing_tags=["安全"])
    assert res.summary == "子进程 AGY 成功整理。"
    assert res.tags == ["AGY"]
    assert res.topic == "工程安全"


@pytest.mark.parametrize("scenario", ["ok", "cli_error", "cleanup_error"])
async def test_agy_enricher_sets_posix_modes_and_owns_only_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
) -> None:
    chmod = Mock()
    chown = Mock()
    lookup_user = Mock(return_value=("/home/assistant", 1234))
    monkeypatch.setattr(
        enricher_module,
        "os",
        SimpleNamespace(name="posix", chmod=chmod, chown=chown, environ=os.environ),
    )
    monkeypatch.setattr(enricher_module.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(enricher_module, "should_run_as_agy_user", lambda settings: True)
    monkeypatch.setattr(enricher_module, "_lookup_posix_user", lookup_user)
    wrap = Mock(side_effect=lambda cmd, settings, env: ["runuser", "-u", "assistant", "--", *cmd])
    monkeypatch.setattr(enricher_module, "wrap_command_for_agy_user", wrap)

    async def start_fake_process(*cmd: str, **kwargs: object) -> SimpleNamespace:
        assert cmd[:4] == ("runuser", "-u", "assistant", "--")
        if cmd[4] != "rm":
            work = Path(str(kwargs["cwd"])) / "work"
            (work / "nested").mkdir()
            (work / "nested" / "out.md").touch()
            (work / ".hidden").touch()
            return SimpleNamespace(
                returncode=int(scenario == "cli_error"),
                communicate=AsyncMock(return_value=(b"{}", b"note")),
            )

        work = Path(cmd[-1])
        assert cmd[4:] == ("rm", "-rf", "--", str(work))
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == kwargs["stderr"] == asyncio.subprocess.PIPE

        async def clean_work() -> tuple[bytes, bytes]:
            assert (work.parent / "schema.json").is_file()
            assert (work / "nested" / "out.md").is_file()
            assert (work / ".hidden").is_file()
            if scenario == "cleanup_error":
                stderr = f"rm: cannot remove '{work / '.hidden'}': Permission denied"
            else:
                (work / ".hidden").unlink()
                (work / "nested" / "out.md").unlink()
                (work / "nested").rmdir()
                stderr = f"rm: cannot remove '{work}': Permission denied"
            return b"", stderr.encode()

        return SimpleNamespace(returncode=1, communicate=clean_work)

    start_proc = AsyncMock(side_effect=start_fake_process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_proc)
    settings = Settings(agy_bin="fake-agy", agy_user="assistant")
    enricher = AgyEnricher(settings)

    with caplog.at_level(logging.INFO, logger="app.enricher"):
        if scenario == "cli_error":
            with pytest.raises(EnrichmentError, match="自动整理失败（AGY exit code: 1）"):
                await enricher._run_agy_cli("prompt", ENRICHMENT_SCHEMA)
        else:
            assert await enricher._run_agy_cli("prompt", ENRICHMENT_SCHEMA) == _CliOutcome(
                stdout="{}", stderr="note"
            )

    assert start_proc.await_count == 2
    root = Path(start_proc.await_args_list[0].kwargs["cwd"])
    assert wrap.call_args.args[:2] == (["rm", "-rf", "--", str(root / "work")], settings)
    if scenario == "cleanup_error":
        assert (root / "work" / ".hidden").is_file()
        assert "AGY work cleanup failed" in caplog.text
    else:
        assert not root.exists()
        assert "AGY work cleanup" not in caplog.text
    assert (
        "app.enricher",
        logging.WARNING if scenario == "cli_error" else logging.INFO,
        "AGY CLI stderr: note",
    ) in caplog.record_tuples
    assert {call.args for call in chmod.call_args_list} == {
        (root, 0o755),
        (root / "schema.json", 0o644),
        (root / "settings.json", 0o644),
        (root / ".agents", 0o755),
        (root / ".agents" / "hooks", 0o755),
        (root / ".agents" / "hooks" / "enrichment_guard.py", 0o755),
        (root / ".agents" / "hooks.json", 0o644),
        (root / "work", 0o700),
    }
    lookup_user.assert_called_once_with("assistant")
    chown.assert_called_once_with(root / "work", 1234, -1)


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "message"),
    [
        (
            1,
            b"",
            b"Permission denied",
            "自动整理失败（AGY exit code: 1; signals: denied, permission）",
        ),
        (
            0,
            b" \n",
            b"CancelCascadeInvocation requested",
            "整理结果格式无效（Empty response; signals: CancelCascadeInvocation requested）",
        ),
        (2, b"", b"first line\nsecond line", "自动整理失败（AGY exit code: 2）"),
    ],
)
async def test_agy_cli_error_keeps_bounded_stderr_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    returncode: int,
    stdout: bytes,
    stderr: bytes,
    message: str,
) -> None:
    fake_proc = SimpleNamespace(
        returncode=returncode, communicate=AsyncMock(return_value=(stdout, stderr))
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc))
    with pytest.raises(EnrichmentError) as caught:
        await AgyEnricher(Settings(agy_user=""))._run_agy_cli("prompt", ENRICHMENT_SCHEMA)
    assert str(caught.value) == message
    assert (
        "app.enricher",
        logging.WARNING,
        f"AGY CLI stderr: {stderr.decode()}",
    ) in caplog.record_tuples


async def test_agy_cli_logs_stderr_at_warning_for_empty_response_without_signals(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake_proc = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(b'{"status":"SUCCESS","response":""}', b"note")),
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc))
    with pytest.raises(
        EnrichmentError, match="整理结果格式无效（Empty response; AGY status: SUCCESS）"
    ):
        await AgyEnricher(Settings(agy_user="")).enrich(_make_sample_article())
    assert ("app.enricher", logging.WARNING, "AGY CLI stderr: note") in caplog.record_tuples


async def test_agy_soft_denial_preserves_archive_and_retryability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-agy-test-value")
    fake_agy = tmp_path / "canceling agy.py"
    fake_agy.write_text(
        """\
import sys

sys.stdin.buffer.read()
print('{"status":"SUCCESS","response":"","usage":"stdout: private-model-value"}')
print('Print mode: soft-denying tool confirmation "ReadFile"', file=sys.stderr)
print('CancelCascadeInvocation requested', file=sys.stderr)
print('noise: secret-agy-test-value', file=sys.stderr)
""",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        agy_bin=sys.executable,
        agy_user="",
        web_password="test-web-password",
        session_secret="test-session-secret",
        mcp_bearer_token="test-mcp-token",
    )
    enricher = AgyEnricher(settings)
    _use_fake_agy(enricher, fake_agy, monkeypatch)
    storage = ArticleStorage(data_dir)
    storage.init_db()
    article_id = "art_cancelled"
    markdown = f"完整归档原文。\n\n![原图](/media/{article_id}/img.jpg)"
    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/CancelEnrich01",
        original_url="https://mp.weixin.qq.com/s/CancelEnrich01",
        title="AGY 拒绝读取文件",
        official_account="测试公众号",
        markdown_content=markdown,
        article_id=article_id,
        image_count=1,
    )
    image = Path(art.markdown_path).parent / "images" / "img.jpg"
    image.parent.mkdir()
    image.write_bytes(b"original image data")

    with caplog.at_level(logging.WARNING, logger="app.enricher"):
        with pytest.raises(EnrichmentError) as exc_info:
            await enricher.enrich(art)
    expected = (
        f"整理结果格式无效（Empty response; AGY status: SUCCESS; signals: {_SOFT_DENIAL_SIGNALS}）"
    )
    assert str(exc_info.value) == expected
    assert sanitize_enrichment_error(expected) == expected
    [(logger_name, level, message)] = caplog.record_tuples
    assert (logger_name, level) == ("app.enricher", logging.WARNING)
    assert message.splitlines() == [
        'AGY CLI stderr: Print mode: soft-denying tool confirmation "ReadFile"',
        "CancelCascadeInvocation requested",
        "noise: [REDACTED]",
    ]
    assert "secret-agy-test-value" not in caplog.text
    assert "noise:" not in str(exc_info.value)

    service = ArticleService(
        settings=settings, storage=storage, scraper=ArticleScraper(data_dir), enricher=enricher
    )
    updated = await service.enrich_article_now(art.id)
    assert updated.status == "unenriched"
    assert updated.enrichment_error == str(exc_info.value)
    with closing(sqlite3.connect(storage.db_path)) as conn:
        assert conn.execute(
            "SELECT enrichment_error FROM articles WHERE id = ?", (art.id,)
        ).fetchone() == (expected,)
    assert updated.markdown_content == markdown
    assert updated.image_count == 1
    archive = Path(updated.markdown_path).read_text(encoding="utf-8")
    assert archive.partition("\n---\n\n")[2] == markdown
    assert image.read_bytes() == b"original image data"
    assert storage.get_article(art.id) == updated
    assert [a.id for a in storage.list_unenriched()] == [art.id]

    client = TestClient(create_app(settings=settings, service=service))
    client.post("/login", data={"password": settings.web_password, "next": "/"})
    page = client.get(f"/articles/{art.id}")
    assert page.status_code == 200
    assert expected in unescape(page.text)
    capture = client.post("/api/capture", json={"url": art.canonical_url})
    assert capture.status_code == 200
    assert capture.json()["article"]["enrichment_error"] == expected
    mcp = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {settings.mcp_bearer_token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_article", "arguments": {"article_id": art.id}},
        },
    )
    assert mcp.status_code == 200
    result = mcp.json()["result"]
    assert result["structuredContent"]["enrichment_error"] == expected
    assert json.loads(result["content"][0]["text"])["enrichment_error"] == expected
    for visible in (str(exc_info.value), page.text, capture.text, mcp.text):
        for raw in (
            "noise:",
            "stderr:",
            "stdout:",
            "preview=",
            "secret-agy-test-value",
            "private-model-value",
        ):
            assert raw not in visible
    assert "private-model-value" not in caplog.text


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


async def test_sparse_text_image_only_article_stages_images_into_work_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import enrichment_guard

    data_dir = tmp_path / "data"
    storage = ArticleStorage(data_dir)
    storage.init_db()
    article_id = "8bce802fe46b7d49"
    markdown = "\n\n".join(f"![](/media/{article_id}/img_00{i}.jpg)" for i in range(1, 4))
    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/ImageOnly01",
        original_url="https://mp.weixin.qq.com/s/ImageOnly01",
        title="这些才是邪修学英语的方法！",
        official_account="戏谑江湖",
        markdown_content=markdown,
        article_id=article_id,
        image_count=3,
    )
    images_dir = Path(art.markdown_path).parent / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, 4):
        (images_dir / f"img_00{i}.jpg").write_bytes(f"jpeg-bytes-{i}".encode())

    fake_agy = tmp_path / "fake_agy_multimodal.py"
    fake_agy.write_text(
        """
import json, re, sys
from pathlib import Path

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
prompt = sys.stdin.read()

session_dir = Path.cwd()
work_media = session_dir / "work" / "media"
staged_files = sorted(p.name for p in work_media.iterdir()) if work_media.is_dir() else []
assert staged_files == ["img_001.jpg", "img_002.jpg", "img_003.jpg"], staged_files
for name in staged_files:
    assert str((work_media / name).resolve()) in prompt
assert "已隔离的本地文章图片" in prompt
assert "先使用 `read_file` 读取下方" in prompt

payload = {
    "summary": "通过图片提取的英语学习方法总结。",
    "key_takeaways": ["要点一", "要点二"],
    "tags": ["英语学习", "学习方法"],
    "reuse_contexts": ["备考复习英语方法时查阅"],
    "topic": "语言学习",
}
print(json.dumps({"status": "SUCCESS", "structured_output": payload}, ensure_ascii=False))
""",
        encoding="utf-8",
    )

    settings = Settings(data_dir=data_dir, agy_bin=sys.executable, agy_user="")
    enricher = AgyEnricher(settings)
    _use_fake_agy(enricher, fake_agy, monkeypatch)

    # Verify guard allows staged paths inside work/media while denying original data_dir images
    session_root = tmp_path / "guard_session"
    (session_root / "work" / "media").mkdir(parents=True)
    assert enrichment_guard.evaluate(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "read_file",
                "args": {"AbsolutePath": str(session_root / "work" / "media" / "img_001.jpg")},
            },
        },
        session_root,
    ) == ("allow", "")
    assert (
        enrichment_guard.evaluate(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "read_file",
                    "args": {"AbsolutePath": str(images_dir / "img_001.jpg")},
                },
            },
            session_root,
        )[0]
        == "deny"
    )

    result = await enricher.enrich(art, existing_tags=["英语学习"])
    assert result.summary == "通过图片提取的英语学习方法总结。"
    assert result.key_takeaways == ["要点一", "要点二"]
    assert result.topic == "语言学习"


async def test_text_rich_article_with_images_keeps_no_tool_prompt(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    storage = ArticleStorage(data_dir)
    storage.init_db()
    article_id = "art_text_rich"
    long_body = "这是非常充实的架构与工程实践分析正文段落。" * 20
    markdown = f"{long_body}\n\n![](/media/{article_id}/img_001.jpg)"
    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/TextRich01",
        original_url="https://mp.weixin.qq.com/s/TextRich01",
        title="长文配图测试",
        official_account="工程笔记",
        markdown_content=markdown,
        article_id=article_id,
        image_count=1,
    )
    images_dir = Path(art.markdown_path).parent / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    (images_dir / "img_001.jpg").write_bytes(b"img")

    captured_prompts: list[str] = []

    async def runner(prompt: str) -> dict:
        captured_prompts.append(prompt)
        return _VALID_PAYLOAD

    enricher = AgyEnricher(Settings(data_dir=data_dir), runner=runner)
    await enricher.enrich(art)
    assert "严禁读取本地文件或访问 `/media/...` 图片链接" in captured_prompts[0]
    assert "已隔离的本地文章图片" not in captured_prompts[0]


def test_collect_local_article_images_filters_unsafe_and_enforces_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    article_id = "art_caps_01"
    other_id = "other_article"
    images_dir = data_dir / "articles" / article_id / "images"
    other_dir = data_dir / "articles" / other_id / "images"
    images_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    (other_dir / "secret.jpg").write_bytes(b"secret")
    outside_file = tmp_path / "outside.jpg"
    outside_file.write_bytes(b"outside")
    symlink_candidate = images_dir / "escape.jpg"
    try:
        os.symlink(outside_file, symlink_candidate)
        symlink_supported = True
    except OSError:
        symlink_supported = False

    monkeypatch.setattr(enricher_module, "_MAX_ENRICHMENT_IMAGES", 2)
    monkeypatch.setattr(enricher_module, "_MAX_ENRICHMENT_IMAGE_BYTES", 10)
    monkeypatch.setattr(enricher_module, "_MAX_ENRICHMENT_TOTAL_IMAGE_BYTES", 15)

    (images_dir / "img_001.jpg").write_bytes(b"12345678")  # 8 bytes -> selected
    (images_dir / "img_002.jpg").write_bytes(
        b"12345678901"
    )  # 11 bytes (> per-image cap) -> skipped
    (images_dir / "img_003.jpg").write_bytes(b"1234567")  # 7 bytes (8+7=15) -> selected
    (images_dir / "img_004.jpg").write_bytes(b"1234")  # would exceed count cap (2)

    lines = [
        f"![foreign](/media/{other_id}/secret.jpg)",
        f"![missing](/media/{article_id}/missing.jpg)",
        f"![dup1](/media/{article_id}/img_001.jpg)",
        f"![dup2](/media/{article_id}/img_001.jpg)",
        f"![big](/media/{article_id}/img_002.jpg)",
        f"![ok2](/media/{article_id}/img_003.jpg)",
        f"![ok3](/media/{article_id}/img_004.jpg)",
    ]
    if symlink_supported:
        lines.append(f"![sym](/media/{article_id}/escape.jpg)")

    article = ArticleDetail(
        id=article_id,
        canonical_url="https://mp.weixin.qq.com/s/Caps01",
        original_url="https://mp.weixin.qq.com/s/Caps01",
        title="上限与路径过滤测试",
        official_account="测试号",
        publish_time=None,
        source_type="wechat",
        first_captured_at="2026-12-16T00:00:00+00:00",
        last_captured_at="2026-12-16T00:00:00+00:00",
        markdown_content="\n".join(lines),
        markdown_path=str(data_dir / "articles" / article_id / "article.md"),
    )

    selected, total = enricher_module._collect_local_article_images(article, data_dir)
    assert total == 4
    assert [p.name for p in selected] == ["img_001.jpg", "img_003.jpg"]

    prompt = AgyEnricher(Settings(data_dir=data_dir)).build_prompt(
        article, [], staged_image_paths=selected, total_image_count=total
    )
    assert "原文共 4 张本地图片，已按上限提供前 2 张" in prompt
