from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app import enricher as enricher_module
from app.config import Settings
from app.enricher import ENRICHMENT_SCHEMA, AgyEnricher, CodexEnricher, EnrichmentError, _CliOutcome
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
        "严禁调用任何工具或 MCP 服务器",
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


def _valid_structured_output() -> dict:
    return {
        "summary": "来自结构化输出",
        "key_takeaways": ["结构化要点"],
        "tags": ["AGY"],
        "reuse_contexts": [],
        "topic": "测试",
    }


@pytest.mark.parametrize("response", ["", "  \n", None, {}])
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
    "output",
    [
        None,
        [],
        {},
        {"summary": "partial"},
        {**_valid_structured_output(), "summary": "  \n"},
        {**_valid_structured_output(), "summary": 12},
        {**_valid_structured_output(), "topic": None},
        {**_valid_structured_output(), "key_takeaways": "a single string"},
        {**_valid_structured_output(), "tags": ["AGY", 12]},
        {**_valid_structured_output(), "reuse_contexts": [{}]},
        {**_valid_structured_output(), "extra": "unexpected"},
    ],
)
def test_envelope_missing_response_rejects_invalid_structured_output(output: object) -> None:
    data = {"status": "SUCCESS", "structured_output": output}
    with pytest.raises(EnrichmentError, match=r"status=SUCCESS.*stderr: denied"):
        enricher_module._unwrap_agy_json_envelope(data, stderr_text="Permission denied")


@pytest.mark.parametrize(
    "status", ["ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING", "OTHER", None]
)
def test_failure_envelope_reports_error_and_stderr(status: str | None) -> None:
    data = {"error": "quota exceeded", "structured_output": _valid_structured_output()}
    if status is not None:
        data["status"] = status
    with pytest.raises(
        EnrichmentError, match=rf"status={status or 'ERROR'}.*quota exceeded.*denied"
    ):
        enricher_module._unwrap_agy_json_envelope(data, stderr_text="Permission denied")


@pytest.mark.parametrize("status", ["WAITING", "RUNNING"])
def test_in_progress_envelope_rejects_structured_output_even_without_error(status: str) -> None:
    data = {"status": status, "response": "", "structured_output": _valid_structured_output()}
    with pytest.raises(EnrichmentError, match=rf"failure status={status}"):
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
assert "--output-format" in args and args[args.index("--output-format") + 1] == "json"
assert "--disable-slash-commands" in args
assert "--model" in args and args[args.index("--model") + 1] == "gemini-3.8-flash-medium"
session = Path.cwd()
settings_path = Path(args[args.index("--settings") + 1])
assert settings_path == session / "settings.json"
settings = json.loads(settings_path.read_text(encoding="utf-8"))
assert settings["agentMode"] == "accept-edits"
assert settings["allowNonWorkspaceAccess"] is False
assert settings["enableTerminalSandbox"] is True
permissions = settings["permissions"]
assert permissions["allow"] == ["read_file(schema.json)", "read_file(work/)", "write_file(work/)"]
assert permissions["ask"] == []
assert permissions["deny"] == [
    "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)", "unsandboxed(*)",
    *(f"{action}_file(/{directory}/)" for directory in ("root", "etc", "app", "home", "proc")
      for action in ("read", "write")),
    "write_file(.agents/)", "write_file(settings.json)", "write_file(schema.json)",
]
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
        agy_routine_model="gemini-3.8-flash-medium",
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
            with pytest.raises(EnrichmentError, match=r"AGY CLI failed \(exit 1\)"):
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
        (1, b"", b"Permission denied", r"failed \(exit 1\).*denied"),
        (
            0,
            b" \n",
            b"CancelCascadeInvocation requested",
            "without producing any output.*CancelCascadeInvocation",
        ),
        (2, b"", b"first line\nsecond line", "first line second line"),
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
    with pytest.raises(EnrichmentError, match=message):
        await AgyEnricher(Settings(agy_user=""))._run_agy_cli("prompt", ENRICHMENT_SCHEMA)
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
    with pytest.raises(EnrichmentError, match="status=SUCCESS.*stderr: note"):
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
print('{"status":"SUCCESS","response":""}')
print('Print mode: soft-denying tool confirmation "ReadFile"', file=sys.stderr)
print('CancelCascadeInvocation requested', file=sys.stderr)
print('noise: secret-agy-test-value', file=sys.stderr)
""",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, agy_bin=sys.executable, agy_user="")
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
        with pytest.raises(
            EnrichmentError, match=r"status=SUCCESS.*soft-denying.*CancelCascadeInvocation"
        ) as exc_info:
            await enricher.enrich(art)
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
    assert updated.markdown_content == markdown
    assert updated.image_count == 1
    archive = Path(updated.markdown_path).read_text(encoding="utf-8")
    assert archive.partition("\n---\n\n")[2] == markdown
    assert image.read_bytes() == b"original image data"
    assert storage.get_article(art.id) == updated
    assert [a.id for a in storage.list_unenriched()] == [art.id]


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
