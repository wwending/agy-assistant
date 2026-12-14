from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from app.agy_runner import AgyRunner
from app.config import Settings
from app.enricher import AgyEnricher, CodexEnricher
from app.scheduler import ProactiveScheduler
from app.scraper import ArticleScraper, ScrapedArticle
from app.service import ArticleService
from app.storage import ArticleStorage, canonicalize_url
from app.telegram_bot import (
    DEFAULT_CHUNK_LEN,
    TelegramBot,
    is_pure_url_message,
    markdown_to_telegram_html,
    sanitize_assistant_prompt,
    split_markdown_chunks,
)


class FakeTgScraper(ArticleScraper):
    async def fetch_article(self, url: str, article_id: str) -> ScrapedArticle:
        canonical = canonicalize_url(url)
        slug = canonical.rsplit("/", 1)[-1]
        return ScrapedArticle(
            title=f"公众号文章-{slug}",
            official_account="极客视角",
            publish_time="2026-04-05T12:00:00+08:00",
            source_type="wechat",
            markdown_content=f"# {slug}\n\n正文内容关于 {slug}。",
            image_count=3,
            canonical_url=canonical,
            original_url=url,
        )


def _make_tg_env(
    tmp_path: Path,
    *,
    with_assistant: bool = False,
    stream_runner: Any | None = None,
    file_bytes_map: dict[str, bytes] | None = None,
    reject_html_once: bool = False,
) -> tuple[
    TelegramBot,
    ArticleService,
    ArticleStorage,
    list[tuple[str, dict[str, Any]]],
    AgyRunner | None,
    ProactiveScheduler | None,
]:
    data_dir = tmp_path / "data"
    workspace_dir = tmp_path / "agy_workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace_dir,
        agy_user="",
        public_base_url="https://kb.example.com",
        telegram_bot_token="123456:FAKE_TOKEN",
        allowed_telegram_user_ids="777001",
        annotation_window_minutes=10,
        agy_chat_model="gemini-4-neon-medium",
        agy_deep_model="gemini-4-neon-high",
        agy_routine_model="gemini-4-hydrogen-xhigh",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    scraper = FakeTgScraper(data_dir)

    async def mock_enrich(prompt: str) -> dict:
        return {
            "summary": "这是 AGY 自动整理的一句话摘要。",
            "key_takeaways": ["核心洞察 1", "核心洞察 2"],
            "tags": ["AI工具", "知识库"],
            "reuse_contexts": ["产品设计复盘时翻阅"],
            "topic": "效率工具",
        }

    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=scraper,
        enricher=AgyEnricher(settings, runner=mock_enrich),
    )

    runner: AgyRunner | None = None
    scheduler: ProactiveScheduler | None = None
    if with_assistant:
        runner = AgyRunner(settings, stream_runner=stream_runner)
        runner.init_db()
        scheduler = ProactiveScheduler(settings=settings, runner=runner)
        scheduler.init_db()

    api_calls: list[tuple[str, dict[str, Any]]] = []
    next_bot_msg_id = 5000
    rejected_once_flag = {"done": False}
    files = file_bytes_map or {}

    def tg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_bot_msg_id
        # File download endpoint: /file/bot<token>/<file_path>
        if "/file/bot" in request.url.path:
            remote_path = request.url.path.split("/file/bot123456:FAKE_TOKEN/", 1)[-1]
            content = files.get(remote_path, b"FAKE_FILE_BYTES")
            return httpx.Response(200, content=content)

        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        api_calls.append((method, payload))

        if method == "getFile":
            fid = payload["file_id"]
            if fid == "photo_large_id":
                return httpx.Response(
                    200, json={"ok": True, "result": {"file_path": "photos/file_42.jpg"}}
                )
            if fid == "doc_pdf_id":
                return httpx.Response(
                    200, json={"ok": True, "result": {"file_path": "documents/paper_llm.pdf"}}
                )
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": f"files/{fid}.bin"}}
            )

        if method == "sendChatAction":
            return httpx.Response(200, json={"ok": True, "result": True})

        if method == "sendMessage":
            if (
                reject_html_once
                and payload.get("parse_mode") == "HTML"
                and not rejected_once_flag["done"]
            ):
                rejected_once_flag["done"] = True
                return httpx.Response(
                    400,
                    json={"ok": False, "description": "Bad Request: can't parse entities"},
                )
            next_bot_msg_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": next_bot_msg_id}})

        if method == "editMessageText":
            if (
                reject_html_once
                and payload.get("parse_mode") == "HTML"
                and not rejected_once_flag["done"]
            ):
                rejected_once_flag["done"] = True
                return httpx.Response(
                    400,
                    json={"ok": False, "description": "Bad Request: can't parse entities"},
                )
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": payload["message_id"]}},
            )

        if method == "answerCallbackQuery":
            return httpx.Response(200, json={"ok": True, "result": True})

        return httpx.Response(200, json={"ok": True, "result": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))
    bot = TelegramBot(
        settings=settings,
        service=service,
        agy_runner=runner,
        scheduler=scheduler,
        client=client,
    )
    if scheduler is not None:
        scheduler.notify_callback = bot.send_proactive_message
    service.add_on_enriched_callback(bot.on_enriched)
    return bot, service, storage, api_calls, runner, scheduler


