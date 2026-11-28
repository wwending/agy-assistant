from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agy_runner import AgyRunner
from app.backends import (
    DISABLED_CHAT_MESSAGE,
    DISABLED_ENRICHMENT_MESSAGE,
    AgyChatBackend,
    AgyEnrichmentBackend,
    ChatBackend,
    DisabledChatBackend,
    DisabledEnricher,
    EnrichmentBackend,
    EnrichmentDisabledError,
    NullRunner,
    create_backends,
    get_backend_name,
    is_agy_binary_available,
    is_backend_enabled,
    resolve_ai_backend,
)
from app.channels import (
    AssistantRouter,
    Channel,
    ChannelCapabilities,
    ChannelRegistry,
    InboundMessage,
    OutboundMessage,
)
from app.config import Settings
from app.enricher import AgyEnricher, EnrichmentError
from app.main import create_app
from app.models import ArticleDetail
from app.scheduler import SHANGHAI_TZ, ProactiveScheduler
from app.scraper import ArticleScraper, ScrapedArticle
from app.service import ArticleService
from app.storage import ArticleStorage, canonicalize_url
from app.telegram_bot import TelegramBot


class _FakeScraper(ArticleScraper):
    async def fetch_article(self, url: str, article_id: str) -> ScrapedArticle:
        canonical = canonicalize_url(url)
        slug = canonical.rsplit("/", 1)[-1]
        return ScrapedArticle(
            title=f"纯知识库文章-{slug}",
            official_account="工程笔记",
            publish_time="2026-04-10T09:00:00+08:00",
            source_type="wechat",
            markdown_content=f"# {slug}\n\n正文内容 {slug}。",
            image_count=2,
            canonical_url=canonical,
            original_url=url,
        )


class _RecordingChannel(Channel):
    name = "qq"
    capabilities = ChannelCapabilities()

    def __init__(self) -> None:
        self.sent: list[OutboundMessage] = []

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


