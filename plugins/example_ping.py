"""A minimal Plugin with a command and a passive message hook."""

from __future__ import annotations

import logging
from time import perf_counter
from typing import TYPE_CHECKING

from app.plugins import Plugin, PluginResult, plugin_command

if TYPE_CHECKING:
    from app.channels import InboundMessage
    from app.plugins import PluginContext

logger = logging.getLogger("app.plugins.example_ping")


class ExamplePing(Plugin):
    name: str = "example_ping"
    version: str = "0.1.0"
    description: str = "Reply with the current channel and local handler latency."
    priority: int = 100

    async def on_load(self, ctx: PluginContext) -> None:
        logger.info("example_ping loaded")

    async def on_unload(self) -> None:
        logger.info("example_ping unloaded")

    async def on_message(self, msg: InboundMessage, ctx: PluginContext) -> None:
        # Observe the channel without logging message contents or IDs.
        logger.debug("example_ping observed a message on %s", msg.channel)
        return None

    @plugin_command("ping", description="Show the channel and local handler latency")
    async def ping(self, msg: InboundMessage, arg: str, ctx: PluginContext) -> PluginResult:
        # Measure local response preparation before any transport I/O.
        started = perf_counter()
        reply = f"pong ({msg.channel})"
        elapsed_ms = (perf_counter() - started) * 1000
        return PluginResult(
            handled=True,
            reply_text=f"{reply} · {elapsed_ms:.3f} ms",
            stop_propagation=True,
        )