def test_pure_url_detection_markdown_html_chunking_and_sanitization() -> None:
    # Q6 pure URL detection (<4 residual non-URL chars, no media)
    assert is_pure_url_message("https://mp.weixin.qq.com/s/Pure1") is True
    assert is_pure_url_message("  收藏 https://mp.weixin.qq.com/s/Pure2 ! ") is True
    assert is_pure_url_message("帮我分析一下这篇文章 https://mp.weixin.qq.com/s/Prose1") is False
    assert is_pure_url_message("https://mp.weixin.qq.com/s/Media1", has_media=True) is False

    # Slash-command sanitization prevents forwarded text from invoking internal agy slash commands
    assert sanitize_assistant_prompt("/compact do something") == "[用户消息] /compact do something"
    assert sanitize_assistant_prompt("普通文本") == "普通文本"

    # Markdown -> Telegram HTML conversion
    md = (
        "# 一级标题\n\n"
        "这是 **加粗**、*斜体*、`inline_code` 与 [链接](https://example.com?a=1&b=2)。\n"
        "原始尖括号 <script>alert(1)</script> 必须转义。\n\n"
        "```python\nif x < 10:\n    print('ok')\n```"
    )
    rendered = markdown_to_telegram_html(md)
    assert "<b>一级标题</b>" in rendered
    assert "<b>加粗</b>" in rendered
    assert "<i>斜体</i>" in rendered
    assert "<code>inline_code</code>" in rendered
    assert '<a href="https://example.com?a=1&amp;b=2">链接</a>' in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert (
        "<pre><code class=\"language-python\">if x &lt; 10:\n    print('ok')</code></pre>"
        in rendered
    )

    # Chunk splitting <= 3900 chars & reopening fenced code blocks across splits
    code_lines = [f"print('line_{i:04d}_{'x' * 60}')" for i in range(90)]
    long_md = "前言段落\n\n```python\n" + "\n".join(code_lines) + "\n```\n\n结语段落"
    assert len(long_md) > 6000
    chunks = split_markdown_chunks(long_md, max_len=DEFAULT_CHUNK_LEN)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert len(chunk) <= DEFAULT_CHUNK_LEN
    # Every chunk containing a code fence has balanced opening & closing fences
    for chunk in chunks:
        assert chunk.count("```") % 2 == 0
    assert chunks[1].startswith("```python")


async def test_telegram_whitelist_ignores_unauthorized_users(tmp_path: Path) -> None:
    bot, _, storage, api_calls, _, _ = _make_tg_env(tmp_path)
    try:
        await bot.handle_update(
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "from": {"id": 999999},
                    "chat": {"id": 999999},
                    "text": "https://mp.weixin.qq.com/s/Unauthorized01",
                },
            }
        )
        await bot.handle_update(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "cb_unauth",
                    "from": {"id": 999999},
                    "data": "reenrich:anyid",
                    "message": {"chat": {"id": 999999}, "message_id": 11},
                },
            }
        )
        assert api_calls == []
        assert storage.list_articles() == []
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_empty_token_start_is_graceful_noop(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, telegram_bot_token="")
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=CodexEnricher(settings, runner=lambda p: {}),
    )
    bot = TelegramBot(settings=settings, service=service)
    await bot.start()
    assert bot._poll_task is None
    await bot.stop()


