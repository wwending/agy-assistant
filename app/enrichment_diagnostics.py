"""Safe Enrichment diagnostics for persistence and user-facing output."""

from __future__ import annotations

import re
from json import JSONDecodeError

from app.backends.base import DISABLED_ENRICHMENT_MESSAGE

INVALID_FORMAT = "整理结果格式无效"
ENRICHMENT_FAILED = "自动整理失败"
ENRICHMENT_TIMEOUT = "自动整理超时"

SAFE_STDERR_SIGNALS = (
    'Print mode: soft-denying tool confirmation "ReadFile"',
    "soft-denying tool confirmation",
    "CancelCascadeInvocation requested",
    "denied",
    "error",
    "failed",
    "permission",
    "canceled",
    "cancelled",
)
AGY_FAILURE_STATUSES = (
    "ERROR",
    "CANCELED",
    "CANCELLED",
    "INTERRUPTED",
    "INVALID",
    "WAITING",
    "RUNNING",
)
_AGY_EMPTY_STATUSES = ("SUCCESS", "MISSING")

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
_SIGNAL = "(?:" + "|".join(map(re.escape, SAFE_STDERR_SIGNALS)) + ")"
_SIGNAL_SUFFIX = rf"(?:; signals: {_SIGNAL}(?:, {_SIGNAL})*)?"
_STATUS_SUFFIX = rf"(?:; AGY status: (?:{'|'.join(_AGY_EMPTY_STATUSES)}))?"
_SAFE_DIAGNOSTIC = re.compile(
    rf"{INVALID_FORMAT}（(?:"
    rf"(?:Outer JSON: )?{_JSON_REASON} at line [0-9]+ column [0-9]+, char [0-9]+"
    rf"|Schema invalid: (?:unexpected fields|missing field {_SCHEMA_FIELD}"
    rf"|{_SCHEMA_FIELD} must be (?:a string|a list of strings)|summary must not be empty)"
    rf"{_STATUS_SUFFIX}{_SIGNAL_SUFFIX}"
    r"|Outer JSON must be an object|Response JSON must be an object"
    rf"|Empty response{_STATUS_SUFFIX}{_SIGNAL_SUFFIX}"
    r"|Unclosed response fence|Unsupported response type|Unsupported output type"
    r"|(?:Outer|Response) JSON exceeds parser limits)）"
    rf"|{ENRICHMENT_FAILED}（(?:(?:AGY status: (?:{'|'.join(AGY_FAILURE_STATUSES)})"
    rf"|AGY exit code: -?[0-9]+){_SIGNAL_SUFFIX}"
    r"|AGY binary missing|AGY launch failed|Runner failed)）"
    rf"|{ENRICHMENT_TIMEOUT}（AGY wait: [0-9]+s）"
)
_LEGACY_JSON_ERROR = re.compile(
    r"(?:(?P<outer>AGY CLI returned invalid JSON)|AGY CLI 'response' field is not valid JSON): "
    rf"(?P<reason>{_JSON_REASON}): line (?P<line>[0-9]+) column (?P<column>[0-9]+)"
    r" \(char (?P<position>[0-9]+)\)"
)
_LEGACY_TIMEOUT = re.compile(r"(?:agy|codex)(?: cli)? (?:timed out|timeout)\b", re.IGNORECASE)
_LEGACY_EMPTY_ENVELOPE = re.compile(
    r"AGY CLI JSON envelope contained an empty 'response'"
    r"(?:\s*\(status=(?P<status>[^,)]*)(?:, stderr: (?P<stderr>.*))?)?",
    re.DOTALL,
)
_LEGACY_EXIT = re.compile(
    r"AGY CLI failed \(exit (?P<code>-?[0-9]+)\)(?:: (?P<detail>.*))?", re.DOTALL
)
_LEGACY_FAILURE = re.compile(r"AGY CLI returned failure status=(?P<status>[^:]*):")
_LEGACY_STDOUT_EMPTY = "AGY CLI completed without producing any output"
_LEGACY_PREVIEW = re.compile(r";\s*preview=")


