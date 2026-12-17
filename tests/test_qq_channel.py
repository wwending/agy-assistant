import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import httpx
import pytest

from app.agy_runner import AgyRunner
from app.channels import (
    AssistantRouter,
    MediaAttachment,
    OutboundMessage,
    QQChannel,
    QQGatewayClient,
    QQMessageSender,
    QQTokenManager,
)
from app.channels.qq.sender import QQShareLink
from app.config import Settings
from app.main import create_app
from app.models import Annotation, ArticleDetail, CaptureResult
from app.plugins import Plugin, PluginResult, plugin_command

C2C = "C2C_MESSAGE_CREATE"
GROUP = "GROUP_AT_MESSAGE_CREATE"
SESSION = "qq:c2c:person"
TELEGRAM = "telegram:42"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        plugins_dir=tmp_path / "plugins",
        agy_user="",
        qq_bot_app_id="test-app",
        qq_bot_app_secret="test-secret",
        allowed_qq_user_openids=" person , ,person ",
        allowed_telegram_user_ids="garbage, 42, 43",
        telegram_bot_token="",
    )


def direct_payload(text, message_id="in"):
    return {"content": text, "id": message_id, "author": {"user_openid": "person"}}


@pytest.mark.parametrize(
    "users, author, admitted",
    [
        ("", {"user_openid": "person"}, False),
        ("other", {"user_openid": "person"}, False),
        ("person", {}, False),
        ("person", {"user_openid": "other", "id": "person"}, False),
        (" , person , ", {"user_openid": "person"}, True),
        ("person", {"id": "person"}, True),
    ],
)
async def test_c2c_allowlist_and_normalized_inbound(settings, users, author, admitted):
    settings.allowed_qq_user_openids = users
    router = create_autospec(AssistantRouter, instance=True)
    channel = QQChannel(settings, router)
    payload = {
        "id": 123,
        "author": author,
        "content": "  See https://example.com/a  ",
        "attachments": [
            {"filename": "photo.png", "content_type": "image/png", "url": "//example.com/photo"},
            None,
            {"file_name": "readme.txt"},
        ],
    }
    await channel.handle_gateway_event(C2C, payload)
    if not admitted:
        router.handle_message.assert_not_awaited()
        return
    router.handle_message.assert_awaited_once()
    (msg,) = router.handle_message.await_args.args
    assert (msg.channel, msg.session_key, msg.sender_id, msg.chat_id, msg.chat_type) == (
        "qq",
        SESSION,
        "person",
        "person",
        "private",
    )
    assert (msg.text, msg.urls, msg.message_id) == (
        "See https://example.com/a",
        ["https://example.com/a"],
        "123",
    )
    assert msg.raw is payload
    assert msg.attachments == [
        MediaAttachment("photo.png", "image/png", url="https://example.com/photo"),
        MediaAttachment("readme.txt"),
    ]


async def test_group_allowlists_and_leading_mentions(settings):
    settings.allowed_qq_group_openids = " team, , team "
    router = create_autospec(AssistantRouter, instance=True)
    channel = QQChannel(settings, router)
    payload = {"group_openid": "team", "author": {"member_openid": "person"}, "id": "group-msg"}
    assert not settings.qq_allow_group_chat
    await channel.handle_gateway_event(GROUP, payload)
    settings.qq_allow_group_chat = True
    await channel.handle_gateway_event(GROUP, {**payload, "group_openid": ""})
    await channel.handle_gateway_event(GROUP, {**payload, "group_openid": "wrong-team"})
    await channel.handle_gateway_event(GROUP, {**payload, "author": {"member_openid": "other"}})
    settings.allowed_qq_group_openids = ""
    await channel.handle_gateway_event(GROUP, payload)
    settings.allowed_qq_group_openids = "team"
    router.handle_message.assert_not_awaited()

    for index, prefix in enumerate(("<@!bot_id>", "<@bot_id>", "@robot")):
        await channel.handle_gateway_event(
            GROUP, {**payload, "id": f"group-msg-{index}", "content": f"  {prefix} \n /help"}
        )
    settings.allowed_qq_user_openids = ""
    await channel.handle_gateway_event(
        GROUP, {"group_id": "team", "author": {"id": "other"}, "content": "<@bot_id>/help"}
    )
    messages = [call.args[0] for call in router.handle_message.await_args_list]
    assert len(messages) == 4
    assert all(
        (msg.session_key, msg.chat_type, msg.text) == ("qq:group:team", "group", "/help")
        for msg in messages
    )
    assert [msg.sender_id for msg in messages] == ["person", "person", "person", "other"]


@pytest.mark.parametrize("event", [C2C, GROUP])
async def test_inbound_dedup_uses_bounded_sliding_ttl(settings, event):
    settings.qq_allow_group_chat = True
    settings.allowed_qq_group_openids = "team"
    router = create_autospec(AssistantRouter, instance=True)
    now = 0.0
    channel = QQChannel(
        settings, router, dedup_ttl_seconds=5, dedup_max_entries=2, clock=lambda: now
    )
    payload = {
        "group_openid": "team",
        "author": {"user_openid": "person", "member_openid": "person"},
    }

    async def deliver(msg_id):
        await channel.handle_gateway_event(event, {**payload, "id": msg_id})

    await asyncio.gather(deliver("a"), deliver("a"))
    await deliver("b")
    now = 4
    await deliver("a")
    await deliver("c")
    await deliver("b")
    now = 9
    await deliver("b")
    await deliver("")
    await deliver("")
    assert [call.args[0].message_id for call in router.handle_message.await_args_list] == [
        "a",
        "b",
        "c",
        "b",
        "b",
        None,
        None,
    ]


@pytest.fixture
async def qq_app(settings, monkeypatch):
    messages = []
    runner_calls = []

    def stream(*, prompt, **kwargs):
        runner_calls.append(prompt)
        return [
            {
                "type": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": "temporary preview"},
            },
            {"type": "result", "status": "success", "response": prompt},
        ]

    class FakeQQAPI:
        status = 200
        code = 0

        def __call__(self, request):
            if request.url.host == "bots.qq.com":
                return httpx.Response(200, json={"access_token": "test-token", "expires_in": 7200})
            messages.append((request.url.path, json.loads(request.content)))
            return httpx.Response(
                self.status, json={"id": f"sent-{len(messages)}", "code": self.code}
            )

    fake_api = FakeQQAPI()
    runner = AgyRunner(settings, stream_runner=stream)
    app = create_app(settings=settings, agy_runner=runner)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_api)) as client:
        sender = QQMessageSender(
            token_manager=QQTokenManager("test-app", "test-secret", http_client=client),
            api_base_url=settings.qq_api_base_url,
            http_client=client,
        )
        monkeypatch.setattr(app.state.qq_channel, "_sender", sender)
        yield SimpleNamespace(
            app=app,
            channel=app.state.qq_channel,
            messages=messages,
            runner_calls=runner_calls,
            api=fake_api,
        )


