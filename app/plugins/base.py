"""Plugin hooks, context, and command declarations."""

from __future__ import annotations

import inspect
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from app.channels.base import InboundMessage, OutboundMessage
    from app.channels.registry import ChannelRegistry
    from app.config import Settings


@dataclass
class PluginContext:
    settings: Settings
    channel_registry: ChannelRegistry
    service: Any = None
    agy_runner: Any = None
    scheduler: Any = None
    router: Any = None
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("app.plugins"))


@dataclass
class PluginResult:
    handled: bool = True
    reply_text: str | None = None
    reply: OutboundMessage | None = None
    stop_propagation: bool = True


CommandHandler = Callable[
    ["InboundMessage", str, PluginContext], Awaitable[PluginResult | str | None]
]


@dataclass(frozen=True)
class RegisteredCommand:
    name: str
    description: str
    handler: CommandHandler
    plugin_name: str = ""


_Handler = TypeVar("_Handler", bound=Callable[..., Awaitable[PluginResult | str | None]])


def _normalize_command(name: str) -> str:
    return name.strip().lstrip("/").strip().lower()


def plugin_command(name: str, description: str = "") -> Callable[[_Handler], _Handler]:
    normalized = _normalize_command(name)
    if not normalized:
        raise ValueError("Plugin command name cannot be empty")

    def decorate(handler: _Handler) -> _Handler:
        vars(handler)["_plugin_command"] = (normalized, description)
        return handler

    return decorate


class Plugin(ABC):
    version: str = "0.1.0"
    description: str = ""
    priority: int = 100

    @property
    @abstractmethod
    def name(self) -> str: ...

    async def on_load(self, ctx: PluginContext) -> None:
        return None

    async def on_unload(self) -> None:
        return None

    async def on_message(self, msg: InboundMessage, ctx: PluginContext) -> PluginResult | None:
        return None

    def get_commands(self) -> dict[str, RegisteredCommand]:
        commands: dict[str, RegisteredCommand] = {}
        for attr, member in inspect.getmembers_static(type(self)):
            if isinstance(member, (staticmethod, classmethod)):
                member = member.__func__
            declaration = getattr(member, "_plugin_command", None)
            if declaration is not None:
                name, description = declaration
                commands[name] = RegisteredCommand(
                    name, description, getattr(self, attr), self.name
                )
        return commands