def stderr_signals(stderr_text: str) -> list[str]:
    """Extract fixed diagnostic labels from CLI stderr."""
    readfile, soft_denial, cancellation, *keywords = SAFE_STDERR_SIGNALS
    signals = []
    if re.search(r"\bsoft-denying\b", stderr_text, re.IGNORECASE):
        if re.search(r'\bsoft-denying tool confirmation "ReadFile"', stderr_text, re.IGNORECASE):
            signals.append(readfile)
        else:
            signals.append(soft_denial)
    if re.search(r"\bCancelCascadeInvocation\b", stderr_text, re.IGNORECASE):
        signals.append(cancellation)
    signals.extend(
        keyword for keyword in keywords if re.search(rf"\b{keyword}\b", stderr_text, re.IGNORECASE)
    )
    return signals


def stderr_signal_suffix(stderr_text: str) -> str:
    signals = stderr_signals(stderr_text)
    return f"; signals: {', '.join(signals)}" if signals else ""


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
    message = _LEGACY_PREVIEW.split(message, maxsplit=1)[0].rstrip()
    if safe := _SAFE_DIAGNOSTIC.fullmatch(message):
        return safe.group()
    if legacy := _LEGACY_JSON_ERROR.match(message):
        prefix = "Outer JSON: " if legacy["outer"] else ""
        return (
            f"{INVALID_FORMAT}（{prefix}{legacy['reason']} at line {legacy['line']} "
            f"column {legacy['column']}, char {legacy['position']}）"
        )
    if empty := _LEGACY_EMPTY_ENVELOPE.match(message):
        status = (empty["status"] or "").strip().upper()
        signals = stderr_signal_suffix(empty["stderr"] or "")
        if status and status not in _AGY_EMPTY_STATUSES:
            status = status if status in AGY_FAILURE_STATUSES else "ERROR"
            return f"{ENRICHMENT_FAILED}（AGY status: {status}{signals}）"
        return f"{INVALID_FORMAT}（Empty response; AGY status: {status or 'MISSING'}{signals}）"
    if message.startswith(_LEGACY_STDOUT_EMPTY):
        signals = stderr_signal_suffix(message.removeprefix(_LEGACY_STDOUT_EMPTY))
        return f"{INVALID_FORMAT}（Empty response{signals}）"
    if exit_error := _LEGACY_EXIT.match(message):
        signals = stderr_signal_suffix(exit_error["detail"] or "")
        return f"{ENRICHMENT_FAILED}（AGY exit code: {exit_error['code']}{signals}）"
    if failure := _LEGACY_FAILURE.match(message):
        status = failure["status"].strip().upper()
        status = status if status in AGY_FAILURE_STATUSES else "ERROR"
        _, marker, stderr = message[failure.end() :].rpartition("(stderr: ")
        signals = stderr_signal_suffix(stderr) if marker else ""
        return f"{ENRICHMENT_FAILED}（AGY status: {status}{signals}）"
    if message.startswith("Required binary not found for AGY enrichment"):
        return f"{ENRICHMENT_FAILED}（AGY binary missing）"
    if message.startswith("Failed to launch AGY CLI"):
        return f"{ENRICHMENT_FAILED}（AGY launch failed）"
    if message.startswith("Enrichment runner raised an error:"):
        return f"{ENRICHMENT_FAILED}（Runner failed）"
    if message.startswith("AGY CLI 'response' JSON must be an object"):
        return f"{INVALID_FORMAT}（Response JSON must be an object）"
    if message.startswith("Enrichment output JSON must be an object"):
        return f"{INVALID_FORMAT}（Outer JSON must be an object）"
    if message.startswith("Unsupported 'response' field type in AGY JSON envelope:"):
        return f"{INVALID_FORMAT}（Unsupported response type）"
    if message.startswith("Unsupported enrichment output type:"):
        return f"{INVALID_FORMAT}（Unsupported output type）"
    if message.startswith("Failed to validate EnrichmentResult:"):
        return INVALID_FORMAT
    if _LEGACY_TIMEOUT.match(message) or message.startswith(ENRICHMENT_TIMEOUT):
        return ENRICHMENT_TIMEOUT
    if message.startswith(INVALID_FORMAT):
        return INVALID_FORMAT
    return ENRICHMENT_FAILED


def format_enrichment_error_for_chat(error: str | None) -> str:
    """Return a short reason suitable for a chat card."""
    return (sanitize_enrichment_error(error) or "等待整理").partition("（")[0]
