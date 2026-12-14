from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.agy_runner import AgyTurnResult
from app.backends import DisabledEnricher
from app.channels import (
    AssistantRouter,
    Channel,
    ChannelCapabilities,
    ChannelRegistry,
    InboundCoalescer,
    InboundMessage,
    MediaAttachment,
    OutboundMessage,
)
from app.config import Settings
from app.scraper import ArticleScraper, ScrapedArticle
from app.service import ArticleService
from app.storage import ArticleStorage, canonicalize_url
from app.telegram_bot import TelegramBot


class _DummyScraper(ArticleScraper):
    async def fetch_article(self, url: str, article_id: str) -> ScrapedArticle:
        canonical = canonicalize_url(url)
        return ScrapedArticle(
            title="测试收录文章",
            official_account="工程笔记",
            publish_time="2026-12-14T10:00:00+08:00",
            source_type="wechat",
            markdown_content="# Test\n\n正文内容",
            image_count=0,
            canonical_url=canonical,
            original_url=url,
        )


class _FakeChannel(Channel):
    def __init__(self, name: str = "qq", *, max_message_len: int = 1800) -> None:
        self._name = name
        self._capabilities = ChannelCapabilities(
            supports_stream_edit=False,
            allows_plain_urls=False,
            supports_markdown=False,
            max_message_len=max_message_len,
        )
        self.sent: list[OutboundMessage] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ChannelCapabilities:
        return self._capabilities

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, msg: OutboundMessage) -> str | None:
        self.sent.append(msg)
        return str(len(self.sent))

    async def send_proactive(self, session_key: str, text: str) -> bool:
        self.sent.append(OutboundMessage(session_key, text))
        return True


@dataclass
class _StubSession:
    active_model: str = "gemini-4-neon-medium"
    turn_count: int = 0
    last_input_tokens: int = 0


class _StubRunner:
    def __init__(self) -> None:
        self.turns: list[tuple[int | str, str, bool]] = []
        self.response = "merged reply"
        self.get_session = Mock(return_value=_StubSession())
        self.reset_session = Mock()
        self.set_model = Mock(side_effect=lambda _, m: m or "gemini-4-neon-medium")
        self.compact_session = AsyncMock(
            return_value=AgyTurnResult(None, "compacted", "SUCCESS", "gemini-4-hydrogen-medium")
        )
        self.cancel_chat = AsyncMock(return_value=True)
        self.turn_started: asyncio.Event | None = None
        self.turn_release: asyncio.Event | None = None

    async def run_turn(
        self,
        chat_id: int | str,
        prompt: str,
        *,
        force_deep: bool = False,
        on_event: Any = None,
    ) -> AgyTurnResult:
        self.turns.append((chat_id, prompt, force_deep))
        if self.turn_started is not None and len(self.turns) == 1:
            self.turn_started.set()
            if self.turn_release is not None:
                await self.turn_release.wait()
        return AgyTurnResult("conv-1", self.response, "SUCCESS", "gemini-4-neon-medium")


async def test_coalescer_idle_debounce_media_window_and_max_wait() -> None:
    batches: list[tuple[str, list[str]]] = []

    async def handler(session_key: str, items: list[str]) -> str:
        batches.append((session_key, list(items)))
        return "|".join(items)

    coalescer = InboundCoalescer[str, str](
        handler=handler,
        cancelled_result=lambda: "",
        text_debounce_ms=40,
        media_debounce_ms=100,
        max_wait_ms=130,
        max_batch_size=20,
    )

    # 1. Rapid idle text messages coalesce into a single batch
    t1 = asyncio.create_task(coalescer.submit("qq:c2c:u1", "hello"))
    await asyncio.sleep(0.015)
    t2 = asyncio.create_task(coalescer.submit("qq:c2c:u1", "world"))
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == "hello|world"
    assert r2 == "hello|world"
    assert batches == [("qq:c2c:u1", ["hello", "world"])]

    # 2. Media message followed by text preserves media window (100ms), and max_wait caps bursts
    batches.clear()
    m1 = asyncio.create_task(coalescer.submit("qq:c2c:u1", "img1", is_media=True))
    await asyncio.sleep(0.055)
    assert batches == []  # still inside 100ms media debounce window
    m2 = asyncio.create_task(coalescer.submit("qq:c2c:u1", "caption", is_media=False))
    await asyncio.sleep(0.045)
    m3 = asyncio.create_task(coalescer.submit("qq:c2c:u1", "extra", is_media=False))
    results = await asyncio.gather(m1, m2, m3)
    assert results == ["img1|caption|extra"] * 3
    assert batches == [("qq:c2c:u1", ["img1", "caption", "extra"])]
    await coalescer.shutdown()


