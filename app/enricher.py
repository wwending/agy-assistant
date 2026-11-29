"""Automated Enrichment via host-installed Antigravity (`agy`) CLI (ADR-0005)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.agy_runner import build_sanitized_env, wrap_command_for_agy_user
from app.config import Settings
from app.enrichment_diagnostics import (
    ENRICHMENT_FAILED,
    ENRICHMENT_TIMEOUT,
    INVALID_FORMAT,
    json_error_detail,
    sanitize_enrichment_error,
)
from app.models import ArticleDetail, EnrichmentResult

# Intentionally NO minItems / maxItems caps so the model adapts depth naturally to each Article.
ENRICHMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "key_takeaways": {
            "type": "array",
            "items": {"type": "string"},
        },
        "tags": {
            "type": "array",
            "items": {"type": "string"},
        },
        "reuse_contexts": {
            "type": "array",
            "items": {"type": "string"},
        },
        "topic": {"type": "string"},
    },
    "required": ["summary", "key_takeaways", "tags", "reuse_contexts", "topic"],
    "additionalProperties": False,
}


class EnrichmentError(Exception):
    """Raised when AGY CLI Enrichment fails, times out, or returns invalid output."""

    def __init__(
        self, message: str, *, stage: str = "runner", error_type: str = "EnrichmentError"
    ) -> None:
        super().__init__(sanitize_enrichment_error(message) or ENRICHMENT_FAILED)
        self.stage = stage
        self.error_type = error_type


_JSON_DECODER = json.JSONDecoder()
_OPENING_FENCE = re.compile(r"```(?:json)?(?=\s|[\[{]|```|$)", re.IGNORECASE)
_CLOSING_FENCE = re.compile(r"^[ \t]*```[ \t]*\r?$", re.MULTILINE)
_JSON_FENCE = re.compile(r"```[ \t]*json\b", re.IGNORECASE)
_FENCED_BLOCK = re.compile(r"```[^\n`]*\r?\n(.*?)```", re.DOTALL)
_JSON_STRUCTURE_START = re.compile(r"[\[{]")
_FAILURE_STATUSES = {"ERROR", "CANCELED", "INTERRUPTED", "INVALID"}


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    fence_match = re.match(
        r"^```(?:json)?\s*(.*?)\s*```$",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if fence_match:
        return fence_match.group(1).strip()
    return text


def _clean_string_list(items: list[str], deduplicate: bool = False) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = item.strip()
        if not text:
            continue
        if deduplicate:
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
        result.append(text)
    return result


def _invalid_format(
    detail: str, *, stage: str, error_type: str = "EnrichmentError"
) -> EnrichmentError:
    return EnrichmentError(f"{INVALID_FORMAT}（{detail}）", stage=stage, error_type=error_type)


def _invalid_json(exc: json.JSONDecodeError, *, stage: str) -> EnrichmentError:
    return _invalid_format(
        json_error_detail(exc, outer=stage == "outer_json"),
        stage=stage,
        error_type=type(exc).__name__,
    )


def _validate_schema(data: dict[str, Any]) -> dict[str, Any]:
    required = ENRICHMENT_SCHEMA["required"]
    for field in required:
        if field not in data:
            raise _invalid_format(f"Schema invalid: missing field {field}", stage="schema")
    if len(data) != len(required):
        raise _invalid_format("Schema invalid: unexpected fields", stage="schema")

    for field, spec in ENRICHMENT_SCHEMA["properties"].items():
        value = data[field]
        if spec["type"] == "string":
            if not isinstance(value, str):
                raise _invalid_format(f"Schema invalid: {field} must be a string", stage="schema")
        elif not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise _invalid_format(
                f"Schema invalid: {field} must be a list of strings", stage="schema"
            )
    return data


def _is_json_value(text: str) -> bool:
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    except (ValueError, RecursionError):
        # Treat JSON beyond the parser's size or nesting limits as ambiguous.
        return True
    return True


def _has_unwrapped_json(segment: str) -> bool:
    try:
        _, end = _JSON_DECODER.raw_decode(segment)
    except json.JSONDecodeError:
        pass
    except (ValueError, RecursionError):
        return True
    else:
        if end == len(segment) or segment[end].isspace():
            return True

    lines = map(str.strip, segment.splitlines())
    if any(_is_json_value(line) for line in lines if line):
        return True
    for candidate in _JSON_STRUCTURE_START.finditer(segment):
        try:
            _JSON_DECODER.raw_decode(segment, candidate.start())
        except json.JSONDecodeError:
            continue
        except (ValueError, RecursionError):
            pass
        return True
    return False


def _contains_extra_json(tail: str) -> bool:
    if tail.startswith(("{", "[", "```")) or _JSON_FENCE.search(tail) or _is_json_value(tail):
        return True
    if _has_unwrapped_json(tail):
        return True
    return any(
        _has_unwrapped_json(block.group(1).strip()) for block in _FENCED_BLOCK.finditer(tail)
    )


def _parse_response(raw: str) -> dict[str, Any]:
    text = raw.strip()
    body = text
    after_fence = len(text)
    if opening := _OPENING_FENCE.match(text):
        text = text[opening.end() :].lstrip()
        if closing := _CLOSING_FENCE.search(text):
            body = text[: closing.start()]
            after_fence = closing.end()
        elif text.endswith("```"):
            body = text[:-3]  # Also accept whole-string fences on a single line.
            after_fence = len(text)
        elif not text:
            body = ""
        else:
            raise _invalid_format("Unclosed response fence", stage="response_json")

    if not body.strip():
        raise _invalid_format("Empty response", stage="response_json")
    try:
        parsed, end = _JSON_DECODER.raw_decode(body)
    except json.JSONDecodeError as exc:
        raise _invalid_json(exc, stage="response_json") from None
    except (ValueError, RecursionError) as exc:
        raise _invalid_format(
            "Response JSON exceeds parser limits",
            stage="response_json",
            error_type=type(exc).__name__,
        ) from None
    if not isinstance(parsed, dict):
        raise _invalid_format("Response JSON must be an object", stage="response_json")
    _validate_schema(parsed)

    # Check each side of the closing fence so prose on one side cannot mask JSON on the other.
    for offset, remainder in ((end, body[end:]), (after_fence, text[after_fence:])):
        tail = remainder.lstrip()
        if tail and _contains_extra_json(tail.rstrip()):
            pos = offset + len(remainder) - len(tail)
            raise _invalid_json(
                json.JSONDecodeError("Extra data", text, pos), stage="response_tail"
            )
    return parsed


def _unwrap_agy_json_envelope(data: dict[str, Any]) -> dict[str, Any]:
    """Unwrap `agy --output-format json` response envelopes while accepting direct schema dicts."""
    # Direct enrichment payload (e.g. from unit test mocks or unwrapped JSON)
    if "summary" in data and ("key_takeaways" in data or "tags" in data or "topic" in data):
        return _validate_schema(data)

    # Standard `agy --output-format json` wrapper:
    # {"conversation_id": "...", "status": "SUCCESS", "response": "<json string>", ...}
    if "response" in data or "status" in data:
        raw_status = data.get("status")
        status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
        error = data.get("error")
        if isinstance(error, str):
            error = error.strip()
        inner = data.get("response")
        if status in _FAILURE_STATUSES or (error and not inner):
            safe_status = status if status in _FAILURE_STATUSES else "ERROR"
            raise EnrichmentError(
                f"{ENRICHMENT_FAILED}（AGY status: {safe_status}）", stage="envelope"
            )

        if isinstance(inner, dict):
            return _validate_schema(inner)
        if isinstance(inner, str):
            return _parse_response(inner)
        raise _invalid_format("Unsupported response type", stage="envelope")

    return _validate_schema(data)


class AgyEnricher:
    """Invoke host `agy` CLI in non-interactive structured JSON mode to enrich an Article."""

    def __init__(
        self,
        settings: Settings,
        runner: Callable[..., Any] | None = None,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.settings = settings
        self._runner = runner
        self._semaphore = semaphore

    def build_prompt(self, article: ArticleDetail, existing_tags: list[str]) -> str:
        """Build the Enrichment prompt passing full original Markdown and soft-reference tags."""
        tags_hint = "、".join(existing_tags) if existing_tags else "（当前知识库尚无已有标签）"
        publish_line = article.publish_time or "未知"

        return (
            "你是一个私人知识库整理助手。请阅读下面完整保存的文章原文，提取结构化的知识整理结果，"
            "严格按照给定的 JSON Schema 输出纯 JSON（不要输出任何额外说明或 Markdown 代码块）。\n\n"
            "整理要求：\n"
            "1. 语言：使用与文章一致的中文（保留关键英文专业术语），表达精炼、准确、不空泛。\n"
            "2. `summary`：用 1-3 句话概括文章核心论点、背景与结论（TL;DR）。\n"
            "3. `key_takeaways`：提炼有信息密度的核心观点、方法论、数据或事实。"
            "不要强行凑数，也不要人为截断；根据文章实际篇幅与深度自然决定条数（短文可以 1-2 条，深度长文可以 8 条以上）。\n"
            "4. `tags`：提炼便于未来检索的核心主题标签。倾向使用简洁、凝练的核心主题词，避免拆成过多零散碎片词；"
            "同时不设硬性数量上下限，完全根据文章实际涉及的概念自由决定。"
            "下方列出知识库已有标签，仅作为软参考以减少无意义的同义词漂移；如文章涉及新领域或更精准的词，请自由新增，不要被已有标签束缚。\n"
            "5. `reuse_contexts`：列出具体的复用场景（例如：写作某类主题、做架构决策、复盘某个问题时为何/如何翻出这篇文章）。\n"
            "6. `topic`：给出一个简洁的高层主题归类（如：AI工程、个人效率、投资思考、系统架构等）。\n\n"
            f"知识库已有标签（仅软参考）：{tags_hint}\n\n"
            "=== 文章元数据 ===\n"
            f"标题：{article.title}\n"
            f"公众号/来源：{article.official_account}\n"
            f"发布时间：{publish_line}\n"
            f"来源类型：{article.source_type}\n"
            "=== 文章完整原文（Markdown） ===\n"
            f"{article.markdown_content}\n"
        )

    def _build_cli_command(self, schema_path: Path, timeout_seconds: int) -> list[str]:
        """Build the raw `agy` CLI command list (prompt is piped cleanly via stdin)."""
        model = (self.settings.agy_routine_model or "gemini-3.8-flash-medium").strip()
        return [
            self.settings.agy_bin,
            "--json-schema",
            str(schema_path),
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--model",
            model,
            "--print-timeout",
            f"{timeout_seconds}s",
        ]

    async def _run_agy_cli(self, prompt: str, schema: dict[str, Any]) -> str:
        timeout = int(
            self.settings.agy_turn_timeout_seconds or self.settings.codex_timeout_seconds or 180
        )

        with tempfile.TemporaryDirectory(prefix="wechat-kb-agy-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            schema_path = tmp_path / "schema.json"
            schema_path.write_text(
                json.dumps(schema, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if os.name != "nt":
                try:
                    os.chmod(tmp_path, 0o755)
                    os.chmod(schema_path, 0o644)
                except OSError:
                    pass

            env = build_sanitized_env(self.settings)
            raw_cmd = self._build_cli_command(schema_path, timeout_seconds=timeout)
            cmd = wrap_command_for_agy_user(raw_cmd, self.settings, env)

            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(tmp_path),
                    env=env,
                )
            except FileNotFoundError:
                raise EnrichmentError(
                    f"{ENRICHMENT_FAILED}（AGY binary missing）",
                    stage="launch",
                    error_type="FileNotFoundError",
                ) from None
            except Exception as exc:
                raise EnrichmentError(
                    f"{ENRICHMENT_FAILED}（AGY launch failed）",
                    stage="launch",
                    error_type=type(exc).__name__,
                ) from None

            wait_seconds = timeout + 15
            try:
                stdout_bytes, _ = await asyncio.wait_for(
                    proc.communicate(input=prompt.encode("utf-8")),
                    timeout=wait_seconds,
                )
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.communicate()
                except Exception:
                    pass
                raise EnrichmentError(
                    f"{ENRICHMENT_TIMEOUT}（AGY wait: {wait_seconds}s）",
                    stage="communicate",
                    error_type="TimeoutError",
                ) from None

            if proc.returncode != 0:
                raise EnrichmentError(
                    f"{ENRICHMENT_FAILED}（AGY exit code: {proc.returncode}）", stage="exit"
                )

            stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
            if stdout_text:
                return stdout_text

            raise _invalid_format("Empty response", stage="stdout")

    async def _invoke_runner(self, prompt: str, schema: dict[str, Any]) -> Any:
        if self._runner is None:
            if self._semaphore is not None:
                async with self._semaphore:
                    return await self._run_agy_cli(prompt, schema)
            return await self._run_agy_cli(prompt, schema)

        sig = inspect.signature(self._runner)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        has_varargs = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
        if has_varargs or len(params) >= 2:
            outcome = self._runner(prompt, schema)
        else:
            outcome = self._runner(prompt)

        if inspect.isawaitable(outcome):
            return await outcome
        return outcome

    async def enrich(
        self,
        article: ArticleDetail,
        existing_tags: list[str] | None = None,
    ) -> EnrichmentResult:
        """Run AGY CLI Enrichment on an Article and return a validated EnrichmentResult."""
        prompt = self.build_prompt(article, existing_tags or [])
        try:
            raw_output = await self._invoke_runner(prompt, ENRICHMENT_SCHEMA)
        except EnrichmentError:
            raise
        except Exception as exc:
            raise EnrichmentError(
                f"{ENRICHMENT_FAILED}（Runner failed）",
                stage="runner",
                error_type=type(exc).__name__,
            ) from None

        if isinstance(raw_output, EnrichmentResult):
            raw_output = dict(raw_output)

        if isinstance(raw_output, dict):
            data = raw_output
        elif isinstance(raw_output, str):
            cleaned = _strip_json_fences(raw_output)
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise _invalid_json(exc, stage="outer_json") from None
            except (ValueError, RecursionError) as exc:
                raise _invalid_format(
                    "Outer JSON exceeds parser limits",
                    stage="outer_json",
                    error_type=type(exc).__name__,
                ) from None
        else:
            raise _invalid_format("Unsupported output type", stage="outer_json")

        if not isinstance(data, dict):
            raise _invalid_format("Outer JSON must be an object", stage="outer_json")

        data = _unwrap_agy_json_envelope(data)
        return EnrichmentResult(
            summary=data["summary"].strip(),
            key_takeaways=_clean_string_list(data["key_takeaways"]),
            tags=_clean_string_list(data["tags"], deduplicate=True),
            reuse_contexts=_clean_string_list(data["reuse_contexts"]),
            topic=data["topic"].strip(),
        )


# Backwards-compatible alias kept for existing callers and tests (ADR-0005).
CodexEnricher = AgyEnricher
