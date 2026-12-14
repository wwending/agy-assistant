"""Transport contracts and shared message formatting."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

ChatType = Literal["private", "group"]

_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?)】》」』，。！？；：）】>"
_MARKDOWN_LINK = re.compile(
    r"\[([^\]\n]+)\]\((https?://(?:[^\s()<>]+|\([^\s()<>]*\))+)\)",
    re.IGNORECASE,
)
_URL_AUTHORITY = re.compile(r"https?://([^/?#\s<>\"'(),。；，！？」』）]+)", re.IGNORECASE)
_DOMAIN_LABEL = re.compile(r"(?:[\w-]+\.)+[a-z][a-z0-9-]*(?::\d+)?", re.IGNORECASE)
_FENCE = re.compile(r"(?m)^ {0,3}(`{3,})([^`\n]*)(?:\n|$)")
_FENCED_BLOCK = re.compile(r"(?m)^ {0,3}(`{3,})([^\n`]*)\n(.*?)^ {0,3}\1[ \t]*$", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_MD_IMAGE = re.compile(r"!\[([^\]\n]*)\]\(([^)\n]+)\)")
_MD_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
_MD_HR = re.compile(r"(?m)^[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_MD_BLOCKQUOTE = re.compile(r"(?m)^[ \t]*>[ \t]?(.*)$")
_MD_TASK_CHECKED = re.compile(r"(?m)^([ \t]*)[-*+][ \t]+\[[xX]\][ \t]+")
_MD_TASK_UNCHECKED = re.compile(r"(?m)^([ \t]*)[-*+][ \t]+\[ \][ \t]+")
_MD_BULLET = re.compile(r"(?m)^([ \t]*)[-*+][ \t]+")
_MD_TABLE_SEP = re.compile(
    r"(?m)^[ \t]*\|?(?:[ \t]*:?-{3,}:?[ \t]*\|)+[ \t]*:?-{3,}:?[ \t]*\|?[ \t]*$"
)
_MD_TABLE_ROW = re.compile(r"(?m)^[ \t]*\|(.+)\|[ \t]*$")
_MD_BOLD_ITALIC = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
_MD_BOLD_STAR = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_MD_BOLD_UNDER = re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)")
_MD_STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_MD_ITALIC_STAR = re.compile(r"(?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*)")
_MD_ITALIC_UNDER = re.compile(r"(?<!\w)_(?=\S)([^_\n]+?)(?<=\S)_(?!\w)")


def normalize_session_key(key_or_chat_id: int | str, default_channel: str = "telegram") -> str:
    """Canonicalize a legacy chat ID or a channel-qualified session key."""
    if isinstance(key_or_chat_id, bool):
        raise ValueError("A boolean is not a session key")
    if not isinstance(key_or_chat_id, (int, str)):
        raise TypeError("Session key must be an integer or string")
    raw = str(key_or_chat_id).strip()
    if not raw:
        raise ValueError("Session key cannot be empty")
    key = raw if ":" in raw else f"{default_channel.strip().lower()}:{raw}"
    if not all(segment.strip() for segment in key.split(":", 2)):
        raise ValueError("Session key requires a channel, target ID, and a non-empty scope if used")
    return key


def make_session_key(channel: str, target_id: str | int, scope: str | None = None) -> str:
    if isinstance(target_id, bool):
        raise TypeError("A boolean is not a target ID")
    channel = channel.strip().lower()
    target = str(target_id).strip()
    scope = scope.strip().lower() if scope else ""
    if not channel or not target:
        raise ValueError("Channel and target ID are required")
    return f"{channel}:{scope}:{target}" if scope else f"{channel}:{target}"


def parse_session_key(session_key: str) -> tuple[str, str | None, str]:
    channel, *parts = normalize_session_key(session_key).split(":", 2)
    scope = parts[0] if len(parts) == 2 else None
    target = parts[-1]
    return channel, scope, target


def extract_legacy_telegram_chat_id(session_key: str) -> int | None:
    """Extract a numeric Telegram chat ID, including a bare negative group ID."""
    if not isinstance(session_key, str):
        return None
    key = session_key.strip()
    prefix = "telegram:"
    target = key[len(prefix) :] if key.lower().startswith(prefix) else key
    if re.fullmatch(r"-?\d+" if key != target else r"-\d+", target):
        try:
            return int(target)
        except ValueError:
            return None
    return None


@dataclass(frozen=True)
class ChannelCapabilities:
    supports_stream_edit: bool = False
    allows_plain_urls: bool = True
    supports_markdown: bool = True
    supports_proactive_push: bool = True
    supports_typing_indicator: bool = False
    supports_media_attachments: bool = False
    max_message_len: int = 4000


@dataclass
class MediaAttachment:
    filename: str
    content_type: str = "application/octet-stream"
    local_path: Path | None = None
    url: str | None = None
    caption: str = ""
    error: str | None = None


@dataclass
class InboundMessage:
    channel: str
    session_key: str
    sender_id: str
    chat_id: str
    chat_type: ChatType = "private"
    text: str = ""
    message_id: str | None = None
    reply_to_message_id: str | None = None
    attachments: list[MediaAttachment] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboundMessage:
    session_key: str
    text: str
    reply_to_message_id: str | None = None
    parse_mode: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _defang_url(match: re.Match[str]) -> str:
    authority = match[1]
    punctuation = _TRAILING_PUNCT if authority.startswith("[") else _TRAILING_PUNCT + "]"
    host = authority.rstrip(punctuation)
    return host.replace(".", "[.]") + authority[len(host) :]


def sanitize_outbound_urls(text: str) -> str:
    """Turn HTTP(S) links into readable, non-clickable text."""

    def unlink(match: re.Match[str]) -> str:
        label, url = match.groups()
        if _DOMAIN_LABEL.fullmatch(label.strip()):
            label = label.replace(".", "[.]")
        return f"{label} ({url})"

    text = _MARKDOWN_LINK.sub(unlink, text)
    text = _URL_AUTHORITY.sub(_defang_url, text)
    return re.sub(r"https?://", "", text, flags=re.IGNORECASE)


def markdown_to_plain_text(text: str) -> str:
    """Convert Markdown markup into readable plain text for non-Markdown channels."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    fenced_blocks: list[str] = []

    def _stash_fence(match: re.Match[str]) -> str:
        lang = match.group(2).strip()
        body = match.group(3).rstrip("\n")
        rendered = f"[{lang}]\n{body}" if lang else body
        token = f"\x00FENCE{len(fenced_blocks)}\x00"
        fenced_blocks.append(rendered)
        return token

    text = _FENCED_BLOCK.sub(_stash_fence, text)

    inline_codes: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        token = f"\x00CODE{len(inline_codes)}\x00"
        inline_codes.append(match.group(1))
        return token

    text = _INLINE_CODE.sub(_stash_code, text)

    text = _MD_IMAGE.sub(lambda m: m.group(1).strip(), text)
    text = _MARKDOWN_LINK.sub(
        lambda m: (
            m.group(2)
            if m.group(1).strip() == m.group(2).strip()
            else f"{m.group(1)} ({m.group(2)})"
        ),
        text,
    )

    def _format_heading(match: re.Match[str]) -> str:
        heading = match.group(1).strip()
        if heading.startswith("【") and heading.endswith("】"):
            return heading
        return f"【{heading}】"

    text = _MD_HEADING.sub(_format_heading, text)
    text = _MD_HR.sub("────────", text)
    text = _MD_BLOCKQUOTE.sub(r"▎ \1", text)
    text = _MD_TASK_CHECKED.sub(r"\1• [✓] ", text)
    text = _MD_TASK_UNCHECKED.sub(r"\1• [ ] ", text)
    text = _MD_BULLET.sub(r"\1• ", text)
    text = _MD_TABLE_SEP.sub("", text)
    text = _MD_TABLE_ROW.sub(
        lambda m: " | ".join(cell.strip() for cell in m.group(1).split("|")),
        text,
    )

    text = _MD_BOLD_ITALIC.sub(r"\1", text)
    text = _MD_BOLD_STAR.sub(r"\1", text)
    text = _MD_BOLD_UNDER.sub(r"\1", text)
    text = _MD_STRIKE.sub(r"\1", text)
    text = _MD_ITALIC_STAR.sub(r"\1", text)
    text = _MD_ITALIC_UNDER.sub(r"\1", text)

    for index, code in enumerate(inline_codes):
        text = text.replace(f"\x00CODE{index}\x00", code)
    for index, block in enumerate(fenced_blocks):
        text = text.replace(f"\x00FENCE{index}\x00", block)

    return re.sub(r"\n{3,}", "\n\n", text)


