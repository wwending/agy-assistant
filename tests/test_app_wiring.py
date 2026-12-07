import html
from pathlib import Path
from unittest.mock import AsyncMock, Mock, create_autospec

import pytest

from app import agy_runner
from app.channels import Channel, ChannelCapabilities, OutboundMessage, TelegramChannel, base
from app.config import Settings
from app.main import create_app
from app.plugins import Plugin, PluginResult, plugin_command
from app.scheduler import ProactiveScheduler
from app.telegram_bot import TelegramBot

TELEGRAM = "telegram:42"
QQ = "qq:c2c:person"
RUN_AT = "2030-01-01T08:00:00+08:00"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        plugins_dir=tmp_path / "plugins",
        allowed_telegram_user_ids="bad, 42, 43",
        telegram_bot_token="",
        agy_user="",
    )


@pytest.fixture
def job_runner(settings):
    def stream(*, prompt, **kwargs):
        return [{"type": "result", "status": "success", "response": prompt}]

    return agy_runner.AgyRunner(settings, stream_runner=stream)


def test_create_app_wires_shared_components(settings):
    state = create_app(settings=settings).state

    assert state.channel_registry.list_channels() == [state.telegram_channel]
    assert isinstance(state.telegram_channel, TelegramChannel)
    assert state.telegram_channel.bot is state.telegram_bot
    assert state.router.channel_registry is state.channel_registry
    assert state.router.plugin_manager is state.plugin_manager
    assert state.telegram_bot.on_enriched in state.service._callbacks
    assert state.router.on_enriched in state.service._callbacks
    assert state.telegram_bot.plugin_manager is state.plugin_manager
    ctx = state.telegram_bot.plugin_context
    assert ctx is state.router.plugin_context
    assert ctx.router is state.router
    assert ctx.settings is state.settings
    assert ctx.channel_registry is state.channel_registry
    assert ctx.service is state.service
    assert ctx.agy_runner is state.agy_runner
    assert ctx.scheduler is state.scheduler


def test_session_key_helpers_are_shared():
    assert agy_runner.normalize_session_key is base.normalize_session_key
    assert agy_runner.extract_legacy_telegram_chat_id is base.extract_legacy_telegram_chat_id


async def test_telegram_channel_capabilities_and_delegation():
    bot = create_autospec(TelegramBot, instance=True)
    bot.is_configured = True
    bot.send_message.return_value = 88
    bot.edit_message_text.return_value = 88
    bot.send_proactive_message.return_value = None  # Legacy delivery callback.
    channel = TelegramChannel(bot)

    assert channel.name == "telegram"
    assert channel.capabilities == ChannelCapabilities(
        supports_stream_edit=True,
        allows_plain_urls=True,
        supports_markdown=True,
        supports_proactive_push=True,
        supports_typing_indicator=True,
        supports_media_attachments=True,
        max_message_len=4000,
    )
    await channel.start()
    await channel.stop()
    bot.start.assert_awaited_once_with()
    bot.stop.assert_awaited_once_with()

    assert await channel.send_message(OutboundMessage(TELEGRAM, "**hello**", "7")) == "88"
    bot.send_message.assert_awaited_once_with(
        42,
        "<b>hello</b>",
        reply_to_message_id=7,
        parse_mode="HTML",
        fallback_plain_text="**hello**",
    )
    assert (
        await channel.send_message(OutboundMessage(TELEGRAM, "<i>hello</i>", "invalid", "HTML"))
        == "88"
    )
    bot.send_message.assert_awaited_with(
        42, "<i>hello</i>", reply_to_message_id=None, parse_mode="HTML"
    )
    assert await channel.edit_message(TELEGRAM, "88", "<b>edited</b>", parse_mode="HTML") == "88"
    bot.edit_message_text.assert_awaited_once_with(42, 88, "<b>edited</b>", parse_mode="HTML")
    assert await channel.edit_message(TELEGRAM, "88", "**edited**") == "88"
    bot.edit_message_text.assert_awaited_with(
        42, 88, "<b>edited</b>", parse_mode="HTML", fallback_plain_text="**edited**"
    )
    assert await channel.edit_message(TELEGRAM, "bad-id", "invalid") is None
    assert await channel.send_proactive(TELEGRAM, "job output")
    bot.send_proactive_message.assert_awaited_once_with(42, "job output")
    await channel.send_typing(TELEGRAM)
    bot.send_chat_action.assert_awaited_once_with(42, "typing")

    assert await channel.send_message(OutboundMessage(QQ, "wrong channel")) is None
    assert await channel.edit_message(QQ, "88", "wrong channel") is None
    assert not await channel.send_proactive(QQ, "wrong channel")
    await channel.send_typing(QQ)
    assert bot.send_message.await_count == 2
    assert bot.edit_message_text.await_count == 2
    assert bot.send_proactive_message.await_count == 1
    assert bot.send_chat_action.await_count == 1


