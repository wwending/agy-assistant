"""Null AI Backend implementations for pure Knowledge Base mode (`AI_BACKEND=none`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from app.agy_runner import AgyStreamEvent, AgyTurnResult, ChatSession
from app.backends.base import DISABLED_CHAT_MESSAGE, DISABLED_ENRICHMENT_MESSAGE
from app.channels.base import normalize_session_key
from app.config import Settings
from app.enricher import EnrichmentError
from app.models import ArticleDetail, EnrichmentResult


class EnrichmentDisabledError(EnrichmentError):
    """Raised when Article Enrichment is invoked while the AI Backend is disabled."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class DisabledChatBackend:
    """No-op chat backend used when running in pure Knowledge Base mode (`AI_BACKEND=none`)."""

    backend_name: str = "none"
    is_enabled: bool = False

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings
        interactive_limit = max(1, int(settings.agy_interactive_concurrency)) if settings else 2
        background_limit = max(1, int(settings.agy_background_concurrency)) if settings else 1
        self._interactive_semaphore = asyncio.Semaphore(interactive_limit)
        self._background_semaphore = asyncio.Semaphore(background_limit)
        self._global_semaphore = self._background_semaphore
        self.active_session_key: str | None = None

    def init_db(self) -> None:
        """No-op: pure Knowledge Base mode does not require chat session persistence."""
        return None

    def get_session(self, chat_id: int | str) -> ChatSession:
        """Return a synthetic read-only session reflecting disabled mode."""
        return ChatSession(
            session_key=normalize_session_key(chat_id),
            conversation_id=None,
            active_model="none",
            last_input_tokens=0,
            turn_count=0,
            updated_at=_utc_now_iso(),
        )

    def list_sessions(self) -> list[ChatSession]:
        """Return an empty session list in disabled mode."""
        return []

    def reset_session(self, chat_id: int | str) -> None:
        """No-op session reset in disabled mode."""
        return None

    def set_model(self, chat_id: int | str, model: str | None) -> str:
        """Return `'none'` without mutating state in disabled mode."""
        return "none"

    async def cancel_chat(self, chat_id: int | str) -> bool:
        """Return False because no AI turns execute in disabled mode."""
        return False

    async def shutdown(self) -> None:
        """No-op shutdown hook for disabled backend parity."""
        return None

    async def compact_session(
        self,
        chat_id: int | str,
        instructions: str = "",
    ) -> AgyTurnResult:
        """Return a friendly disabled result without invoking any external CLI."""
        return AgyTurnResult(
            conversation_id=None,
            response=DISABLED_CHAT_MESSAGE,
            status="DISABLED",
            model="none",
        )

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
    ) -> AgyTurnResult:
        """Return a friendly disabled result without invoking any external CLI."""
        return AgyTurnResult(
            conversation_id=None,
            response=DISABLED_CHAT_MESSAGE,
            status="DISABLED",
            model="none",
        )


NullRunner = DisabledChatBackend


class DisabledEnricher:
    """No-op enrichment backend used when running in pure Knowledge Base mode (`AI_BACKEND=none`)."""

    backend_name: str = "none"
    is_enabled: bool = False

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings

    async def enrich(
        self,
        article: ArticleDetail,
        existing_tags: list[str] | None = None,
    ) -> EnrichmentResult:
        """Always raise `EnrichmentDisabledError` when invoked directly."""
        raise EnrichmentDisabledError(DISABLED_ENRICHMENT_MESSAGE)
