"""Backend resolution and factory wiring for pluggable AI Backends (ADR-0008)."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

from app.agy_runner import AgyRunner
from app.backends.base import (
    SUPPORTED_AI_BACKENDS,
    ChatBackend,
    EnrichmentBackend,
)
from app.backends.null import DisabledChatBackend, DisabledEnricher
from app.config import Settings
from app.enricher import AgyEnricher

logger = logging.getLogger(__name__)


class AgyChatBackend(AgyRunner):
    """`agy` CLI-backed implementation of `ChatBackend`."""

    backend_name: str = "agy"
    is_enabled: bool = True


class AgyEnrichmentBackend(AgyEnricher):
    """`agy` CLI-backed implementation of `EnrichmentBackend`."""

    backend_name: str = "agy"
    is_enabled: bool = True


def is_agy_binary_available(agy_bin: str) -> bool:
    """Return True when `agy_bin` points to an executable file or exists on PATH."""
    raw = (agy_bin or "").strip()
    if not raw:
        return False
    candidate = Path(raw)
    if candidate.is_file():
        return os.name == "nt" or os.access(candidate, os.X_OK)
    return shutil.which(raw) is not None


def resolve_ai_backend(settings: Settings) -> str:
    """Resolve the effective AI Backend name (`'agy'` or `'none'`) from settings."""
    configured = (settings.ai_backend or "auto").strip().lower()
    if configured not in SUPPORTED_AI_BACKENDS:
        supported = ", ".join(SUPPORTED_AI_BACKENDS)
        raise ValueError(
            f"Unsupported AI_BACKEND={settings.ai_backend!r}. Supported values: {supported}."
        )

    if configured == "none":
        return "none"

    if configured == "agy":
        if not is_agy_binary_available(settings.agy_bin):
            logger.warning(
                "AI_BACKEND=agy is configured, but agy binary %r was not found or is not executable.",
                settings.agy_bin,
            )
        return "agy"

    # configured == "auto"
    if is_agy_binary_available(settings.agy_bin):
        return "agy"

    logger.info(
        "AI_BACKEND=auto: agy binary %r was not found; degrading gracefully to pure Knowledge Base mode (none).",
        settings.agy_bin,
    )
    return "none"


def create_chat_backend(
    settings: Settings,
    *,
    resolved_backend: str | None = None,
) -> ChatBackend:
    """Instantiate the configured `ChatBackend`."""
    backend = resolved_backend if resolved_backend is not None else resolve_ai_backend(settings)
    normalized = backend.strip().lower()
    if normalized == "agy":
        return AgyChatBackend(settings=settings)
    if normalized == "none":
        return DisabledChatBackend(settings=settings)
    supported = ", ".join(SUPPORTED_AI_BACKENDS)
    raise ValueError(f"Unsupported resolved AI backend {backend!r}. Supported values: {supported}.")


def create_enrichment_backend(
    settings: Settings,
    *,
    semaphore: asyncio.Semaphore | None = None,
    resolved_backend: str | None = None,
) -> EnrichmentBackend:
    """Instantiate the configured `EnrichmentBackend`."""
    backend = resolved_backend if resolved_backend is not None else resolve_ai_backend(settings)
    normalized = backend.strip().lower()
    if normalized == "agy":
        return AgyEnrichmentBackend(settings, semaphore=semaphore)
    if normalized == "none":
        return DisabledEnricher(settings=settings)
    supported = ", ".join(SUPPORTED_AI_BACKENDS)
    raise ValueError(f"Unsupported resolved AI backend {backend!r}. Supported values: {supported}.")


def create_backends(settings: Settings) -> tuple[str, ChatBackend, EnrichmentBackend]:
    """Resolve and construct the paired `(backend_name, chat_backend, enrichment_backend)`."""
    resolved = resolve_ai_backend(settings)
    chat_backend = create_chat_backend(settings, resolved_backend=resolved)
    enrichment_backend = create_enrichment_backend(
        settings,
        semaphore=getattr(chat_backend, "_background_semaphore", chat_backend._global_semaphore),
        resolved_backend=resolved,
    )
    return resolved, chat_backend, enrichment_backend