async def test_coalescer_busy_queue_batch_cap_clear_and_zero_debounce() -> None:
    batches: list[list[str]] = []
    turn1_started = asyncio.Event()
    turn1_release = asyncio.Event()

    async def handler(session_key: str, items: list[str]) -> list[str]:
        batches.append(list(items))
        if len(batches) == 1:
            turn1_started.set()
            await turn1_release.wait()
        return list(items)

    coalescer = InboundCoalescer[str, list[str]](
        handler=handler,
        cancelled_result=list,
        text_debounce_ms=0,
        media_debounce_ms=0,
        max_wait_ms=0,
        max_batch_size=2,
    )

    # 1. With 0ms debounce, first message runs immediately; follow-ups during execution queue and split at max_batch_size=2
    first = asyncio.create_task(coalescer.submit("telegram:1", "m1"))
    await asyncio.wait_for(turn1_started.wait(), timeout=1.0)
    followups = [asyncio.create_task(coalescer.submit("telegram:1", f"q{i}")) for i in range(1, 4)]
    await asyncio.sleep(0.01)
    assert len(batches) == 1  # Turn 1 is not interrupted

    turn1_release.set()
    out_first = await first
    out_followups = await asyncio.gather(*followups)
    assert out_first == ["m1"]
    assert out_followups == [["q1", "q2"], ["q1", "q2"], ["q3"]]
    assert batches == [["m1"], ["q1", "q2"], ["q3"]]

    # 2. clear_pending cancels queued items without error
    batches.clear()
    turn1_started.clear()
    turn1_release.clear()
    first2 = asyncio.create_task(coalescer.submit("telegram:2", "m1"))
    await asyncio.wait_for(turn1_started.wait(), timeout=1.0)
    queued = asyncio.create_task(coalescer.submit("telegram:2", "stale"))
    await asyncio.sleep(0)
    assert coalescer.clear_pending("telegram:2") == 1
    assert await queued == []
    turn1_release.set()
    assert await first2 == ["m1"]
    assert batches == [["m1"]]
    await coalescer.shutdown()


