from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.agy_runner import AgyRunner
from app.backends.null import DisabledChatBackend
from app.briefing_service import DAILY_BRIEFING_JOB_NAME, DailyBriefingService
from app.briefings import (
    BriefingStore,
    build_safe_teaser,
    paginate_briefing_for_channel,
    shanghai_today_str,
)
from app.channels.base import ChannelCapabilities, InboundMessage
from app.channels.qq.channel import QQChannel
from app.channels.qq.sender import QQMessageSender
from app.channels.registry import ChannelRegistry
from app.channels.router import AssistantRouter
from app.config import Settings
from app.main import create_app
from app.scheduler import ProactiveScheduler

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_briefing_store_persistence_idempotency_and_search(tmp_path: Path) -> None:
    store = BriefingStore(tmp_path / "assistant.sqlite3", tmp_path / "briefings")
    store.init_db()

    body = (
        "# 每日晨间简报｜2026-12-02\n\n"
        "## 一、AI 与科技前沿\n"
        "新一代推理引擎大幅提升了 KV Cache（键值缓存：保存注意力中间结果以避免重复计算）利用率。\n\n"
        "## 四、每日知识：背压（Backpressure）\n"
        "背压用于保护下游系统不被上游突发流量压垮。\n"
    )
    saved, created = store.save_briefing(
        date="2026-12-02",
        title="每日晨间简报｜2026-12-02",
        teaser="☀️ 今日简报要点：KV Cache 进展 + 背压机制。",
        body_markdown=body,
        knowledge_topic="背压（Backpressure）",
        topics=["AI", "系统架构"],
        model="gemini-4-neon-medium",
    )
    assert created is True
    assert saved.date == "2026-12-02"
    assert saved.knowledge_topic == "背压（Backpressure）"
    assert saved.topics == ["AI", "系统架构"]
    assert "/brief" in saved.teaser
    assert len(saved.teaser) <= 1200

    md_file = tmp_path / "briefings" / "2026-12-02.md"
    assert md_file.is_file()
    md_text = md_file.read_text(encoding="utf-8")
    assert "knowledge_topic: 背压（Backpressure）" in md_text
    assert "KV Cache" in md_text

    # Strict once-per-day idempotency: second save without overwrite=True keeps original intact.
    existing, created_again = store.save_briefing(
        date="2026-12-02",
        title="试图覆盖的标题",
        teaser="试图覆盖的导读",
        body_markdown="试图覆盖的正文",
        knowledge_topic="另一个主题",
    )
    assert created_again is False
    assert existing.title == "每日晨间简报｜2026-12-02"
    assert existing.knowledge_topic == "背压（Backpressure）"

    # Second day + adjacent date navigation + search
    store.save_briefing(
        date="2026-12-01",
        title="每日晨间简报｜2026-12-01",
        teaser="昨日导读",
        body_markdown="## 一、AI 与科技前沿\n昨日测试正文内容。",
        knowledge_topic="一致性哈希",
        topics=["分布式"],
    )
    assert store.count_briefings() == 2
    assert store.get_adjacent_dates("2026-12-02") == ("2026-12-01", None)
    assert store.get_adjacent_dates("2026-12-01") == (None, "2026-12-02")

    hits = store.list_briefings(query="背压")
    assert [item.date for item in hits] == ["2026-12-02"]

    with pytest.raises(ValueError):
        store.get_briefing("../etc/passwd")


def test_teaser_cap_and_qq_passive_pagination() -> None:
    huge = "这是一段很长的导读内容。" * 200
    teaser = build_safe_teaser(huge, date="2026-12-02", title="每日晨间简报｜2026-12-02")
    assert len(teaser) <= 1200
    assert "/brief" in teaser

    # Build a ~9,500 char body that spans 2 pages under QQ's 4-chunk x 1800-char passive limit.
    paragraph = (
        "## 章节示例\n详情请参考 https://example.com/spec ，这是一段包含 **加粗** 文本的深度工程分析。"
        + "技术细节与行业影响说明。" * 28
    )
    huge_body = "\n\n".join(f"{paragraph} 第{i}段。" for i in range(1, 22))

    page1, p1, total = paginate_briefing_for_channel(
        huge_body,
        date="2026-12-02",
        title="每日晨间简报｜2026-12-02",
        max_chunk_len=1800,
        max_chunks_per_page=4,
        allow_plain_urls=False,
        supports_markdown=False,
        page=1,
    )
    assert total >= 2
    assert p1 == 1
    assert 1 <= len(page1) <= 4
    assert all(len(c) <= 1800 for c in page1)
    assert "example[.]com/spec" in "\n".join(page1)
    assert "https://example.com/spec" not in "\n".join(page1)
    assert "**加粗**" not in "\n".join(page1)
    assert "/brief 2026-12-02 p2" in page1[-1]

    page2, p2, _ = paginate_briefing_for_channel(
        huge_body,
        date="2026-12-02",
        title="每日晨间简报｜2026-12-02",
        max_chunk_len=1800,
        max_chunks_per_page=4,
        allow_plain_urls=False,
        supports_markdown=False,
        page=2,
    )
    assert p2 == 2
    assert 1 <= len(page2) <= 4
    assert all(len(c) <= 1800 for c in page2)


