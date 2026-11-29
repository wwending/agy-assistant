"""Safe Enrichment diagnostics for persistence and user-facing output."""

from __future__ import annotations

import re
from json import JSONDecodeError

from app.backends.base import DISABLED_ENRICHMENT_MESSAGE

INVALID_FORMAT = "整理结果格式无效"
ENRICHMENT_FAILED = "自动整理失败"
ENRICHMENT_TIMEOUT = "自动整理超时"

_JSON_REASONS = (
    "Extra data",
    "Expecting value",
    "Expecting property name enclosed in double quotes",
    "Expecting ',' delimiter",
    "Expecting ':' delimiter",
    "Unterminated string starting at",
    "Invalid control character at",
    "Invalid \\escape",
    "Invalid \\uXXXX escape",
    "Illegal trailing comma before end of object",
    "Illegal trailing comma before end of array",
    "Unexpected UTF-8 BOM (decode using utf-8-sig)",
)
_JSON_REASON = "(?:" + "|".join(map(re.escape, (*_JSON_REASONS, "JSONDecodeError"))) + ")"
_SCHEMA_FIELD = "(?:summary|key_takeaways|tags|reuse_contexts|topic)"
_SAFE_DIAGNOSTIC = re.compile(
    rf"{INVALID_FORMAT}（(?:"
    rf"(?:Outer JSON: )?{_JSON_REASON} at line [0-9]+ column [0-9]+, char [0-9]+"
    rf"|Schema invalid: (?:unexpected fields|missing field {_SCHEMA_FIELD}"
    rf"|{_SCHEMA_FIELD} must be (?:a string|a list of strings))"
    r"|Outer JSON must be an object|Response JSON must be an object"
    r"|Empty response|Unclosed response fence|Unsupported response type|Unsupported output type"
    r"|(?:Outer|Response) JSON exceeds parser limits)）"
    rf"|{ENRICHMENT_FAILED}（(?:AGY status: (?:ERROR|CANCELED|INTERRUPTED|INVALID)"
    r"|AGY exit code: -?[0-9]+|AGY binary missing|AGY launch failed|Runner failed)）"
    rf"|{ENRICHMENT_TIMEOUT}（AGY wait: [0-9]+s）"
)
_LEGACY_JSON_ERROR = re.compile(
    r"(?:(?P<outer>AGY CLI returned invalid JSON)|AGY CLI 'response' field is not valid JSON): "
    rf"(?P<reason>{_JSON_REASON}): line (?P<line>[0-9]+) column (?P<column>[0-9]+)"
    r" \(char (?P<position>[0-9]+)\)"
)
_LEGACY_TIMEOUT = re.compile(r"(?:agy|codex)(?: cli)? (?:timed out|timeout)\b", re.IGNORECASE)


def json_error_detail(error: JSONDecodeError, *, outer: bool) -> str:
    """Preserve the parse location even if the decoder adds a new error message."""
    prefix = "Outer JSON: " if outer else ""
    reason = error.msg if error.msg in _JSON_REASONS else "JSONDecodeError"
    return f"{prefix}{reason} at line {error.lineno} column {error.colno}, char {error.pos}"


def sanitize_enrichment_error(error: str | None) -> str | None:
    """Keep only recognized, safe diagnostics, including locations from legacy rows."""
    if not error or not (message := error.strip()):
        return None
    if message == DISABLED_ENRICHMENT_MESSAGE:
        return DISABLED_ENRICHMENT_MESSAGE
    if safe := _SAFE_DIAGNOSTIC.match(message):
        return safe.group()
    if legacy := _LEGACY_JSON_ERROR.match(message):
        prefix = "Outer JSON: " if legacy["outer"] else ""
        return (
            f"{INVALID_FORMAT}（{prefix}{legacy['reason']} at line {legacy['line']} "
            f"column {legacy['column']}, char {legacy['position']}）"
        )
    if _LEGACY_TIMEOUT.match(message) or message.startswith(ENRICHMENT_TIMEOUT):
        return ENRICHMENT_TIMEOUT
    if message.startswith(INVALID_FORMAT):
        return INVALID_FORMAT
    return ENRICHMENT_FAILED


def format_enrichment_error_for_chat(error: str | None) -> str:
    """Return a short reason suitable for a chat card."""
    return (sanitize_enrichment_error(error) or "等待整理").partition("（")[0]
