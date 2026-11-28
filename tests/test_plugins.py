from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent

import pytest

from app.channels import ChannelRegistry, InboundMessage
from app.config import Settings
from app.plugins import (
    ENTRY_POINT_GROUP,
    Plugin,
    PluginContext,
    PluginManager,
    PluginResult,
    plugin_command,
)
from app.plugins import manager as manager_module


@pytest.fixture
def ctx():
    return PluginContext(settings=Settings(), channel_registry=ChannelRegistry())


@pytest.fixture
def msg():
    return InboundMessage("telegram", "telegram:10", "10", "10", text="hello")


class Greeting(Plugin):
    name = "greeting"

    @plugin_command(" /HELLO ", "Say hello")
    async def greet(self, msg, arg, ctx):
        return f"hello {arg}"


async def test_decorated_bound_command_normalizes_and_keeps_metadata(msg, ctx):
    class InheritedGreeting(Greeting):
        name = "inherited"

        @property
        def unrelated(self):
            raise AssertionError("Discovery must not call unrelated getters")

    plugin = InheritedGreeting()
    commands = plugin.get_commands()
    assert list(commands) == ["hello"]
    command = commands["hello"]
    assert (command.name, command.description, command.plugin_name) == (
        "hello",
        "Say hello",
        "inherited",
    )
    assert await command.handler(msg, "world", ctx) == "hello world"
    manager = PluginManager()
    manager.register(plugin)
    assert await manager.dispatch_command(" /HELLO ", "world", msg, ctx) == PluginResult(
        reply_text="hello world"
    )
    assert await manager.dispatch_command("missing", "", msg, ctx) is None


@pytest.mark.parametrize("name", ["", " ", "/", " // "])
def test_plugin_command_rejects_empty_name(name):
    with pytest.raises(ValueError):
        plugin_command(name)


class Middleware(Plugin):
    name = ""

    def __init__(self, name, priority, calls, *, result=None):
        self.name = name
        self.priority = priority
        self.calls = calls
        self.result = result

    @plugin_command("collision")
    async def collision(self, msg, arg, ctx):
        self.calls.append(("command", self.name))
        return self.name

    async def on_load(self, ctx):
        self.calls.append(("load", self.name))

    async def on_unload(self):
        self.calls.append(("unload", self.name))

    async def on_message(self, msg, ctx):
        self.calls.append(("message", self.name))
        return self.result


async def test_registration_order_priority_and_command_collision(msg, ctx):
    calls = []
    slow = Middleware("slow", 100, calls)
    first = Middleware("first", 0, calls)
    second = Middleware("second", 0, calls)
    manager = PluginManager()
    for plugin in (slow, first, second):
        manager.register(plugin)
    assert manager.list_plugins() == [first, second, slow]
    assert manager.list_commands()["collision"].plugin_name == "first"
    manager.list_commands().clear()
    with pytest.raises(ValueError):
        manager.register(Middleware("first", 500, calls))
    with pytest.raises(ValueError):
        manager.register(Middleware(" ", 10, calls))

    assert await manager.dispatch_message(msg, ctx) is None
    assert calls == [("message", "first"), ("message", "second"), ("message", "slow")]
    assert await manager.dispatch_command("/COLLISION", "", msg, ctx) == PluginResult(
        reply_text="first"
    )
    assert calls[-1] == ("command", "first")

    assert manager.unregister("first") is first
    assert manager.unregister("missing") is None
    assert await manager.dispatch_command("collision", "", msg, ctx) == PluginResult(
        reply_text="second"
    )
    assert manager.list_commands()["collision"].plugin_name == "second"


@pytest.mark.parametrize("stop_later", [False, True])
async def test_middleware_pass_through_records_reply_and_stop_short_circuits(msg, ctx, stop_later):
    calls = []
    initial = PluginResult(reply_text="first response", stop_propagation=False)
    final = PluginResult(reply_text="stop here")
    manager = PluginManager()
    manager.register(Middleware("first", 1, calls, result=initial))
    manager.register(
        Middleware(
            "second",
            2,
            calls,
            result=final if stop_later else PluginResult(handled=False, reply_text="ignored"),
        )
    )
    manager.register(Middleware("third", 3, calls))
    result = await manager.dispatch_message(msg, ctx)
    assert result is (final if stop_later else initial)
    expected = [("message", "first"), ("message", "second")]
    if not stop_later:
        expected.append(("message", "third"))
    assert calls == expected


