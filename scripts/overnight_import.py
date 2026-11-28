"""Overnight resumable batch importer and Codex enricher for historical WeChat articles.

Runs standalone on the VPS (e.g. via nohup / subprocess) directly against SQLite WAL +
local Markdown/images storage, so it continues unattended even when the user's PC sleeps
and never blocks the live Web UI, MCP server, or Telegram Bot.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import random
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import Settings, get_settings
from app.enricher import CodexEnricher
from app.scraper import ArticleScraper
from app.storage import ArticleStorage, canonicalize_url, generate_article_id

logger = logging.getLogger("overnight_import")


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


async def _send_telegram_notice(settings: Settings, text: str) -> None:
    token = (settings.telegram_bot_token or "").strip()
    allowed = sorted(settings.allowed_tg_ids)
    if not token or not allowed:
        return
    proxy = (settings.http_proxy or "").strip() or None
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(proxy=proxy, timeout=20.0) as client:
            for chat_id in allowed:
                await client.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
    except Exception as exc:
        logger.warning("Failed to send Telegram overnight notification: %s", exc)


_QUOTA_PATTERNS = (
    "usage limit",
    "rate limit",
    "too many requests",
    "429",
    "quota",
    "limit reached",
    "try again in",
    "resets in",
    "exceeded your",
)


def _is_quota_error(error_text: str) -> bool:
    lower = error_text.lower()
    return any(p in lower for p in _QUOTA_PATTERNS)


def _parse_wait_seconds(error_text: str, default_minutes: int) -> int:
    """Parse reset duration from Codex error text if present; else use default_minutes."""
    lower = error_text.lower()
    hours = 0
    mins = 0
    hm = re.search(r"(\d+)\s*(?:h|hr|hrs|hour|hours|小时)", lower)
    mm = re.search(r"(\d+)\s*(?:m|min|mins|minute|minutes|分钟)", lower)
    if hm:
        hours = int(hm.group(1))
    if mm:
        mins = int(mm.group(1))
    if hours or mins:
        total = hours * 3600 + mins * 60 + 180  # +3 min safety buffer
        return max(300, min(total, 6 * 3600))
    return max(300, default_minutes * 60)


async def run_overnight_import(
    input_path: Path | None,
    *,
    archive_delay_min: float = 2.5,
    archive_delay_max: float = 3.8,
    enrich_delay: float = 4.0,
    enrich_limit: int = 0,
    skip_enrich: bool = False,
    enrich_only: bool = False,
    quota_wait_minutes: int = 125,
    max_quota_waits: int = 6,
) -> dict[str, Any]:
    os.chdir(ROOT_DIR)
    settings = get_settings()
    storage = ArticleStorage(settings.data_dir)
    storage.init_db()
    scraper = ArticleScraper(settings.data_dir, timeout=30.0)
    enricher = CodexEnricher(settings)

    status_path = settings.data_dir / "overnight_status.json"
    failures_path = settings.data_dir / "overnight_failures.json"
    state_path = settings.data_dir / "overnight_processed_events.json"

    records: list[dict[str, Any]] = []
    if not enrich_only and input_path is not None:
        records = json.loads(input_path.read_text(encoding="utf-8"))
        # Sort chronologically oldest -> newest so first_captured_at / last_captured_at are accurate
        records.sort(key=lambda r: str(r.get("sent_at") or ""))

    processed_keys: set[str] = set()
    if state_path.is_file():
        try:
            processed_keys = set(json.loads(state_path.read_text(encoding="utf-8")))
        except Exception:
            processed_keys = set()

    failures: list[dict[str, Any]] = []
    if failures_path.is_file():
        try:
            failures = json.loads(failures_path.read_text(encoding="utf-8"))
        except Exception:
            failures = []

    status: dict[str, Any] = {
        "pid": os.getpid(),
        "phase": "phase2_enriching" if enrich_only else "phase1_archiving",
        "started_at": _utc_iso(),
        "updated_at": _utc_iso(),
        "finished_at": None,
        "input_file": str(input_path) if input_path else "",
        "total_records": len(records),
        "archive_processed": 0,
        "archived_new": 0,
        "recaptured": 0,
        "skipped_existing": 0,
        "archive_failed": 0,
        "enrich_total": 0,
        "enriched_ok": 0,
        "enrich_failed": 0,
        "enrich_paused_reason": None,
        "last_article": "",
    }
    _write_json_atomic(status_path, status)

    if not enrich_only and records:
        logger.info("Starting Phase 1: archiving %d records from %s", len(records), input_path)

    # ---------------- PHASE 1: ARCHIVE ALL ARTICLES ----------------
    for idx, rec in enumerate(records, start=1):
        raw_url = str(rec.get("url") or "").strip()
        sent_at = str(rec.get("sent_at") or "").strip() or None
        fallback_title = str(rec.get("title") or "").strip()
        fallback_account = str(rec.get("official_account") or "").strip()
        note = str(rec.get("note") or "").strip()

        if not raw_url.startswith(("http://", "https://")):
            status["archive_processed"] = idx
            status["archive_failed"] += 1
            continue

        canonical = canonicalize_url(raw_url)
        event_key = f"{canonical}|{sent_at or idx}"
        if event_key in processed_keys:
            status["archive_processed"] = idx
            status["skipped_existing"] += 1
            continue

        existing = storage.get_article_by_url(canonical)
        if existing is not None:
            # Record legitimate Re-capture if this is a distinct historical send event
            try:
                updated = storage.record_recapture(
                    existing.id,
                    source="wechat-import",
                    captured_at=sent_at,
                )
                if note:
                    storage.add_annotation(updated.id, note, source="wechat-import")
                status["recaptured"] += 1
                status["last_article"] = f"[重收×{updated.capture_count}] {updated.title}"
                processed_keys.add(event_key)
                _write_json_atomic(state_path, sorted(processed_keys))
                logger.info(
                    "[%d/%d] Re-capture recorded: %s (count=%d)",
                    idx,
                    len(records),
                    updated.title,
                    updated.capture_count,
                )
            except Exception as exc:
                logger.warning("[%d/%d] Re-capture error: %s", idx, len(records), exc)
                status["archive_failed"] += 1
            status["archive_processed"] = idx
            status["updated_at"] = _utc_iso()
            _write_json_atomic(status_path, status)
            continue

        article_id = generate_article_id(canonical)
        try:
            scraped = await scraper.fetch_article(raw_url, article_id=article_id)
            title = scraped.title
            if (not title or title == "无标题文章") and fallback_title:
                title = fallback_title
            account = scraped.official_account
            if (not account or account == "未知公众号") and fallback_account:
                account = fallback_account

            detail, is_recap = storage.upsert_captured_article(
                canonical_url=scraped.canonical_url,
                original_url=scraped.original_url,
                title=title,
                official_account=account,
                markdown_content=scraped.markdown_content,
                publish_time=scraped.publish_time,
                source_type=scraped.source_type,
                image_count=scraped.image_count,
                source="wechat-import",
                article_id=article_id,
                captured_at=sent_at,
            )
            if note:
                storage.add_annotation(detail.id, note, source="wechat-import")

            processed_keys.add(event_key)
            _write_json_atomic(state_path, sorted(processed_keys))
            if is_recap:
                status["recaptured"] += 1
            else:
                status["archived_new"] += 1
            status["last_article"] = f"{detail.official_account} | {detail.title}"
            logger.info(
                "[%d/%d] Archived: %s (%s, imgs=%d, chars=%d)",
                idx,
                len(records),
                detail.title,
                detail.official_account,
                detail.image_count,
                len(detail.markdown_content),
            )
        except Exception as exc:
            status["archive_failed"] += 1
            err_entry = {
                "index": idx,
                "title": fallback_title,
                "official_account": fallback_account,
                "sent_at": sent_at,
                "url": raw_url,
                "error": str(exc),
                "failed_at": _utc_iso(),
            }
            failures.append(err_entry)
            _write_json_atomic(failures_path, failures)
            logger.warning(
                "[%d/%d] Failed to archive %s (%s): %s",
                idx,
                len(records),
                fallback_title or raw_url[:60],
                fallback_account,
                exc,
            )

        status["archive_processed"] = idx
        status["updated_at"] = _utc_iso()
        _write_json_atomic(status_path, status)

        if idx < len(records):
            await asyncio.sleep(random.uniform(archive_delay_min, archive_delay_max))

    if not enrich_only and records:
        phase1_msg = (
            "📦 <b>历史文章存档阶段已完成（Phase 1/2）</b>\n"
            f"• 新存档：<b>{status['archived_new']}</b> 篇\n"
            f"• 重复共鸣：<b>{status['recaptured']}</b> 条\n"
            f"• 已跳过（已入库）：{status['skipped_existing']} 条\n"
            f"• 删稿/抓取失败：{status['archive_failed']} 条\n\n"
            f"接下来将按<b>最新优先</b>顺序，由服务器 Codex CLI 后台继续逐篇自动整理摘要与标签。"
        )
        logger.info("Phase 1 done: %s", json.dumps(status, ensure_ascii=False))
        await _send_telegram_notice(settings, phase1_msg)

    # ---------------- PHASE 2: OVERNIGHT CODEX ENRICHMENT ----------------
    if not skip_enrich:
        status["phase"] = "phase2_enriching"
        pending = storage.list_unenriched(limit=enrich_limit if enrich_limit > 0 else 1000)
        status["enrich_total"] = len(pending)
        status["updated_at"] = _utc_iso()
        _write_json_atomic(status_path, status)
        logger.info(
            "Starting Phase 2: enriching %d unenriched articles (newest first)", len(pending)
        )

        consecutive_failures = 0
        cooldown_retries = 0
        idx_pos = 0

        while idx_pos < len(pending):
            item = pending[idx_pos]
            article = storage.get_article(item.id)
            if article is None or article.status == "enriched":
                idx_pos += 1
                continue

            t0 = time.monotonic()
            storage.update_enrichment(article.id, None, status="enriching", error=None)
            try:
                existing_tags = storage.list_all_tags()
                result = await enricher.enrich(article, existing_tags=existing_tags)
                updated = storage.update_enrichment(
                    article.id,
                    result,
                    status="enriched",
                    error=None,
                )
                consecutive_failures = 0
                status["enriched_ok"] += 1
                status["last_article"] = f"[已整理] {updated.title}"
                elapsed = time.monotonic() - t0
                logger.info(
                    "[Enrich %d/%d] OK (%.1fs): %s | tags=%d",
                    status["enriched_ok"],
                    status["enrich_total"],
                    elapsed,
                    updated.title,
                    len(updated.tags),
                )
                idx_pos += 1
            except Exception as exc:
                consecutive_failures += 1
                status["enrich_failed"] += 1
                storage.update_enrichment(
                    article.id,
                    None,
                    status="unenriched",
                    error=str(exc),
                )
                logger.warning(
                    "[Enrich fail streak=%d] %s: %s",
                    consecutive_failures,
                    article.title,
                    exc,
                )

                is_quota = _is_quota_error(str(exc))
                # Circuit breaker: wait ~2h on Codex 5h quota limit (or 3 consecutive failures)
                if is_quota or consecutive_failures >= 3:
                    cooldown_retries += 1
                    if cooldown_retries <= max_quota_waits:
                        wait_secs = _parse_wait_seconds(str(exc), quota_wait_minutes)
                        wait_mins = round(wait_secs / 60)
                        logger.warning(
                            "Codex quota/failure triggered (%s); sleeping %d minutes (cycle %d/%d)...",
                            "quota" if is_quota else "streak=3",
                            wait_mins,
                            cooldown_retries,
                            max_quota_waits,
                        )
                        status["phase"] = "phase2_waiting_quota_reset"
                        status["enrich_paused_reason"] = (
                            f"Waiting {wait_mins}m for Codex quota reset (cycle {cooldown_retries}/{max_quota_waits})"
                        )
                        status["updated_at"] = _utc_iso()
                        _write_json_atomic(status_path, status)
                        rem_now = len(storage.list_unenriched(limit=1000))
                        await _send_telegram_notice(
                            settings,
                            (
                                f"⏸️ <b>Codex 额度休眠等待中（第 {cooldown_retries}/{max_quota_waits} 轮）</b>\n"
                                f"• 已整理完成：<b>{status['enriched_ok']}</b> 篇\n"
                                f"• 剩余待整理：<b>{rem_now}</b> 篇\n"
                                f"• 将自动休眠约 <b>{wait_mins} 分钟</b>，等额度重置后继续整理（无需人工操作）。"
                            ),
                        )
                        await asyncio.sleep(wait_secs)
                        consecutive_failures = 0
                        status["phase"] = "phase2_enriching"
                        status["enrich_paused_reason"] = None
                        status["updated_at"] = _utc_iso()
                        _write_json_atomic(status_path, status)
                        continue
                    else:
                        status["enrich_paused_reason"] = (
                            f"Stopped after {max_quota_waits} quota wait cycles: {exc}"
                        )
                        logger.error("Stopping Phase 2 after max quota waits: %s", exc)
                        break
                else:
                    idx_pos += 1

            status["updated_at"] = _utc_iso()
            _write_json_atomic(status_path, status)
            await asyncio.sleep(enrich_delay)

    remaining = len(storage.list_unenriched(limit=1000))
    accounts_count = len(storage.list_official_accounts())
    status["phase"] = "completed" if not status["enrich_paused_reason"] else "paused"
    status["finished_at"] = _utc_iso()
    status["updated_at"] = status["finished_at"]
    status["remaining_unenriched"] = remaining
    _write_json_atomic(status_path, status)

    pause_line = (
        f"\n⚠️ 整理阶段提前暂停：{html.escape(str(status['enrich_paused_reason']))}\n"
        f"（剩余 {remaining} 篇已安全存档，随时可续跑整理）"
        if status["enrich_paused_reason"]
        else ""
    )
    final_msg = (
        "☀️ <b>夜间历史文章导入与整理汇报</b>\n\n"
        f"• 新存档：<b>{status['archived_new']}</b> 篇（重复共鸣：{status['recaptured']}，删稿/失败：{status['archive_failed']}）\n"
        f"• 覆盖公众号：<b>{accounts_count}</b> 个\n"
        f"• Codex 自动整理完成：<b>{status['enriched_ok']}</b> 篇（剩余待整理：{remaining} 篇）"
        f"{pause_line}\n\n"
        f'👉 <a href="{html.escape(settings.normalized_base_url)}">打开私人知识库浏览</a>'
    )
    await _send_telegram_notice(settings, final_msg)
    logger.info("Overnight import finished: %s", json.dumps(status, ensure_ascii=False))
    return status


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Overnight resumable importer for historical WeChat articles"
    )
    parser.add_argument("--input", default="", help="Path to exported JSON array file")
    parser.add_argument(
        "--enrich-only",
        action="store_true",
        help="Skip Phase 1 and enrich remaining unenriched articles",
    )
    parser.add_argument("--archive-delay-min", type=float, default=2.5)
    parser.add_argument("--archive-delay-max", type=float, default=3.8)
    parser.add_argument("--enrich-delay", type=float, default=4.0)
    parser.add_argument(
        "--enrich-limit", type=int, default=0, help="0 = enrich all unenriched articles"
    )
    parser.add_argument("--skip-enrich", action="store_true")
    parser.add_argument(
        "--quota-wait-minutes",
        type=int,
        default=125,
        help="Minutes to sleep when Codex quota hits limit",
    )
    parser.add_argument(
        "--max-quota-waits", type=int, default=6, help="Max overnight quota sleep cycles"
    )
    args = parser.parse_args()

    if not args.enrich_only and not args.input:
        parser.error("--input is required unless --enrich-only is set")

    asyncio.run(
        run_overnight_import(
            Path(args.input) if args.input else None,
            archive_delay_min=args.archive_delay_min,
            archive_delay_max=args.archive_delay_max,
            enrich_delay=args.enrich_delay,
            enrich_limit=args.enrich_limit,
            skip_enrich=args.skip_enrich,
            enrich_only=args.enrich_only,
            quota_wait_minutes=args.quota_wait_minutes,
            max_quota_waits=args.max_quota_waits,
        )
    )


if __name__ == "__main__":
    main()