async def test_telegram_channel_proactive_reports_delivery_failures(settings, monkeypatch):
    state = create_app(settings=settings).state
    bot = state.telegram_bot
    channel = state.telegram_channel
    send = AsyncMock(return_value=None)
    monkeypatch.setattr(bot, "send_message", send)

    assert not await channel.send_proactive(TELEGRAM, "unconfigured")
    send.assert_not_awaited()

    monkeypatch.setattr(bot, "_external_client", object())
    assert not await channel.send_proactive(TELEGRAM, "sendMessage failed")
    send.assert_awaited_once()
    send.side_effect = RuntimeError("transport failed")
    assert not await channel.send_proactive(TELEGRAM, "transport failed")


class Interceptor(Plugin):
    name = "interceptor"

    def __init__(self):
        self.commands = []
        self.messages = []

    @plugin_command("ping")
    async def ping(self, msg, arg, ctx):
        self.commands.append((msg, arg, ctx))
        return PluginResult(reply_text=f"**pong** {arg}")

    async def on_message(self, msg, ctx):
        self.messages.append((msg, ctx))
        if msg.text == "intercept":
            return PluginResult(
                reply=OutboundMessage(TELEGRAM, "<i>intercepted</i>", "77", parse_mode="HTML")
            )
        if msg.text == "/help":
            return PluginResult(reply_text="plugin help", stop_propagation=False)
        return PluginResult(handled=False)


def telegram_message(text, *, sender=42):
    return {
        "from": {"id": sender},
        "chat": {"id": -40, "type": "supergroup"},
        "message_id": 12,
        "reply_to_message": {"message_id": 11},
        "text": text,
    }


async def test_telegram_plugin_order_replies_and_native_fallthrough(settings, monkeypatch):
    state = create_app(settings=settings).state
    plugin = Interceptor()
    state.plugin_manager.register(plugin)
    bot = state.telegram_bot
    send = AsyncMock()
    native_command = AsyncMock()
    native_url = AsyncMock()
    native_assistant = AsyncMock()
    monkeypatch.setattr(bot, "send_message", send)
    monkeypatch.setattr(bot, "_handle_command", native_command)
    monkeypatch.setattr(bot, "_handle_url_capture", native_url)
    monkeypatch.setattr(bot, "_handle_assistant_turn", native_assistant)

    await bot._handle_message(telegram_message("/ping denied", sender=99))
    assert plugin.commands == plugin.messages == []
    send.assert_not_awaited()

    ping = telegram_message("/PING@ExampleBot trailing args")
    await bot._handle_message(ping)
    [(inbound, arg, ctx)] = plugin.commands
    assert arg == "trailing args"
    assert ctx is state.router.plugin_context
    assert inbound.channel == "telegram"
    assert inbound.session_key == "telegram:-40"
    assert (inbound.sender_id, inbound.chat_id, inbound.chat_type) == ("42", "-40", "group")
    assert (inbound.message_id, inbound.reply_to_message_id) == ("12", "11")
    assert inbound.text == ping["text"]
    assert inbound.raw is ping
    assert plugin.messages == []
    send.assert_awaited_once_with(
        -40,
        "<b>pong</b> trailing args",
        reply_to_message_id=12,
        parse_mode="HTML",
        fallback_plain_text="**pong** trailing args",
    )

    await bot._handle_message(telegram_message("intercept"))
    assert len(plugin.messages) == 1
    send.assert_awaited_with(42, "<i>intercepted</i>", reply_to_message_id=77, parse_mode="HTML")
    native_command.assert_not_awaited()
    native_url.assert_not_awaited()
    native_assistant.assert_not_awaited()

    help_message = telegram_message("/help")
    await bot._handle_message(help_message)
    send.assert_awaited_with(
        -40,
        "plugin help",
        reply_to_message_id=12,
        parse_mode="HTML",
        fallback_plain_text="plugin help",
    )
    native_command.assert_awaited_once_with(
        chat_id=-40, user_msg_id=12, text="/help", message=help_message
    )

    url = "https://example.com/article"
    await bot._handle_message(telegram_message(url))
    assert plugin.messages[-1][0].urls == [url]
    native_url.assert_awaited_once_with(chat_id=-40, user_msg_id=12, url=url)
    assistant_message = telegram_message("regular message")
    await bot._handle_message(assistant_message)
    native_assistant.assert_awaited_once_with(
        chat_id=-40, user_msg_id=12, text="regular message", message=assistant_message
    )


