from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.agy_runner import AgyStreamEvent, AgyTurnResult
from app.channels import (
    AssistantRouter,
    Channel,
    ChannelCapabilities,
    ChannelRegistry,
    InboundMessage,
    MediaAttachment,
    OutboundMessage,
    extract_legacy_telegram_chat_id,
    extract_urls,
    is_pure_url_message,
    make_session_key,
    markdown_to_plain_text,
    normalize_session_key,
    parse_command,
    parse_session_key,
    sanitize_assistant_prompt,
    sanitize_outbound_urls,
    split_message_chunks,
)
from app.config import Settings
from app.models import AccountSummary, ArticleDetail, CaptureResult
from app.plugins import Plugin, PluginContext, PluginManager, PluginResult, plugin_command


@pytest.mark.parametrize(
    ("value", "channel", "expected"),
    [
        (123, "telegram", "telegram:123"),
        (-42, "telegram", "telegram:-42"),
        (" 123 ", "telegram", "telegram:123"),
        ("-42", "telegram", "telegram:-42"),
        (" qq:c2c:abc ", "telegram", "qq:c2c:abc"),
        ("telegram:123", "qq", "telegram:123"),
        ("QQ:C2C:abc", "telegram", "QQ:C2C:abc"),
        ("person", " QQ ", "qq:person"),
        (9, " Feishu ", "feishu:9"),
    ],
)
def test_normalize_session_key(value, channel, expected):
    assert normalize_session_key(value, channel) == expected


@pytest.mark.parametrize("invalid", ["", " \n", True, False])
def test_normalize_rejects_empty_and_bool(invalid):
    with pytest.raises((TypeError, ValueError)):
        normalize_session_key(invalid)


@pytest.mark.parametrize(
    "key", [":", ":abc", "telegram:", "qq:", "qq::abc", "qq:c2c:", " :abc", "qq: :abc"]
)
def test_normalize_rejects_missing_session_key_segments(key):
    with pytest.raises(ValueError):
        normalize_session_key(key)


def test_make_session_key_normalizes_segments():
    assert make_session_key(" QQ ", " AbC ", " C2C ") == "qq:c2c:AbC"
    assert make_session_key(" Telegram ", -10) == "telegram:-10"
    assert make_session_key("qq", " user ", " ") == "qq:user"


@pytest.mark.parametrize(("channel", "target"), [(" ", 1), ("qq", " "), ("qq", True)])
def test_make_session_key_rejects_invalid_segments(channel, target):
    with pytest.raises((TypeError, ValueError)):
        make_session_key(channel, target)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (" telegram:123 ", ("telegram", None, "123")),
        ("qq:c2c:abc", ("qq", "c2c", "abc")),
        ("qq:group:abc:def", ("qq", "group", "abc:def")),
        (" -88 ", ("telegram", None, "-88")),
    ],
)
def test_parse_session_key(key, expected):
    assert parse_session_key(key) == expected


@pytest.mark.parametrize("key", ["", " ", ":", ":abc", "qq:", "qq::abc", "qq:c2c:"])
def test_parse_invalid_session_key(key):
    with pytest.raises(ValueError):
        parse_session_key(key)


@pytest.mark.parametrize(
    ("key", "chat_id"),
    [
        ("telegram:123", 123),
        ("telegram:-55", -55),
        ("TELEGRAM:123", 123),
        ("Telegram:-100123", -100123),
        ("-100123", -100123),
        ("123", None),
        ("qq:c2c:123", None),
        ("telegram:abc", None),
        ("telegram:", None),
    ],
)
def test_legacy_telegram_id(key, chat_id):
    assert extract_legacy_telegram_chat_id(key) == chat_id


def test_sanitize_urls_keeps_labels_paths_and_punctuation():
    text = "[title](https://example.com/a(b)?x=1), (http://other.net/a). HTTPS://a.b/z。"
    sanitized = sanitize_outbound_urls(text)
    assert sanitized == "title (example[.]com/a(b)?x=1), (other[.]net/a). a[.]b/z。"
    assert "http://" not in sanitized.lower()
    assert "https://" not in sanitized.lower()