def test_briefing_mcp_router_crud_and_auth(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        mcp_bearer_token="secret-briefing-token",
        agy_user="",
    )
    app = create_app(settings=settings)
    client = TestClient(app)

    # Unauthorized without Bearer token
    unauth = client.post("/mcp/briefings", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert unauth.status_code == 401

    headers = {"Authorization": "Bearer secret-briefing-token"}

    # tools/list exposes all 3 briefing tools
    resp = client.post(
        "/mcp/briefings",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp.status_code == 200
    tool_names = {t["name"] for t in resp.json()["result"]["tools"]}
    assert tool_names == {"list_recent_briefings", "get_daily_briefing", "save_daily_briefing"}

    # save_daily_briefing persists cleanly
    save_resp = client.post(
        "/mcp/briefings",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "save_daily_briefing",
                "arguments": {
                    "date": "2026-12-02",
                    "title": "每日晨间简报｜2026-12-02",
                    "teaser": "☀️ 今日导读：AI 推理优化与 Rust 新版发布。",
                    "body_markdown": "## 一、AI 与科技前沿\n完整简报正文内容。",
                    "knowledge_topic": "Raft 共识算法",
                    "topics": ["AI", "Rust"],
                },
            },
        },
    )
    assert save_resp.status_code == 200
    payload = json.loads(save_resp.json()["result"]["content"][0]["text"])
    assert payload["created"] is True
    assert payload["already_exists"] is False

    # Re-saving same date does NOT overwrite
    dup_resp = client.post(
        "/mcp/briefings",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "save_daily_briefing",
                "arguments": {
                    "date": "2026-12-02",
                    "title": "新标题",
                    "teaser": "新导读",
                    "body_markdown": "新正文",
                },
            },
        },
    )
    dup_payload = json.loads(dup_resp.json()["result"]["content"][0]["text"])
    assert dup_payload["created"] is False
    assert dup_payload["already_exists"] is True
    assert dup_payload["briefing"]["title"] == "每日晨间简报｜2026-12-02"

    # list_recent_briefings & get_daily_briefing
    list_resp = client.post(
        "/mcp/briefings",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_recent_briefings", "arguments": {"limit": 14}},
        },
    )
    list_payload = json.loads(list_resp.json()["result"]["content"][0]["text"])
    assert list_payload["count"] == 1
    assert list_payload["briefings"][0]["knowledge_topic"] == "Raft 共识算法"

    get_resp = client.post(
        "/mcp/briefings",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "get_daily_briefing", "arguments": {"date": "2026-12-02"}},
        },
    )
    get_payload = json.loads(get_resp.json()["result"]["content"][0]["text"])
    assert "完整简报正文内容" in get_payload["briefing"]["body_markdown"]


