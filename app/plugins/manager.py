"""Discover and dispatch in-process extensions with per-plugin fault isolation."""

from __future__ import annotations

import inspect
import logging
import sys
from collections.abc import Iterable
from importlib import metadata, util
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING
from uuid import uuid4

from .base import Plugin, PluginContext, PluginResult, RegisteredCommand, _normalize_command

if TYPE_CHECKING:
    from app.channels.base import InboundMessage

logger = logging.getLogger(__name__)
ENTRY_POINT_GROUP = "agy_assistant.plugins"


class PluginManager:
    def __init__(self) -> None:
        self._plugins: dict[str, Plugin] = {}
        self._plugin_commands: dict[str, dict[str, RegisteredCommand]] = {}
        self._commands: dict[str, RegisteredCommand] = {}
        self._disabled: set[str] = set()

    def register(self, plugin: Plugin) -> None:
        name = plugin.name.strip()
        if not name or name in self._plugins:
            raise ValueError(f"Empty or duplicate plugin name: {plugin.name!r}")
        commands = plugin.get_commands()
        self._plugins[name] = plugin
        self._plugin_commands[name] = commands
        self._rebuild_commands()

    def unregister(self, name: str) -> Plugin | None:
        name = name.strip()
        plugin = self._plugins.pop(name, None)
        if plugin is not None:
            self._plugin_commands.pop(name)
            self._disabled.discard(name)
            self._rebuild_commands()
        return plugin

    def _ordered_names(self) -> list[str]:
        return sorted(self._plugins, key=lambda name: self._plugins[name].priority)

    def _active_plugins(self) -> list[Plugin]:
        return [self._plugins[name] for name in self._ordered_names() if name not in self._disabled]

    def _rebuild_commands(self) -> None:
        self._commands.clear()
        for name in self._ordered_names():
            if name not in self._disabled:
                for command, registration in self._plugin_commands[name].items():
                    self._commands.setdefault(command, registration)

    def list_plugins(self) -> list[Plugin]:
        return [self._plugins[name] for name in self._ordered_names()]

    def list_commands(self) -> dict[str, RegisteredCommand]:
        return self._commands.copy()

    def _register_discovered(self, candidate: object, origin: object) -> list[Plugin]:
        registered: list[Plugin] = []
        try:
            if callable(candidate) and not isinstance(candidate, Plugin):
                candidate = candidate()
            if isinstance(candidate, Plugin):
                candidates: Iterable[object] = (candidate,)
            elif isinstance(candidate, Iterable) and not isinstance(candidate, (str, bytes)):
                candidates = candidate
            else:
                raise TypeError("Expected a Plugin or iterable of Plugins")
            for plugin in candidates:
                try:
                    if not isinstance(plugin, Plugin):
                        raise TypeError("Expected a Plugin instance")
                    self.register(plugin)
                    registered.append(plugin)
                except Exception:
                    logger.exception("Could not register plugin from %s", origin)
        except Exception:
            logger.exception("Could not construct plugins from %s", origin)
        return registered

    @staticmethod
    def _load_module(path: Path, *, package: bool) -> ModuleType:
        name = f"_agy_plugin_{uuid4().hex}"
        spec = util.spec_from_file_location(
            name, path, submodule_search_locations=[str(path.parent)] if package else None
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load plugin module {path}")
        module = util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
        return module

    def _discover_module(self, module: ModuleType, path: Path) -> list[Plugin]:
        factory = getattr(module, "create_plugin", None)
        if callable(factory):
            return self._register_discovered(factory, path)
        exports = [vars(module)[name] for name in ("PLUGIN", "PLUGINS") if name in vars(module)]
        if not exports:
            exports = [
                value
                for value in vars(module).values()
                if isinstance(value, type)
                and issubclass(value, Plugin)
                and value.__module__ == module.__name__
                and not inspect.isabstract(value)
            ]
        return [plugin for export in exports for plugin in self._register_discovered(export, path)]

    def discover_directory(self, plugins_dir: Path) -> list[Plugin]:
        if not plugins_dir.is_dir():
            return []
        discovered: list[Plugin] = []
        for entry in sorted(plugins_dir.iterdir()):
            if entry.name.startswith("_"):
                continue
            package = entry.is_dir()
            if package:
                path = entry / "__init__.py"
                if not path.is_file():
                    path = entry / "plugin.py"
            else:
                path = entry
            if path.suffix != ".py" or not path.is_file():
                continue
            try:
                module = self._load_module(path, package=package)
                discovered.extend(self._discover_module(module, path))
            except Exception:
                logger.exception("Could not load plugin module %s", path)
        return discovered

    def discover_entry_points(self, group: str = ENTRY_POINT_GROUP) -> list[Plugin]:
        discovered: list[Plugin] = []
        for entry in metadata.entry_points(group=group):
            try:
                discovered.extend(self._register_discovered(entry.load(), entry.name))
            except Exception:
                logger.exception("Could not load plugin entry point %s", entry.name)
        return discovered

    async def startup(self, ctx: PluginContext) -> None:
        for name in self._ordered_names():
            plugin = self._plugins.get(name)
            if plugin is None:
                continue
            try:
                await plugin.on_load(ctx)
            except Exception:
                self._disabled.add(name)
                logger.exception("Could not start plugin %s", name)
            else:
                self._disabled.discard(name)
            self._rebuild_commands()

    async def shutdown(self) -> None:
        for plugin in reversed(self._active_plugins()):
            try:
                await plugin.on_unload()
            except Exception:
                logger.exception("Could not stop plugin %s", plugin.name)

    async def dispatch_command(
        self, command: str, arg: str, msg: InboundMessage, ctx: PluginContext
    ) -> PluginResult | None:
        registration = self._commands.get(_normalize_command(command))
        if registration is None:
            return None
        try:
            result = await registration.handler(msg, arg, ctx)
        except Exception:
            logger.exception("Plugin %s command %s failed", registration.plugin_name, command)
            return None
        if isinstance(result, str):
            return PluginResult(reply_text=result)
        return result

    async def dispatch_message(
        self, msg: InboundMessage, ctx: PluginContext
    ) -> PluginResult | None:
        handled = None
        for plugin in self._active_plugins():
            try:
                result = await plugin.on_message(msg, ctx)
            except Exception:
                logger.exception("Plugin %s message hook failed", plugin.name)
                continue
            if result is not None and not isinstance(result, PluginResult):
                logger.warning(
                    "Plugin %s message hook returned unexpected type %s",
                    plugin.name,
                    type(result).__name__,
                )
                continue
            if result is not None and result.handled:
                if result.stop_propagation:
                    return result
                handled = result
        return handled