def test_sanitize_urls_defangs_bare_hosts_created_by_unlinking():
    assert sanitize_outbound_urls("See https://example.com, https://foo.net。") == (
        "See example[.]com, foo[.]net。"
    )
    assert sanitize_outbound_urls("See https://mp.weixin.qq.com/s/abc?x=1") == (
        "See mp[.]weixin[.]qq[.]com/s/abc?x=1"
    )
    assert sanitize_outbound_urls("[example.com](https://example.com)") == (
        "example[.]com (example[.]com)"
    )
    assert sanitize_outbound_urls("(https://one.com)https://two.net") == "(one[.]com)two[.]net"


def test_markdown_to_plain_text_strips_markup_and_preserves_code():
    raw = (
        "### 栖夏介绍\n\n"
        "你好呀，我是**栖夏（Qixia）**，支持 `user_openid` 与 *斜体* 和 ~~删除线~~。\n\n"
        "- **搭档**：看 [文档](https://example.com/doc)\n"
        "- [x] 已完成\n"
        "> 引用内容\n\n"
        "```python\n"
        "x = 2 * 3\n"
        "```\n"
    )
    rendered = markdown_to_plain_text(raw)
    assert "**" not in rendered
    assert "###" not in rendered
    assert "```" not in rendered
    assert "【栖夏介绍】" in rendered
    assert "我是栖夏（Qixia），支持 user_openid 与 斜体 和 删除线。" in rendered
    assert "• 搭档：看 文档 (https://example.com/doc)" in rendered
    assert "• [✓] 已完成" in rendered
    assert "▎ 引用内容" in rendered
    assert "[python]\nx = 2 * 3" in rendered
    # Idempotent when applied again
    assert markdown_to_plain_text(rendered) == rendered


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("short", 10, ["short"]),
        ("", 10, [""]),
        ("a\r\nb\rc", 10, ["a\nb\nc"]),
        ("alpha\n\nbeta\nmore", 12, ["alpha\n\n", "beta\nmore"]),
        ("first\nsecond\nthird", 13, ["first\nsecond\n", "third"]),
        ("aaa bbbbb cc", 6, ["aaa ", "bbbbb ", "cc"]),
        ("abcdefghij", 4, ["abcd", "efgh", "ij"]),
    ],
)
def test_split_message_chunks(text, limit, expected):
    assert split_message_chunks(text, limit) == expected


@pytest.mark.parametrize("limit", [0, -1])
def test_split_rejects_invalid_length(limit):
    with pytest.raises(ValueError):
        split_message_chunks("hello", limit)


@pytest.mark.parametrize("limit", [20, 24, 35])
def test_split_reopens_and_closes_code_fence(limit):
    lines = ["abc()", "def()", "ghi()", "jkl()", "mno()"]
    text = "```python\n" + "\n".join(lines) + "\n```"
    chunks = split_message_chunks(text, limit)
    assert len(chunks) > 1
    assert all(len(chunk) <= limit and chunk.count("```") == 2 for chunk in chunks)
    payload = [chunk.removeprefix("```python\n").removesuffix("```").strip() for chunk in chunks]
    assert "\n".join(filter(None, payload)) == "\n".join(lines)


def test_message_helpers():
    text = "(https://foo.com/a), https://bar.com/。 https://foo.com/a"
    urls = ["https://foo.com/a", "https://bar.com/"]
    assert extract_urls(text) == urls
    assert is_pure_url_message(text)
    assert is_pure_url_message("请看！ " + text, urls=urls)
    assert not is_pure_url_message("请总结它 " + text)
    assert not is_pure_url_message(text, has_media=True)
    assert not is_pure_url_message("please")
    assert extract_urls("https://) https://valid.com") == ["https://valid.com"]
    assert parse_command(" /MODEL@Assistant flash ") == ("/model", "flash")
    assert parse_command("/help") == ("/help", "")
    assert parse_command("see /help") is None
    assert sanitize_assistant_prompt("  /unknown") == "[用户消息] /unknown"
    assert sanitize_assistant_prompt("  input") == "  input"