@pytest.mark.parametrize("urls_allowed", [False, True])
async def test_direct_reply_formats_and_chunks_without_losing_passive_id(
    qq_app, settings, urls_allowed
):
    settings.qq_allow_outbound_urls = urls_allowed
    caps = qq_app.channel.capabilities
    assert caps.allows_plain_urls == urls_allowed
    assert not caps.supports_stream_edit and not caps.supports_markdown
    assert caps.supports_media_attachments and caps.supports_proactive_push
    assert not caps.supports_typing_indicator and caps.max_message_len == 1800
    content = "x" * 3601 + " https://example.com/a"
    expected = content if urls_allowed else content.replace("https://example.com", "example[.]com")
    assert (
        await qq_app.channel.send_message(OutboundMessage(SESSION, content, "original")) == "sent-3"
    )
    payloads = [payload for _, payload in qq_app.messages]
    assert "".join(data["content"] for data in payloads) == expected
    assert [data["msg_id"] for data in payloads] == ["original"] * 3
    assert [data["msg_seq"] for data in payloads] == [1, 2, 3]
    assert [len(data["content"]) for data in payloads][:2] == [1800, 1800]


async def test_router_and_agy_runner_send_full_final_turn_in_passive_chunks(qq_app):
    text = "x" * 3601
    await qq_app.channel.handle_gateway_event(C2C, direct_payload(text))
    assert qq_app.runner_calls == [text]
    payloads = [payload for _, payload in qq_app.messages]
    assert "".join(data["content"] for data in payloads) == text
    assert [(data["msg_id"], data["msg_seq"]) for data in payloads] == [
        ("in", 1),
        ("in", 2),
        ("in", 3),
    ]
    await qq_app.channel.send_message(OutboundMessage(SESSION, "outside dispatch"))
    assert qq_app.messages[-1][1] == {"content": "outside dispatch", "msg_type": 0}


async def test_concurrent_reply_contexts_are_isolated(settings):
    router = create_autospec(AssistantRouter, instance=True)
    sender = create_autospec(QQMessageSender, instance=True)
    channel = QQChannel(settings, router, sender=sender)
    both_arrived = asyncio.Event()
    messages = []

    async def handle(msg):
        messages.append(msg)
        if len(messages) == 2:
            both_arrived.set()
        await both_arrived.wait()
        await channel.send_message(OutboundMessage(msg.session_key, msg.text))
        await channel.send_message(OutboundMessage("qq:c2c:other", "cross-session"))

    router.handle_message.side_effect = handle
    await asyncio.wait_for(
        asyncio.gather(
            channel.handle_gateway_event(C2C, direct_payload("first", "first-id")),
            channel.handle_gateway_event(C2C, direct_payload("second", "second-id")),
        ),
        2,
    )
    assert sorted(
        (call.args[1], call.kwargs["msg_id"]) for call in sender.send_c2c_message.await_args_list
    ) == [
        ("cross-session", None),
        ("cross-session", None),
        ("first", "first-id"),
        ("second", "second-id"),
    ]


class PingPlugin(Plugin):
    name = "ping"

    @plugin_command("ping")
    async def ping(self, msg, arg, ctx):
        assert msg.channel == "qq"
        return PluginResult(reply_text=f"pong {arg}")


async def test_router_dispatches_url_capture_and_plugin_command(qq_app, monkeypatch):
    state = qq_app.app.state
    state.plugin_manager.register(PingPlugin())
    article = ArticleDetail(
        id="art-1",
        canonical_url="https://example.com/article",
        original_url="https://example.com/article",
        title="article",
        official_account="工程笔记",
        image_count=3,
        first_captured_at="2026-01-01T00:00:00Z",
        last_captured_at="2026-01-01T00:00:00Z",
    )
    capture = AsyncMock(
        return_value=CaptureResult(article=article, is_recapture=False, enrichment_queued=True)
    )
    monkeypatch.setattr(state.service, "capture_url", capture)
    link = "https://example.com/article"
    await qq_app.channel.handle_gateway_event(C2C, direct_payload(link, "capture"))
    await qq_app.channel.handle_gateway_event(C2C, direct_payload("/ping hi", "plugin"))
    capture.assert_awaited_once_with(link, source="qq")
    assert qq_app.runner_calls == []
    assert len(qq_app.messages) == 2
    capture_msg, plugin_msg = qq_app.messages[0][1], qq_app.messages[1][1]
    assert capture_msg["msg_id"] == "capture"
    assert capture_msg["msg_seq"] == 1
    assert capture_msg["content"].startswith("已收录：article\n")
    assert "公众号：工程笔记 | 图片 3 张" in capture_msg["content"]
    assert "正在后台自动整理" in capture_msg["content"]
    assert "https://" not in capture_msg["content"]
    assert (plugin_msg["content"], plugin_msg["msg_id"]) == ("pong hi", "plugin")


