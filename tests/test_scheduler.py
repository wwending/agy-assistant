from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agy_runner import AgyRunner
from app.config import Settings
from app.enricher import AgyEnricher
from app.main import create_app
from app.scheduler import (
    SHANGHAI_TZ,
    ProactiveScheduler,
    compute_next_run,
    should_suppress_proactive_output,
)
from app.scheduler_mcp import create_scheduler_mcp_router
from app.scraper import ArticleScraper
from app.service import ArticleService
from app.storage import ArticleStorage


def test_compute_next_run_asia_shanghai_once_and_cron_formats() -> None:
    # Reference: 2026-11-26 20:00:00+08:00 (Thursday) == 2026-11-26 12:00:00+00:00
    now_utc = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)

    # 1. `once` with explicit +08:00 offset
    once_utc = compute_next_run("once", "2026-11-27T08:30:00+08:00", now_utc=now_utc)
    assert once_utc == "2026-11-27T00:30:00+00:00"

    # 2. `once` naive timestamp -> interpreted in Asia/Shanghai (UTC+8)
    once_naive = compute_next_run("once", "2026-11-27 09:00:00", now_utc=now_utc)
    assert once_naive == "2026-11-27T01:00:00+00:00"

    # 3. Daily `HH:MM`: later same evening in Shanghai (23:45+08:00 -> 15:45 UTC)
    same_day = compute_next_run("cron", "23:45", now_utc=now_utc)
    assert same_day == "2026-11-26T15:45:00+00:00"

    # 4. Daily `HH:MM`: earlier time today (08:30+08:00 already passed at 20:00) -> tomorrow 08:30+08:00
    next_day = compute_next_run("cron", "08:30", now_utc=now_utc)
    assert next_day == "2026-11-27T00:30:00+00:00"

    # 5. Weekly `mon,wed,fri HH:MM`: Thursday 20:00 -> Friday (2026-11-27) 09:00+08:00
    weekly = compute_next_run("cron", "mon,wed,fri 09:00", now_utc=now_utc)
    assert weekly == "2026-11-27T01:00:00+00:00"

    # 6. Standard 5-field cron `30 8 * * *` (evaluated in Asia/Shanghai)
    five_field = compute_next_run("cron", "30 8 * * *", now_utc=now_utc)
    assert five_field == "2026-11-27T00:30:00+00:00"

    # 7. Standard 5-field cron crossing UTC day boundary: 00:30 Shanghai = 16:30 UTC same calendar day!
    midnight_shanghai = compute_next_run("cron", "30 0 * * *", now_utc=now_utc)
    assert midnight_shanghai == "2026-11-26T16:30:00+00:00"


def test_should_suppress_proactive_output_variants() -> None:
    assert should_suppress_proactive_output("") is True
    assert should_suppress_proactive_output("   \n  ") is True
    assert should_suppress_proactive_output("HEARTBEAT_OK") is True
    assert should_suppress_proactive_output("`HEARTBEAT_OK`") is True
    assert should_suppress_proactive_output("heartbeat_ok.") is True
    assert should_suppress_proactive_output("早安！今天有两个提醒需要关注。") is False