class RecordingChannel(Channel):
    name = "qq"
    capabilities = ChannelCapabilities()

    def __init__(self, name: str = "qq", capabilities: ChannelCapabilities | None = None):
        self.name = name
        if capabilities is not None:
            self.capabilities = capabilities
        self.started = AsyncMock()
        self.stopped = AsyncMock()
        self.proactive = AsyncMock(return_value=True)
        self.typing = AsyncMock()
        self.sent: list[OutboundMessage] = []
        self.edits: list[tuple[str, str, str]] = []

    async def start(self) -> None:
        await self.started()

    async def stop(self) -> None:
        await self.stopped()

    async def send_message(self, msg: OutboundMessage) -> str | None:
        self.sent.append(msg)
        return str(len(self.sent))

    async def send_proactive(self, session_key: str, text: str) -> bool:
        return await self.proactive(session_key, text)

    async def send_typing(self, session_key: str) -> None:
        await self.typing(session_key)

    async def edit_message(self, session_key, message_id, text, *, parse_mode=None):
        self.edits.append((session_key, message_id, text))
        return message_id


def registry_with(*channels: RecordingChannel) -> ChannelRegistry:
    registry = ChannelRegistry()
    for channel in channels:
        registry.register(channel)
    return registry


async def test_channel_lifecycle_order_and_fault_isolation():
    events = []

    def hook(event, *, fails=False):
        def record():
            events.append(event)
            if fails:
                raise RuntimeError(event)

        return record

    first, second = RecordingChannel(" QQ "), RecordingChannel("telegram")
    registry = registry_with(first, second)
    assert registry.get("qq") is first
    assert registry.list_channels() == [first, second]
    with pytest.raises(ValueError):
        registry.register(RecordingChannel("qQ"))
    with pytest.raises(ValueError):
        registry.register(RecordingChannel(" "))
    first.started.side_effect = hook("start qq", fails=True)
    second.started.side_effect = hook("start telegram")
    first.stopped.side_effect = hook("stop qq")
    second.stopped.side_effect = hook("stop telegram", fails=True)
    await registry.start_all()
    await registry.stop_all()
    assert events == ["start qq", "start telegram", "stop telegram", "stop qq"]
    assert registry.unregister("QQ") is first
    assert registry.unregister("qq") is None
    assert registry.list_channels() == [second]


async def test_proactive_success_never_attempts_fallback():
    qq = RecordingChannel(capabilities=ChannelCapabilities(allows_plain_urls=False))
    tg = RecordingChannel("telegram")
    registry = registry_with(qq, tg)
    assert await registry.send_proactive(
        " qq:c2c:x ", "https://example.com/a", fallback_session_key="12"
    ) == (True, "qq:c2c:x")
    qq.proactive.assert_awaited_once_with("qq:c2c:x", "example[.]com/a")
    tg.proactive.assert_not_awaited()


@pytest.mark.parametrize("failure", ["missing", "unsupported", "false", "exception"])
async def test_proactive_fallback_is_attempted_only_after_failure(failure):
    qq = RecordingChannel(
        capabilities=ChannelCapabilities(supports_proactive_push=failure != "unsupported")
    )
    tg = RecordingChannel("telegram", ChannelCapabilities(allows_plain_urls=False))
    qq.proactive.return_value = False
    if failure == "exception":
        qq.proactive.side_effect = RuntimeError("transport failed")
    registry = registry_with(tg) if failure == "missing" else registry_with(qq, tg)
    assert await registry.send_proactive(
        "qq:c2c:x", "https://example.com/a", fallback_session_key="-12"
    ) == (True, "telegram:-12")
    assert qq.proactive.await_count == int(failure in {"false", "exception"})
    tg.proactive.assert_awaited_once_with("telegram:-12", "[Fallback from qq] example[.]com/a")