async def test_qq_enrichment_callback_reuses_passive_msg_id_and_sanitizes(qq_app, monkeypatch):
    state = qq_app.app.state
    now = 100.0
    monkeypatch.setattr(state.router, "_clock", lambda: now)

    article = ArticleDetail(
        id="art-enrich-1",
        canonical_url="https://mp.weixin.qq.com/s/test1",
        original_url="https://mp.weixin.qq.com/s/test1",
        title="如何成为一个逻辑清晰的人",
        official_account="思维笔记",
        image_count=4,
        first_captured_at="2026-01-01T00:00:00Z",
        last_captured_at="2026-01-01T00:00:00Z",
    )
    capture = AsyncMock(
        return_value=CaptureResult(article=article, is_recapture=False, enrichment_queued=True)
    )
    monkeypatch.setattr(state.service, "capture_url", capture)

    await qq_app.channel.handle_gateway_event(
        C2C, direct_payload("https://mp.weixin.qq.com/s/test1", "cap-msg-1")
    )
    assert len(qq_app.messages) == 1
    assert qq_app.messages[0][1]["msg_id"] == "cap-msg-1"
    assert qq_app.messages[0][1]["msg_seq"] == 1

    # Enrichment finishes just inside the 5-minute passive reply window.
    now = 399.0
    enriched = article.model_copy(
        update={
            "status": "enriched",
            "summary": "用**金字塔原理**先说结论，参考 https://ref.example.com/guide。",
            "key_takeaways": ["结论先行", "MECE 分类拆解"],
            "tags": ["逻辑", "表达"],
            "reuse_contexts": ["周报汇报", "方案评审"],
        }
    )
    await state.service._notify_enriched(enriched)

    assert len(qq_app.messages) == 2
    path, payload = qq_app.messages[1]
    assert path == "/v2/users/person/messages"
    assert payload["msg_type"] == 0
    assert payload["msg_id"] == "cap-msg-1"
    assert payload["msg_seq"] == 2
    content = payload["content"]
    assert "整理完成：如何成为一个逻辑清晰的人" in content
    assert "公众号：思维笔记" in content
    assert "用金字塔原理先说结论" in content
    assert "**" not in content
    assert "ref[.]example[.]com/guide" in content
    assert "https://" not in content
    assert "• 结论先行" in content
    assert "• MECE 分类拆解" in content
    assert "#逻辑 #表达" in content
    assert "• 周报汇报" in content
    assert "• 方案评审" in content
    assert "/note --article art-enrich-1 <内容>" in content


async def test_qq_enrichment_falls_back_to_proactive_after_window_or_passive_error(
    qq_app, settings, monkeypatch
):
    state = qq_app.app.state
    now = 100.0
    monkeypatch.setattr(state.router, "_clock", lambda: now)

    article = ArticleDetail(
        id="art-timeout",
        canonical_url="https://mp.weixin.qq.com/s/timeout",
        original_url="https://mp.weixin.qq.com/s/timeout",
        title="超时文章",
        official_account="深度专栏",
        image_count=1,
        first_captured_at="2026-01-01T00:00:00Z",
        last_captured_at="2026-01-01T00:00:00Z",
    )

    async def capture_after_fetch(*_args, **_kwargs):
        nonlocal now
        now += 90.0
        return CaptureResult(article=article, is_recapture=False, enrichment_queued=True)

    monkeypatch.setattr(state.service, "capture_url", capture_after_fetch)

    await qq_app.channel.handle_gateway_event(
        C2C, direct_payload("https://mp.weixin.qq.com/s/timeout", "cap-timeout")
    )
    # Five minutes since receipt, but only 210 seconds since the fetch finished.
    now = 400.0
    enriched = article.model_copy(
        update={
            "status": "enriched",
            "summary": "超长整理完成后走主动推送",
            "key_takeaways": ["要点 A"],
            "tags": ["架构"],
            "reuse_contexts": ["复盘"],
        }
    )
    await state.service._notify_enriched(enriched)

    assert len(qq_app.messages) == 2
    _, proactive_payload = qq_app.messages[1]
    assert "msg_id" not in proactive_payload
    assert "msg_seq" not in proactive_payload
    assert "超长整理完成后走主动推送" in proactive_payload["content"]

    # Now test passive reply error fallback inside the 5-minute window
    article2 = article.model_copy(update={"id": "art-err", "title": "被动失败文章"})
    monkeypatch.setattr(
        state.service,
        "capture_url",
        AsyncMock(
            return_value=CaptureResult(article=article2, is_recapture=False, enrichment_queued=True)
        ),
    )
    await qq_app.channel.handle_gateway_event(
        C2C, direct_payload("https://mp.weixin.qq.com/s/err", "cap-err")
    )
    send_c2c = qq_app.channel._sender.send_c2c_message
    monkeypatch.setattr(
        qq_app.channel._sender,
        "send_c2c_message",
        AsyncMock(side_effect=RuntimeError("msg_id expired")),
    )
    await state.service._notify_enriched(
        article2.model_copy(update={"status": "enriched", "summary": "降级主动推送成功"})
    )
    monkeypatch.setattr(qq_app.channel._sender, "send_c2c_message", send_c2c)
    _, fallback_payload = qq_app.messages[-1]
    assert "msg_id" not in fallback_payload
    assert "降级主动推送成功" in fallback_payload["content"]

    # Test recapture card includes existing summary, tags, and annotations
    recaptured = article2.model_copy(
        update={
            "capture_count": 3,
            "status": "enriched",
            "summary": "已有摘要内容",
            "tags": ["复盘", "方法论"],
            "annotations": [
                Annotation(
                    id=1,
                    article_id="art-err",
                    content="很有启发的观点",
                    source="qq",
                    created_at="2026-01-01T00:00:00Z",
                )
            ],
        }
    )
    settings.qq_allow_outbound_urls = True
    settings.qq_enable_markdown = True
    monkeypatch.setattr(
        state.service,
        "capture_url",
        AsyncMock(
            return_value=CaptureResult(
                article=recaptured, is_recapture=True, enrichment_queued=False
            )
        ),
    )
    await qq_app.channel.handle_gateway_event(
        C2C, direct_payload("https://mp.weixin.qq.com/s/err", "cap-recap")
    )
    _, recap_payload = qq_app.messages[-1]
    assert recap_payload["msg_type"] == 2
    recap_text = recap_payload["markdown"]["content"]
    assert "已再次收录：被动失败文章（第 3 次）" in recap_text
    assert "摘要：已有摘要内容" in recap_text
    assert "标签：#复盘 #方法论" in recap_text
    assert "• 很有启发的观点" in recap_text
    assert f"{settings.normalized_base_url}/articles/art-err" in recap_text


async def test_qq_enrichment_long_card_preserves_passive_msg_id_across_chunks(qq_app, monkeypatch):
    state = qq_app.app.state
    article = ArticleDetail(
        id="art-long",
        canonical_url="https://mp.weixin.qq.com/s/long",
        original_url="https://mp.weixin.qq.com/s/long",
        title="超长摘要文章",
        official_account="长文号",
        image_count=2,
        first_captured_at="2026-01-01T00:00:00Z",
        last_captured_at="2026-01-01T00:00:00Z",
    )
    monkeypatch.setattr(
        state.service,
        "capture_url",
        AsyncMock(
            return_value=CaptureResult(article=article, is_recapture=False, enrichment_queued=True)
        ),
    )
    await qq_app.channel.handle_gateway_event(
        C2C, direct_payload("https://mp.weixin.qq.com/s/long", "cap-long")
    )
    await state.service._notify_enriched(
        article.model_copy(
            update={
                "status": "enriched",
                "summary": "这是一段很长的摘要。" * 260,
                "key_takeaways": ["核心要点"],
            }
        )
    )
    # 1 confirmation + >= 2 enriched chunks, all sharing passive msg_id="cap-long"
    assert len(qq_app.messages) >= 3
    for idx, (_, payload) in enumerate(qq_app.messages, start=1):
        assert payload["msg_id"] == "cap-long"
        assert payload["msg_seq"] == idx