async def test_telegram_enrichment_card_uses_safe_concise_reason(tmp_path: Path) -> None:
    bot, service, storage, _, _, _ = _make_tg_env(tmp_path)
    try:
        capture = await service.capture_url("https://mp.weixin.qq.com/s/TgDiagnostic")
        article_id = capture.article.id
        errors = (
            "整理结果格式无效（Extra data at line 31 column 1, char 1222）",
            "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
            "preview=<TELEGRAM_LEGACY_MODEL_OUTPUT>",
            "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
            "preview='TELEGRAM_LEGACY_MODEL_OUTPUT_FIRST\nTELEGRAM_LEGACY_MODEL_OUTPUT_SECOND'",
            "整理结果格式无效（Empty response; AGY status: SUCCESS; signals: "
            'Print mode: soft-denying tool confirmation "ReadFile", CancelCascadeInvocation requested）',
            "AGY CLI JSON envelope contained an empty 'response' (status=SUCCESS, stderr: "
            'Print mode: soft-denying tool confirmation "ReadFile", CancelCascadeInvocation requested, '
            "noise: TELEGRAM_LEGACY_MODEL_OUTPUT).; preview=stdout: hidden",
        )
        for error in errors:
            with closing(sqlite3.connect(storage.db_path)) as conn, conn:
                conn.execute(
                    "UPDATE articles SET enrichment_error = ? WHERE id = ?", (error, article_id)
                )
            article = storage.get_article(article_id)
            assert article is not None
            card = bot._format_enriched_card(
                article, f"https://kb.example.com/articles/{article_id}"
            )
            assert "整理结果格式无效" in card
            assert "Extra data" not in card
            assert "TELEGRAM_LEGACY_MODEL_OUTPUT" not in card
            for diagnostic in (
                "ReadFile",
                "CancelCascadeInvocation",
                "noise:",
                "stderr:",
                "stdout:",
                "preview=",
            ):
                assert diagnostic not in card
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_capture_recapture_callback_reenrich_and_reply_annotation_legacy_mode(
    tmp_path: Path,
) -> None:
    """Backwards-compatible behavior when `agy_runner=None`."""
    bot, service, storage, api_calls, _, _ = _make_tg_env(tmp_path, with_assistant=False)
    try:
        await bot.handle_update(
            {
                "update_id": 10,
                "message": {
                    "message_id": 100,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "好文章分享 https://mp.weixin.qq.com/s/TgArt1?chksm=abc",
                },
            }
        )
        art1 = storage.get_article_by_url("https://mp.weixin.qq.com/s/TgArt1")
        assert art1 is not None
        assert len(api_calls) == 1
        method, payload = api_calls[0]
        assert method == "sendMessage"
        assert "已永久存档" in payload["text"]
        assert "公众号文章-TgArt1" in payload["text"]
        assert "图片 3 张" in payload["text"]
        assert storage.get_article_id_by_telegram_message(100) == art1.id
        assert storage.get_article_id_by_telegram_message(5001) == art1.id

        await service.enrich_article_now(art1.id)
        assert api_calls[-1][0] == "editMessageText"
        edit_payload = api_calls[-1][1]
        assert edit_payload["message_id"] == 5001
        assert "这是 AGY 自动整理的一句话摘要" in edit_payload["text"]
        assert "核心洞察 1" in edit_payload["text"]
        assert "#AI工具" in edit_payload["text"]
        buttons = edit_payload["reply_markup"]["inline_keyboard"][0]
        assert any(b.get("callback_data") == f"reenrich:{art1.id}" for b in buttons)

        await bot.handle_update(
            {
                "update_id": 11,
                "message": {
                    "message_id": 200,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "https://mp.weixin.qq.com/s/TgArt2",
                },
            }
        )
        art2 = storage.get_article_by_url("https://mp.weixin.qq.com/s/TgArt2")
        assert art2 is not None

        await bot.handle_update(
            {
                "update_id": 12,
                "message": {
                    "message_id": 205,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "回复文章1卡片的专属批注",
                    "reply_to_message": {"message_id": 5001},
                },
            }
        )
        art1_after_ann = storage.get_article(art1.id)
        assert art1_after_ann is not None
        assert [a.content for a in art1_after_ann.annotations] == ["回复文章1卡片的专属批注"]

        await bot.handle_update(
            {
                "update_id": 13,
                "message": {
                    "message_id": 210,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "https://mp.weixin.qq.com/s/TgArt1?mpshare=1&scene=126",
                },
            }
        )
        recap_method, recap_payload = api_calls[-1]
        assert recap_method == "sendMessage"
        assert "第 2 次收录（高共鸣）" in recap_payload["text"]
        assert "回复文章1卡片的专属批注" in recap_payload["text"]

        calls_before = len(api_calls)
        await bot.handle_update(
            {
                "update_id": 14,
                "callback_query": {
                    "id": "cb_reenrich_2",
                    "from": {"id": 777001},
                    "data": f"reenrich:{art2.id}",
                    "message": {"chat": {"id": 777001}, "message_id": 5002},
                },
            }
        )
        methods = [m for m, _ in api_calls[calls_before:]]
        assert "answerCallbackQuery" in methods
        assert "sendMessage" in methods
        assert "editMessageText" in methods
        art2_reloaded = storage.get_article(art2.id)
        assert art2_reloaded is not None and art2_reloaded.status == "enriched"

        for idx, cmd in enumerate(("/recent", "/accounts", "/search TgArt1"), start=30):
            before = len(api_calls)
            await bot.handle_update(
                {
                    "update_id": idx,
                    "message": {
                        "message_id": 300 + idx,
                        "from": {"id": 777001},
                        "chat": {"id": 777001},
                        "text": cmd,
                    },
                }
            )
            assert len(api_calls) == before + 1
            assert api_calls[-1][0] == "sendMessage"
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_q6_four_way_routing_streaming_chunks_and_media(tmp_path: Path) -> None:
    agy_calls: list[dict[str, Any]] = []
    long_reply = (
        "这是一段超长的助手深度回复内容，包含详细的原理说明与术语对照。\n\n" * 160
    ).strip()
    assert len(long_reply) > 4500

    async def fake_stream_runner(*, prompt: str, model: str, conversation_id: str | None, **_: Any):
        agy_calls.append({"prompt": prompt, "model": model, "conversation_id": conversation_id})
        conv_id = conversation_id or "conv-q6-1"
        yield json.dumps({"event": "init", "conversation_id": conv_id})

        if "超长回复测试" in prompt:
            yield json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_type": "tool",
                        "tool_name": "wechat-kb.search_articles",
                        "state": "ACTIVE",
                    },
                }
            )
            await asyncio.sleep(0.02)
            yield json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_type": "tool",
                        "tool_name": "wechat-kb.search_articles",
                        "state": "DONE",
                    },
                }
            )
            yield json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_type": "agent_response",
                        "state": "ACTIVE",
                        "text_delta": "阶段一：先用大白话讲透底层机制……" * 4,
                    },
                }
            )
            yield json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": long_reply,
                        "usage": {"input_tokens": 800, "output_tokens": 900, "total_tokens": 1700},
                    },
                }
            )
            return

        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "SUCCESS",
                    "response": f"**助手收到**：{prompt[:120]}",
                    "usage": {"input_tokens": 400, "output_tokens": 100, "total_tokens": 500},
                },
            }
        )

    bot, _, storage, api_calls, runner, _ = _make_tg_env(
        tmp_path,
        with_assistant=True,
        stream_runner=fake_stream_runner,
        file_bytes_map={
            "photos/file_42.jpg": b"\xff\xd8\xffFAKE_JPEG_DATA",
            "documents/paper_llm.pdf": b"%PDF-1.4 FAKE_PDF",
        },
    )
    bot._stream_edit_interval = 0.005  # fast throttle window for deterministic streaming edit test

    try:
        # 1. Pure URL -> fast KB Capture WITHOUT invoking AGY!
        await bot.handle_update(
            {
                "update_id": 101,
                "message": {
                    "message_id": 1001,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "https://mp.weixin.qq.com/s/FastRoute01",
                },
            }
        )
        assert agy_calls == []
        art1 = storage.get_article_by_url("https://mp.weixin.qq.com/s/FastRoute01")
        assert art1 is not None
        card1_msg_id = 5001
        assert storage.get_article_id_by_telegram_message(card1_msg_id) == art1.id

        # Ensure art1 has an earlier capture timestamp so art2 is deterministically the latest
        with storage._connect() as conn:
            conn.execute(
                "UPDATE articles SET last_captured_at = '2026-04-01T00:00:00+00:00' WHERE id = ?",
                (art1.id,),
            )

        # Capture a second article to test historical vs latest `/note` binding
        await bot.handle_update(
            {
                "update_id": 102,
                "message": {
                    "message_id": 1002,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "看 https://mp.weixin.qq.com/s/FastRoute02",
                },
            }
        )
        assert agy_calls == []
        art2 = storage.get_article_by_url("https://mp.weixin.qq.com/s/FastRoute02")
        assert art2 is not None

        # 2a. `/note <text>` without reply -> quiet annotation on latest captured Article (art2), NO AGY!
        await bot.handle_update(
            {
                "update_id": 103,
                "message": {
                    "message_id": 1003,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/note 绑定最新文章的静默批注",
                },
            }
        )
        assert agy_calls == []
        art2_reloaded = storage.get_article(art2.id)
        assert art2_reloaded is not None
        assert [a.content for a in art2_reloaded.annotations] == ["绑定最新文章的静默批注"]
        assert "📝 已追加批注到《" in api_calls[-1][1]["text"]

        # 2b. `/note <text>` replying to historical Article 1 card -> binds to Article 1, NO AGY!
        await bot.handle_update(
            {
                "update_id": 104,
                "message": {
                    "message_id": 1004,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/note 绑定历史文章1的批注",
                    "reply_to_message": {"message_id": card1_msg_id},
                },
            }
        )
        assert agy_calls == []
        art1_reloaded = storage.get_article(art1.id)
        assert art1_reloaded is not None
        assert [a.content for a in art1_reloaded.annotations] == ["绑定历史文章1的批注"]

        # 3. Replying to Article 1 card WITHOUT `/note` -> invokes AGY with article context injected!
        await bot.handle_update(
            {
                "update_id": 105,
                "message": {
                    "message_id": 1005,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "这篇文章的核心论点跟我现在做的 MCP 架构有什么联系？",
                    "reply_to_message": {"message_id": card1_msg_id},
                },
            }
        )
        assert len(agy_calls) == 1
        ctx_prompt = agy_calls[-1]["prompt"]
        assert f"article_id: {art1.id}" in ctx_prompt
        assert art1.title in ctx_prompt
        assert "wechat-kb.get_article" in ctx_prompt
        assert "这篇文章的核心论点" in ctx_prompt

        # 4a. Natural language + URL -> invokes AGY (NOT fast capture!)
        await bot.handle_update(
            {
                "update_id": 106,
                "message": {
                    "message_id": 1006,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "帮我看看这个链接里面的设计思路 https://mp.weixin.qq.com/s/ProsePlusUrl",
                },
            }
        )
        assert len(agy_calls) == 2
        assert storage.get_article_by_url("https://mp.weixin.qq.com/s/ProsePlusUrl") is None

        # 4b. Plain text triggering streaming edits (tool progress + text preview) & >3900-char chunk splitting
        calls_before = len(api_calls)
        await bot.handle_update(
            {
                "update_id": 107,
                "message": {
                    "message_id": 1007,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "超长回复测试：帮我系统梳理一下原理",
                },
            }
        )
        stream_calls = api_calls[calls_before:]
        assert any(m == "sendChatAction" and p["action"] == "typing" for m, p in stream_calls)
        assert any(
            m == "sendMessage" and "✨ Assistant 正在思考..." in p["text"] for m, p in stream_calls
        )
        edit_texts = [p["text"] for m, p in stream_calls if m == "editMessageText"]
        assert any("🔍 正在调用工具：wechat-kb.search_articles..." in t for t in edit_texts)
        # Final chunked reply: chunk 1 edited into draft, chunks 2..N sent as new sendMessage(s)
        follow_up_sends = [
            p["text"]
            for m, p in stream_calls
            if m == "sendMessage" and "✨ Assistant 正在思考..." not in p["text"]
        ]
        assert len(follow_up_sends) >= 1
        assert all(len(t) <= 4096 for t in follow_up_sends)

        # 4c. Unknown slash text is sanitized before reaching AGY
        await bot.handle_update(
            {
                "update_id": 108,
                "message": {
                    "message_id": 1008,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/some_unknown_slash_cmd payload",
                },
            }
        )
        assert not agy_calls[-1]["prompt"].startswith("/")
        assert "/some_unknown_slash_cmd payload" in agy_calls[-1]["prompt"]

        # 4d. Photo upload -> downloads largest photo into workspace inbox/ and passes path to AGY
        await bot.handle_update(
            {
                "update_id": 109,
                "message": {
                    "message_id": 1009,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "caption": "看看这张架构截图",
                    "photo": [
                        {"file_id": "photo_small_id", "width": 90, "height": 90},
                        {"file_id": "photo_large_id", "width": 1280, "height": 720},
                    ],
                },
            }
        )
        photo_prompt = agy_calls[-1]["prompt"]
        assert "已保存到工作区路径：" in photo_prompt
        assert "看看这张架构截图" in photo_prompt
        inbox_files = list((bot.settings.agy_workspace / "inbox").glob("*photo_1009.jpg"))
        assert len(inbox_files) == 1
        assert inbox_files[0].read_bytes() == b"\xff\xd8\xffFAKE_JPEG_DATA"

        # 4e. Document upload -> downloads PDF into workspace inbox/ and passes path to AGY
        await bot.handle_update(
            {
                "update_id": 110,
                "message": {
                    "message_id": 1010,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "caption": "总结这份 LLM 论文 PDF",
                    "document": {
                        "file_id": "doc_pdf_id",
                        "file_name": "paper_llm.pdf",
                    },
                },
            }
        )
        doc_prompt = agy_calls[-1]["prompt"]
        assert "已保存到工作区路径：" in doc_prompt
        assert "paper_llm.pdf" in doc_prompt
        pdf_files = list((bot.settings.agy_workspace / "inbox").glob("*paper_llm.pdf"))
        assert len(pdf_files) == 1
        assert pdf_files[0].read_bytes() == b"%PDF-1.4 FAKE_PDF"
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_assistant_commands_and_inline_callbacks(tmp_path: Path) -> None:
    recorded: list[dict[str, Any]] = []

    async def fake_stream_runner(*, prompt: str, model: str, conversation_id: str | None, **_: Any):
        recorded.append({"prompt": prompt, "model": model, "conversation_id": conversation_id})
        if prompt.startswith("/compact"):
            yield json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conversation_id,
                        "status": "SUCCESS",
                        "response": "已保留核心项目结论。",
                        "usage": {"input_tokens": 3000},
                    },
                }
            )
            return
        yield json.dumps({"event": "init", "conversation_id": conversation_id or "conv-cmd-1"})
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": conversation_id or "conv-cmd-1",
                    "status": "SUCCESS",
                    "response": f"执行完成（model={model}）",
                    "usage": {"input_tokens": 600},
                },
            }
        )

    bot, _, _, api_calls, runner, scheduler = _make_tg_env(
        tmp_path,
        with_assistant=True,
        stream_runner=fake_stream_runner,
    )
    assert runner is not None and scheduler is not None

    try:
        # 1. `/deep <prompt>` forces gemini-4-neon-high & appends subtle deep footer
        await bot.handle_update(
            {
                "update_id": 201,
                "message": {
                    "message_id": 2001,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/deep 仔细对比两种内存隔离架构",
                },
            }
        )
        assert recorded[-1]["model"] == "gemini-4-neon-high"
        final_deep_edit = [p["text"] for m, p in api_calls if m == "editMessageText"][-1]
        assert "⚡ 本轮已切换至 gemini-4-neon-high" in final_deep_edit

        # 2. `/compact [instructions]` calls compact_session and edits status notice
        await bot.handle_update(
            {
                "update_id": 202,
                "message": {
                    "message_id": 2002,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/compact 保留架构讨论结论",
                },
            }
        )
        assert recorded[-1]["prompt"] == "/compact 保留架构讨论结论"
        assert "已完成压缩整理" in api_calls[-1][1]["text"]

        # 3. `/model` (no arg -> inline keyboard), `/model hydrogen`, and `model:neon-high` callback
        await bot.handle_update(
            {
                "update_id": 203,
                "message": {
                    "message_id": 2003,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/model",
                },
            }
        )
        model_kb = api_calls[-1][1]["reply_markup"]["inline_keyboard"]
        flat_cbs = [btn["callback_data"] for row in model_kb for btn in row]
        assert {"model:neon-med", "model:neon-high", "model:hydrogen", "model:reset"} <= set(
            flat_cbs
        )

        await bot.handle_update(
            {
                "update_id": 204,
                "message": {
                    "message_id": 2004,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/model hydrogen",
                },
            }
        )
        assert runner.get_session(777001).active_model == "gemini-4-hydrogen-xhigh"

        await bot.handle_update(
            {
                "update_id": 205,
                "callback_query": {
                    "id": "cb_model_high",
                    "from": {"id": 777001},
                    "data": "model:neon-high",
                    "message": {"chat": {"id": 777001}, "message_id": 5005},
                },
            }
        )
        assert runner.get_session(777001).active_model == "gemini-4-neon-high"

        # 4. `/new` resets active conversation_id while keeping long-term memory message
        assert runner.get_session(777001).conversation_id is not None
        await bot.handle_update(
            {
                "update_id": 206,
                "message": {
                    "message_id": 2006,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/new",
                },
            }
        )
        assert runner.get_session(777001).conversation_id is None
        assert "🌱 已开启新对话" in api_calls[-1][1]["text"]

        # 5. `/stop` when idle -> reports no active reply; when cancel_chat returns True -> confirms stop
        await bot.handle_update(
            {
                "update_id": 207,
                "message": {
                    "message_id": 2007,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/stop",
                },
            }
        )
        assert "当前没有正在进行的回复任务" in api_calls[-1][1]["text"]

        orig_cancel = runner.cancel_chat

        async def fake_cancel_true(chat_id: int) -> bool:
            return True

        runner.cancel_chat = fake_cancel_true  # type: ignore[method-assign]
        await bot.handle_update(
            {
                "update_id": 208,
                "message": {
                    "message_id": 2008,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/stop",
                },
            }
        )
        assert "🛑 已终止当前正在进行的回复" in api_calls[-1][1]["text"]
        runner.cancel_chat = orig_cancel  # type: ignore[method-assign]

        # 6. `/jobs` + inline callbacks `job_toggle:`, `job_run:`, `job_del:`
        job = scheduler.add_cron_job(
            chat_id=777001,
            name="morning-brief",
            cron_expr="08:30",
            prompt="生成今日早报",
        )
        await bot.handle_update(
            {
                "update_id": 209,
                "message": {
                    "message_id": 2009,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/jobs",
                },
            }
        )
        jobs_msg = api_calls[-1][1]
        assert "morning-brief" in jobs_msg["text"]
        job_row = jobs_msg["reply_markup"]["inline_keyboard"][0]
        assert [b["callback_data"] for b in job_row] == [
            f"job_toggle:{job.id}",
            f"job_run:{job.id}",
            f"job_del:{job.id}",
        ]

        # Toggle off -> enabled=False and message edited
        await bot.handle_update(
            {
                "update_id": 210,
                "callback_query": {
                    "id": "cb_toggle",
                    "from": {"id": 777001},
                    "data": f"job_toggle:{job.id}",
                    "message": {"chat": {"id": 777001}, "message_id": 5010},
                },
            }
        )
        toggled_job = scheduler.get_job(job.id)
        assert toggled_job is not None and toggled_job.enabled is False
        assert api_calls[-1][0] == "editMessageText"

        # Run now -> triggers runner statelessly and delivers proactive message via send_proactive_message
        calls_before_run = len(api_calls)
        await bot.handle_update(
            {
                "update_id": 211,
                "callback_query": {
                    "id": "cb_run",
                    "from": {"id": 777001},
                    "data": f"job_run:{job.id}",
                    "message": {"chat": {"id": 777001}, "message_id": 5010},
                },
            }
        )
        run_calls = api_calls[calls_before_run:]
        assert any(m == "answerCallbackQuery" for m, _ in run_calls)
        assert any(m == "sendMessage" and "执行完成" in p["text"] for m, p in run_calls)

        # Delete -> removes from DB and updates message
        await bot.handle_update(
            {
                "update_id": 212,
                "callback_query": {
                    "id": "cb_del",
                    "from": {"id": 777001},
                    "data": f"job_del:{job.id}",
                    "message": {"chat": {"id": 777001}, "message_id": 5010},
                },
            }
        )
        assert scheduler.get_job(job.id) is None
        assert api_calls[-1][0] == "editMessageText"

        # 7. `/status` includes Assistant section
        await bot.handle_update(
            {
                "update_id": 213,
                "message": {
                    "message_id": 2013,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "/status",
                },
            }
        )
        assert "Assistant 助手状态" in api_calls[-1][1]["text"]
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_html_error_automatically_falls_back_to_plain_text(tmp_path: Path) -> None:
    bot, _, _, api_calls, _, _ = _make_tg_env(
        tmp_path,
        with_assistant=True,
        stream_runner=lambda **_: [],
        reject_html_once=True,
    )
    try:
        await bot.send_proactive_message(777001, "**早安**，这是带有 Markdown 的主动推送。")
        send_calls = [p for m, p in api_calls if m == "sendMessage"]
        assert len(send_calls) == 2
        assert send_calls[0].get("parse_mode") == "HTML"
        assert "parse_mode" not in send_calls[1]
        assert "早安" in send_calls[1]["text"]
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_notifies_user_with_retry_button_when_enrichment_fails(
    tmp_path: Path,
) -> None:
    bot, service, storage, api_calls, _, _ = _make_tg_env(tmp_path)
    service.enricher = AgyEnricher(
        service.settings,
        runner=lambda p: {"response": '{\n"summary": "TELEGRAM_MODEL_OUTPUT",\n}'},
    )
    try:
        await bot.handle_update(
            {
                "update_id": 50,
                "message": {
                    "message_id": 500,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "text": "https://mp.weixin.qq.com/s/FailCard01",
                },
            }
        )
        art = storage.get_article_by_url("https://mp.weixin.qq.com/s/FailCard01")
        assert art is not None
        await service.enrich_article_now(art.id)

        assert api_calls[-1][0] == "editMessageText"
        edit_payload = api_calls[-1][1]
        assert "整理结果格式无效" in edit_payload["text"]
        assert "TELEGRAM_MODEL_OUTPUT" not in edit_payload["text"]
        assert "at line" not in edit_payload["text"]
        buttons = edit_payload["reply_markup"]["inline_keyboard"][0]
        assert any(b.get("callback_data") == f"reenrich:{art.id}" for b in buttons)
    finally:
        await bot._client.aclose()  # type: ignore[union-attr]