async def test_scheduler_persistence_due_execution_heartbeat_suppression_and_delivery(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        allowed_telegram_user_ids="777001",
        agy_user="",
        agy_routine_model="gemini-4-hydrogen-xhigh",
        morning_brief_time="08:30",
        nightly_memory_time="23:45",
    )

    runner_calls: list[dict[str, Any]] = []

    async def fake_stream_runner(*, prompt: str, model: str, conversation_id: str | None, **_: Any):
        runner_calls.append({"prompt": prompt, "model": model, "conversation_id": conversation_id})
        if "静默检查" in prompt:
            resp = "HEARTBEAT_OK"
        else:
            resp = f"提醒触发：{prompt}"
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "ephemeral-job-conv",
                    "status": "SUCCESS",
                    "response": resp,
                    "usage": {"input_tokens": 120},
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=fake_stream_runner)
    runner.init_db()
    # Give chat 777001 an active interactive session to verify proactive jobs NEVER pollute it!
    runner.set_model(777001, "gemini-4-neon-medium")
    await runner.run_turn(777001, "主会话内容")
    main_conv_before = runner.get_session(777001).conversation_id
    runner_calls.clear()

    delivered: list[tuple[int, str]] = []

    async def notify(chat_id: int, text: str) -> None:
        delivered.append((chat_id, text))

    scheduler = ProactiveScheduler(settings, runner, notify_callback=notify)
    scheduler.init_db()

    # Seed default jobs idempotently
    seeded = scheduler.seed_default_jobs()
    assert {j.name for j in seeded} == {"morning-brief", "nightly-memory-distill"}
    assert scheduler.seed_default_jobs() == []  # idempotent on re-run

    # Add a due `once` job (actionable delivery) and a due `once` job (HEARTBEAT_OK suppressed)
    past_shanghai = (datetime.now(SHANGHAI_TZ) - timedelta(minutes=5)).isoformat(timespec="seconds")
    due_deliver = scheduler.add_once_job(
        chat_id=777001,
        name="stretch-reminder",
        run_at_iso=past_shanghai,
        prompt="起身拉伸十分钟",
    )
    due_silent = scheduler.add_once_job(
        chat_id=777001,
        name="silent-check",
        run_at_iso=past_shanghai,
        prompt="静默检查系统状态",
    )
    # Add a future cron job (should NOT run yet)
    cron_job = scheduler.add_cron_job(
        chat_id=777001,
        name="weekly-review",
        cron_expr="mon,wed,fri 20:00",
        prompt="每周复盘",
    )

    # Verify SQLite persistence across a brand new scheduler instance
    scheduler2 = ProactiveScheduler(settings, runner, notify_callback=notify)
    persisted_names = {j.name for j in scheduler2.list_jobs()}
    assert {
        "morning-brief",
        "nightly-memory-distill",
        "stretch-reminder",
        "silent-check",
        "weekly-review",
    } <= persisted_names

    # Run due jobs now
    executed_ids = await scheduler2.run_due_jobs()
    assert set(executed_ids) == {due_deliver.id, due_silent.id}

    # Actionable job delivered; HEARTBEAT_OK job strictly suppressed!
    assert delivered == [(777001, "提醒触发：起身拉伸十分钟")]

    # Both once jobs are now disabled with next_run_at=None and last_run_at populated
    reloaded_deliver = scheduler2.get_job(due_deliver.id)
    assert reloaded_deliver is not None
    assert reloaded_deliver.enabled is False
    assert reloaded_deliver.next_run_at is None
    assert reloaded_deliver.last_run_at is not None

    # Proactive jobs ran statelessly and used routine model without polluting main chat session!
    assert all(c["conversation_id"] is None for c in runner_calls)
    assert all(c["model"] == "gemini-4-hydrogen-xhigh" for c in runner_calls)
    assert runner.get_session(777001).conversation_id == main_conv_before

    # Toggle and delete operations
    toggled = scheduler2.toggle_job(cron_job.id)
    assert toggled is not None and toggled.enabled is False
    toggled_back = scheduler2.toggle_job(cron_job.id)
    assert (
        toggled_back is not None
        and toggled_back.enabled is True
        and toggled_back.next_run_at is not None
    )
    assert scheduler2.delete_job(cron_job.id) is True
    assert scheduler2.delete_job(cron_job.id) is False


def _build_scheduler_mcp_client(tmp_path: Path) -> tuple[TestClient, ProactiveScheduler]:
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        public_base_url="https://kb.example.com",
        web_password="secret-password",
        session_secret="secret-session-key",
        mcp_bearer_token="scheduler-mcp-secret-token",
        telegram_bot_token="",
        allowed_telegram_user_ids="777001",
        agy_user="",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    runner = AgyRunner(settings, stream_runner=lambda **_: [])
    runner.init_db()
    scheduler = ProactiveScheduler(settings=settings, runner=runner)
    scheduler.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=ArticleScraper(data_dir),
        enricher=AgyEnricher(settings, runner=lambda p: {}),
    )
    app = create_app(
        settings=settings,
        service=service,
        agy_runner=runner,
        scheduler=scheduler,
    )
    return TestClient(app), scheduler