async def test_router_qq_coalescing_anchor_bypass_stop_and_attachment_errors(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        message_coalesce_text_ms=40,
        message_coalesce_media_ms=80,
        message_coalesce_max_wait_ms=500,
        message_coalesce_max_batch_size=20,
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=_DummyScraper(data_dir),
        enricher=DisabledEnricher(settings),
    )
    runner = _StubRunner()
    runner.response = "A" * 20  # forces 2 chunks with max_message_len=12
    channel = _FakeChannel("qq", max_message_len=12)
    registry = ChannelRegistry()
    registry.register(channel)
    router = AssistantRouter(
        settings=settings,
        channel_registry=registry,
        service=service,
        agy_runner=runner,
    )

    def _msg(text: str, msg_id: str, **kwargs: Any) -> InboundMessage:
        return InboundMessage(
            channel="qq",
            session_key="qq:c2c:u1",
            sender_id="u1",
            chat_id="u1",
            text=text,
            message_id=msg_id,
            **kwargs,
        )

    try:
        # 1. Idle burst coalesces, promotes /deep, and anchors every QQ chunk to the last message_id
        t1 = asyncio.create_task(router.handle_message(_msg("第一句", "m-1")))
        t2 = asyncio.create_task(router.handle_message(_msg("/deep 第二句", "m-2")))
        r1, r2 = await asyncio.gather(t1, t2)
        assert len(runner.turns) == 1
        assert runner.turns[0][1] == "第一句\n\n第二句"
        assert runner.turns[0][2] is True  # force_deep promoted for the merged batch
        assert len(channel.sent) == 2
        assert all(sent.reply_to_message_id == "m-2" for sent in channel.sent)
        assert r1 == r2 == channel.sent

        # 2. Busy-period queueing + deterministic command & URL bypass + /stop clears queue
        runner.turns.clear()
        channel.sent.clear()
        runner.response = "ok"
        runner.turn_started = asyncio.Event()
        runner.turn_release = asyncio.Event()

        busy_t1 = asyncio.create_task(router.handle_message(_msg("正在处理", "m-3")))
        await asyncio.wait_for(runner.turn_started.wait(), timeout=1.0)
        queued_t = asyncio.create_task(router.handle_message(_msg("排队消息", "m-4")))
        await asyncio.sleep(0.01)

        # Pure URL and deterministic command bypass immediately while turn 1 is still running
        status_replies = await router.handle_message(_msg("/status", "m-5"))
        assert "AI 后端" in "".join(reply.text for reply in status_replies)
        url_replies = await router.handle_message(
            _msg("https://mp.weixin.qq.com/s/Bypass01", "m-6")
        )
        assert "已收录" in "".join(reply.text for reply in url_replies)

        # /stop clears queued_t cleanly and cancels active run
        stop_replies = await router.handle_message(_msg("/stop", "m-7"))
        assert "停止" in "".join(reply.text for reply in stop_replies)
        assert await queued_t == []
        runner.turn_release.set()
        await busy_t1
        assert len(runner.turns) == 1

        # 3. All attachments failed with error and no text -> replies with error without calling runner
        runner.turns.clear()
        runner.turn_started = None
        runner.turn_release = None
        channel.sent.clear()
        err_replies = await router.handle_message(
            _msg(
                "",
                "m-8",
                attachments=[
                    MediaAttachment(
                        "bad.jpg", "image/jpeg", local_path=None, error="TimeoutException"
                    )
                ],
            )
        )
        assert len(runner.turns) == 0
        assert "下载失败" in "".join(reply.text for reply in err_replies)
        assert err_replies[0].reply_to_message_id == "m-8"

        # 4. Partial attachment failure + valid attachment -> keeps valid file and reports failed item
        saved_file = tmp_path / "inbox" / "good.jpg"
        await router.handle_message(
            _msg(
                "看看这两张图",
                "m-9",
                attachments=[
                    MediaAttachment("good.jpg", "image/jpeg", local_path=saved_file),
                    MediaAttachment(
                        "bad2.jpg", "image/jpeg", local_path=None, error="HTTPStatusError"
                    ),
                ],
            )
        )
        assert len(runner.turns) == 1
        assert f"- good.jpg ({saved_file})" in runner.turns[0][1]
        assert "- bad2.jpg（下载失败：HTTPStatusError）" in runner.turns[0][1]
    finally:
        await router.cancel_background_tasks()


