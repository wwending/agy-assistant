"""Automated Enrichment via host-installed Antigravity (`agy`) CLI (ADR-0005)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable

from app.agy_runner import build_sanitized_env, wrap_command_for_agy_user
from app.config import Settings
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


def _clean_string_list(items: list[Any], deduplicate: bool = False) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        if deduplicate:
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
        result.append(text)
    return result


def _unwrap_agy_json_envelope(data: dict[str, Any]) -> dict[str, Any]:
    """Unwrap `agy --output-format json` response envelopes while accepting direct schema dicts."""
    # Direct enrichment payload (e.g. from unit test mocks or unwrapped JSON)
    if "summary" in data and ("key_takeaways" in data or "tags" in data or "topic" in data):
        return data

    # Standard `agy --output-format json` wrapper:
    # {"conversation_id": "...", "status": "SUCCESS", "response": "<json string>", ...}
    if "response" in data or "status" in data:
        status = str(data.get("status") or "").strip().upper()
        error_msg = str(data.get("error") or "").strip()
        if status in {"ERROR", "CANCELED", "INTERRUPTED", "INVALID"} or (
            error_msg and not data.get("response")
        ):
            raise EnrichmentError(
                f"AGY CLI returned failure status '{status or 'ERROR'}': {error_msg or 'unknown error'}"
            )

        inner = data.get("response")
        if isinstance(inner, dict):
            return inner
        if isinstance(inner, str):
            cleaned = _strip_json_fences(inner)
            if not cleaned:
                raise EnrichmentError("AGY CLI JSON envelope contained an empty 'response'.")
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise EnrichmentError(
                    f"AGY CLI 'response' field is not valid JSON: {exc}; preview={cleaned[:200]!r}"
                ) from exc
            if not isinstance(parsed, dict):
                raise EnrichmentError("AGY CLI 'response' JSON must be an object.")
            return parsed
        raise EnrichmentError(
            f"Unsupported 'response' field type in AGY JSON envelope: {type(inner).__name__}"
        )

    return data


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
            self.settings.agy_turn_timeout_seconds
            or self.settings.codex_timeout_seconds
            or 180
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
            except FileNotFoundError as exc:
                missing = exc.filename or (cmd[0] if cmd else self.settings.agy_bin)
                raise EnrichmentError(
                    f"Required binary not found for AGY enrichment: '{missing}'"
                ) from exc
            except Exception as exc:
                raise EnrichmentError(f"Failed to launch AGY CLI: {exc}") from exc

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(input=prompt.encode("utf-8")),
                    timeout=timeout + 15,
                )
            except asyncio.TimeoutError as exc:
                try:
                    proc.kill()
                    await proc.communicate()
                except Exception:
                    pass
                raise EnrichmentError(
                    f"AGY CLI timed out after {timeout}s"
                ) from exc

            stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

            if proc.returncode != 0:
                detail = stderr_text or stdout_text or f"exit code {proc.returncode}"
                raise EnrichmentError(
                    f"AGY CLI failed (exit {proc.returncode}): {detail[:500]}"
                )

            if stdout_text:
                return stdout_text

            raise EnrichmentError("AGY CLI completed without producing any output.")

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
            raise EnrichmentError(f"Enrichment runner raised an error: {exc}") from exc

        if isinstance(raw_output, EnrichmentResult):
            return raw_output

        if isinstance(raw_output, dict):
            data = raw_output
        elif isinstance(raw_output, str):
            cleaned = _strip_json_fences(raw_output)
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise EnrichmentError(
                    f"AGY CLI returned invalid JSON: {exc}; preview={cleaned[:200]!r}"
                ) from exc
        else:
            raise EnrichmentError(
                f"Unsupported enrichment output type: {type(raw_output).__name__}"
            )

        if not isinstance(data, dict):
            raise EnrichmentError("Enrichment output JSON must be an object.")

        data = _unwrap_agy_json_envelope(data)
        if not isinstance(data, dict):
            raise EnrichmentError("Enrichment output JSON must be an object.")

        try:
            return EnrichmentResult(
                summary=str(data.get("summary", "")).strip(),
                key_takeaways=_clean_string_list(list(data.get("key_takeaways", []))),
                tags=_clean_string_list(list(data.get("tags", [])), deduplicate=True),
                reuse_contexts=_clean_string_list(list(data.get("reuse_contexts", []))),
                topic=str(data.get("topic", "")).strip(),
            )
        except Exception as exc:
            raise EnrichmentError(f"Failed to validate EnrichmentResult: {exc}") from exc


# Backwards-compatible alias kept for existing callers and tests (ADR-0005).
CodexEnricher = AgyEnricher