@pytest.mark.parametrize("status, code", [(200, 0), (403, 0), (200, 123)])
async def test_scheduled_job_targets_qq_and_uses_telegram_only_on_failure(
    qq_app, monkeypatch, status, code
):
    state = qq_app.app.state
    qq_app.api.status = status
    qq_app.api.code = code
    telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(state.telegram_channel, "send_proactive", telegram)
    job = state.scheduler.add_once_job(SESSION, "QQ job", "2030-01-01T08:00:00+08:00", "job output")

    assert await state.scheduler.run_job_now(job.id) == "job output"
    assert qq_app.messages == [
        ("/v2/users/person/messages", {"content": "job output", "msg_type": 0})
    ]
    if status == 200 and code == 0:
        telegram.assert_not_awaited()
    else:
        telegram.assert_awaited_once_with(TELEGRAM, "[Fallback from qq] job output")


async def test_proactive_chunking_and_invalid_targets(qq_app, settings):
    for invalid in ("", "qq:c2c:", "qq:c2c:/path", "qq:c2c:more:parts", "qq:person", TELEGRAM):
        assert not await qq_app.channel.send_proactive(invalid, "invalid")
        assert await qq_app.channel.send_message(OutboundMessage(invalid, "invalid")) is None
    assert not qq_app.messages
    settings.qq_allow_group_chat = True
    settings.allowed_qq_group_openids = "team"
    assert await qq_app.channel.send_proactive("qq:group:team", "x" * 1800 + "https://example.com")
    assert qq_app.messages == [
        ("/v2/groups/team/messages", {"content": "x" * 1800, "msg_type": 0}),
        ("/v2/groups/team/messages", {"content": "example[.]com", "msg_type": 0}),
    ]


@pytest.mark.parametrize("failure", [False, RuntimeError("send failed")])
async def test_proactive_returns_false_when_a_chunk_fails(qq_app, monkeypatch, failure):
    send = AsyncMock(side_effect=[True, failure, True])
    monkeypatch.setattr(qq_app.channel._sender, "send_proactive_c2c", send)
    assert not await qq_app.channel.send_proactive(SESSION, "x" * 3601)
    assert [len(call.args[1]) for call in send.await_args_list] == [1800, 1800]


@pytest.mark.parametrize(
    "session_key, enable_groups",
    [("qq:group:team", False), ("qq:group:other", True), ("qq:c2c:other", False)],
)
async def test_proactive_denial_triggers_registry_fallback(
    qq_app, settings, monkeypatch, caplog, session_key, enable_groups
):
    settings.qq_allow_group_chat = enable_groups
    settings.allowed_qq_group_openids = "team"
    state = qq_app.app.state
    telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(state.telegram_channel, "send_proactive", telegram)

    assert not await qq_app.channel.send_proactive(session_key, "denied")
    assert await state.channel_registry.send_proactive(
        session_key, "denied", fallback_session_key=TELEGRAM
    ) == (True, TELEGRAM)
    assert not qq_app.messages
    assert "QQ proactive delivery denied" in caplog.text
    telegram.assert_awaited_once_with(TELEGRAM, "[Fallback from qq] denied")


async def test_uppercase_qq_destination_preserves_openid_case(qq_app, settings):
    settings.allowed_qq_user_openids = "Person"
    assert await qq_app.channel.send_proactive("QQ:C2C:Person", "hello")
    assert qq_app.messages[0][0] == "/v2/users/Person/messages"


@pytest.mark.parametrize("configured", [False, True])
async def test_app_registration_and_lifespan(settings, monkeypatch, configured):
    if not configured:
        settings.qq_bot_app_secret = " "
    app = create_app(settings=settings)
    state = app.state
    assert state.channel_registry.get("qq") is state.qq_channel
    assert isinstance(state.qq_channel, QQChannel) is configured
    qq_start, qq_stop = AsyncMock(), AsyncMock()
    tg_start, tg_stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(QQGatewayClient, "start", qq_start)
    monkeypatch.setattr(QQGatewayClient, "stop", qq_stop)
    monkeypatch.setattr(state.telegram_bot, "start", tg_start)
    monkeypatch.setattr(state.telegram_bot, "stop", tg_stop)
    async with app.router.lifespan_context(app):
        assert qq_start.await_count == int(configured)
        tg_start.assert_awaited_once_with()
        qq_stop.assert_not_awaited()
        tg_stop.assert_not_awaited()
    assert qq_stop.await_count == int(configured)
    tg_stop.assert_awaited_once_with()


def test_settings_switch_between_production_and_sandbox(settings):
    assert settings.qq_bot_configured
    assert settings.qq_gateway_intents == 1 << 25
    assert settings.qq_api_base_url == "https://api.sgroup.qq.com"
    settings.qq_bot_sandbox = True
    assert settings.qq_api_base_url == "https://sandbox.api.sgroup.qq.com"


def test_settings_repr_hides_qq_app_secret():
    settings = Settings(_env_file=None, qq_bot_app_secret="super-secret")
    assert settings.qq_bot_app_secret == "super-secret"
    assert "super-secret" not in repr(settings)


async def test_unconfigured_channel_does_not_start_and_preserves_injected_resources(settings):
    settings.qq_bot_app_id = ""
    gateway = create_autospec(QQGatewayClient, instance=True)
    sender = create_autospec(QQMessageSender, instance=True)
    tokens = create_autospec(QQTokenManager, instance=True)
    channel = QQChannel(
        settings,
        create_autospec(AssistantRouter, instance=True),
        gateway=gateway,
        sender=sender,
        token_manager=tokens,
    )
    await channel.start()
    await channel.stop()
    gateway.start.assert_not_awaited()
    gateway.stop.assert_awaited_once_with()
    sender.aclose.assert_not_awaited()
    tokens.aclose.assert_not_awaited()