async def test_telegram_coalescing_album_single_draft_bypass_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        assistant_name="栖霞",
        telegram_bot_token="123456:FAKE",
        allowed_telegram_user_ids="777001",
        agy_workspace=tmp_path / "ws",
        message_coalesce_text_ms=40,
        message_coalesce_media_ms=80,
        message_coalesce_max_wait_ms=500,
        message_coalesce_max_batch_size=20,
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=_DummyScraper(data_dir),
        enricher=DisabledEnricher(settings),
    )
    runner = _StubRunner()
    runner.response = "相册合并回复"

    api_calls: list[tuple[str, dict[str, Any]]] = []
    msg_counter = 9000

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal msg_counter
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        api_calls.append((method, payload))
        if method == "sendMessage":
            msg_counter += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": msg_counter}})
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = TelegramBot(settings=settings, service=service, agy_runner=runner, client=client)

    async def fake_download(message: dict[str, Any], user_msg_id: int) -> Path | None:
        if user_msg_id == 202:
            raise RuntimeError("429 Too Many Requests")
        path = tmp_path / "ws" / "inbox" / f"photo_{user_msg_id}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"img")
        return path

    monkeypatch.setattr(bot, "_download_telegram_media", fake_download)

    def _tg_msg(msg_id: int, text: str = "", **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message_id": msg_id,
            "from": {"id": 777001},
            "chat": {"id": 777001, "type": "private"},
        }
        if text:
            payload["text"] = text
        payload.update(extra)
        return payload

    try:
        # 1. Album (media_group_id) with partial failure coalesces into ONE turn & ONE "正在思考..." draft
        album1 = _tg_msg(
            201,
            caption="帮我看这组图",
            media_group_id="grp-1",
            photo=[{"file_id": "f1"}],
        )
        album2 = _tg_msg(
            202,
            media_group_id="grp-1",
            photo=[{"file_id": "f2"}],
        )
        album3 = _tg_msg(
            203,
            media_group_id="grp-1",
            photo=[{"file_id": "f3"}],
        )
        await asyncio.gather(
            bot._handle_message(album1),
            bot._handle_message(album2),
            bot._handle_message(album3),
        )
        assert len(runner.turns) == 1
        prompt = runner.turns[0][1]
        assert "photo_201.jpg" in prompt
        assert "photo_203.jpg" in prompt
        assert "消息 202 的附件（下载失败：429 Too Many Requests）" in prompt
        assert "帮我看这组图" in prompt

        thinking_drafts = [
            p for m, p in api_calls if m == "sendMessage" and "正在思考" in str(p.get("text"))
        ]
        assert len(thinking_drafts) == 1
        assert thinking_drafts[0]["reply_to_message_id"] == 203

        # 2. All media failed with no text -> replies error without calling runner
        runner.turns.clear()
        api_calls.clear()
        await bot._handle_message(_tg_msg(202, photo=[{"file_id": "f-fail"}]))
        assert len(runner.turns) == 0
        assert any(m == "sendMessage" and "下载失败" in str(p.get("text")) for m, p in api_calls)

        # 3. Busy-period follow-ups queue and merge into next single turn; /new clears pending queue
        runner.turns.clear()
        api_calls.clear()
        runner.turn_started = asyncio.Event()
        runner.turn_release = asyncio.Event()

        t_busy = asyncio.create_task(bot._handle_message(_tg_msg(301, "第一轮问题")))
        await asyncio.wait_for(runner.turn_started.wait(), timeout=1.0)

        t_q1 = asyncio.create_task(bot._handle_message(_tg_msg(302, "补充 A")))
        t_q2 = asyncio.create_task(bot._handle_message(_tg_msg(303, "补充 B")))
        await asyncio.sleep(0.01)

        # No extra "正在思考..." draft while queued
        assert (
            sum(1 for m, p in api_calls if m == "sendMessage" and "正在思考" in str(p.get("text")))
            == 1
        )
        runner.turn_release.set()
        await asyncio.gather(t_busy, t_q1, t_q2)
        assert len(runner.turns) == 2
        assert runner.turns[1][1] == "补充 A\n\n补充 B"

        # 4. /new clears queued follow-ups before reset
        runner.turns.clear()
        runner.turn_started = asyncio.Event()
        runner.turn_release = asyncio.Event()
        t_busy2 = asyncio.create_task(bot._handle_message(_tg_msg(401, "进行中")))
        await asyncio.wait_for(runner.turn_started.wait(), timeout=1.0)
        t_dropped = asyncio.create_task(bot._handle_message(_tg_msg(402, "应当被清空")))
        await asyncio.sleep(0.01)
        await bot._handle_message(_tg_msg(403, "/new"))
        runner.turn_release.set()
        await asyncio.gather(t_busy2, t_dropped)
        assert len(runner.turns) == 1
        runner.reset_session.assert_called_once_with(777001)

        # 5. Replied-to-article context is deduplicated across coalesced messages
        runner.turns.clear()
        runner.turn_started = None
        runner.turn_release = None
        captured = await service.capture_url(
            "https://mp.weixin.qq.com/s/Dedup01", source="telegram"
        )
        storage.link_telegram_message(8001, captured.article.id)
        await asyncio.gather(
            bot._handle_message(_tg_msg(501, "问题一", reply_to_message={"message_id": 8001})),
            bot._handle_message(_tg_msg(502, "问题二", reply_to_message={"message_id": 8001})),
        )
        assert len(runner.turns) == 1
        assert runner.turns[0][1].count(captured.article.id) == 1
        assert "问题一\n\n问题二" in runner.turns[0][1]
    finally:
        await bot.stop()
        await client.aclose()