async def test_proactive_failure_returns_primary_key_without_retrying_same_destination():
    qq = RecordingChannel()
    tg = RecordingChannel("telegram")
    qq.proactive.return_value = False
    tg.proactive.side_effect = RuntimeError("fallback failed")
    registry = registry_with(qq, tg)
    assert await registry.send_proactive(
        "qq:c2c:x", "hello", fallback_session_key=" qq:c2c:x "
    ) == (False, "qq:c2c:x")
    qq.proactive.assert_awaited_once_with("qq:c2c:x", "hello")
    assert await registry.send_proactive("qq:c2c:x", "hello", fallback_session_key="10") == (
        False,
        "qq:c2c:x",
    )
    tg.proactive.assert_awaited_once()


def inbound(text: str, **kwargs) -> InboundMessage:
    return InboundMessage(
        "qq", "qq:c2c:person", "person", "person", text=text, message_id="42", **kwargs
    )


@dataclass
class Session:
    active_model: str = "default-model"
    turn_count: int = 3
    last_input_tokens: int = 123


class RecordingRunner:
    """Use the migrated int-or-str key signature and a legacy parameter name."""

    def __init__(self):
        self.get_session = Mock(return_value=Session())
        self.reset_session = Mock()
        self.set_model = Mock(side_effect=lambda _, model: model or "default-model")
        self.compact_session = AsyncMock(
            return_value=AgyTurnResult(None, "compacted", "OK", "test")
        )
        self.cancel_chat = AsyncMock(return_value=True)
        self.turns = []
        self.response = "assistant response"
        self.deltas: list[str] = []

    async def run_turn(self, chat_id: int | str, prompt: str, *, force_deep=False, on_event=None):
        self.turns.append((chat_id, prompt, force_deep, on_event is not None))
        if on_event is not None:
            for delta in self.deltas:
                await on_event(AgyStreamEvent("step_update", text_delta=delta))
        return AgyTurnResult(None, self.response, "OK", "test")


def build_router(channel=None, **dependencies):
    channel = channel if channel is not None else RecordingChannel()
    router = AssistantRouter(
        settings=Settings(), channel_registry=registry_with(channel), **dependencies
    )
    return router, channel


class Interceptor(Plugin):
    name = "interceptor"

    @plugin_command("/PING", "respond to a ping")
    async def ping(self, msg, arg, ctx):
        return PluginResult(reply_text="pong", stop_propagation=arg != "continue")

    @plugin_command("help")
    async def help(self, msg, arg, ctx):
        return PluginResult(reply_text="custom help", stop_propagation=False)

    async def on_message(self, msg, ctx):
        assert isinstance(ctx, PluginContext)
        assert ctx.router.plugin_context is ctx
        if msg.text == "intercept":
            return PluginResult(
                reply=OutboundMessage(
                    msg.session_key, "**middleware**", "original", "Markdown", {"source": self.name}
                )
            )


async def test_router_plugins_run_before_core_and_assistant():
    manager, runner = PluginManager(), RecordingRunner()
    manager.register(Interceptor())
    router, channel = build_router(plugin_manager=manager, agy_runner=runner)
    assert [msg.text for msg in await router.handle_message(inbound("/PiNg@bot"))] == ["pong"]
    assert runner.turns == []
    replies = await router.handle_message(inbound("/ping continue"))
    assert [msg.text for msg in replies] == ["pong", runner.response]
    assert runner.turns == [("qq:c2c:person", "[用户消息] /ping continue", False, False)]
    replies = await router.handle_message(inbound("intercept"))
    assert replies == channel.sent[-1:]
    assert replies[0].parse_mode == "Markdown"
    assert replies[0].reply_to_message_id == "original"
    assert replies[0].metadata == {"source": "interceptor"}
    responses = await router.handle_message(inbound("/help"))
    assert responses[0].text == "custom help"
    assert "/ping · respond to a ping" in responses[1].text


