"""Protocols and runtime helpers for pluggable AI Backends (ADR-0008).

Keep runtime imports in this module lightweight (stdlib only) so platform-neutral
modules such as `app.channels.router` can inspect backend state without triggering
circular imports through `app.agy_runner` or `app.enricher`.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from app.agy_runner import AgyStreamEvent, AgyTurnResult, ChatSession
    from app.models import ArticleDetail, EnrichmentResult

SUPPORTED_AI_BACKENDS: tuple[str, ...] = ("auto", "agy", "none")

DISABLED_CHAT_MESSAGE = (
    "当前处于纯知识库模式（AI_BACKEND=none），未启用 AI 后端。"
    "文章收录、检索、笔记与 /weblogin 均正常可用。"
)

DISABLED_ENRICHMENT_MESSAGE = (
    "当前处于纯知识库模式（AI_BACKEND=none），未启用 AI 自动整理后端。"
    "文章原文、检索、笔记与 /weblogin 均正常可用。"
)


@runtime_checkable
class ChatBackend(Protocol):
    """Pluggable interactive and headless AI Assistant backend interface."""

    backend_name: str
    is_enabled: bool
    _global_semaphore: asyncio.Semaphore
    active_session_key: str | None

    def init_db(self) -> None: ...

    def get_session(self, chat_id: int | str) -> ChatSession: ...

    def list_sessions(self) -> list[ChatSession]: ...

    def reset_session(self, chat_id: int | str) -> None: ...

    def set_model(self, chat_id: int | str, model: str | None) -> str: ...

    async def cancel_chat(self, chat_id: int | str) -> bool: ...

    async def compact_session(
        self,
        chat_id: int | str,
        instructions: str = ...,
    ) -> AgyTurnResult: ...

    async def run_turn(
        self,
        chat_id: int | str,
        prompt: str,
        *,
        model_override: str | None = None,
        force_deep: bool = False,
        stateless: bool = False,
        disable_slash_commands: bool = False,
        timeout_seconds: int | None = None,
        on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None,
    ) -> AgyTurnResult: ...


@runtime_checkable
class EnrichmentBackend(Protocol):
    """Pluggable Article Enrichment backend interface."""

    backend_name: str
    is_enabled: bool

    async def enrich(
        self,
        article: ArticleDetail,
        existing_tags: list[str] | None = None,
    ) -> EnrichmentResult: ...


def is_backend_enabled(backend: object | None) -> bool:
    """Return True when `backend` is present and not explicitly disabled."""
    if backend is None:
        return False
    return bool(getattr(backend, "is_enabled", True))


def get_backend_name(backend: object | None, default: str = "none") -> str:
    """Return the active backend slug for diagnostics, `/status`, and `/settings`."""
    if backend is None:
        return default
    name = getattr(backend, "backend_name", None)
    if isinstance(name, str) and name.strip():
        return name.strip()

    agy_mod = sys.modules.get("app.agy_runner")
    agy_runner_cls = getattr(agy_mod, "AgyRunner", None) if agy_mod is not None else None
    if isinstance(agy_runner_cls, type) and isinstance(backend, agy_runner_cls):
        return "agy"

    enricher_mod = sys.modules.get("app.enricher")
    agy_enricher_cls = (
        getattr(enricher_mod, "AgyEnricher", None) if enricher_mod is not None else None
    )
    if isinstance(agy_enricher_cls, type) and isinstance(backend, agy_enricher_cls):
        return "agy"

    return default