async def test_scheduler_daily_briefing_seeding_idempotency_fallback_and_retry(
    tmp_path: Path,
) -> None:
    # 1. Opt-in seeding prefers QQ C2C over Telegram and uses chat model
    settings = Settings(
        data_dir=tmp_path / "data",
        allowed_qq_user_openids="qq-openid-1",
        allowed_telegram_user_ids="777001",
        agy_user="",
        agy_chat_model="gemini-4-neon-medium",
        daily_briefing_enabled=True,
        daily_briefing_time="06:00",
        daily_briefing_timeout_seconds=600,
        daily_briefing_retry_delay_seconds=0,
    )
    store = BriefingStore(settings.assistant_db_path, settings.briefings_dir)
    store.init_db()

    captured_cmds: list[list[str]] = []
    mode = {"behavior": "mcp_save"}
    target_utc = datetime(2026, 12, 2, 22, 0, 0, tzinfo=UTC)  # 2026-12-03 06:00+08:00
    target_date = shanghai_today_str(target_utc)

    async def fake_stream(*, cmd: list[str], prompt: str, model: str, **_: Any):
        captured_cmds.append(cmd)
        if mode["behavior"] == "mcp_save":
            store.save_briefing(
                date=target_date,
                title=f"每日晨间简报｜{target_date}",
                teaser=f"☀️ {target_date} 精简导读（MCP 落盘）。",
                body_markdown="## 一、AI 与科技前沿\n" + "深度内容。" * 100,
                knowledge_topic="零拷贝（Zero-Copy）",
                model=model,
            )
            resp = f"☀️ {target_date} 精简导读（单条消息）。\n回复 /brief 查看完整版。"
            status = "SUCCESS"
        elif mode["behavior"] == "forgot_mcp":
            resp = "## 一、AI 与科技前沿\n" + "模型忘了调 MCP 但写了很长一段深度正文内容。" * 80
            status = "SUCCESS"
        else:
            mode["behavior"] = "mcp_save"  # Succeed on automatic retry
            resp = ""
            status = "ERROR"
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "status": status,
                    "response": resp,
                    "error": None if status == "SUCCESS" else "transient network failure",
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=fake_stream)
    runner.init_db()
    briefing_service = DailyBriefingService(settings, store, runner)

    delivered: list[tuple[str, str]] = []

    async def notify(session_key: str, text: str) -> None:
        delivered.append((session_key, text))

    scheduler = ProactiveScheduler(
        settings,
        runner,
        notify_session_callback=notify,
        briefing_service=briefing_service,
    )
    scheduler.init_db()
    seeded = scheduler.seed_default_jobs()
    by_name = {j.name: j for j in seeded}
    assert DAILY_BRIEFING_JOB_NAME in by_name
    brief_job = by_name[DAILY_BRIEFING_JOB_NAME]
    assert brief_job.target_session_key == "qq:c2c:qq-openid-1"
    assert brief_job.schedule_expr == "06:00"
    assert brief_job.model == "gemini-4-neon-medium"

    # 2. Happy path: MCP save + single <=1200 char teaser + 600s CLI timeout
    await scheduler._execute_job(brief_job, advance_schedule=False, now_utc=target_utc)
    assert len(delivered) == 1
    assert delivered[0][0] == "qq:c2c:qq-openid-1"
    assert len(delivered[0][1]) <= 1200
    assert "--print-timeout" in captured_cmds[-1]
    timeout_idx = captured_cmds[-1].index("--print-timeout")
    assert captured_cmds[-1][timeout_idx + 1] == "600s"

    # 3. Q16A strict once-per-day idempotency: running 06:00 again when today already exists skips!
    calls_before = len(captured_cmds)
    await scheduler._execute_job(brief_job, advance_schedule=False, now_utc=target_utc)
    assert len(captured_cmds) == calls_before
    assert len(delivered) == 1

    # 4. Safeguard path: model forgets MCP -> host persists full body & sends <=1200 char teaser
    next_day_utc = datetime(2026, 12, 3, 22, 0, 0, tzinfo=UTC)  # 2026-12-04 06:00+08:00
    next_date = shanghai_today_str(next_day_utc)
    mode["behavior"] = "forgot_mcp"
    await scheduler._execute_job(brief_job, advance_schedule=False, now_utc=next_day_utc)
    assert store.has_briefing(next_date)
    assert len(delivered) == 2
    assert len(delivered[1][1]) <= 1200
    assert "/brief" in delivered[1][1]

    # 5. Failure + 1 automatic retry when scheduled run fails
    retry_day_utc = datetime(2026, 12, 4, 22, 0, 0, tzinfo=UTC)  # 2026-12-05 06:00+08:00
    retry_date = shanghai_today_str(retry_day_utc)
    mode["behavior"] = "fail_once"
    # Note: retry runs against current Shanghai date via `_retry()`; seed date check with real today
    # by testing retry scheduling directly on today's UTC time.
    today_str = shanghai_today_str()
    assert not store.has_briefing(today_str)
    target_date = today_str
    await scheduler._execute_job(brief_job, advance_schedule=True)
    # Wait for the 0s retry task to complete
    if scheduler._retry_tasks:
        await asyncio.gather(*list(scheduler._retry_tasks))
    assert store.has_briefing(today_str)
    assert len(delivered) == 3
    assert not store.has_briefing(retry_date)