@pytest.fixture
def service():
    article = ArticleDetail(
        id="article",
        title="Test article https://example.com/content",
        canonical_url="https://example.com",
        original_url="https://example.com",
        official_account="News",
        first_captured_at="2026-01-01",
        last_captured_at="2026-01-01",
    )
    storage = Mock()
    storage.list_articles.return_value = [article]
    storage.list_official_accounts.return_value = [
        AccountSummary(
            name="News", article_count=8, total_captures=10, latest_captured_at="2026-01-01"
        )
    ]
    storage.get_latest_captured_article.return_value = article
    capture = AsyncMock(
        side_effect=[
            CaptureResult(article=article, is_recapture=False, enrichment_queued=True),
            CaptureResult(article=article, is_recapture=True, enrichment_queued=False),
        ]
    )
    return Mock(storage=storage, capture_url=capture)


async def test_router_captures_pure_urls_but_sends_prose_to_assistant(service):
    runner = RecordingRunner()
    channel = RecordingChannel(capabilities=ChannelCapabilities(allows_plain_urls=False))
    router, _ = build_router(channel, service=service, agy_runner=runner)
    msg = inbound("看 https://a.com/, https://b.net/。")
    replies = await router.handle_message(msg)
    assert [call.args for call in service.capture_url.await_args_list] == [
        ("https://a.com/",),
        ("https://b.net/",),
    ]
    assert all(call.kwargs == {"source": "qq"} for call in service.capture_url.await_args_list)
    assert [reply.text.split("：")[0] for reply in replies] == ["已收录", "已再次收录"]
    assert all("example[.]com/content" in reply.text for reply in replies)
    assert runner.turns == []
    await router.handle_message(inbound("Please summarize https://a.com/"))
    assert runner.turns == [("qq:c2c:person", "Please summarize https://a.com/", False, False)]
    assert service.capture_url.await_count == 2


async def test_router_article_cards_follow_channel_urls_and_link_notes_to_original_article(service):
    channel = RecordingChannel(capabilities=ChannelCapabilities(allows_plain_urls=True))
    router, _ = build_router(channel, service=service)
    assert not router.settings.qq_allow_outbound_urls
    article = service.storage.get_latest_captured_article.return_value
    service.storage.get_article.return_value = article

    replies = await router.handle_message(inbound("https://example.com"))
    kb_url = f"{router.settings.normalized_base_url}/articles/{article.id}"
    assert kb_url in replies[0].text
    await router.on_enriched(article.model_copy(update={"status": "enriched"}))
    assert kb_url in channel.sent[-1].text

    service.storage.get_latest_captured_article.return_value = article.model_copy(
        update={"id": "newer-article"}
    )
    await router.handle_message(inbound(f"/note --article {article.id} 要点摘录"))
    service.storage.get_latest_captured_article.assert_not_called()
    service.storage.add_annotation.assert_called_once_with(article.id, "要点摘录", source="qq")


async def test_router_runner_commands():
    runner = RecordingRunner()
    router, _ = build_router(agy_runner=runner)
    key = "qq:c2c:person"
    await router.handle_message(inbound("/new"))
    runner.reset_session.assert_called_once_with(key)
    assert (await router.handle_message(inbound("/compact keep this")))[0].text == "compacted"
    runner.compact_session.assert_awaited_with(key, "keep this")
    await router.handle_message(inbound("/compact"))
    runner.compact_session.assert_awaited_with(key)
    assert "default-model" in (await router.handle_message(inbound("/model")))[0].text
    runner.get_session.assert_called_once_with(key)
    assert "flash" in (await router.handle_message(inbound("/model flash")))[0].text
    runner.set_model.assert_called_with(key, "flash")
    for alias in ("reset", "default"):
        await router.handle_message(inbound(f"/model {alias}"))
        runner.set_model.assert_called_with(key, None)
    assert "用法" in (await router.handle_message(inbound("/deep")))[0].text
    assert runner.turns == []
    await router.handle_message(inbound("/deep solve it"))
    assert runner.turns == [(key, "solve it", True, False)]
    assert "停止" in (await router.handle_message(inbound("/stop")))[0].text
    runner.cancel_chat.assert_awaited_once_with(key)


