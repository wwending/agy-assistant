"""Pluggable AI Backend abstractions, null mode, and factory wiring (ADR-0008)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.backends.base import (
    DISABLED_CHAT_MESSAGE,
    DISABLED_ENRICHMENT_MESSAGE,
    SUPPORTED_AI_BACKENDS,
    ChatBackend,
    EnrichmentBackend,
    get_backend_name,
    is_backend_enabled,
)

if TYPE_CHECKING:
    from app.backends.factory import (
        AgyChatBackend,
        AgyEnrichmentBackend,
        create_backends,
        create_chat_backend,
        create_enrichment_backend,
        is_agy_binary_available,
        resolve_ai_backend,
    )
    from app.backends.null import (
        DisabledChatBackend,
        DisabledEnricher,
        EnrichmentDisabledError,
        NullRunner,
    )

_NULL_EXPORTS = frozenset(
    {
        "DisabledChatBackend",
        "DisabledEnricher",
        "EnrichmentDisabledError",
        "NullRunner",
    }
)
_FACTORY_EXPORTS = frozenset(
    {
        "AgyChatBackend",
        "AgyEnrichmentBackend",
        "create_backends",
        "create_chat_backend",
        "create_enrichment_backend",
        "is_agy_binary_available",
        "resolve_ai_backend",
    }
)


def __getattr__(name: str) -> Any:
    if name in _NULL_EXPORTS:
        from app.backends import null

        return getattr(null, name)
    if name in _FACTORY_EXPORTS:
        from app.backends import factory

        return getattr(factory, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AgyChatBackend",
    "AgyEnrichmentBackend",
    "ChatBackend",
    "DISABLED_CHAT_MESSAGE",
    "DISABLED_ENRICHMENT_MESSAGE",
    "DisabledChatBackend",
    "DisabledEnricher",
    "EnrichmentBackend",
    "EnrichmentDisabledError",
    "NullRunner",
    "SUPPORTED_AI_BACKENDS",
    "create_backends",
    "create_chat_backend",
    "create_enrichment_backend",
    "get_backend_name",
    "is_agy_binary_available",
    "is_backend_enabled",
    "resolve_ai_backend",
]