async def test_hook_and_command_failures_are_isolated(msg, ctx, caplog):
    calls = []

    class BrokenLoad(Middleware):
        async def on_load(self, ctx):
            await super().on_load(ctx)
            raise RuntimeError("load failure")

    class BrokenHooks(Middleware):
        async def on_message(self, msg, ctx):
            await super().on_message(msg, ctx)
            raise RuntimeError("message failure")

        async def on_unload(self):
            await super().on_unload()
            raise RuntimeError("unload failure")

        @plugin_command("fails")
        async def broken_command(self, msg, arg, ctx):
            raise RuntimeError("command failure")

    manager = PluginManager()
    manager.register(BrokenLoad("broken load", 0, calls))
    manager.register(Middleware("early", 10, calls))
    manager.register(BrokenHooks("broken hooks", 20, calls))
    manager.register(Middleware("healthy", 30, calls, result=PluginResult(reply_text="worked")))
    await manager.startup(ctx)
    assert manager.list_commands()["collision"].plugin_name == "early"
    assert await manager.dispatch_command("fails", "", msg, ctx) is None
    assert await manager.dispatch_message(msg, ctx) == PluginResult(reply_text="worked")
    await manager.shutdown()
    assert calls == [
        ("load", "broken load"),
        ("load", "early"),
        ("load", "broken hooks"),
        ("load", "healthy"),
        ("message", "early"),
        ("message", "broken hooks"),
        ("message", "healthy"),
        ("unload", "healthy"),
        ("unload", "broken hooks"),
        ("unload", "early"),
    ]
    for failure in ("load failure", "message failure", "unload failure", "command failure"):
        assert failure in caplog.text


async def test_unexpected_message_hook_results_are_isolated(msg, ctx, caplog):
    calls = []
    manager = PluginManager()
    manager.register(Middleware("bad str", 10, calls, result="unexpected"))
    manager.register(Middleware("bad int", 20, calls, result=1))
    expected = PluginResult(reply_text="worked")
    manager.register(Middleware("healthy", 30, calls, result=expected))

    assert await manager.dispatch_message(msg, ctx) is expected
    assert calls == [("message", name) for name in ("bad str", "bad int", "healthy")]
    assert "Plugin bad str message hook returned unexpected type str" in caplog.messages
    assert "Plugin bad int message hook returned unexpected type int" in caplog.messages


def write_plugin(path: Path, source: str) -> None:
    path.write_text(dedent(source), encoding="utf-8")


def test_discover_directory_is_sorted_fault_isolated_and_supports_packages(tmp_path, caplog):
    manager = PluginManager()
    assert manager.discover_directory(tmp_path / "absent") == []

    write_plugin(tmp_path / "a_broken.py", "class :\n")
    write_plugin(tmp_path / "b_import_error.py", "import nonexistent_plugin_dependency\n")
    write_plugin(tmp_path / "_private.py", "raise RuntimeError('must be skipped')\n")
    write_plugin(
        tmp_path / "c_class.py",
        """
        from app.plugins import Plugin

        class Direct(Plugin):
            name = "direct"

        class BadConstructor(Plugin):
            name = "constructor failure"

            def __init__(self, required):
                pass

        class Sibling(Plugin):
            name = "sibling"
    """,
    )
    write_plugin(
        tmp_path / "d_factory.py",
        """
        from app.plugins import Plugin

        class FactoryPlugin(Plugin):
            name = "factory"

        def create_plugin():
            return [FactoryPlugin(), FactoryPlugin()]
    """,
    )
    package = tmp_path / "e_package"
    package.mkdir()
    write_plugin(package / "__init__.py", "from .implementation import PLUGIN\n")
    write_plugin(
        package / "implementation.py",
        """
        from app.plugins import Plugin

        class PackagePlugin(Plugin):
            name = "package"

        PLUGIN = PackagePlugin()
    """,
    )
    plugin_dir = tmp_path / "f_plugin_subdir"
    plugin_dir.mkdir()
    write_plugin(
        plugin_dir / "plugin.py",
        """
        from app.plugins import Plugin

        class Exported(Plugin):
            name = "explicit export"

        PLUGINS = [Exported()]
    """,
    )
    assert manager.discover_directory(tmp_path / "a_broken.py") == []
    plugins = manager.discover_directory(tmp_path)
    assert [plugin.name for plugin in plugins] == [
        "direct",
        "sibling",
        "factory",
        "package",
        "explicit export",
    ]
    assert manager.list_plugins() == plugins
    assert "a_broken.py" in caplog.text
    assert "b_import_error.py" in caplog.text
    assert "must be skipped" not in caplog.text


@dataclass
class EntryPoint:
    name: str
    value: object

    def load(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def test_discover_entry_points_accepts_class_instance_factory_and_skips_failures(
    monkeypatch, caplog
):
    class ClassPlugin(Plugin):
        name = "class"

    class FactoryPlugin(Plugin):
        name = "factory"

    def entries(*, group):
        assert group == ENTRY_POINT_GROUP
        return [
            EntryPoint("class", ClassPlugin),
            EntryPoint("broken", RuntimeError("entry point error")),
            EntryPoint("instance", Greeting()),
            EntryPoint("factory", lambda: iter([FactoryPlugin()])),
        ]

    monkeypatch.setattr(manager_module.metadata, "entry_points", entries)
    manager = PluginManager()
    assert [plugin.name for plugin in manager.discover_entry_points()] == [
        "class",
        "greeting",
        "factory",
    ]
    assert "entry point error" in caplog.text
