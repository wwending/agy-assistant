from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agy_runner import (
    STRIPPED_SECRET_ENV_KEYS,
    AgyRunner,
    AgyStreamEvent,
    ChatSession,
    build_sanitized_env,
    extract_legacy_telegram_chat_id,
    normalize_session_key,
)
from app.config import Settings
from app.scheduler import ProactiveScheduler, ScheduledJob
from app.scheduler_mcp import create_scheduler_mcp_router

QQ_USER = "qq:c2c:user123"
QQ_GROUP = "qq:group:grp999"
RUN_AT = "2030-01-01T09:00:00+08:00"
NOW_UTC = datetime(2030, 1, 1, 1, 0, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        agy_user="",
        allowed_telegram_user_ids="invalid, 777001, 123",
        mcp_bearer_token="test-scheduler-token",
    )


def success_event(conversation_id: str, response: str) -> dict[str, Any]:
    return {
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "conversation_id": conversation_id,
            "response": response,
            "usage": {"input_tokens": 12},
        },
    }


@pytest.mark.parametrize(
    ("raw", "canonical", "legacy_id"),
    [
        (123456, "telegram:123456", 123456),
        (-100999, "telegram:-100999", -100999),
        (" 123456 ", "telegram:123456", 123456),
        ("-100999", "telegram:-100999", -100999),
        ("  telegram:00042  ", "telegram:00042", 42),
        ("-0", "telegram:-0", 0),
        (QQ_USER, QQ_USER, None),
        (f" {QQ_GROUP} ", QQ_GROUP, None),
        ("local-user", "telegram:local-user", None),
        ("telegram:+1", "telegram:+1", None),
        ("telegram: 1", "telegram: 1", None),
        ("custom:one:two", "custom:one:two", None),
    ],
)
def test_session_key_helpers(raw: int | str, canonical: str, legacy_id: int | None) -> None:
    assert normalize_session_key(raw) == canonical
    assert extract_legacy_telegram_chat_id(f" {canonical} ") == legacy_id


def test_session_key_alternate_channel_and_invalid_input() -> None:
    assert normalize_session_key(123, default_channel="other") == "other:123"
    assert normalize_session_key("-123", default_channel="other") == "other:-123"
    assert normalize_session_key(QQ_USER, default_channel="other") == QQ_USER
    assert extract_legacy_telegram_chat_id("123") is None
    assert extract_legacy_telegram_chat_id(" ") is None
    for raw in (True, False, "", " \t\n"):
        with pytest.raises(ValueError):
            normalize_session_key(raw)
    with pytest.raises(TypeError):
        normalize_session_key(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("configured_ids", "expected"),
    [("", None), (" , bad, ", None), (" 42 ", "telegram:42"), ("bad, 900, 42", "telegram:900")],
)
def test_settings_session_defaults(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, configured_ids: str, expected: str | None
) -> None:
    monkeypatch.delenv("PLUGINS_DIR", raising=False)
    assert Settings(_env_file=None).plugins_dir == Path("./plugins")
    settings.allowed_telegram_user_ids = configured_ids
    scheduler = ProactiveScheduler(settings, AgyRunner(settings))
    assert settings.primary_telegram_session_key == scheduler.default_session_key == expected
    first_id = extract_legacy_telegram_chat_id(expected) if expected is not None else None
    assert scheduler.default_chat_id == first_id
    seeded = scheduler.seed_default_jobs()
    if expected is None:
        assert seeded == []
    else:
        assert len(seeded) == 2
        assert {(job.target_session_key, job.chat_id) for job in seeded} == {(expected, first_id)}
    assert scheduler.seed_default_jobs() == []