def _headers(token: str = "scheduler-mcp-secret-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_scheduler_mcp_unauthorized_returns_401_strictly_without_www_authenticate(
    tmp_path: Path,
) -> None:
    client, _ = _build_scheduler_mcp_client(tmp_path)

    cases = [
        ("POST", "/mcp/scheduler", {}),
        ("POST", "/mcp/scheduler", {"Authorization": "Bearer wrong-token"}),
        ("POST", "/mcp/scheduler", {"Authorization": "Basic dXNlcjpwYXNz"}),
        ("GET", "/mcp/scheduler", {}),
        ("DELETE", "/mcp/scheduler", {}),
    ]
    for method, path, headers in cases:
        resp = client.request(
            method,
            path,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"} if method == "POST" else None,
        )
        assert resp.status_code == 401
        assert resp.json() == {"error": "unauthorized"}
        # CRITICAL ADR-0003/0004 invariant: NEVER emit WWW-Authenticate on MCP 401 responses
        header_names_lower = {k.lower() for k in resp.headers.keys()}
        assert "www-authenticate" not in header_names_lower


def test_scheduler_mcp_protocol_and_all_four_tools(tmp_path: Path) -> None:
    client, scheduler = _build_scheduler_mcp_client(tmp_path)

    # 1. initialize
    init_resp = client.post(
        "/mcp/scheduler",
        headers=_headers(),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "pytest"}},
        },
    )
    assert init_resp.status_code == 200
    assert init_resp.headers.get("mcp-protocol-version") == "2025-03-26"
    init_body = init_resp.json()["result"]
    assert init_body["protocolVersion"] == "2025-03-26"
    assert init_body["serverInfo"]["name"] == "agy-scheduler"

    # notifications/initialized -> 202, GET -> 405, DELETE -> 200
    assert (
        client.post(
            "/mcp/scheduler",
            headers=_headers(),
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        ).status_code
        == 202
    )
    assert client.get("/mcp/scheduler", headers=_headers()).status_code == 405
    assert client.delete("/mcp/scheduler", headers=_headers()).status_code == 200

    # 2. tools/list -> exact 4 tools
    list_resp = client.post(
        "/mcp/scheduler",
        headers=_headers(),
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert list_resp.status_code == 200
    tools = list_resp.json()["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "list_scheduled_jobs",
        "create_reminder",
        "create_recurring_job",
        "delete_scheduled_job",
    ]

    def call_tool(
        req_id: int, name: str, arguments: dict[str, Any]
    ) -> tuple[bool, dict[str, Any] | str]:
        resp = client.post(
            "/mcp/scheduler",
            headers=_headers(),
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert resp.status_code == 200
        body = resp.json()["result"]
        raw_text = body["content"][0]["text"]
        if body["isError"]:
            return True, raw_text
        return False, json.loads(raw_text)

    # Tool 1: create_reminder via delay_minutes
    is_err, rem1 = call_tool(
        3,
        "create_reminder",
        {"name": "喝水提醒", "prompt": "提醒用户站起来喝杯温水", "delay_minutes": 45},
    )
    assert is_err is False
    assert isinstance(rem1, dict)
    assert rem1["job"]["job_type"] == "once"
    assert rem1["job"]["chat_id"] == 777001
    assert rem1["job"]["next_run_shanghai"].endswith("+08:00")
    rem1_id = rem1["job"]["id"]

    # Tool 1b: create_reminder via explicit Asia/Shanghai run_at
    is_err, rem2 = call_tool(
        4,
        "create_reminder",
        {
            "name": "明早会议",
            "prompt": "准备 10 点技术评审",
            "run_at": "2026-11-28T09:30:00+08:00",
        },
    )
    assert is_err is False
    assert isinstance(rem2, dict)
    assert rem2["job"]["next_run_at"] == "2026-11-28T01:30:00+00:00"

    # Tool 2: create_recurring_job
    is_err, rec = call_tool(
        5,
        "create_recurring_job",
        {
            "name": "周一三五晚间复盘",
            "schedule": "mon,wed,fri 21:00",
            "prompt": "回顾今天学习与项目进展",
            "model": "hydrogen",
        },
    )
    assert is_err is False
    assert isinstance(rec, dict)
    assert rec["job"]["job_type"] == "cron"
    assert rec["job"]["model"] == "gemini-4-hydrogen-xhigh"
    rec_id = rec["job"]["id"]

    # Tool 3: list_scheduled_jobs
    is_err, listed = call_tool(6, "list_scheduled_jobs", {})
    assert is_err is False
    assert isinstance(listed, dict)
    assert listed["count"] == 3
    ids = {j["id"] for j in listed["jobs"]}
    assert {rem1_id, rem2["job"]["id"], rec_id} == ids

    # Tool 4: delete_scheduled_job
    is_err, deleted = call_tool(7, "delete_scheduled_job", {"job_id": rem1_id})
    assert is_err is False
    assert isinstance(deleted, dict)
    assert deleted == {"deleted": True, "job_id": rem1_id}
    assert scheduler.get_job(rem1_id) is None

    # Deleting missing job returns MCP tool error cleanly
    is_err, err_text = call_tool(8, "delete_scheduled_job", {"job_id": "job_nonexistent"})
    assert is_err is True
    assert "not found" in str(err_text).lower()


async def test_multi_target_migration_seeding_execution_and_mcp(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "assistant.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE proactive_jobs (
                id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL DEFAULT 0,
                target_session_key TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                job_type TEXT NOT NULL,
                schedule_expr TEXT NOT NULL,
                prompt TEXT NOT NULL,
                model TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run_at TEXT,
                last_run_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO proactive_jobs
            (id, chat_id, target_session_key, name, job_type, schedule_expr, prompt, model, enabled, next_run_at, last_run_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "job_legacy_morning",
                777001,
                "telegram:777001",
                "morning-brief",
                "cron",
                "08:30",
                "old prompt",
                "gemini-4-hydrogen-xhigh",
                1,
                "2030-01-01T00:30:00+00:00",
                None,
                "2026-11-27T00:00:00+00:00",
            ),
        )

    settings = Settings(
        data_dir=tmp_path / "data",
        agy_user="",
        allowed_telegram_user_ids="777001",
        allowed_qq_user_openids="qq-openid-1",
        mcp_bearer_token="test-token",
    )

    runner_calls = 0

    async def fake_stream_runner(*, prompt: str, **_: Any):
        nonlocal runner_calls
        runner_calls += 1
        return [
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "conversation_id": f"conv-{runner_calls}",
                    "response": f"早安：{prompt}",
                    "usage": {"input_tokens": 10},
                },
            }
        ]

    runner = AgyRunner(settings, stream_runner=fake_stream_runner)
    delivered: list[tuple[str, str]] = []

    async def notify_session(session_key: str, text: str) -> None:
        if session_key == "telegram:777001" and text.startswith("早安：dual"):
            raise RuntimeError("transient telegram error")
        delivered.append((session_key, text))

    scheduler = ProactiveScheduler(settings, runner, notify_session_callback=notify_session)
    scheduler.init_db()

    # Legacy row migrates with delivery_targets = [target_session_key]
    migrated = scheduler.get_job("job_legacy_morning")
    assert migrated is not None
    assert migrated.delivery_targets == ["telegram:777001"]

    # Blank MORNING_BRIEF_TARGET_SESSION_KEYS does not overwrite existing job
    assert scheduler.seed_default_jobs()  # seeds nightly-memory-distill only
    assert scheduler.get_job("job_legacy_morning").delivery_targets == ["telegram:777001"]

    # Configuring MORNING_BRIEF_TARGET_SESSION_KEYS syncs existing morning-brief targets
    settings.morning_brief_target_session_keys = (
        " telegram:777001 , qq:c2c:qq-openid-1 , TELEGRAM:777001 "
    )
    assert settings.resolved_morning_brief_targets == ["telegram:777001", "qq:c2c:qq-openid-1"]
    assert scheduler.seed_default_jobs() == []
    synced = scheduler.get_job("job_legacy_morning")
    assert synced is not None
    assert synced.target_session_key == "telegram:777001"
    assert synced.delivery_targets == ["telegram:777001", "qq:c2c:qq-openid-1"]
    assert [j.id for j in scheduler.list_jobs(target_session_key="qq:c2c:qq-openid-1")] == [
        "job_legacy_morning"
    ]

    # update_job_targets rejects empty list and returns None for unknown job
    with pytest.raises(ValueError, match="At least one delivery target"):
        scheduler.update_job_targets("job_legacy_morning", [])
    assert scheduler.update_job_targets("missing-id", ["telegram:777001"]) is None

    # Multi-target job runs AI once and isolates per-target notify_session_callback failure
    dual = scheduler.add_cron_job(
        name="dual-job",
        cron_expr="09:00",
        prompt="dual run",
        delivery_targets=["telegram:777001", "qq:c2c:qq-openid-1", "QQ:C2C:qq-openid-1"],
    )
    assert dual.target_session_key == "telegram:777001"
    assert dual.delivery_targets == ["telegram:777001", "qq:c2c:qq-openid-1"]
    out = await scheduler.run_job_now(dual.id)
    assert out == "早安：dual run"
    assert runner_calls == 1
    assert delivered == [("qq:c2c:qq-openid-1", "早安：dual run")]

    # Fresh DB seeds morning-brief with both targets when env var is configured
    fresh_settings = Settings(
        data_dir=tmp_path / "fresh",
        agy_user="",
        allowed_telegram_user_ids="777001",
        allowed_qq_user_openids="qq-openid-1",
        morning_brief_target_session_keys="telegram:777001,qq:c2c:qq-openid-1",
    )
    fresh_sched = ProactiveScheduler(fresh_settings, AgyRunner(fresh_settings))
    fresh_seeded = {job.name: job for job in fresh_sched.seed_default_jobs()}
    assert fresh_seeded["morning-brief"].delivery_targets == [
        "telegram:777001",
        "qq:c2c:qq-openid-1",
    ]

    # Scheduler MCP supports optional delivery_targets without altering the 4-tool surface
    app = FastAPI()
    app.include_router(create_scheduler_mcp_router(settings, scheduler))
    with TestClient(app) as client:
        headers = {"Authorization": "Bearer test-token"}

        def mcp_call(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = client.post(
                "/mcp/scheduler",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
            )
            assert resp.status_code == 200
            return resp.json()["result"]

        res_once = mcp_call(
            "create_reminder",
            {
                "name": "双端提醒",
                "prompt": "吃药",
                "delay_minutes": 10,
                "delivery_targets": ["telegram:777001", "qq:c2c:qq-openid-1"],
            },
        )
        assert res_once["isError"] is False
        once_job = json.loads(res_once["content"][0]["text"])["job"]
        assert once_job["delivery_targets"] == ["telegram:777001", "qq:c2c:qq-openid-1"]

        res_cron = mcp_call(
            "create_recurring_job",
            {
                "name": "双端周报",
                "schedule": "09:00",
                "prompt": "周报",
                "target_session_key": "qq:c2c:qq-openid-1",
                "delivery_targets": ["telegram:777001"],
            },
        )
        assert res_cron["isError"] is False
        cron_job = json.loads(res_cron["content"][0]["text"])["job"]
        assert cron_job["target_session_key"] == "qq:c2c:qq-openid-1"
        assert cron_job["delivery_targets"] == ["qq:c2c:qq-openid-1", "telegram:777001"]

        for bad_targets in ([], "telegram:777001", [""], [123]):
            bad_res = mcp_call(
                "create_reminder",
                {
                    "name": "bad",
                    "prompt": "bad",
                    "delay_minutes": 5,
                    "delivery_targets": bad_targets,
                },
            )
            assert bad_res["isError"] is True
