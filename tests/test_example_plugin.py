from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from app.channels import (
    AssistantRouter,
    Channel,
    ChannelCapabilities,
    ChannelRegistry,
    InboundMessage,
    OutboundMessage,
    make_session_key,
)
from app.config import Settings
from app.plugins import PluginContext, PluginManager, PluginResult


@pytest.fixture
def plugin_context() -> PluginContext:
    return PluginContext(
        settings=Settings(_env_file=None, plugins_dir=Path("plugins")),
        channel_registry=ChannelRegistry(),
    )


def inbound(text: str) -> InboundMessage:
    return InboundMessage(
        channel="qq",
        session_key=make_session_key("qq", "test-user", scope="c2c"),
        sender_id="test-user",
        chat_id="test-user",
        text=text,
        message_id="test-message",
    )


async def test_discovery_lifecycle_and_dispatch(
    plugin_context: PluginContext, caplog: pytest.LogCaptureFixture
) -> None:
    manager = PluginManager()
    discovered = manager.discover_directory(Path("plugins"))
    [plugin] = [plugin for plugin in discovered if plugin.name == "example_ping"]
    assert plugin in manager.list_plugins()

    with caplog.at_level(logging.DEBUG, logger="app.plugins.example_ping"):
        await manager.startup(plugin_context)
        try:
            assert manager.list_commands()["ping"].plugin_name == "example_ping"
            msg = inbound("/ping")
            result = await manager.dispatch_command("ping", "", msg, plugin_context)
            assert isinstance(result, PluginResult)
            assert result.handled is True
            assert result.stop_propagation is True
            assert result.reply_text is not None
            assert re.fullmatch(r"pong \(qq\) · \d+\.\d{3} ms", result.reply_text)

            assert await manager.dispatch_message(inbound("普通消息"), plugin_context) is None
        finally:
            await manager.shutdown()

    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "app.plugins.example_ping"
    ] == [
        "example_ping loaded",
        "example_ping observed a message on qq",
        "example_ping unloaded",
    ]


class RecordingChannel(Channel):
    name = "qq"
    capabilities = ChannelCapabilities()

    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def send_message(self, msg: OutboundMessage) -> str:
        self.sent.append(msg)
        return "sent-message"

    async def send_proactive(self, session_key: str, text: str) -> bool:
        return False


async def test_ping_through_assistant_router(plugin_context: PluginContext) -> None:
    channel = RecordingChannel()
    plugin_context.channel_registry.register(channel)
    manager = PluginManager()
    manager.discover_directory(plugin_context.settings.plugins_dir)
    router = AssistantRouter(
        settings=plugin_context.settings,
        channel_registry=plugin_context.channel_registry,
        plugin_manager=manager,
        plugin_context=plugin_context,
    )

    await manager.startup(plugin_context)
    try:
        msg = inbound("/ping")
        [reply] = await router.handle_message(msg)
        assert channel.sent == [reply]
        assert reply.session_key == msg.session_key
        assert reply.reply_to_message_id == msg.message_id
        assert re.fullmatch(r"pong \(qq\) · \d+\.\d{3} ms", reply.text)

        [help_reply] = await router.handle_message(inbound("/help"))
        assert "/ping" in help_reply.text
        assert channel.sent == [reply, help_reply]
    finally:
        await manager.shutdown()