def _chunk_end(text: str, start: int, limit: int) -> int:
    if limit >= len(text):
        return len(text)
    for separator in ("\n\n", "\n"):
        index = text.rfind(separator, start + 1, limit)
        if index != -1:
            return index + len(separator)
    for index in range(limit - 1, start, -1):
        if text[index].isspace():
            return index + 1
    return limit


def _fence_boundaries(text: str) -> tuple[list[int], list[tuple[int, str, str]]]:
    offsets: list[int] = []
    fences: list[tuple[int, str, str]] = []
    marker = ""
    for match in _FENCE.finditer(text):
        run, info = match.groups()
        if not marker:
            marker = run
            fence = (f"{run}{info}\n", run)
        elif len(run) >= len(marker) and not info.strip():
            marker = ""
            fence = ("", "")
        else:
            continue
        offsets.append(match.end())
        fences.append((match.start(), *fence))
    return offsets, fences


def split_message_chunks(text: str, max_len: int) -> list[str]:
    """Split text at natural boundaries and balance code fences when space permits."""
    if max_len <= 0:
        raise ValueError("Maximum message length must be positive")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) <= max_len:
        return [text]

    offsets, fences = _fence_boundaries(text) if max_len >= 20 else ([], [])

    def fence_at(index: int) -> tuple[str, str]:
        position = bisect_right(offsets, index)
        return fences[position - 1][1:] if position else ("", "")

    def choose_end(start: int, limit: int) -> int:
        end = _chunk_end(text, start, limit)
        position = bisect_right(offsets, end)
        if position < len(fences):
            fence_start = fences[position][0]
            if start < fence_start < end:
                return fence_start
        return end

    chunks: list[str] = []
    start = 0
    while start < len(text):
        prefix, marker = fence_at(start)
        if len(prefix) + len(marker) + 2 > max_len:
            prefix = ""
        limit = start + max_len - len(prefix)
        end = choose_end(start, limit)
        while True:
            opening, closing = fence_at(end)
            if end == len(text) or not closing or len(opening) + len(closing) + 2 > max_len:
                suffix = ""
                break
            suffix = closing if text[end - 1] == "\n" else f"\n{closing}"
            if end + len(suffix) <= limit:
                break
            if limit - len(suffix) <= start:
                suffix = ""
                break
            end = choose_end(start, limit - len(suffix))
        chunks.append(prefix + text[start:end] + suffix)
        start = end
    return chunks


class Channel(ABC):
    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def capabilities(self) -> ChannelCapabilities: ...

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def send_message(self, msg: OutboundMessage) -> str | None: ...

    @abstractmethod
    async def send_proactive(self, session_key: str, text: str) -> bool: ...

    async def edit_message(
        self,
        session_key: str,
        message_id: str,
        text: str,
        *,
        parse_mode: str | None = None,
    ) -> str | None:
        return None

    async def send_typing(self, session_key: str) -> None:
        return None