async def test_telegram_media_getfile_400_surfaces_real_error_without_retry(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token="123456:SECRET_TG_TOKEN",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )
    runner = AgyRunner(settings, stream_runner=lambda **_: [])
    runner.init_db()

    getfile_calls = 0
    sent_messages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal getfile_calls
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        if method == "getFile":
            getfile_calls += 1
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: file is too big",
                },
            )
        if method == "sendMessage":
            sent_messages.append(payload["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = TelegramBot(settings, service, agy_runner=runner, client=client)
    try:
        await bot.handle_update(
            {
                "update_id": 601,
                "message": {
                    "message_id": 6001,
                    "from": {"id": 777001},
                    "chat": {"id": 777001},
                    "photo": [{"file_id": "too_big_photo", "width": 100, "height": 100}],
                },
            }
        )
    finally:
        await client.aclose()

    assert getfile_calls == 1
    assert sent_messages
    assert "Bad Request: file is too big" in sent_messages[-1]
    assert "did not return a valid file_path" not in sent_messages[-1]
    assert "123456:SECRET_TG_TOKEN" not in sent_messages[-1]


async def test_telegram_media_retries_transient_errors_429_and_redacts_token(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    secret_token = "999888:ULTRA_SECRET_BOT_TOKEN"
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token=secret_token,
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )

    getfile_attempts = 0
    download_attempts = 0
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal getfile_attempts, download_attempts
        if "/file/bot" in request.url.path:
            download_attempts += 1
            if download_attempts == 1:
                raise httpx.ReadTimeout("", request=request)
            return httpx.Response(200, content=b"RECOVERED_PHOTO")

        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getFile":
            getfile_attempts += 1
            if getfile_attempts == 1:
                raise httpx.RemoteProtocolError("Server disconnected without sending a response")
            if getfile_attempts == 2:
                return httpx.Response(
                    429,
                    json={
                        "ok": False,
                        "error_code": 429,
                        "description": "Too Many Requests: retry after 1",
                        "parameters": {"retry_after": 1},
                    },
                )
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "photos/recovered.jpg"}}
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = TelegramBot(settings, service, client=client)
    bot._media_retry_sleep = fake_sleep
    try:
        saved = await bot._download_telegram_media(
            {"photo": [{"file_id": "retry_photo", "width": 100, "height": 100}]},
            user_msg_id=7001,
        )
        assert saved is not None
        assert saved.read_bytes() == b"RECOVERED_PHOTO"
        assert getfile_attempts == 3
        assert download_attempts == 2
        assert sleep_calls == [0.5, 1.0, 0.5]

        # Exhausting all download attempts redacts token from error string
        def fail_download(request: httpx.Request) -> httpx.Response:
            if "/file/bot" in request.url.path:
                raise httpx.ReadTimeout(
                    f"timed out requesting {request.url}",
                    request=request,
                )
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "photos/fail.jpg"}}
            )

        fail_client = httpx.AsyncClient(transport=httpx.MockTransport(fail_download))
        bot_fail = TelegramBot(settings, service, client=fail_client)
        bot_fail._media_retry_sleep = fake_sleep
        try:
            with pytest.raises(RuntimeError) as exc_info:
                await bot_fail._download_telegram_media(
                    {"photo": [{"file_id": "fail_photo", "width": 100, "height": 100}]},
                    user_msg_id=7002,
                )
            msg = str(exc_info.value)
            assert "ReadTimeout" in msg
            assert secret_token not in msg
            assert "<redacted>" in msg
        finally:
            await fail_client.aclose()
    finally:
        await client.aclose()


