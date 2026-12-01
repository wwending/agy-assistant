"""Orchestration service for generating, persisting, and serving Daily Briefings (ADR-0011)."""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from app.agy_runner import AgyRunner, resolve_model_name
from app.backends import ChatBackend, is_backend_enabled
from app.briefings import (
    BriefingStore,
    DailyBriefingDetail,
    build_safe_teaser,
    shanghai_today_str,
    validate_briefing_date,
)
from app.config import Settings

logger = logging.getLogger(__name__)

DAILY_BRIEFING_JOB_NAME = "daily-briefing"
MIN_FALLBACK_BODY_CHARS = 400
MAX_TEASER_LEN = 1200

DEFAULT_DAILY_BRIEFING_PROMPT = (
    "请执行每日深度早报例行任务（严格参考 daily-briefing 技能）：\n"
    "1. 先调用 `daily-briefing.list_recent_briefings(limit=14)` 查看近 14 期已归档简报的主题与「每日知识」，"
    "避免重复近期已讲过的知识概念或昨天已报道的旧闻；\n"
    "2. 联网检索过去 24 小时内的最新高价值动态，涵盖四大板块：AI/科技重要动态、编程开发相关更新、"
    "值得关注的重要新闻，以及一条每日值得学习的知识；\n"
    "3. 撰写目标阅读时长 8–10 分钟（约 3,800–5,200 中文字符）的完整 Markdown 深度正文，"
    "对重要事项逐一说明「发生了什么 / 为什么值得关注 / 实际影响」，并对正文首次出现的专业术语或缩写紧跟一句通俗随文解释；\n"
    "4. 调用 `daily-briefing.save_daily_briefing` 将完整正文、标题、单条导读（<=1200 字）、今日知识主题与标签落盘归档；\n"
    "5. 最终回复中**只输出那条 <=1200 字的单条精简导读**（提醒用户回复 `/brief` 查看全文），不要在最终回复里重复粘贴整篇长文。"
)

GenerationStatus = Literal[
    "already_exists",
    "generated",
    "generated_fallback_saved",
    "disabled",
    "failed",
]


@dataclass
class BriefingGenerationResult:
    """Outcome of a single Daily Briefing generation attempt."""

    status: GenerationStatus
    date: str
    briefing: DailyBriefingDetail | None = None
    teaser: str = ""
    error: str | None = None