async def test_native_markdown_mode_and_plain_text_fallback(qq_app, settings):
    settings.qq_enable_markdown = True
    assert qq_app.channel.capabilities.supports_markdown
    await qq_app.channel.send_message(
        OutboundMessage(SESSION, "你好，我是**栖夏**，看 https://example.com", "m1")
    )
    assert qq_app.messages[-1] == (
        "/v2/users/person/messages",
        {
            "msg_type": 2,
            "markdown": {"content": "你好，我是**栖夏**，看 example[.]com"},
            "msg_id": "m1",
            "msg_seq": 1,
        },
    )

    assert await qq_app.channel.send_proactive(SESSION, "### 早报\n- **重点**")
    assert qq_app.messages[-1] == (
        "/v2/users/person/messages",
        {"msg_type": 2, "markdown": {"content": "### 早报\n- **重点**"}},
    )

    settings.qq_enable_markdown = False
    assert not qq_app.channel.capabilities.supports_markdown
    await qq_app.channel.send_message(OutboundMessage(SESSION, "你好，我是**栖夏**", "m2"))
    assert qq_app.messages[-1] == (
        "/v2/users/person/messages",
        {"content": "你好，我是栖夏", "msg_type": 0, "msg_id": "m2", "msg_seq": 1},
    )


async def test_channel_status_and_generate_share_url(settings):
    settings.qq_bot_sandbox = True
    router = create_autospec(AssistantRouter, instance=True)
    sender = create_autospec(QQMessageSender, instance=True)
    share = QQShareLink("https://qun.qq.com/qunpro/robot/qunshare?k=test", has_callback=True)
    sender.generate_url_link.return_value = share
    channel = QQChannel(settings, router, sender=sender)
    status = channel.status()
    assert status.state == "stopped"
    assert status.sandbox is True
    url = await channel.generate_share_url(callback_data="PAIR99")
    assert url == share
    sender.generate_url_link.assert_awaited_once_with(callback_data="PAIR99")


async def test_channel_dynamic_allowlist_provider_for_inbound_and_proactive(settings):
    router = create_autospec(AssistantRouter, instance=True)
    sender = create_autospec(QQMessageSender, instance=True)
    sender.send_proactive_c2c.return_value = True
    sender.send_proactive_group.return_value = True

    allowed_users = {"u1"}
    allowed_groups = {"g1"}
    allow_group = False

    channel = QQChannel(
        settings,
        router,
        sender=sender,
        allowlist_provider=lambda: (set(allowed_users), set(allowed_groups), allow_group),
    )

    # Static settings has "person", but dynamic provider only allows "u1".
    await channel.handle_gateway_event(C2C, direct_payload("hi", "m1"))
    router.handle_message.assert_not_awaited()
    assert not await channel.send_proactive("qq:c2c:person", "push")

    allowed_users.add("person")
    await channel.handle_gateway_event(C2C, direct_payload("hi again", "m2"))
    router.handle_message.assert_awaited_once()
    assert await channel.send_proactive("qq:c2c:person", "push")

    assert not await channel.send_proactive("qq:group:g1", "group push")
    allow_group = True
    assert await channel.send_proactive("qq:group:g1", "group push")
    allowed_users.clear()
    await channel.handle_gateway_event(
        GROUP,
        {
            "id": "group-message",
            "group_openid": "g1",
            "author": {"member_openid": "person"},
            "content": "group greeting",
        },
    )
    assert router.handle_message.await_args.args[0].session_key == "qq:group:g1"


async def test_channel_friend_add_dispatch_and_no_router_forwarding(settings, caplog):
    caplog.set_level("INFO")
    router = create_autospec(AssistantRouter, instance=True)
    calls = []

    async def on_friend_add(openid: str, scene_param: str | None) -> bool:
        calls.append((openid, scene_param))
        return scene_param == "CODE99"

    channel = QQChannel(settings, router, friend_add_handler=on_friend_add)
    await channel.handle_gateway_event(
        "FRIEND_ADD", {"openid": "new-user", "scene_param": "CODE99"}
    )
    await channel.handle_gateway_event("FRIEND_ADD", {"openid": "other-user"})
    await channel.handle_gateway_event("FRIEND_ADD", {"openid": "  ", "scene_param": "CODE99"})

    assert calls == [("new-user", "CODE99"), ("other-user", None)]
    router.handle_message.assert_not_awaited()
    assert "QQ user paired via FRIEND_ADD (user_openid=new-user)" in caplog.text
    assert "other-user" not in caplog.text


async def test_channel_c2c_pairing_code_success_and_silent_blocked_attempt(settings, caplog):
    caplog.set_level("INFO")
    router = create_autospec(AssistantRouter, instance=True)
    sender = create_autospec(QQMessageSender, instance=True)
    blocked = []
    pairing_calls = []

    async def on_pairing_code(openid: str, raw_text: str) -> bool:
        pairing_calls.append((openid, raw_text))
        return raw_text.strip() == "PAIR88"

    channel = QQChannel(
        settings,
        router,
        sender=sender,
        pairing_code_handler=on_pairing_code,
        blocked_attempt_handler=lambda kind, oid: blocked.append((kind, oid)),
    )

    # Matching pairing code succeeds, sends confirmation reply, skips router & blocked_attempt
    await channel.handle_gateway_event(
        C2C,
        {"id": "pair-msg", "content": "  PAIR88  ", "author": {"user_openid": "stranger-1"}},
    )
    assert pairing_calls == [("stranger-1", "  PAIR88  ")]
    sender.send_c2c_message.assert_awaited_once_with(
        "stranger-1",
        "配对成功！你现在可以直接向助手发消息了。",
        msg_id="pair-msg",
        msg_seq=1,
    )
    router.handle_message.assert_not_awaited()
    assert blocked == []
    assert "stranger-1" in caplog.text
    assert "PAIR88" not in caplog.text

    # Send failure on confirmation reply is swallowed gracefully
    sender.send_c2c_message.reset_mock()
    sender.send_c2c_message.side_effect = RuntimeError("network error")
    await channel.handle_gateway_event(
        C2C,
        {"id": "pair-msg-2", "content": "PAIR88", "author": {"user_openid": "stranger-2"}},
    )
    assert "QQ pairing confirmation send failed (user_openid=stranger-2)" in caplog.text
    assert blocked == []

    # Non-matching message stays silent, logs redacted WARNING (no content!), records blocked attempt
    sender.send_c2c_message.reset_mock()
    sender.send_c2c_message.side_effect = None
    secret_probe = "SUPER_PRIVATE_MESSAGE_BODY"
    await channel.handle_gateway_event(
        C2C,
        {"id": "probe-msg", "content": secret_probe, "author": {"user_openid": "stranger-3"}},
    )
    assert blocked == [("c2c", "stranger-3")]
    sender.send_c2c_message.assert_not_awaited()
    router.handle_message.assert_not_awaited()
    assert "stranger-3" in caplog.text
    assert secret_probe not in caplog.text