@pytest.mark.parametrize("char", ["x", "&"])
async def test_long_telegram_plugin_reply_is_sent_in_full(settings, monkeypatch, char):
    bot = create_app(settings=settings).state.telegram_bot
    request = AsyncMock(return_value=({"message_id": 88}, None))
    monkeypatch.setattr(bot, "_api_call_detail", request)
    inbound = base.InboundMessage("telegram", TELEGRAM, "42", "42", message_id="12")
    max_len = TelegramChannel.capabilities.max_message_len
    text = char * (max_len + 100)
    result = PluginResult(reply=OutboundMessage("", text))

    assert await bot._handle_plugin_result(inbound, result)
    payloads = [call.args[1] for call in request.await_args_list]
    assert len(payloads) >= 2
    assert all(call.args[0] == "sendMessage" for call in request.await_args_list)
    assert all(payload["chat_id"] == 42 and payload["parse_mode"] == "HTML" for payload in payloads)
    assert all(len(payload["text"]) <= max_len for payload in payloads)
    assert "".join(html.unescape(payload["text"]) for payload in payloads) == text
    assert [payload.get("reply_to_message_id") for payload in payloads] == [12] + [None] * (
        len(payloads) - 1
    )


@pytest.mark.parametrize("qq_delivery", [True, False])
async def test_job_falls_back_only_on_channel_failure(
    settings, job_runner, monkeypatch, qq_delivery
):
    state = create_app(settings=settings, agy_runner=job_runner).state
    qq = create_autospec(Channel, instance=True)
    qq.name = "qq"
    qq.capabilities = ChannelCapabilities()
    qq.send_proactive.return_value = qq_delivery
    state.channel_registry.register(qq)
    telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(state.telegram_channel, "send_proactive", telegram)
    sched = state.scheduler
    job = sched.add_once_job(QQ, "QQ job", RUN_AT, "job output")

    assert await sched.run_job_now(job.id) == "job output"
    qq.send_proactive.assert_awaited_once_with(QQ, "job output")
    if qq_delivery:
        telegram.assert_not_awaited()
    else:
        telegram.assert_awaited_once_with(TELEGRAM, "[Fallback from qq] job output")


@pytest.mark.parametrize("target", ["telegram:-100123", "TELEGRAM:-100123", "Telegram :-100123"])
async def test_failed_telegram_job_does_not_fall_back(
    settings, job_runner, monkeypatch, caplog, target
):
    state = create_app(settings=settings, agy_runner=job_runner).state
    telegram = AsyncMock(side_effect=lambda session_key, text: session_key == TELEGRAM)
    monkeypatch.setattr(state.telegram_channel, "send_proactive", telegram)
    job = state.scheduler.add_once_job(target, "group job", RUN_AT, "private group output")

    await state.scheduler.run_job_now(job.id)

    telegram.assert_awaited_once_with(target, "private group output")
    assert f"Could not deliver proactive notification to {target}" in caplog.messages


@pytest.mark.parametrize("session_aware", [True, False])
async def test_create_app_preserves_injected_scheduler_notifications(
    settings, job_runner, session_aware
):
    deliveries = []

    async def notify_chat(chat_id: int, text: str) -> None:
        deliveries.append((chat_id, text))

    async def notify_session(session_key: str, text: str) -> None:
        deliveries.append((session_key, text))

    sched = ProactiveScheduler(
        settings,
        job_runner,
        notify_callback=None if session_aware else notify_chat,
        notify_session_callback=notify_session if session_aware else None,
    )
    state = create_app(settings=settings, agy_runner=job_runner, scheduler=sched).state
    assert state.scheduler is sched
    assert sched.notify_callback is (None if session_aware else notify_chat)
    assert sched.notify_session_callback is (notify_session if session_aware else None)

    job = sched.add_once_job(TELEGRAM, "custom job", RUN_AT, "job output")
    assert await sched.run_job_now(job.id) == "job output"
    assert deliveries == [(TELEGRAM if session_aware else 42, "job output")]


async def test_telegram_job_run_button_delivers_once(settings, job_runner, monkeypatch):
    state = create_app(settings=settings, agy_runner=job_runner).state
    bot = state.telegram_bot
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(bot, "_external_client", object())
    monkeypatch.setattr(bot, "send_proactive_message", send)
    job = state.scheduler.add_once_job(TELEGRAM, "manual job", RUN_AT, "job output")

    await bot._handle_callback_query(
        {"from": {"id": 42}, "message": {"chat": {"id": 42}}, "data": f"job_run:{job.id}"}
    )

    send.assert_awaited_once_with(42, "job output")