async def test_telegram_media_download_caps_concurrency(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token="123456:FAKE_TOKEN",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )

    active = 0
    max_active = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.02)
            if "/file/bot" in request.url.path:
                return httpx.Response(200, content=b"IMG")
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "photos/batch.jpg"}}
            )
        finally:
            active -= 1

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = TelegramBot(settings, service, client=client)
    try:
        paths = await asyncio.gather(
            *(
                bot._download_telegram_media(
                    {"photo": [{"file_id": f"f_{idx}", "width": 100, "height": 100}]},
                    user_msg_id=8000 + idx,
                )
                for idx in range(10)
            )
        )
    finally:
        await client.aclose()

    assert max_active <= 4
    assert len(paths) == 10
    assert len({p for p in paths if p is not None}) == 10


async def test_telegram_poll_loop_rebuilds_internal_client_and_preserves_external(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token="123456:FAKE_TOKEN",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )

    # 1. Internal client: PoolTimeout triggers immediate rebuild, and 3x ReadTimeout triggers rebuild
    bot = TelegramBot(settings, service)
    created_clients: list[httpx.AsyncClient] = []
    attempt = 0

    class FakeClient(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            created_clients.append(self)

        async def post(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise httpx.PoolTimeout("")
            if attempt in (2, 3, 4):
                raise httpx.ReadTimeout("")
            bot._stopping = True
            return httpx.Response(
                200,
                json={"ok": True, "result": []},
                request=httpx.Request("POST", str(url)),
            )

    async def noop_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", noop_sleep)

    with monkeypatch.context() as mp:
        mp.setattr(httpx, "AsyncClient", FakeClient)
        with caplog.at_level(logging.WARNING, logger="app.telegram_bot"):
            await bot._poll_loop()

    assert len(created_clients) == 3
    assert created_clients[0].is_closed
    assert created_clients[1].is_closed
    assert not created_clients[2].is_closed
    await created_clients[2].aclose()

    assert "Telegram polling error: PoolTimeout" in caplog.text
    assert "Telegram polling error: ReadTimeout" in caplog.text

    # 2. External client: MUST NEVER be closed or replaced on PoolTimeout
    ext_attempts = 0

    def ext_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ext_attempts
        ext_attempts += 1
        if ext_attempts == 1:
            raise httpx.PoolTimeout("")
        bot_ext._stopping = True
        return httpx.Response(200, json={"ok": True, "result": []})

    ext_client = httpx.AsyncClient(transport=httpx.MockTransport(ext_handler))
    bot_ext = TelegramBot(settings, service, client=ext_client)
    try:
        await bot_ext._poll_loop()
        assert bot_ext._client is ext_client
        assert not ext_client.is_closed
    finally:
        await ext_client.aclose()


async def test_telegram_concurrent_reset_does_not_interrupt_inflight_requests_or_polling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token="123456:FAKE_TOKEN",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )

    bot = TelegramBot(settings, service)
    req_a_started = asyncio.Event()
    release_req_a = asyncio.Event()
    created_clients: list[httpx.AsyncClient] = []

    class ConcurrentClient(httpx.AsyncClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.idx = len(created_clients)
            created_clients.append(self)

        async def post(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            payload = kwargs.get("json") or {}
            text = str(payload.get("text") or "")
            if text == "req_a":
                req_a_started.set()
                await release_req_a.wait()
                if self.is_closed:
                    raise anyio.ClosedResourceError()
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"message_id": 9001}},
                    request=httpx.Request("POST", str(url)),
                )
            if text == "req_b":
                raise httpx.ConnectError("transient connect error")
            if str(url).endswith("/getUpdates"):
                bot._stopping = True
                return httpx.Response(
                    200,
                    json={"ok": True, "result": []},
                    request=httpx.Request("POST", str(url)),
                )
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 9002 + self.idx}},
                request=httpx.Request("POST", str(url)),
            )

    async def noop_sleep(_: float) -> None:
        return None

    bot._send_retry_sleep = noop_sleep

    with monkeypatch.context() as mp:
        mp.setattr(httpx, "AsyncClient", ConcurrentClient)
        poll_task = asyncio.create_task(bot._poll_loop())
        try:
            task_a = asyncio.create_task(bot.send_message(777001, "req_a", parse_mode=None))
            await req_a_started.wait()
            c1 = bot._client
            assert c1 is not None

            # Request B fails with ConnectError and triggers _reset_client(failed_client=c1).
            # Because Request A is still in-flight on c1, c1 MUST remain open until Request A finishes.
            res_b, err_b, retryable_b, _ = await bot._api_call_raw(
                "sendMessage", {"chat_id": 777001, "text": "req_b"}
            )
            assert res_b is None
            assert err_b == "ConnectError: transient connect error"
            assert retryable_b is True
            assert not c1.is_closed
            assert bot._client is None

            # Request C borrows a brand-new API client c2 while c1 is still finishing Request A.
            msg_c = await bot.send_message(777001, "req_c", parse_mode=None)
            c2 = bot._client
            assert c2 is not None
            assert c2 is not c1
            assert msg_c is not None
            assert not c1.is_closed

            # Poll loop uses its own dedicated _poll_client distinct from API clients c1 and c2.
            await poll_task
            assert bot._poll_client is not None
            assert bot._poll_client not in (c1, c2)
            assert not bot._poll_client.is_closed

            # Let Request A finish; c1 should close immediately once its last inflight call exits.
            release_req_a.set()
            msg_a = await task_a
            assert msg_a == 9001
            assert c1.is_closed
            assert not c2.is_closed
            assert not bot._poll_client.is_closed
        finally:
            release_req_a.set()
            await bot.stop()

    assert all(client.is_closed for client in created_clients)