def test_chat_sessions_migrate_and_preserve_every_field(settings: Settings) -> None:
    rows = [
        (123, "conv-123", "custom-model", 81, 2, "2026-11-27T10:00:00+00:00"),
        (-100999, "conv-group", "group-model", 98, 3, "2026-11-28T10:00:00+00:00"),
        (456, None, "another-model", 0, 0, "2026-11-28T10:00:00+00:00"),
    ]
    with closing(sqlite3.connect(settings.assistant_db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE chat_sessions (
                chat_id INTEGER PRIMARY KEY,
                conversation_id TEXT,
                active_model TEXT NOT NULL,
                last_input_tokens INTEGER NOT NULL DEFAULT 0,
                turn_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.executemany("INSERT INTO chat_sessions VALUES (?, ?, ?, ?, ?, ?)", rows)

    runner = AgyRunner(settings)
    expected = [
        ChatSession(f"telegram:{chat_id}", conversation_id, model, tokens, turns, updated, chat_id)
        for chat_id, conversation_id, model, tokens, turns, updated in rows
    ]
    for _ in range(2):
        runner.init_db()
        assert runner.list_sessions() == [expected[1], expected[2], expected[0]]
        for session in expected:
            assert session.chat_id is not None
            assert runner.get_session(session.chat_id) == runner.get_session(session.session_key)
            assert runner.get_session(str(session.chat_id)) == session

    with closing(sqlite3.connect(settings.assistant_db_path)) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(chat_sessions)")}
        assert columns["session_key"][2:] == ("TEXT", 0, None, 1)
        assert columns["chat_id"][2:] == ("INTEGER", 0, None, 0)
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'chat_sessions_migrated'"
        ).fetchall()


async def test_qq_turns_persist_and_serialize_per_session(settings: Settings) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[tuple[str, str, str | None]] = []

    async def stream(
        *, session_key: str, chat_id: str, prompt: str, conversation_id: str | None
    ) -> AsyncIterator[dict[str, Any]]:
        assert runner.active_session_key == session_key == chat_id
        calls.append((session_key, prompt, conversation_id))
        if prompt == "first":
            started.set()
            await release.wait()
        yield success_event(conversation_id or f"conversation:{session_key}", prompt)

    runner = AgyRunner(settings, stream_runner=stream)
    new_session = runner.get_session(f" {QQ_USER} ")
    assert new_session.session_key == QQ_USER
    assert new_session.chat_id is None
    assert new_session.conversation_id is None
    assert runner.list_sessions() == []
    user_model = runner.set_model(QQ_USER, "flash")
    assert runner._get_chat_lock(QQ_USER) is runner._get_chat_lock(f" {QQ_USER} ")
    assert runner._get_chat_lock(QQ_USER) is not runner._get_chat_lock(QQ_GROUP)

    first = asyncio.create_task(runner.run_turn(QQ_USER, "first"))
    await asyncio.wait_for(started.wait(), timeout=5)
    second = asyncio.create_task(runner.run_turn(f" {QQ_USER} ", "second"))
    group = asyncio.create_task(runner.run_turn(QQ_GROUP, "group"))
    await asyncio.sleep(0)
    assert runner.active_session_key == QQ_USER
    assert calls == [(QQ_USER, "first", None)]
    release.set()
    assert [result.response for result in await asyncio.gather(first, second, group)] == [
        "first",
        "second",
        "group",
    ]
    assert runner.active_session_key is None
    assert set(calls[1:]) == {
        (QQ_USER, "second", f"conversation:{QQ_USER}"),
        (QQ_GROUP, "group", None),
    }

    reopened = AgyRunner(settings)
    persisted = {session.session_key: session for session in reopened.list_sessions()}
    assert set(persisted) == {QQ_USER, QQ_GROUP}
    assert persisted[QQ_USER].turn_count == 2
    assert persisted[QQ_USER].last_input_tokens == 12
    assert persisted[QQ_USER].active_model == user_model
    assert persisted[QQ_GROUP].turn_count == 1
    assert persisted[QQ_GROUP].active_model == settings.agy_chat_model
    assert all(session.chat_id is None for session in persisted.values())
    reopened.reset_session(QQ_USER)
    reset = reopened.get_session(QQ_USER)
    assert (reset.conversation_id, reset.turn_count, reset.last_input_tokens) == (None, 0, 0)
    assert reset.active_model == user_model
    assert reopened.get_session(QQ_GROUP) == persisted[QQ_GROUP]


async def test_active_origin_is_restored_when_cli_raises(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = AgyRunner(settings)
    runner.active_session_key = QQ_GROUP

    async def fail(*, session_key: str, **kwargs: Any) -> None:
        assert runner.active_session_key == session_key == QQ_USER
        raise RuntimeError("CLI failed")

    monkeypatch.setattr(runner, "_run_cli_turn", fail)
    for stateless in (False, True):
        with pytest.raises(RuntimeError, match="CLI failed"):
            await runner.run_turn(
                QQ_USER, "stateless" if stateless else "interactive", stateless=stateless
            )
        assert runner.active_session_key == QQ_GROUP
    assert runner.list_sessions() == []


async def test_cancel_chat_uses_the_string_session_key(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = AgyRunner(settings)
    started = asyncio.Event()
    source = 'import time; print(\'{"event": "init"}\', flush=True); time.sleep(30)'
    monkeypatch.setattr(runner, "_build_turn_command", lambda **_: [sys.executable, "-c", source])

    async def on_event(event: AgyStreamEvent) -> None:
        if event.event_type == "init":
            started.set()

    turn = asyncio.create_task(runner.run_turn(QQ_USER, "cancel me", on_event=on_event))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert runner.active_session_key == QQ_USER
        assert not await runner.cancel_chat(QQ_GROUP)
        assert await runner.cancel_chat(f" {QQ_USER} ")
        assert (await asyncio.wait_for(turn, timeout=5)).status == "INTERRUPTED"
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
    assert runner.active_session_key is None
    assert not await runner.cancel_chat(QQ_USER)


def test_sanitized_env_strips_channel_secrets(settings: Settings) -> None:
    assert {"QQ_BOT_APP_ID", "QQ_BOT_APP_SECRET"} <= STRIPPED_SECRET_ENV_KEYS
    secrets = {
        "QQ_BOT_APP_ID",
        "QQ_BOT_APP_SECRET",
        "qq_bot_app_id",
        "qq_bot_app_secret",
        "telegram_bot_token",
        "CUSTOM_BOT_SECRET",
        "custom_app_secret",
        "Mixed_Bot_Secret",
    }
    safe = {"PATH": "test-path", "QQ_BOT_NAME": "assistant", "APP_SECRET_HINT": "public"}
    sanitized = build_sanitized_env(settings, dict.fromkeys(secrets, "secret") | safe)
    assert secrets.isdisjoint(sanitized)
    assert {key: sanitized[key] for key in safe} == safe


def test_scheduler_migrates_legacy_jobs(settings: Settings) -> None:
    with closing(sqlite3.connect(settings.assistant_db_path)) as conn, conn:
        conn.execute(
            """
            CREATE TABLE proactive_jobs (
                id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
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
        conn.executemany(
            "INSERT INTO proactive_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "legacy-a",
                    777001,
                    "first",
                    "once",
                    RUN_AT,
                    "one",
                    "model-a",
                    1,
                    NOW_UTC.isoformat(),
                    None,
                    "2026-11-27T00:00:00+00:00",
                ),
                (
                    "legacy-b",
                    -100999,
                    "second",
                    "cron",
                    "12:00",
                    "two",
                    "model-b",
                    0,
                    None,
                    "2026-11-27T01:00:00+00:00",
                    "2026-11-27T00:00:00+00:00",
                ),
            ],
        )

    scheduler = ProactiveScheduler(settings, AgyRunner(settings))
    scheduler.init_db()
    first, second = scheduler.list_jobs()
    assert first == ScheduledJob(
        id="legacy-a",
        chat_id=777001,
        name="first",
        job_type="once",
        schedule_expr=RUN_AT,
        prompt="one",
        model="model-a",
        next_run_at=NOW_UTC.isoformat(),
        created_at="2026-11-27T00:00:00+00:00",
    )
    assert second == ScheduledJob(
        id="legacy-b",
        chat_id=-100999,
        name="second",
        job_type="cron",
        schedule_expr="12:00",
        prompt="two",
        model="model-b",
        enabled=False,
        last_run_at="2026-11-27T01:00:00+00:00",
        created_at="2026-11-27T00:00:00+00:00",
    )
    assert first.target_session_key == "telegram:777001"
    assert second.target_session_key == "telegram:-100999"
    group = scheduler.add_cron_job(QQ_GROUP, "group", "08:30", "notify group")
    assert (group.target_session_key, group.chat_id) == (QQ_GROUP, 0)

    scheduler.init_db()
    assert scheduler.list_jobs(777001) == [first]
    assert scheduler.list_jobs(target_session_key="telegram:-100999") == [second]
    assert scheduler.list_jobs(chat_id=777001, target_session_key=f" {QQ_GROUP} ") == [group]
    with closing(sqlite3.connect(settings.assistant_db_path)) as conn:
        columns = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(proactive_jobs)")}
        assert columns["target_session_key"] == "TEXT"
        assert dict(conn.execute("SELECT id, target_session_key FROM proactive_jobs")) == {
            first.id: "telegram:777001",
            second.id: "telegram:-100999",
            group.id: QQ_GROUP,
        }
        for name, expected in [
            ("idx_proactive_jobs_due", ["enabled", "next_run_at"]),
            ("idx_proactive_jobs_target", ["target_session_key"]),
        ]:
            assert [row[2] for row in conn.execute(f"PRAGMA index_info({name})")] == expected


async def test_scheduler_delivers_only_to_the_job_target(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[tuple[str, int | str, str | None]] = []
    delivered: list[tuple[str, str | int, str]] = []

    def stream(
        *, session_key: str, chat_id: int | str, conversation_id: str | None, prompt: str
    ) -> list[dict[str, Any]]:
        assert runner.active_session_key == session_key
        seen.append((session_key, chat_id, conversation_id))
        return [success_event("stateless-conversation", prompt)]

    async def primary(session_key: str, text: str) -> None:
        delivered.append(("primary", session_key, text))

    async def by_annotation(destination: str, text: str) -> None:
        delivered.append(("annotation", destination, text))

    async def by_name(target_session_key, text: str) -> None:
        delivered.append(("name", target_session_key, text))

    async def legacy(chat_id: int, text: str) -> None:
        delivered.append(("legacy", chat_id, text))

    runner = AgyRunner(settings, stream_runner=stream)
    scheduler = ProactiveScheduler(
        settings, runner, notify_callback=legacy, notify_session_callback=primary
    )
    with pytest.raises(ValueError, match="target_session_key or chat_id"):
        scheduler.add_once_job(name="missing", run_at_iso=RUN_AT, prompt="no target")
    with pytest.raises(ValueError, match="target_session_key or chat_id"):
        scheduler.add_cron_job(name="missing", cron_expr="08:30", prompt="no target")

    user = scheduler.add_once_job(
        target_session_key=QQ_USER, name="user", run_at_iso=RUN_AT, prompt="user output"
    )
    group = scheduler.add_cron_job(QQ_GROUP, "group", "08:30", "group output")
    telegram = scheduler.add_once_job(-100999, "telegram", RUN_AT, "telegram output")
    silent = scheduler.add_once_job(
        chat_id=777001, name="silent", run_at_iso=RUN_AT, prompt="HEARTBEAT_OK"
    )
    assert scheduler.list_jobs(QQ_USER) == [user]
    assert scheduler.list_jobs(0) == []
    assert scheduler.list_jobs(target_session_key=QQ_GROUP) == [group]

    assert group.next_run_at is not None
    due_at = max(NOW_UTC, datetime.fromisoformat(group.next_run_at))
    assert set(await scheduler.run_due_jobs(due_at)) == {user.id, group.id, telegram.id, silent.id}
    assert len(delivered) == 3
    assert set(delivered) == {
        ("primary", QQ_USER, "user output"),
        ("primary", QQ_GROUP, "group output"),
        ("primary", "telegram:-100999", "telegram output"),
    }
    delivered.clear()

    scheduler.notify_session_callback = None
    scheduler.notify_callback = by_annotation
    assert await scheduler.run_job_now(group.id) == "group output"
    scheduler.notify_callback = by_name
    assert await scheduler.run_job_now(telegram.id) == "telegram output"
    scheduler.notify_callback = legacy
    assert await scheduler.run_job_now(user.id) == "user output"
    assert f"Skipping Telegram callback for job {user.id} targeting {QQ_USER}" in caplog.text
    assert await scheduler.run_job_now(telegram.id) == "telegram output"
    assert delivered == [
        ("annotation", QQ_GROUP, "group output"),
        ("name", "telegram:-100999", "telegram output"),
        ("legacy", -100999, "telegram output"),
    ]
    assert (QQ_USER, QQ_USER, None) in seen
    assert (QQ_GROUP, QQ_GROUP, None) in seen
    assert ("telegram:-100999", -100999, None) in seen
    assert runner.list_sessions() == []


@pytest.mark.parametrize("stateless", [False, True])
async def test_mcp_binds_targets_during_a_real_turn(settings: Settings, stateless: bool) -> None:
    def rpc(method: str, **params: Any) -> dict[str, Any]:
        response = client.post(
            "/mcp/scheduler",
            headers={"Authorization": f"Bearer {settings.mcp_bearer_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        assert response.status_code == 200
        return response.json()["result"]

    def call_tool(tool_name: str, **arguments: Any) -> dict[str, Any]:
        result = rpc("tools/call", name=tool_name, arguments=arguments)
        assert result["isError"] is False, result
        return json.loads(result["content"][0]["text"])

    def make_reminder(**target: Any) -> dict[str, Any]:
        return call_tool(
            "create_reminder", name="reminder", prompt="remember", run_at=RUN_AT, **target
        )["job"]

    def create_from_active_turn() -> None:
        assert runner.active_session_key == QQ_USER
        reminder = make_reminder()
        recurring = call_tool(
            "create_recurring_job", name="daily", prompt="report", schedule="08:30"
        )["job"]
        for job in (reminder, recurring):
            assert (job["target_session_key"], job["chat_id"]) == (QQ_USER, 0)
            assert job["next_run_shanghai"].endswith("+08:00")
        explicit = make_reminder(target_session_key=f" {QQ_GROUP} ", chat_id=999)
        assert (explicit["target_session_key"], explicit["chat_id"]) == (QQ_GROUP, 0)
        legacy = make_reminder(chat_id=-100999)
        assert (legacy["target_session_key"], legacy["chat_id"]) == ("telegram:-100999", -100999)
        assert call_tool("list_scheduled_jobs")["count"] == 4
        assert {
            job["id"]
            for job in call_tool("list_scheduled_jobs", target_session_key=QQ_USER)["jobs"]
        } == {reminder["id"], recurring["id"]}
        assert call_tool("list_scheduled_jobs", chat_id=-100999)["jobs"] == [legacy]
        assert call_tool("list_scheduled_jobs", target_session_key=QQ_GROUP, chat_id=-100999)[
            "jobs"
        ] == [explicit]

    async def stream() -> AsyncIterator[dict[str, Any]]:
        await asyncio.to_thread(create_from_active_turn)
        yield success_event("conv-qq", "created")

    runner = AgyRunner(settings, stream_runner=stream)
    scheduler = ProactiveScheduler(settings, runner)
    app = FastAPI()
    app.include_router(create_scheduler_mcp_router(settings, scheduler))
    with TestClient(app) as client:
        tools = rpc("tools/list")["tools"]
        assert [tool["name"] for tool in tools] == [
            "list_scheduled_jobs",
            "create_reminder",
            "create_recurring_job",
            "delete_scheduled_job",
        ]
        for tool in tools[:3]:
            schema = tool["inputSchema"]
            assert schema["properties"]["target_session_key"]["type"] == "string"
            assert schema["properties"]["chat_id"]["type"] == "integer"
            assert not {"target_session_key", "chat_id"}.intersection(schema.get("required", []))

        result = await runner.run_turn(QQ_USER, "create reminders", stateless=stateless)
        assert result.status == "SUCCESS", result.error
        assert runner.active_session_key is None
        fallback = make_reminder()
        assert (fallback["target_session_key"], fallback["chat_id"]) == ("telegram:777001", 777001)

        for invalid in (
            {"target_session_key": " ", "chat_id": 123},
            {"target_session_key": None},
            {"target_session_key": 123},
            {"chat_id": True},
            {"chat_id": "123"},
            {"chat_id": None},
        ):
            arguments = {"name": "invalid", "prompt": "remember", "run_at": RUN_AT, **invalid}
            for tool_name in ("create_reminder", "list_scheduled_jobs"):
                assert rpc("tools/call", name=tool_name, arguments=arguments)["isError"] is True
        settings.allowed_telegram_user_ids = ""
        assert (
            rpc(
                "tools/call",
                name="create_recurring_job",
                arguments={
                    "name": "no target",
                    "prompt": "report",
                    "schedule": "08:30",
                },
            )["isError"]
            is True
        )
        assert call_tool("list_scheduled_jobs")["count"] == 5