async def test_channel_group_blocked_attempts_and_redacted_logging(settings, caplog):
    caplog.set_level("WARNING")
    router = create_autospec(AssistantRouter, instance=True)
    blocked = []
    channel = QQChannel(
        settings,
        router,
        blocked_attempt_handler=lambda kind, oid: blocked.append((kind, oid)),
    )
    secret_group_text = "CONFIDENTIAL_GROUP_TEXT"

    # 1. Group chat disabled
    await channel.handle_gateway_event(
        GROUP,
        {
            "id": "g1",
            "group_openid": "grp-disabled",
            "author": {"member_openid": "person"},
            "content": secret_group_text,
        },
    )
    # 2. Group chat enabled, group not in allowlist
    settings.qq_allow_group_chat = True
    settings.allowed_qq_group_openids = "grp-ok"
    await channel.handle_gateway_event(
        GROUP,
        {
            "id": "g2",
            "group_openid": "grp-unlisted",
            "author": {"member_openid": "person"},
            "content": secret_group_text,
        },
    )
    # 3. Group in allowlist, member not in allowlist
    await channel.handle_gateway_event(
        GROUP,
        {
            "id": "g3",
            "group_openid": "grp-ok",
            "author": {"member_openid": "outsider"},
            "content": secret_group_text,
        },
    )
    # 4. Empty group_openid does not emit empty blocked attempt
    await channel.handle_gateway_event(
        GROUP,
        {
            "id": "g4",
            "group_openid": "",
            "author": {"member_openid": "person"},
            "content": secret_group_text,
        },
    )

    assert blocked == [
        ("group", "grp-disabled"),
        ("group", "grp-unlisted"),
        ("group", "grp-ok"),
    ]
    router.handle_message.assert_not_awaited()
    assert "group chat disabled (group_openid=" in caplog.text
    assert "group not in allowlist (group_openid=" in caplog.text
    assert "member not in allowlist (group_openid=" in caplog.text
    for openid in ("grp-disabled", "grp-unlisted", "grp-ok", "outsider"):
        assert openid not in caplog.text
    assert secret_group_text not in caplog.text


async def test_channel_pairing_code_redelivery_is_deduplicated_after_pairing(settings):
    router = create_autospec(AssistantRouter, instance=True)
    sender = create_autospec(QQMessageSender, instance=True)
    allowed_users: set[str] = set()

    async def on_pairing_code(openid: str, raw_text: str) -> bool:
        if raw_text.strip() == "PAIR88":
            allowed_users.add(openid)
            return True
        return False

    channel = QQChannel(
        settings,
        router,
        sender=sender,
        pairing_code_handler=on_pairing_code,
        allowlist_provider=lambda: (set(allowed_users), set(), False),
    )

    frame = {"id": "pair-dup-1", "content": "PAIR88", "author": {"user_openid": "new-user"}}
    await channel.handle_gateway_event(C2C, frame)
    assert "new-user" in allowed_users
    router.handle_message.assert_not_awaited()

    # Gateway redelivery of the exact same pairing frame MUST be deduplicated, not routed.
    await channel.handle_gateway_event(C2C, frame)
    router.handle_message.assert_not_awaited()

    # Subsequent distinct message from the newly paired user routes normally.
    await channel.handle_gateway_event(
        C2C, {"id": "msg-after-pair", "content": "hello", "author": {"user_openid": "new-user"}}
    )
    router.handle_message.assert_awaited_once()
    assert router.handle_message.await_args.args[0].text == "hello"


async def test_qq_c2c_image_attachments_downloaded_to_inbox_and_routed(settings, tmp_path):
    settings.agy_workspace = tmp_path / "agy"
    image_bytes = b"\xff\xd8\xff\xe0FAKE_QQ_JPEG"
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert "authorization" not in {k.lower() for k in request.headers}
        return httpx.Response(
            200,
            content=image_bytes,
            headers={"content-type": "image/jpeg"},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    runner = AsyncMock()
    runner.run_turn.return_value = SimpleNamespace(
        response="收到图片",
        conversation_id="conv-1",
        status="SUCCESS",
        model="gemini-4-neon-medium",
        error=None,
    )
    sender = create_autospec(QQMessageSender, instance=True)
    sender.send_c2c_message = AsyncMock(return_value="reply-1")

    from app.channels import ChannelRegistry

    registry = ChannelRegistry()
    router = AssistantRouter(settings=settings, channel_registry=registry, agy_runner=runner)
    channel = QQChannel(settings, router, sender=sender, http_client=client)
    registry.register(channel)

    try:
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "img-msg-1",
                "author": {"user_openid": "person"},
                "content": "",
                "attachments": [
                    {
                        "filename": "E98FE63408E82F8605EB4227EE7AD481.jpg",
                        "content_type": "image/jpeg",
                        "url": "//multimedia.nt.qq.com.cn/download?fileid=abc",
                    }
                ],
            },
        )
    finally:
        await client.aclose()

    assert seen_urls == ["https://multimedia.nt.qq.com.cn/download?fileid=abc"]
    inbox_files = list(
        (settings.agy_workspace / "inbox").glob("*_E98FE63408E82F8605EB4227EE7AD481.jpg")
    )
    assert len(inbox_files) == 1
    assert inbox_files[0].read_bytes() == image_bytes

    runner.run_turn.assert_awaited_once()
    prompt_arg = runner.run_turn.await_args.args[1]
    assert "请查看以下附件并结合上下文回答。" in prompt_arg
    assert "read_file" in prompt_arg
    assert str(inbox_files[0]) in prompt_arg