async def test_router_article_and_scheduler_commands(service):
    jobs = [
        Mock(enabled=True, target_session_key="qq:c2c:person", schedule_expr="09:30"),
        Mock(enabled=False, target_session_key=None, chat_id=-42, schedule_expr="12:30"),
    ]
    jobs[0].name = "Reminder"
    jobs[1].name = "Legacy reminder"
    scheduler = Mock(list_jobs=Mock(return_value=jobs))
    router, _ = build_router(service=service, agy_runner=RecordingRunner(), scheduler=scheduler)
    assert "/jobs" in (await router.handle_message(inbound("/start")))[0].text
    status = (await router.handle_message(inbound("/status")))[0].text
    assert all(fragment in status for fragment in ("8 篇", "default-model", "3 轮", "123", "1/2"))
    assert "Test article" in (await router.handle_message(inbound("/recent")))[0].text
    service.storage.list_articles.assert_called_with(sort="recent", limit=8)
    assert "News" in (await router.handle_message(inbound("/accounts")))[0].text
    assert "用法" in (await router.handle_message(inbound("/search")))[0].text
    await router.handle_message(inbound("/search topics"))
    service.storage.list_articles.assert_called_with(query="topics", limit=8)
    assert "用法" in (await router.handle_message(inbound("/note")))[0].text
    assert "添加笔记" in (await router.handle_message(inbound("/note my thought")))[0].text
    service.storage.get_latest_captured_article.assert_called_once_with(within_minutes=None)
    service.storage.add_annotation.assert_called_once_with("article", "my thought", source="qq")
    job_text = (await router.handle_message(inbound("/jobs")))[0].text
    assert all(
        fragment in job_text for fragment in ("Reminder", "09:30", "qq:c2c:person", "telegram:-42")
    )


@pytest.mark.parametrize("command", ["/new", "/recent", "/jobs", "/status"])
async def test_router_core_commands_report_missing_dependencies(command):
    router, _ = build_router()
    assert (await router.handle_message(inbound(command)))[0].text


async def test_router_ignores_unregistered_channel_and_no_runner():
    router, channel = build_router()
    assert (
        await router.handle_message(InboundMessage("missing", "missing:x", "x", "x", text="hi"))
        == []
    )
    assert await router.handle_message(inbound("hi")) == []
    assert channel.sent == []


async def test_send_reply_applies_capabilities_to_every_chunk():
    channel = RecordingChannel(
        capabilities=ChannelCapabilities(
            allows_plain_urls=False, supports_markdown=False, max_message_len=15
        )
    )
    router, _ = build_router(channel)
    replies = await router.send_reply(
        channel,
        "qq:c2c:person",
        "https://example.com/x\nsecond piece\nthird",
        reply_to_message_id="42",
        parse_mode="Markdown",
        metadata={"source": "test"},
    )
    assert replies == channel.sent
    assert len(replies) > 1
    assert all(reply.parse_mode is None and len(reply.text) <= 15 for reply in replies)
    assert [reply.reply_to_message_id for reply in replies] == [
        "42",
        *([None] * (len(replies) - 1)),
    ]
    assert all(reply.metadata == {"source": "test"} for reply in replies)
    assert "".join(reply.text for reply in replies).startswith("example[.]com/x")