async def test_telegram_closed_resource_error_retries_and_formats_without_empty_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    secret_token = "888777:SECRET_CLOSED_TOKEN"
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token=secret_token,
        allowed_telegram_user_ids="777001",
        message_coalesce_media_ms=0,
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )
    runner = AgyRunner(settings, stream_runner=lambda **_: [])
    runner.init_db()

    getfile_attempts = 0
    download_attempts = 0
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal getfile_attempts, download_attempts
        if "/file/bot" in request.url.path:
            download_attempts += 1
            if download_attempts == 1:
                raise anyio.ClosedResourceError()
            return httpx.Response(200, content=b"OK_AFTER_CLOSED_RESOURCE")
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getFile":
            getfile_attempts += 1
            if getfile_attempts == 1:
                raise anyio.ClosedResourceError()
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/ok.jpg"}})
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = TelegramBot(settings, service, agy_runner=runner, client=client)
    bot._media_retry_sleep = fake_sleep
    try:
        saved = await bot._download_telegram_media(
            {"photo": [{"file_id": "closed_recover", "width": 100, "height": 100}]},
            user_msg_id=9101,
        )
        assert saved is not None
        assert saved.read_bytes() == b"OK_AFTER_CLOSED_RESOURCE"
        assert getfile_attempts == 2
        assert download_attempts == 2
        assert sleep_calls == [0.5, 0.5]
    finally:
        await client.aclose()

    # Exhausting ClosedResourceError on getFile AND bare ClosedResourceError escaping download
    # both format non-empty reasons without leaking the token.
    sent_messages: list[str] = []

    def always_closed_handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getFile":
            raise anyio.ClosedResourceError()
        if method == "sendMessage":
            payload = json.loads(request.content.decode("utf-8"))
            sent_messages.append(payload["text"])
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 11}})
        return httpx.Response(200, json={"ok": True, "result": True})

    fail_client = httpx.AsyncClient(transport=httpx.MockTransport(always_closed_handler))
    bot_fail = TelegramBot(settings, service, agy_runner=runner, client=fail_client)
    bot_fail._media_retry_sleep = fake_sleep
    try:
        with caplog.at_level(logging.WARNING, logger="app.telegram_bot"):
            await bot_fail._handle_assistant_turn(
                chat_id=777001,
                user_msg_id=9102,
                text="",
                message={"photo": [{"file_id": "always_closed", "width": 100, "height": 100}]},
            )
            assert sent_messages
            assert "ClosedResourceError" in sent_messages[-1]
            assert "<code></code>" not in sent_messages[-1]
            assert secret_token not in sent_messages[-1]

            async def raise_bare_closed(*_args: Any, **_kwargs: Any) -> Path | None:
                raise anyio.ClosedResourceError(f"stream closed for {secret_token}")

            monkeypatch.setattr(bot_fail, "_download_telegram_media", raise_bare_closed)
            await bot_fail._handle_assistant_turn(
                chat_id=777001,
                user_msg_id=9103,
                text="",
                message={"photo": [{"file_id": "bare_closed", "width": 100, "height": 100}]},
            )
            assert "ClosedResourceError: stream closed for &lt;redacted&gt;" in sent_messages[-1]
            assert "<code></code>" not in sent_messages[-1]
            assert secret_token not in sent_messages[-1]
    finally:
        await bot_fail._coalescer.shutdown()
        await fail_client.aclose()

    assert (
        "Failed to download Telegram media for msg 9102: Telegram getFile failed: ClosedResourceError"
        in caplog.text
    )
    assert (
        "Failed to download Telegram media for msg 9103: ClosedResourceError: stream closed for <redacted>"
        in caplog.text
    )