def _runner_accepts_timeout(runner: object) -> bool:
    run_turn = getattr(runner, "run_turn", None)
    if run_turn is None:
        return False
    try:
        sig = inspect.signature(run_turn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "timeout_seconds":
            return True
    return False


class DailyBriefingService:
    """Coordinates idempotent once-per-day generation, MCP fallback saving, and locking."""

    def __init__(
        self,
        settings: Settings,
        store: BriefingStore,
        runner: ChatBackend | AgyRunner,
    ) -> None:
        self.settings = settings
        self.store = store
        self.runner = runner
        self._active_dates: set[str] = set()
        self._date_locks: dict[str, asyncio.Lock] = {}

    def _lock_for_date(self, date_str: str) -> asyncio.Lock:
        lock = self._date_locks.get(date_str)
        if lock is None:
            lock = asyncio.Lock()
            self._date_locks[date_str] = lock
        return lock

    def is_generating(self, date: str | None = None, *, now_utc: datetime | None = None) -> bool:
        target_date = (
            validate_briefing_date(date) if date is not None else shanghai_today_str(now_utc)
        )
        return target_date in self._active_dates

    def build_prompt_for_date(self, date_str: str, base_prompt: str | None = None) -> str:
        prompt = (base_prompt or DEFAULT_DAILY_BRIEFING_PROMPT).strip()
        return f"【本日日期（Asia/Shanghai）】{date_str}\n\n{prompt}"

    async def generate_for_date(
        self,
        *,
        target_session_key: str,
        date: str | None = None,
        prompt: str | None = None,
        model_override: str | None = None,
        now_utc: datetime | None = None,
    ) -> BriefingGenerationResult:
        """Generate and archive the Daily Briefing for `date` (default: today Asia/Shanghai).

        Strictly enforces one edition per calendar day (ADR-0011): if an edition
        already exists for `date`, returns `status='already_exists'` without invoking
        the AI backend or overwriting the archive.
        """
        target_date = (
            validate_briefing_date(date) if date is not None else shanghai_today_str(now_utc)
        )
        self.store.init_db()

        existing = self.store.get_briefing(target_date)
        if existing is not None:
            return BriefingGenerationResult(
                status="already_exists",
                date=target_date,
                briefing=existing,
                teaser=build_safe_teaser(
                    existing.teaser,
                    date=target_date,
                    title=existing.title,
                    max_len=MAX_TEASER_LEN,
                ),
            )

        if not is_backend_enabled(self.runner):
            return BriefingGenerationResult(
                status="disabled",
                date=target_date,
                error="AI backend is disabled",
            )

        lock = self._lock_for_date(target_date)
        async with lock:
            # Re-check after acquiring the per-day lock in case another caller finished first.
            existing = self.store.get_briefing(target_date)
            if existing is not None:
                return BriefingGenerationResult(
                    status="already_exists",
                    date=target_date,
                    briefing=existing,
                    teaser=build_safe_teaser(
                        existing.teaser,
                        date=target_date,
                        title=existing.title,
                        max_len=MAX_TEASER_LEN,
                    ),
                )

            selected_model = resolve_model_name(
                model_override, self.settings.resolved_daily_briefing_model
            )
            full_prompt = self.build_prompt_for_date(target_date, prompt)
            timeout_seconds = max(60, int(self.settings.daily_briefing_timeout_seconds))

            self._active_dates.add(target_date)
            try:
                kwargs: dict[str, Any] = {
                    "model_override": selected_model,
                    "stateless": True,
                }
                if _runner_accepts_timeout(self.runner):
                    kwargs["timeout_seconds"] = timeout_seconds

                result = await self.runner.run_turn(
                    target_session_key,
                    full_prompt,
                    **kwargs,
                )
            except Exception as exc:
                logger.exception("Daily Briefing generation raised error for %s", target_date)
                return BriefingGenerationResult(
                    status="failed",
                    date=target_date,
                    error=str(exc),
                )
            finally:
                self._active_dates.discard(target_date)

            output = (result.response or "").strip()
            saved = self.store.get_briefing(target_date)

            # Happy path: `agy` persisted the full edition via `save_daily_briefing` MCP.
            if saved is not None:
                # If `agy` returned a concise teaser, use it; if it accidentally dumped
                # a huge reply (> MAX_TEASER_LEN), prefer the stored teaser so QQ stays 1 message.
                candidate_teaser = (
                    output if (output and len(output) <= MAX_TEASER_LEN) else saved.teaser
                )
                safe_teaser = build_safe_teaser(
                    candidate_teaser,
                    date=target_date,
                    title=saved.title,
                    max_len=MAX_TEASER_LEN,
                )
                return BriefingGenerationResult(
                    status="generated",
                    date=target_date,
                    briefing=saved,
                    teaser=safe_teaser,
                )

            # Host safeguard: `agy` forgot to call `save_daily_briefing`, but wrote a substantial body.
            if result.status in {"SUCCESS", "OK"} and len(output) >= MIN_FALLBACK_BODY_CHARS:
                title = f"每日晨间简报｜{target_date}"
                fallback_teaser = build_safe_teaser(
                    output,
                    date=target_date,
                    title=title,
                    max_len=MAX_TEASER_LEN,
                )
                saved, _ = self.store.save_briefing(
                    date=target_date,
                    title=title,
                    teaser=fallback_teaser,
                    body_markdown=output,
                    model=selected_model,
                    overwrite=False,
                )
                logger.warning(
                    "Daily Briefing %s was not saved via MCP; host persisted fallback archive (%d chars).",
                    target_date,
                    len(output),
                )
                return BriefingGenerationResult(
                    status="generated_fallback_saved",
                    date=target_date,
                    briefing=saved,
                    teaser=fallback_teaser,
                )

            error_detail = (
                result.error
                or f"Daily Briefing generation finished with status={result.status} and no archive"
            )
            logger.warning("Daily Briefing generation failed for %s: %s", target_date, error_detail)
            return BriefingGenerationResult(
                status="failed",
                date=target_date,
                error=error_detail,
            )