async def test_qq_brief_command_read_paginate_list_and_now(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        qq_bot_app_id="app-1",
        qq_bot_app_secret="secret-1",
        allowed_qq_user_openids="user-openid-1",
        qq_allow_outbound_urls=False,
        qq_enable_markdown=False,
        agy_user="",
    )
    store = BriefingStore(settings.assistant_db_path, settings.briefings_dir)
    store.init_db()

    today = shanghai_today_str()
    gen_gate = asyncio.Event()

    async def fake_stream(*, prompt: str, model: str, **_: Any):
        await gen_gate.wait()
        store.save_briefing(
            date=today,
            title=f"每日晨间简报｜{today}",
            teaser=f"☀️ {today} 导读：今日技术动态。\n回复 /brief 查看全文。",
            body_markdown=(
                "## 一、AI 与科技前沿\n"
                + ("深度分析 https://news.example.com/item1 与 **加粗** 关键术语解释。" * 80)
            ),
            knowledge_topic="布隆过滤器",
            model=model,
        )
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": f"☀️ {today} 导读：今日技术动态。\n回复 /brief 查看全文。",
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=fake_stream)
    runner.init_db()
    briefing_service = DailyBriefingService(settings, store, runner)

    registry = ChannelRegistry()
    router = AssistantRouter(
        settings=settings,
        channel_registry=registry,
        agy_runner=runner,
        briefing_store=store,
        briefing_service=briefing_service,
    )

    mock_sender = AsyncMock(spec=QQMessageSender)
    mock_sender.send_c2c_message.return_value = "qq-reply-id"
    qq_channel = QQChannel(settings=settings, router=router, sender=mock_sender)
    registry.register(qq_channel)

    def make_msg(text: str, msg_id: str) -> InboundMessage:
        return InboundMessage(
            channel="qq",
            session_key="qq:c2c:user-openid-1",
            sender_id="user-openid-1",
            chat_id="user-openid-1",
            chat_type="private",
            text=text,
            message_id=msg_id,
        )

    # 1. `/brief` before today's edition exists
    await router.handle_message(make_msg("/brief", "m-empty"))
    assert "尚未生成" in mock_sender.send_c2c_message.call_args_list[-1].args[1]

    # 2. `/brief now` sends instant ack & runs in background, rejecting duplicate concurrent trigger
    await router.handle_message(make_msg("/brief now", "m-now-1"))
    ack_call = mock_sender.send_c2c_message.call_args_list[-1]
    assert "正在联网检索" in ack_call.args[1]
    assert ack_call.kwargs["msg_id"] == "m-now-1"

    await asyncio.sleep(0)  # Let background task acquire lock and mark date active
    await router.handle_message(make_msg("/brief now", "m-now-dup"))
    assert "正在生成中" in mock_sender.send_c2c_message.call_args_list[-1].args[1]

    # Release generation and verify passive follow-up uses the SAME original msg_id!
    gen_gate.set()
    await router.wait_for_background_tasks()
    follow_up_call = mock_sender.send_c2c_message.call_args_list[-1]
    assert "今日技术动态" in follow_up_call.args[1]
    assert follow_up_call.kwargs["msg_id"] == "m-now-1"

    # 3. `/brief now` again today does NOT overwrite or re-invoke agy (Q16A)
    mock_sender.send_c2c_message.reset_mock()
    await router.handle_message(make_msg("/brief now", "m-now-again"))
    assert mock_sender.send_c2c_message.await_count == 1
    assert "每天仅保留一篇" in mock_sender.send_c2c_message.call_args.args[1]

    # 4. `/brief` returns full text passively (<= 4 chunks, every chunk bound to m-read)
    mock_sender.send_c2c_message.reset_mock()
    await router.handle_message(make_msg("/brief", "m-read"))
    assert 1 <= mock_sender.send_c2c_message.await_count <= 4
    for call in mock_sender.send_c2c_message.call_args_list:
        assert call.kwargs["msg_id"] == "m-read"
        assert len(call.args[1]) <= 1800
        assert "https://news.example.com" not in call.args[1]

    # 5. `/brief list` lists archived editions
    mock_sender.send_c2c_message.reset_mock()
    await router.handle_message(make_msg("/brief list", "m-list"))
    list_text = mock_sender.send_c2c_message.call_args.args[1]
    assert today in list_text
    assert "布隆过滤器" in list_text

    # 6. Disabled backend refuses `/brief now` cleanly
    disabled_router = AssistantRouter(
        settings=settings,
        channel_registry=registry,
        agy_runner=DisabledChatBackend(settings),
        briefing_store=BriefingStore(tmp_path / "empty.sqlite3", tmp_path / "empty_briefings"),
        briefing_service=DailyBriefingService(
            settings,
            BriefingStore(tmp_path / "empty.sqlite3", tmp_path / "empty_briefings"),
            DisabledChatBackend(settings),
        ),
    )
    mock_sender.send_c2c_message.reset_mock()
    await disabled_router.handle_message(make_msg("/brief now", "m-disabled"))
    assert "AI_BACKEND=none" in mock_sender.send_c2c_message.call_args.args[1]