@pytest.mark.parametrize("stream", [False, True])
async def test_free_form_turn_typing_attachments_and_stream_degradation(stream):
    channel = RecordingChannel(
        capabilities=ChannelCapabilities(
            supports_stream_edit=stream,
            supports_typing_indicator=True,
            allows_plain_urls=False,
            max_message_len=20,
        )
    )
    runner = RecordingRunner()
    runner.deltas = ["initial", "x", "https://example.com"]
    runner.response = "final https://example.com/route"
    router, _ = build_router(
        channel, agy_runner=runner, stream_edit_interval=0, stream_edit_min_delta=2
    )
    key = "qq:c2c:person"
    local_path = Path("attachments/report.pdf")
    replies = await router.handle_message(
        inbound(
            "/unknown see file", attachments=[MediaAttachment("report.pdf", local_path=local_path)]
        )
    )
    channel.typing.assert_awaited_once_with(key)
    assert runner.turns == [
        (
            key,
            f"[用户消息] /unknown see file\n\n附件（已保存的文件请用 read_file 查看）：\n- report.pdf ({local_path})",
            False,
            stream,
        )
    ]
    assert len(replies) == 2
    assert "".join(reply.text for reply in replies) == "final example[.]com/route"
    if stream:
        assert channel.sent[0].text == "initial"
        assert [edit[2] for edit in channel.edits] == ["initialxexample[.]co", replies[0].text]
        assert channel.sent[1:] == replies[1:]
    else:
        assert channel.sent == replies
        assert channel.edits == []


async def test_stream_without_editable_preview_id_sends_final_reply():
    class NoMessageIDs(RecordingChannel):
        async def send_message(self, msg: OutboundMessage) -> None:
            self.sent.append(msg)

    channel = NoMessageIDs(capabilities=ChannelCapabilities(supports_stream_edit=True))
    runner = RecordingRunner()
    runner.deltas = ["first", "second", "third"]
    router, _ = build_router(
        channel, agy_runner=runner, stream_edit_interval=0, stream_edit_min_delta=1
    )
    replies = await router.handle_message(inbound("hello"))
    assert [msg.text for msg in channel.sent] == ["first", runner.response]
    assert replies == channel.sent[1:]
    assert channel.edits == []


@pytest.mark.parametrize(
    "error, expected",
    [
        ("agy timeout", "自动整理超时"),
        ("整理结果格式无效（Extra data at line 31 column 1, char 1222）", "整理结果格式无效"),
        (
            "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
            "preview=QQ_LEGACY_MODEL_OUTPUT",
            "整理结果格式无效",
        ),
        (
            "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
            "preview='QQ_LEGACY_MODEL_OUTPUT_FIRST\nQQ_LEGACY_MODEL_OUTPUT_SECOND'",
            "整理结果格式无效",
        ),
        (
            "整理结果格式无效（Empty response; AGY status: SUCCESS; signals: "
            'Print mode: soft-denying tool confirmation "ReadFile", CancelCascadeInvocation requested）',
            "整理结果格式无效",
        ),
        (
            "AGY CLI returned failure status=CANCELLED: stdout: QQ_LEGACY_MODEL_OUTPUT "
            '(stderr: Print mode: soft-denying tool confirmation "ReadFile", '
            "CancelCascadeInvocation requested, noise: private-stderr); preview=hidden",
            "自动整理失败",
        ),
    ],
)
async def test_router_on_enriched_ignores_untracked_and_reports_failure(service, error, expected):
    channel = RecordingChannel(
        capabilities=ChannelCapabilities(allows_plain_urls=False, supports_markdown=False)
    )
    router, _ = build_router(channel, service=service)
    untracked = ArticleDetail(
        id="other-article",
        title="Telegram article",
        canonical_url="https://example.com/tg",
        original_url="https://example.com/tg",
        official_account="TG",
        first_captured_at="2026-01-01",
        last_captured_at="2026-01-01",
    )
    await router.on_enriched(untracked)
    assert channel.sent == []
    channel.proactive.assert_not_awaited()

    await router.handle_message(inbound("https://a.com/"))
    assert len(channel.sent) == 1
    assert "正在后台自动整理" in channel.sent[0].text

    failed = untracked.model_copy(
        update={
            "id": "article",
            "title": "Test article",
            "status": "unenriched",
            "enrichment_error": error,
        }
    )
    await router.on_enriched(failed)
    assert len(channel.sent) == 2
    assert channel.sent[1].reply_to_message_id == "42"
    assert "整理未完成" in channel.sent[1].text
    assert expected in channel.sent[1].text
    assert "Extra data" not in channel.sent[1].text
    assert "QQ_LEGACY_MODEL_OUTPUT" not in channel.sent[1].text
    for diagnostic in (
        "ReadFile",
        "CancelCascadeInvocation",
        "noise:",
        "stderr:",
        "stdout:",
        "preview=",
    ):
        assert diagnostic not in channel.sent[1].text