async def test_qq_attachment_auth_retry_and_redirect_validation(settings, tmp_path):
    settings.agy_workspace = tmp_path / "agy"
    calls: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        auth = request.headers.get("authorization")
        calls.append((url, auth))
        if url == "https://bots.qq.com/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": "tok-media", "expires_in": 7200})
        if url == "https://multimedia.nt.qq.com.cn/auth-needed":
            if auth != "QQBot tok-media":
                return httpx.Response(401)
            return httpx.Response(
                302,
                headers={"location": "https://cdn.qpic.cn/final/pic.png"},
            )
        if url == "https://cdn.qpic.cn/final/pic.png":
            # Authorization must NOT leak across redirects
            assert auth is None
            return httpx.Response(200, content=b"PNG_DATA", headers={"content-type": "image/png"})
        if url == "https://multimedia.nt.qq.com.cn/bad-redirect":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8765/secret"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    router = create_autospec(AssistantRouter, instance=True)
    channel = QQChannel(settings, router, http_client=client)

    try:
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "auth-redir-1",
                "author": {"user_openid": "person"},
                "content": "look",
                "attachments": [
                    {
                        "filename": "../../evil_name",
                        "content_type": "image/png",
                        "url": "https://multimedia.nt.qq.com.cn/auth-needed",
                    },
                    {
                        "filename": "ssrf.jpg",
                        "content_type": "image/jpeg",
                        "url": "https://multimedia.nt.qq.com.cn/bad-redirect",
                    },
                ],
            },
        )
    finally:
        await client.aclose()

    router.handle_message.assert_awaited_once()
    (msg,) = router.handle_message.await_args.args
    assert len(msg.attachments) == 2

    saved_path = msg.attachments[0].local_path
    assert saved_path is not None
    assert saved_path.parent == settings.agy_workspace / "inbox"
    assert saved_path.name.endswith("_evil_name.png")
    assert saved_path.read_bytes() == b"PNG_DATA"

    # Disallowed redirect target is safely rejected without breaking message delivery
    assert msg.attachments[1].local_path is None
    assert not any(url.startswith("http://127.0.0.1") for url, _ in calls)


async def test_qq_attachment_size_limit_collision_and_stop_cleanup(settings, tmp_path):
    settings.agy_workspace = tmp_path / "agy"
    payload_a = b"AAA"
    payload_b = b"BBB"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/a.jpg"):
            return httpx.Response(200, content=payload_a)
        if url.endswith("/b.jpg"):
            return httpx.Response(200, content=payload_b)
        if url.endswith("/huge.jpg"):
            return httpx.Response(
                200,
                content=b"small-body-with-huge-header",
                headers={"content-length": str(25 * 1024 * 1024)},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    router = create_autospec(AssistantRouter, instance=True)
    channel = QQChannel(settings, router, http_client=client)

    try:
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "multi-1",
                "author": {"user_openid": "person"},
                "content": "files",
                "attachments": [
                    {
                        "filename": "same.jpg",
                        "content_type": "image/jpeg",
                        "url": "https://multimedia.nt.qq.com.cn/a.jpg",
                    },
                    {
                        "filename": "same.jpg",
                        "content_type": "image/jpeg",
                        "url": "https://multimedia.nt.qq.com.cn/b.jpg",
                    },
                    {
                        "filename": "huge.jpg",
                        "content_type": "image/jpeg",
                        "url": "https://multimedia.nt.qq.com.cn/huge.jpg",
                    },
                ],
            },
        )
    finally:
        await client.aclose()

    (msg,) = router.handle_message.await_args.args
    path_a, path_b, path_huge = (att.local_path for att in msg.attachments)
    assert path_a is not None and path_b is not None
    assert path_a != path_b
    assert path_a.read_bytes() == payload_a
    assert path_b.read_bytes() == payload_b
    assert path_huge is None

    # Verify stop() closes lazily owned media HTTP client when http_client is None
    owned_channel = QQChannel(settings, router)
    media_client = owned_channel._ensure_media_http()
    assert not media_client.is_closed
    await owned_channel.stop()
    assert media_client.is_closed
    assert owned_channel._media_http is None


async def test_qq_message_reference_parsing_and_quote_context_injection(settings, tmp_path):
    from app.channels import ChannelRegistry
    from app.channels.qq import QQMessageContextStore

    settings.qq_allow_group_chat = True
    settings.allowed_qq_group_openids = "team"
    settings.allowed_qq_user_openids = "person,other"
    settings.message_coalesce_text_ms = 0

    store = QQMessageContextStore(settings.assistant_db_path)
    registry = ChannelRegistry()
    runner = AsyncMock()
    runner.backend_name = "agy"
    runner.is_enabled = True
    runner.run_turn.side_effect = [
        SimpleNamespace(response="第一条助手长回复" + "X" * 10),
        SimpleNamespace(response="已收到引用"),
        SimpleNamespace(response="群聊首条"),
        SimpleNamespace(response="群聊收到"),
        SimpleNamespace(response="降级回答"),
        SimpleNamespace(response="隔离回答"),
    ]
    router = AssistantRouter(settings=settings, channel_registry=registry, agy_runner=runner)

    send_seq = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal send_seq
        url = str(request.url)
        if url == "https://bots.qq.com/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": "tok-q", "expires_in": 7200})
        if "/messages" in url:
            send_seq += 1
            return httpx.Response(200, json={"id": f"bot-msg-{send_seq}"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    channel = QQChannel(settings, router, http_client=client, message_store=store)
    registry.register(channel)

    try:
        # 1. User sends initial C2C message, assistant replies -> bot-msg-1 cached
        await channel.handle_gateway_event(C2C, direct_payload("先帮我看下这个", "user-msg-1"))
        assert store.get("user-msg-1", session_key=SESSION).text == "先帮我看下这个"
        cached_bot = store.get("bot-msg-1", session_key=SESSION)
        assert cached_bot is not None
        assert "第一条助手长回复" in cached_bot.text

        # 2. User quotes assistant reply bot-msg-1
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "user-msg-2",
                "author": {"user_openid": "person"},
                "content": "这个提醒我明天修一下",
                "message_reference": {"message_id": "bot-msg-1"},
            },
        )
        prompt_2 = runner.run_turn.await_args_list[1].args[1]
        assert "[用户引用了之前的助手消息：" in prompt_2
        assert "第一条助手长回复" in prompt_2
        assert "这个提醒我明天修一下" in prompt_2

        # 3. Group message quoting user-msg-g1 cached in group session
        await channel.handle_gateway_event(
            GROUP,
            {
                "id": "group-msg-1",
                "group_openid": "team",
                "author": {"member_openid": "person"},
                "content": "<@bot_id> 原消息内容",
            },
        )
        await channel.handle_gateway_event(
            GROUP,
            {
                "id": "group-msg-2",
                "group_openid": "team",
                "author": {"member_openid": "person"},
                "content": "<@bot_id> 补充这条",
                "message_reference": {"message_id": "group-msg-1"},
            },
        )
        prompt_3 = runner.run_turn.await_args_list[3].args[1]
        assert "[用户引用了之前的用户消息：" in prompt_3
        assert "原消息内容" in prompt_3
        assert "补充这条" in prompt_3

        # 4. Missing quote ID degrades gracefully
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "user-msg-3",
                "author": {"user_openid": "person"},
                "content": "看上面",
                "message_reference": {"message_id": "unknown-msg-999"},
            },
        )
        prompt_4 = runner.run_turn.await_args_list[4].args[1]
        assert "系统未缓存该消息原文" in prompt_4
        assert "看上面" in prompt_4

        # 5. Cross-session isolation: 'other' quoting person's bot-msg-1 must NOT see person's text
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "other-msg-1",
                "author": {"user_openid": "other"},
                "content": "偷看别人消息",
                "message_reference": {"message_id": "bot-msg-1"},
            },
        )
        prompt_5 = runner.run_turn.await_args_list[5].args[1]
        assert "第一条助手长回复" not in prompt_5
        assert "系统未缓存该消息原文" in prompt_5
    finally:
        await client.aclose()