def test_web_ui_briefings_archive_and_auth(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        web_password="strong-test-password",
        session_secret="test-session-secret",
        agy_user="",
    )
    app = create_app(settings=settings)
    app.state.briefing_store.save_briefing(
        date="2026-12-01",
        title="每日晨间简报｜2026-12-01",
        teaser="第一期导读",
        body_markdown="## 一、AI 与科技前沿\n昨日亮点。\n\n## 四、每日知识：幂等性\n幂等性定义。",
        knowledge_topic="幂等性",
        topics=["工程实践"],
        model="gemini-4-neon-medium",
    )
    app.state.briefing_store.save_briefing(
        date="2026-12-02",
        title="每日晨间简报｜2026-12-02",
        teaser="第二期导读",
        body_markdown=(
            "## 一、AI 与科技前沿\nHBM（高带宽内存）最新进展。\n\n"
            "## 四、每日知识：背压\n背压用于流控。"
        ),
        knowledge_topic="背压",
        topics=["AI", "硬件"],
        model="gemini-4-neon-medium",
    )

    client = TestClient(app)

    # Unauthenticated access redirects to login
    assert client.get("/briefings", follow_redirects=False).status_code == 303
    assert client.get("/briefings/2026-12-02", follow_redirects=False).status_code == 303

    # Log in via existing Web password auth
    login_resp = client.post(
        "/login",
        data={"password": "strong-test-password", "next": "/briefings"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303

    # Archive index + search
    index_resp = client.get("/briefings")
    assert index_resp.status_code == 200
    assert "每日晨间简报｜2026-12-02" in index_resp.text
    assert "每日晨间简报｜2026-12-01" in index_resp.text
    assert "☀️ 每日简报" in index_resp.text

    search_resp = client.get("/briefings?q=HBM")
    assert search_resp.status_code == 200
    assert "2026-12-02" in search_resp.text
    assert "每日晨间简报｜2026-12-01" not in search_resp.text

    # Reading page renders TOC, body, and prev-edition link
    detail_resp = client.get("/briefings/2026-12-02")
    assert detail_resp.status_code == 200
    assert "HBM（高带宽内存）最新进展" in detail_resp.text
    assert 'id="sec-1"' in detail_resp.text
    assert "/briefings/2026-12-01" in detail_resp.text

    # Invalid / missing dates
    assert client.get("/briefings/not-a-date").status_code == 400
    assert client.get("/briefings/2026-12-25").status_code == 404


def test_daily_briefing_workspace_templates_and_env_example() -> None:
    skill_path = (
        REPO_ROOT / "workspace_template" / ".agents" / "skills" / "daily-briefing" / "SKILL.md"
    )
    assert skill_path.is_file()
    skill_text = skill_path.read_text(encoding="utf-8")
    assert "list_recent_briefings" in skill_text
    assert "save_daily_briefing" in skill_text
    assert "随文术语解释" in skill_text
    assert "1,200" in skill_text

    mcp_tmpl = json.loads(
        (REPO_ROOT / "workspace_template" / ".agents" / "mcp_config.json.template").read_text(
            encoding="utf-8"
        )
    )
    assert "daily-briefing" in mcp_tmpl["mcpServers"]
    assert mcp_tmpl["mcpServers"]["daily-briefing"]["url"].endswith("/mcp/briefings")

    ws_settings = json.loads(
        (REPO_ROOT / "workspace_template" / "settings.json").read_text(encoding="utf-8")
    )
    assert "mcp(daily-briefing/*)" in ws_settings["permissions"]["allow"]

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DAILY_BRIEFING_ENABLED=false" in env_example
    assert "DAILY_BRIEFING_TIME=06:00" in env_example
    assert "DAILY_BRIEFING_TIMEOUT_SECONDS=600" in env_example


def test_qq_sender_default_seq_ttl_covers_briefing_window() -> None:
    assert QQMessageSender.__init__.__kwdefaults__ is not None
    assert QQMessageSender.__init__.__kwdefaults__["seq_ttl_seconds"] >= 600.0
    assert ChannelCapabilities().max_message_len >= 1800