async def test_registry_send_proactive_many_and_router_jobs_multi_target():
    tg_calls: list[tuple[str, str]] = []
    qq_calls: list[tuple[str, str]] = []

    class MultiChannel(RecordingChannel):
        def __init__(self, name: str, *, allows_plain_urls: bool, result: bool = True):
            super().__init__(
                name=name,
                capabilities=ChannelCapabilities(
                    allows_plain_urls=allows_plain_urls,
                    supports_proactive_push=True,
                ),
            )
            self._result = result

        async def send_proactive(self, session_key: str, text: str) -> bool:
            if self.name == "telegram":
                tg_calls.append((session_key, text))
            else:
                qq_calls.append((session_key, text))
            return self._result

    registry = ChannelRegistry()
    tg = MultiChannel("telegram", allows_plain_urls=True, result=True)
    qq = MultiChannel("qq", allows_plain_urls=False, result=True)
    registry.register(tg)
    registry.register(qq)

    res = await registry.send_proactive_many(
        ["telegram:42", "qq:c2c:person", "TELEGRAM:42"],
        "Check https://example.com/news",
        fallback_session_key="telegram:42",
    )
    assert res.delivered == ["telegram:42", "qq:c2c:person"]
    assert res.failed == []
    assert res.fallback_delivered is None
    assert tg_calls == [("telegram:42", "Check https://example.com/news")]
    assert qq_calls == [("qq:c2c:person", "Check example[.]com/news")]

    # All non-Telegram targets fail -> single fallback to primary Telegram
    qq_fail = MultiChannel("qq", allows_plain_urls=False, result=False)
    registry2 = ChannelRegistry()
    registry2.register(tg)
    registry2.register(qq_fail)
    tg_calls.clear()
    res2 = await registry2.send_proactive_many(
        ["qq:c2c:person1", "qq:c2c:person2"],
        "Morning check-in",
        fallback_session_key="telegram:42",
    )
    assert res2.delivered == []
    assert res2.failed == ["qq:c2c:person1", "qq:c2c:person2"]
    assert res2.fallback_delivered == "telegram:42"
    assert tg_calls == [("telegram:42", "[Fallback from qq] Morning check-in")]

    # `/jobs` displays multi-target lists cleanly
    multi_job = Mock(
        enabled=True,
        target_session_key="telegram:42",
        delivery_targets=["telegram:42", "qq:c2c:person"],
        schedule_expr="08:30",
    )
    multi_job.name = "morning-brief"
    router, _ = build_router(scheduler=Mock(list_jobs=Mock(return_value=[multi_job])))
    jobs_reply = (await router.handle_message(inbound("/jobs")))[0].text
    assert "telegram:42, qq:c2c:person" in jobs_reply


async def test_router_attachment_only_and_undownloaded_prompts(tmp_path):
    runner = RecordingRunner()
    router, _ = build_router(agy_runner=runner)

    # 1. Image-only message with local_path set -> injects default prompt and read_file instruction
    saved = tmp_path / "inbox" / "20261208_230000_photo.jpg"
    await router.handle_message(
        inbound(
            "",
            attachments=[MediaAttachment("photo.jpg", "image/jpeg", local_path=saved)],
        )
    )
    assert runner.turns[-1][1] == (
        "请查看以下附件并结合上下文回答。\n\n"
        "附件（已保存的文件请用 read_file 查看）：\n"
        f"- photo.jpg ({saved})"
    )

    # 2. Attachment without local_path -> explicitly marks undownloaded
    await router.handle_message(
        inbound(
            "",
            attachments=[MediaAttachment("photo.jpg", "image/jpeg", local_path=None)],
        )
    )
    assert runner.turns[-1][1] == (
        "用户发送了附件，但未能下载到本地工作区。\n\n附件：\n- photo.jpg（未下载到本地工作区）"
    )