def _make_executable_stub(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_resolve_ai_backend_modes_and_validation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing_bin = str(tmp_path / "does-not-exist-agy")
    fake_bin = _make_executable_stub(tmp_path / "fake-agy")

    # Explicit none (case-insensitive)
    s_none = Settings(_env_file=None, ai_backend="NONE", agy_bin=str(fake_bin))
    assert resolve_ai_backend(s_none) == "none"

    # auto with missing binary -> degrades gracefully to none with info log
    caplog.clear()
    with caplog.at_level(logging.INFO):
        s_auto_missing = Settings(_env_file=None, ai_backend="AUTO", agy_bin=missing_bin)
        assert resolve_ai_backend(s_auto_missing) == "none"
    assert "degrading gracefully" in caplog.text.lower()

    # auto with available executable binary -> resolves to agy
    s_auto_ok = Settings(_env_file=None, ai_backend="auto", agy_bin=str(fake_bin))
    assert is_agy_binary_available(str(fake_bin)) is True
    assert resolve_ai_backend(s_auto_ok) == "agy"

    # explicit agy with missing binary -> resolves to agy with clear warning
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        s_agy_missing = Settings(_env_file=None, ai_backend="agy", agy_bin=missing_bin)
        assert resolve_ai_backend(s_agy_missing) == "agy"
    assert "not found or is not executable" in caplog.text

    # unknown backend -> raises ValueError listing supported values
    s_bad = Settings(_env_file=None, ai_backend="unsupported-engine")
    with pytest.raises(ValueError, match="auto.*agy.*none"):
        resolve_ai_backend(s_bad)


async def test_null_backends_and_protocols(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", ai_backend="none")
    resolved, chat_backend, enrichment_backend = create_backends(settings)

    assert resolved == "none"
    assert isinstance(chat_backend, DisabledChatBackend)
    assert NullRunner is DisabledChatBackend
    assert isinstance(chat_backend, ChatBackend)
    assert isinstance(enrichment_backend, DisabledEnricher)
    assert isinstance(enrichment_backend, EnrichmentBackend)

    assert chat_backend.backend_name == "none"
    assert chat_backend.is_enabled is False
    assert is_backend_enabled(chat_backend) is False
    assert get_backend_name(chat_backend) == "none"
    assert isinstance(chat_backend._global_semaphore, asyncio.Semaphore)

    chat_backend.init_db()
    session = chat_backend.get_session("telegram:42")
    assert session.session_key == "telegram:42"
    assert session.active_model == "none"
    assert session.turn_count == 0
    assert chat_backend.list_sessions() == []
    chat_backend.reset_session("telegram:42")
    assert chat_backend.set_model("telegram:42", "flash") == "none"
    assert await chat_backend.cancel_chat("telegram:42") is False

    turn = await chat_backend.run_turn("telegram:42", "你好")
    assert turn.conversation_id is None
    assert turn.status == "DISABLED"
    assert turn.model == "none"
    assert turn.response == DISABLED_CHAT_MESSAGE

    compacted = await chat_backend.compact_session("telegram:42", "focus")
    assert compacted.conversation_id is None
    assert compacted.status == "DISABLED"
    assert compacted.model == "none"
    assert compacted.response == DISABLED_CHAT_MESSAGE

    assert enrichment_backend.backend_name == "none"
    assert enrichment_backend.is_enabled is False
    assert is_backend_enabled(enrichment_backend) is False
    assert get_backend_name(enrichment_backend) == "none"

    article = ArticleDetail(
        id="art_1",
        canonical_url="https://mp.weixin.qq.com/s/test",
        original_url="https://mp.weixin.qq.com/s/test",
        title="测试文章",
        official_account="测试号",
        first_captured_at="2026-04-01T00:00:00+00:00",
        last_captured_at="2026-04-01T00:00:00+00:00",
    )
    with pytest.raises(EnrichmentDisabledError) as exc_info:
        await enrichment_backend.enrich(article)
    assert isinstance(exc_info.value, EnrichmentError)


def test_create_app_exposes_backend_state_and_respects_injections(tmp_path: Path) -> None:
    missing_bin = str(tmp_path / "no-agy")
    fake_bin = _make_executable_stub(tmp_path / "agy-bin")

    # 1. Pure KB mode via auto degradation
    settings_auto = Settings(
        _env_file=None,
        data_dir=tmp_path / "data-auto",
        ai_backend="auto",
        agy_bin=missing_bin,
        telegram_bot_token="",
    )
    app_none = create_app(settings=settings_auto)
    assert app_none.state.ai_backend_name == "none"
    assert app_none.state.ai_backend_configured == "auto"
    assert isinstance(app_none.state.agy_runner, DisabledChatBackend)
    assert isinstance(app_none.state.service.enricher, DisabledEnricher)
    with TestClient(app_none) as client:
        assert client.get("/health").json() == {"status": "ok"}

    # 2. agy mode via auto when binary exists
    settings_agy = Settings(
        _env_file=None,
        data_dir=tmp_path / "data-agy",
        ai_backend="auto",
        agy_bin=str(fake_bin),
        telegram_bot_token="",
    )
    app_agy = create_app(settings=settings_agy)
    assert app_agy.state.ai_backend_name == "agy"
    assert app_agy.state.ai_backend_configured == "auto"
    assert isinstance(app_agy.state.agy_runner, AgyChatBackend)
    assert isinstance(app_agy.state.agy_runner, AgyRunner)
    assert isinstance(app_agy.state.service.enricher, AgyEnrichmentBackend)
    assert isinstance(app_agy.state.service.enricher, AgyEnricher)

    # 3. Explicitly injected AgyRunner is respected even if agy_bin is missing
    injected = AgyRunner(settings_auto, stream_runner=lambda **_: [])
    app_injected = create_app(settings=settings_auto, agy_runner=injected)
    assert app_injected.state.agy_runner is injected
    assert app_injected.state.ai_backend_name == "agy"

    # 4. Unknown AI_BACKEND fails fast
    bad_settings = Settings(_env_file=None, data_dir=tmp_path / "data-bad", ai_backend="bogus")
    with pytest.raises(ValueError, match="Unsupported AI_BACKEND"):
        create_app(settings=bad_settings)


async def test_service_and_scheduler_degrade_gracefully_in_none_mode(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        ai_backend="none",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=_FakeScraper(data_dir),
        enricher=DisabledEnricher(settings),
    )

    service.start_worker()
    try:
        cap1 = await service.capture_url("https://mp.weixin.qq.com/s/PureKb01", source="telegram")
        assert cap1.is_recapture is False
        assert cap1.enrichment_queued is False
        assert cap1.article.status == "unenriched"
        assert cap1.article.enrichment_error is None

        # Recapture of unenriched article also does not queue enrichment
        cap2 = await service.capture_url("https://mp.weixin.qq.com/s/PureKb01", source="telegram")
        assert cap2.is_recapture is True
        assert cap2.enrichment_queued is False
        assert cap2.article.capture_count == 2

        # Re-enrich and enrich_article_now skip cleanly without raising or setting error
        skipped = await service.reenrich_article(cap1.article.id)
        assert skipped.status == "unenriched"
        assert skipped.enrichment_error is None

        skipped_now = await service.enrich_article_now(cap1.article.id)
        assert skipped_now.status == "unenriched"
        assert skipped_now.enrichment_error is None
    finally:
        await service.stop_worker()

    # ProactiveScheduler skips invoking backend cleanly without crashing or sending notifications
    notified: list[tuple[str, str]] = []

    async def notify(session_key: str, text: str) -> None:
        notified.append((session_key, text))

    runner = DisabledChatBackend(settings)
    scheduler = ProactiveScheduler(settings, runner, notify_session_callback=notify)
    scheduler.init_db()
    past = (datetime.now(SHANGHAI_TZ) - timedelta(minutes=2)).isoformat(timespec="seconds")
    due_job = scheduler.add_once_job(
        target_session_key="telegram:777001",
        name="disabled-reminder",
        run_at_iso=past,
        prompt="检查今日事项",
    )

    caplog.clear()
    with caplog.at_level(logging.INFO):
        executed = await scheduler.run_due_jobs()
        manual_out = await scheduler.run_job_now(due_job.id)

    assert executed == [due_job.id]
    assert manual_out == ""
    assert notified == []
    reloaded_job = scheduler.get_job(due_job.id)
    assert reloaded_job is not None
    assert reloaded_job.enabled is False
    assert reloaded_job.last_run_at is not None
    assert "Skipping proactive job" in caplog.text


async def test_router_commands_and_chat_in_none_mode(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(_env_file=None, data_dir=data_dir, ai_backend="none")
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=_FakeScraper(data_dir),
        enricher=DisabledEnricher(settings),
    )
    runner = DisabledChatBackend(settings)
    scheduler = ProactiveScheduler(settings, runner)
    scheduler.init_db()

    channel = _RecordingChannel()
    registry = ChannelRegistry()
    registry.register(channel)
    router = AssistantRouter(
        settings=settings,
        channel_registry=registry,
        service=service,
        agy_runner=runner,
        scheduler=scheduler,
    )

    def _msg(text: str) -> InboundMessage:
        return InboundMessage(
            channel="qq",
            session_key="qq:c2c:user1",
            sender_id="user1",
            chat_id="user1",
            text=text,
            message_id="m1",
        )

    # Pure URL capture works 100%
    cap_replies = await router.handle_message(_msg("https://mp.weixin.qq.com/s/RouterPure01"))
    assert cap_replies[0].text.startswith("已收录：纯知识库文章-RouterPure01")
    assert "公众号：工程笔记" in cap_replies[0].text
    assert "图片 2 张" in cap_replies[0].text
    assert "纯知识库模式" in cap_replies[0].text

    # KB commands work 100%
    assert "纯知识库文章-RouterPure01" in (await router.handle_message(_msg("/recent")))[0].text
    assert "工程笔记" in (await router.handle_message(_msg("/accounts")))[0].text
    assert (
        "纯知识库文章-RouterPure01"
        in (await router.handle_message(_msg("/search RouterPure01")))[0].text
    )
    assert "已为《纯知识库文章-RouterPure01》添加笔记" in (
        (await router.handle_message(_msg("/note 重要摘录")))[0].text
    )
    assert "/recent" in (await router.handle_message(_msg("/help")))[0].text

    # /status displays active backend name
    status_text = (await router.handle_message(_msg("/status")))[0].text
    assert "AI 后端：none" in status_text
    assert "1 篇文章" in status_text

    # Chat & AI commands degrade cleanly with friendly Chinese message
    for text in (
        "你好，帮我总结一下",
        "/deep 分析架构",
        "/deep",
        "/compact",
        "/new",
        "/model",
        "/stop",
    ):
        reply = (await router.handle_message(_msg(text)))[0].text
        assert reply == DISABLED_CHAT_MESSAGE


async def test_telegram_bot_pure_kb_mode_commands_capture_and_callbacks(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        ai_backend="none",
        public_base_url="https://kb.example.com",
        telegram_bot_token="123456:FAKE_TOKEN",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=_FakeScraper(data_dir),
        enricher=DisabledEnricher(settings),
    )
    runner = DisabledChatBackend(settings)
    scheduler = ProactiveScheduler(settings, runner)
    scheduler.init_db()

    api_calls: list[tuple[str, dict[str, Any]]] = []
    msg_counter = 6000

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
    bot = TelegramBot(
        settings=settings,
        service=service,
        agy_runner=runner,
        scheduler=scheduler,
        client=client,
    )

    async def send_text(update_id: int, message_id: int, text: str) -> str:
        await bot.handle_update(
            {
                "update_id": update_id,
                "message": {
                    "message_id": message_id,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": text,
                },
            }
        )
        return str(api_calls[-1][1]["text"])

    try:
        # 1. URL capture archives cleanly without queuing AGY enrichment
        cap_text = await send_text(1, 101, "https://mp.weixin.qq.com/s/TgNone01")
        assert "已永久存档" in cap_text
        assert "纯知识库模式" in cap_text
        assert "正在调用 AGY 自动整理" not in cap_text
        article = storage.get_article_by_url("https://mp.weixin.qq.com/s/TgNone01")
        assert article is not None

        # 2. KB commands work cleanly
        assert "纯知识库文章-TgNone01" in await send_text(2, 102, "/recent")
        assert "工程笔记" in await send_text(3, 103, "/accounts")
        assert "纯知识库文章-TgNone01" in await send_text(4, 104, "/search TgNone01")
        assert "已追加批注" in await send_text(5, 105, "/note 纯知识库笔记")
        assert "/recent" in await send_text(6, 106, "/help")

        # 3. /status shows active AI backend name (`none`)
        status_text = await send_text(7, 107, "/status")
        assert "AI 后端：<code>none</code>" in status_text

        # 4. Free-form chat, /deep, /compact, /new, /model, /stop reply with friendly explanation
        for idx, text in enumerate(
            ("随便聊聊", "/deep 深入分析", "/compact", "/new", "/model", "/stop"), start=10
        ):
            before = len(api_calls)
            reply = await send_text(idx, 100 + idx, text)
            assert reply == DISABLED_CHAT_MESSAGE
            # Must NOT send typing indicator or "正在思考..." draft in disabled mode
            methods = [m for m, _ in api_calls[before:]]
            assert methods == ["sendMessage"]

        # 5. /reenrich replies with friendly disabled explanation
        reenrich_reply = await send_text(20, 120, f"/reenrich {article.id}")
        assert reenrich_reply == DISABLED_ENRICHMENT_MESSAGE

        # 6. reenrich callback degrades cleanly
        before_cb = len(api_calls)
        await bot.handle_update(
            {
                "update_id": 21,
                "callback_query": {
                    "id": "cb_reenrich_none",
                    "from": {"id": 777001},
                    "data": f"reenrich:{article.id}",
                    "message": {"chat": {"id": 777001}, "message_id": 6001},
                },
            }
        )
        cb_methods = [m for m, _ in api_calls[before_cb:]]
        assert "answerCallbackQuery" in cb_methods
        assert api_calls[-1][1]["text"] == DISABLED_ENRICHMENT_MESSAGE
    finally:
        await client.aclose()