async def test_lifespan_discovers_plugins_and_orders_startup_and_shutdown(settings, monkeypatch):
    settings.plugins_dir.mkdir()
    (settings.plugins_dir / "example.py").write_text(
        """from app.plugins import Plugin

class Example(Plugin):
    name = "example"

    async def on_load(self, ctx):
        self.ctx = ctx
        self.events = ["plugin loaded"]

    async def on_unload(self):
        self.events.append("plugin unloaded")
""",
        encoding="utf-8",
    )
    app = create_app(settings=settings)
    state = app.state
    discover_entry_points = Mock(return_value=[])
    monkeypatch.setattr(state.plugin_manager, "discover_entry_points", discover_entry_points)

    async def start_channel():
        [plugin] = state.plugin_manager.list_plugins()
        plugin.events.append("channel started")

    async def stop_channel():
        [plugin] = state.plugin_manager.list_plugins()
        plugin.events.append("channel stopped")

    monkeypatch.setattr(state.telegram_bot, "start", start_channel)
    monkeypatch.setattr(state.telegram_bot, "stop", stop_channel)

    async with app.router.lifespan_context(app):
        [plugin] = state.plugin_manager.list_plugins()
        assert plugin.name == "example"
        assert plugin.ctx is state.router.plugin_context
        assert plugin.events == ["plugin loaded", "channel started"]
        discover_entry_points.assert_called_once_with()

    assert plugin.events == [
        "plugin loaded",
        "channel started",
        "channel stopped",
        "plugin unloaded",
    ]


@pytest.mark.parametrize(
    ("tg_ok", "qq_ok", "expected_tg_calls", "expected_qq_calls", "expected_warning_target"),
    [
        (True, True, [(TELEGRAM, "morning output")], [(QQ, "morning output")], None),
        (True, False, [(TELEGRAM, "morning output")], [(QQ, "morning output")], QQ),
        (False, True, [(TELEGRAM, "morning output")], [(QQ, "morning output")], TELEGRAM),
    ],
)
async def test_multi_target_job_delivers_once_per_target_without_duplicate_fallback(
    settings,
    caplog,
    tg_ok,
    qq_ok,
    expected_tg_calls,
    expected_qq_calls,
    expected_warning_target,
):
    ai_calls = 0

    def stream(*, prompt, **kwargs):
        nonlocal ai_calls
        ai_calls += 1
        return [{"type": "result", "status": "success", "response": "morning output"}]

    runner = agy_runner.AgyRunner(settings, stream_runner=stream)
    state = create_app(settings=settings, agy_runner=runner).state

    qq = create_autospec(Channel, instance=True)
    qq.name = "qq"
    qq.capabilities = ChannelCapabilities()
    qq.send_proactive = AsyncMock(return_value=qq_ok)
    state.channel_registry.register(qq)

    tg_mock = AsyncMock(return_value=tg_ok)
    state.telegram_channel.send_proactive = tg_mock

    job = state.scheduler.add_cron_job(
        name="morning-brief",
        cron_expr="08:30",
        prompt="generate morning brief",
        delivery_targets=[TELEGRAM, QQ],
    )

    assert await state.scheduler.run_job_now(job.id) == "morning output"
    assert ai_calls == 1
    assert [tuple(call.args) for call in tg_mock.await_args_list] == expected_tg_calls
    assert [tuple(call.args) for call in qq.send_proactive.await_args_list] == expected_qq_calls
    if expected_warning_target is not None:
        assert (
            f"Could not deliver proactive notification to {expected_warning_target}"
            in caplog.messages
        )


async def test_multi_qq_job_all_failed_falls_back_once_to_telegram(
    settings, job_runner, monkeypatch
):
    state = create_app(settings=settings, agy_runner=job_runner).state
    qq = create_autospec(Channel, instance=True)
    qq.name = "qq"
    qq.capabilities = ChannelCapabilities()
    qq.send_proactive = AsyncMock(return_value=False)
    state.channel_registry.register(qq)

    telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(state.telegram_channel, "send_proactive", telegram)

    job = state.scheduler.add_once_job(
        name="dual qq",
        run_at_iso=RUN_AT,
        prompt="qq payload",
        delivery_targets=[QQ, "qq:c2c:person2"],
    )

    assert await state.scheduler.run_job_now(job.id) == "qq payload"
    assert qq.send_proactive.await_count == 2
    telegram.assert_awaited_once_with(TELEGRAM, "[Fallback from qq] qq payload")
