"""Public API for in-process Assistant extensions."""

from __future__ import annotations

from .base import (
    CommandHandler,
    Plugin,
    PluginContext,
    PluginResult,
    RegisteredCommand,
    plugin_command,
)
from .manager import ENTRY_POINT_GROUP, PluginManager

__all__ = [
    "ENTRY_POINT_GROUP",
    "CommandHandler",
    "Plugin",
    "PluginContext",
    "PluginManager",
    "PluginResult",
    "RegisteredCommand",
    "plugin_command",
]
