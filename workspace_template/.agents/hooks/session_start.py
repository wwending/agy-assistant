#!/usr/bin/env python3
"""Antigravity SessionStart hook: inject Beijing time and recent Daily Log tail."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BEIJING_TZ = timezone(timedelta(hours=8))
WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
TODAY_TAIL_CHARS = 1500
YESTERDAY_TAIL_CHARS = 900


def _read_tail(path: Path, max_chars: int) -> str | None:
    if not path.is_file():
        return None
    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not content:
        return None
    if len(content) <= max_chars:
        return content
    return "...(较早内容已省略)\n" + content[-max_chars:].lstrip()


def _resolve_workspace(payload: dict[str, Any]) -> Path:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidate = Path(cwd)
        if candidate.is_dir():
            return candidate
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths and isinstance(ws_paths[0], str):
        candidate = Path(ws_paths[0])
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parents[2]


def main() -> None:
    raw = sys.stdin.read().strip()
    payload: dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = {}

    workspace = _resolve_workspace(payload)
    now_bj = datetime.now(BEIJING_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")
    yesterday_str = (now_bj - timedelta(days=1)).strftime("%Y-%m-%d")
    weekday_zh = WEEKDAYS_ZH[now_bj.weekday()]

    lines: list[str] = [
        f"[会话上下文] 当前北京时间：{now_bj.strftime('%Y-%m-%d %H:%M')}（{weekday_zh}，Asia/Shanghai / UTC+8）",
        f"今日每日日志路径：memory/{today_str}.md",
    ]

    memory_dir = workspace / "memory"
    today_tail = _read_tail(memory_dir / f"{today_str}.md", TODAY_TAIL_CHARS)
    yesterday_tail = _read_tail(memory_dir / f"{yesterday_str}.md", YESTERDAY_TAIL_CHARS)

    if today_tail:
        lines.append(f"\n### 今日日志摘录（memory/{today_str}.md）\n{today_tail}")
    else:
        lines.append(
            "\n（今日尚无每日日志记录，如有值得沉淀的进展、想法或情绪可随时追加到今日日志。）"
        )

    if yesterday_tail:
        lines.append(f"\n### 昨日日志摘录（memory/{yesterday_str}.md）\n{yesterday_tail}")

    output = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(lines),
                }
            }
        ]
    }
    sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
