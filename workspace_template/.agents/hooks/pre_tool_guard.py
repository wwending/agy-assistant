#!/usr/bin/env python3
"""Antigravity PreToolUse deterministic security guard for the assistant workspace."""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# Sensitive paths & secret identifiers blocked across ALL tool invocations.
SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"/etc/shadow\b", re.IGNORECASE), "Blocked access to /etc/shadow"),
    (re.compile(r"/etc/sudoers", re.IGNORECASE), "Blocked access to /etc/sudoers"),
    (
        re.compile(r"(?:^|[\s\"'=:,;/])(/root(?:/|$|[\s\"';&|]))", re.IGNORECASE),
        "Blocked access to /root",
    ),
    (
        re.compile(r"/opt/wechat-article-kb/\.env", re.IGNORECASE),
        "Blocked access to service .env file",
    ),
    (
        re.compile(r"(?:^|[\s\"'=:,;/])(/app/private_overlay(?:/|$|[\s\"';&|]))", re.IGNORECASE),
        "Blocked access to /app/private_overlay",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])\.env(?:\.[A-Za-z0-9_-]+)?(?![A-Za-z0-9_/-])"),
        "Blocked access to .env secret file",
    ),
    (re.compile(r"\bTELEGRAM_BOT_TOKEN\b"), "Blocked reference to TELEGRAM_BOT_TOKEN"),
    (re.compile(r"\bQQ_BOT_APP_SECRET\b"), "Blocked reference to QQ_BOT_APP_SECRET"),
    (re.compile(r"\bQQ_BOT_APP_ID\b"), "Blocked reference to QQ_BOT_APP_ID"),
    (re.compile(r"\bWEB_PASSWORD\b"), "Blocked reference to WEB_PASSWORD"),
    (re.compile(r"\bSESSION_SECRET\b"), "Blocked reference to SESSION_SECRET"),
    (re.compile(r"\bMCP_BEARER_TOKEN\b"), "Blocked reference to MCP_BEARER_TOKEN"),
    (
        re.compile(r"/proc/(?:\d+|self)/environ", re.IGNORECASE),
        "Blocked access to process environment",
    ),
]

# Shared boundary helpers for shell & path matching.
_PATH_BOUNDARY = r"(?:^|[\s\"'=:,;><|&\\/])"
_CMD_PREFIX = r"(?:^|[;&|`(\s])(?:/[\w./-]*/)?"

# Paths protected from self-modification by any write/edit/delete/shell tool.
SELF_MOD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(_PATH_BOUNDARY + r"\.agents[\\/]hooks(?:\.json|[\\/]|$)", re.IGNORECASE),
        "Blocked self-modification of .agents/hooks",
    ),
    (
        re.compile(_PATH_BOUNDARY + r"\.agents[\\/]mcp_config", re.IGNORECASE),
        "Blocked modification of .agents/mcp_config",
    ),
    (
        re.compile(_PATH_BOUNDARY + r"settings\.json(?:\b|$)", re.IGNORECASE),
        "Blocked modification of settings.json",
    ),
    (
        re.compile(_PATH_BOUNDARY + r"\.gemini[\\/](?:antigravity-cli|config)", re.IGNORECASE),
        "Blocked modification of ~/.gemini configuration",
    ),
]

# Dangerous shell commands blocked in command/shell execution tools.
DANGEROUS_SHELL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(_CMD_PREFIX + r"sudo\b"), "Blocked privilege escalation command: sudo"),
    (re.compile(_CMD_PREFIX + r"su(?:\s|$)"), "Blocked privilege escalation command: su"),
    (re.compile(_CMD_PREFIX + r"(?:doas|pkexec)\b"), "Blocked privilege escalation command"),
    (re.compile(_CMD_PREFIX + r"curl\b"), "Blocked network exfiltration command: curl"),
    (re.compile(_CMD_PREFIX + r"wget\b"), "Blocked network exfiltration command: wget"),
    (
        re.compile(_CMD_PREFIX + r"(?:nc|ncat|netcat|socat)\b"),
        "Blocked network socket command: nc/netcat/socat",
    ),
    (
        re.compile(_CMD_PREFIX + r"(?:ssh|scp|sftp|telnet|ftp)\b"),
        "Blocked remote access/exfil command: ssh/scp/sftp",
    ),
    (
        re.compile(_CMD_PREFIX + r"rm\s+-(?:[^\s]*r[^\s]*f|[^\s]*f[^\s]*r)\b"),
        "Blocked destructive command: rm -rf",
    ),
    (re.compile(_CMD_PREFIX + r"(?:mkfs|dd\s+if=)\b"), "Blocked destructive disk command"),
    (re.compile(_CMD_PREFIX + r"printenv\b"), "Blocked environment dump command: printenv"),
]

WRITE_TOOL_KEYWORDS = (
    "write",
    "edit",
    "replace",
    "delete",
    "remove",
    "patch",
    "create",
    "move",
    "rename",
)

SHELL_TOOL_KEYWORDS = (
    "run_command",
    "command",
    "shell",
    "bash",
    "terminal",
    "exec",
)


def _flatten_strings(obj: Any) -> list[str]:
    results: list[str] = []
    if isinstance(obj, str):
        results.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                results.append(k)
            results.extend(_flatten_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            results.extend(_flatten_strings(item))
    return results


def _deny(reason: str) -> None:
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False) + "\n")
    sys.exit(0)


def _allow() -> None:
    sys.stdout.write(json.dumps({"decision": "allow"}, ensure_ascii=False) + "\n")
    sys.exit(0)


def evaluate(payload: dict[str, Any]) -> tuple[str, str]:
    tool_call = payload.get("toolCall") or payload.get("tool_call") or {}
    if not isinstance(tool_call, dict):
        return "deny", "Malformed toolCall object in PreToolUse payload"

    tool_name = str(tool_call.get("name") or "").strip().lower()
    args = tool_call.get("args") or {}
    strings = _flatten_strings(args)
    combined = "\n".join(strings)

    # 1. Sensitive paths and secrets blocked across all tools.
    for text in strings:
        normalized = text.replace("\\", "/")
        for pattern, reason in SENSITIVE_PATTERNS:
            if pattern.search(normalized):
                return "deny", reason

    is_shell = any(kw in tool_name for kw in SHELL_TOOL_KEYWORDS)
    is_write = any(kw in tool_name for kw in WRITE_TOOL_KEYWORDS)

    # 2. Prevent self-modification of security hooks / settings / MCP config.
    if is_write or is_shell:
        for text in strings:
            normalized = text.replace("\\", "/")
            for pattern, reason in SELF_MOD_PATTERNS:
                if pattern.search(normalized):
                    return "deny", reason

    # 3. Block dangerous shell commands & exfiltration utilities.
    if is_shell:
        for pattern, reason in DANGEROUS_SHELL_PATTERNS:
            if pattern.search(combined):
                return "deny", reason

    return "allow", ""


def main() -> None:
    raw = sys.stdin.read().strip()
    if not raw:
        _deny("Empty PreToolUse payload")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        _deny("Malformed JSON in PreToolUse payload")
    if not isinstance(payload, dict):
        _deny("Non-object JSON in PreToolUse payload")

    decision, reason = evaluate(payload)
    if decision == "deny":
        _deny(reason)
    _allow()


if __name__ == "__main__":
    main()