async def test_telegram_send_message_retries_transient_and_closed_resource_errors(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    workspace = tmp_path / "agy_workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        agy_workspace=workspace,
        agy_user="",
        telegram_bot_token="123456:FAKE_TOKEN",
        allowed_telegram_user_ids="777001",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=FakeTgScraper(data_dir),
        enricher=AgyEnricher(settings),
    )

    attempts = 0
    seen_parse_modes: list[str | None] = []
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        payload = json.loads(request.content.decode("utf-8"))
        seen_parse_modes.append(payload.get("parse_mode"))
        if attempts == 1:
            raise httpx.ConnectError("connect reset")
        if attempts == 2:
            raise anyio.ClosedResourceError()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 4321}})

    ext_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bot = TelegramBot(settings, service, client=ext_client)
    bot._send_retry_sleep = fake_sleep
    try:
        # 1. HTML send retries ConnectError & ClosedResourceError and keeps parse_mode="HTML"
        msg_id = await bot.send_message(777001, "<b>hello</b>", parse_mode="HTML")
        assert msg_id == 4321
        assert attempts == 3
        assert seen_parse_modes == ["HTML", "HTML", "HTML"]
        assert sleep_calls == [0.5, 1.0]
        assert not ext_client.is_closed
        assert bot._client is ext_client

        # 2. Exhausting ClosedResourceError stops after max_attempts without plain-text fallback
        fail_attempts = 0

        def always_closed(request: httpx.Request) -> httpx.Response:
            nonlocal fail_attempts
            fail_attempts += 1
            raise anyio.ClosedResourceError()

        fail_ext = httpx.AsyncClient(transport=httpx.MockTransport(always_closed))
        bot_fail = TelegramBot(settings, service, client=fail_ext)
        bot_fail._send_retry_sleep = fake_sleep
        try:
            res = await bot_fail.send_message(777001, "<b>fail</b>", parse_mode="HTML")
            assert res is None
            assert fail_attempts == bot_fail._send_message_max_attempts
            assert not fail_ext.is_closed
            assert bot_fail._client is fail_ext
        finally:
            await fail_ext.aclose()

        # 3. parse_mode=None also retries ClosedResourceError and recovers
        attempts = 0
        seen_parse_modes.clear()
        sleep_calls.clear()
        msg_id_plain = await bot.send_message(777001, "plain", parse_mode=None)
        assert msg_id_plain == 4321
        assert attempts == 3
        assert seen_parse_modes == [None, None, None]
    finally:
        await ext_client.aclose()