async def test_qq_quote_article_card_context_and_note_binding(settings):
    from app.channels import ChannelRegistry
    from app.channels.qq import QQMessageContextStore

    settings.message_coalesce_text_ms = 0
    store = QQMessageContextStore(settings.assistant_db_path)
    registry = ChannelRegistry()
    runner = AsyncMock()
    runner.backend_name = "agy"
    runner.is_enabled = True
    runner.run_turn.return_value = SimpleNamespace(response="了解，已查看文章上下文")

    article = ArticleDetail(
        id="8bce802fe46b7d49",
        canonical_url="https://mp.weixin.qq.com/s/ImgEnglish",
        original_url="https://mp.weixin.qq.com/s/ImgEnglish",
        title="这些才是邪修学英语的方法！",
        official_account="戏谑江湖",
        publish_time=None,
        source_type="wechat",
        first_captured_at="2026-12-16T00:05:00+00:00",
        last_captured_at="2026-12-16T00:05:00+00:00",
        markdown_content="![](/media/8bce802fe46b7d49/img_001.jpg)",
        summary="图片方法汇总",
        status="enriched",
    )
    newer_article = article.model_copy(update={"id": "newer_art_02", "title": "较新的文章"})

    service = AsyncMock()
    service.capture_url.return_value = CaptureResult(
        article=article.model_copy(update={"status": "unenriched"}),
        is_recapture=False,
        enrichment_queued=True,
    )
    service.storage = AsyncMock()
    service.storage.get_article = lambda aid: (
        article if aid == article.id else newer_article if aid == newer_article.id else None
    )
    service.storage.get_latest_captured_article = lambda within_minutes=None: newer_article
    service.storage.add_annotation = lambda aid, content, source="qq": Annotation(
        id=1, article_id=aid, content=content, source=source, created_at="2026-12-16T00:08:00Z"
    )

    router = AssistantRouter(
        settings=settings,
        channel_registry=registry,
        service=service,
        agy_runner=runner,
        passive_reply_ttl_seconds=0.0,  # Force proactive delivery for on_enriched card
    )

    send_seq = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal send_seq
        url = str(request.url)
        if url == "https://bots.qq.com/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": "tok-art", "expires_in": 7200})
        if "/messages" in url:
            send_seq += 1
            return httpx.Response(200, json={"id": f"card-msg-{send_seq}"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    channel = QQChannel(settings, router, http_client=client, message_store=store)
    registry.register(channel)

    try:
        await channel.handle_gateway_event(
            C2C, direct_payload("https://mp.weixin.qq.com/s/ImgEnglish", "in-url-1")
        )
        # card-msg-1 is the capture confirmation
        assert store.get("card-msg-1", session_key=SESSION).article_id == article.id

        # Proactive on_enriched card -> card-msg-2 cached with article_id
        await router.on_enriched(article)
        proactive_rec = store.get("card-msg-2", session_key=SESSION)
        assert proactive_rec is not None
        assert proactive_rec.article_id == article.id

        # User quotes the proactive enriched card in QQ
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "in-quote-card",
                "author": {"user_openid": "person"},
                "content": "这个提醒我明天修一下这个bug",
                "message_reference": {"message_id": "card-msg-2"},
            },
        )
        prompt = runner.run_turn.await_args.args[1]
        assert "用户正在回复知识库文章《这些才是邪修学英语的方法！》" in prompt
        assert article.id in prompt
        assert "wechat-kb.get_article" in prompt
        assert "[用户引用了之前的助手消息：" in prompt
        assert "这个提醒我明天修一下这个bug" in prompt

        # /note quoting the article card binds to quoted article instead of newer_article
        recorded_notes: list[tuple[str, str, str]] = []
        service.storage.add_annotation = lambda aid, content, source="qq": (
            recorded_notes.append((aid, content, source))
            or Annotation(id=2, article_id=aid, content=content, source=source, created_at="now")
        )
        await channel.handle_gateway_event(
            C2C,
            {
                "id": "in-note-quote",
                "author": {"user_openid": "person"},
                "content": "/note 待修复纯图整理",
                "message_reference": {"message_id": "card-msg-2"},
            },
        )
        assert recorded_notes == [(article.id, "待修复纯图整理", "qq")]
    finally:
        await client.aclose()


def test_qq_message_context_store_persistence_and_bounded_pruning(tmp_path):
    from app.channels.qq import QQMessageContextStore

    db_path = tmp_path / "assistant.sqlite3"
    store1 = QQMessageContextStore(db_path, max_entries=3, max_text_chars=10)
    store1.record("m1", SESSION, "user", "0123456789ABCDEF")
    store1.record("m2", SESSION, "assistant", "second", article_id="art_2")
    store1.record("m3", SESSION, "user", "third")
    store1.record("m4", SESSION, "assistant", "fourth")

    store2 = QQMessageContextStore(db_path, max_entries=3, max_text_chars=10)
    assert store2.get("m1", session_key=SESSION) is None  # pruned
    rec2 = store2.get("m2", session_key=SESSION)
    assert rec2 is not None
    assert rec2.text == "second"
    assert rec2.article_id == "art_2"
    assert store2.get("m4", session_key=SESSION) is not None
