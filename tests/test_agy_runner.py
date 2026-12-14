from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from app.agy_runner import (
    AgyRunner,
    AgyStreamEvent,
    build_sanitized_env,
    parse_stream_json_item,
    resolve_model_name,
    should_upgrade_to_deep,
)
from app.config import Settings


def test_build_sanitized_env_strips_all_secrets_and_sets_proxy_and_no_proxy() -> None:
    settings = Settings(
        http_proxy="http://127.0.0.1:7890",
        agy_user="assistant",
    )
    dirty_base = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "TELEGRAM_BOT_TOKEN": "123456:SECRET_TELEGRAM_TOKEN",
        "WEB_PASSWORD": "my-web-password",
        "SESSION_SECRET": "my-session-secret",
        "MCP_BEARER_TOKEN": "my-mcp-bearer-token",
        # Also test lowercase variants to ensure case-insensitive stripping
        "telegram_bot_token": "lower-secret",
        "mcp_bearer_token": "lower-mcp",
        "CUSTOM_SAFE_VAR": "keep-me",
    }

    sanitized = build_sanitized_env(settings, base_env=dirty_base)

    for forbidden in (
        "TELEGRAM_BOT_TOKEN",
        "WEB_PASSWORD",
        "SESSION_SECRET",
        "MCP_BEARER_TOKEN",
        "telegram_bot_token",
        "mcp_bearer_token",
    ):
        assert forbidden not in sanitized

    # Ensure none of the secret values leaked under any key
    secret_values = {
        "123456:SECRET_TELEGRAM_TOKEN",
        "my-web-password",
        "my-session-secret",
        "my-mcp-bearer-token",
        "lower-secret",
        "lower-mcp",
    }
    assert secret_values.isdisjoint(set(sanitized.values()))

    assert sanitized["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert sanitized["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert sanitized["no_proxy"] == "localhost,127.0.0.1,::1"
    assert sanitized["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert sanitized["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert sanitized["USER"] == "assistant"
    assert sanitized["HOME"].endswith("assistant")
    assert sanitized["CUSTOM_SAFE_VAR"] == "keep-me"


def test_parse_stream_json_item_handles_init_step_update_result_and_noise() -> None:
    # 1. init event
    ev_init, res_init = parse_stream_json_item(
        json.dumps(
            {
                "event": "init",
                "conversation_id": "conv-abc-1",
                "init": {"cwd": "/home/assistant/agy", "model": "gemini-4-neon-medium"},
            }
        )
    )
    assert ev_init is not None
    assert ev_init.event_type == "init"
    assert ev_init.conversation_id == "conv-abc-1"
    assert res_init is None

    # 2. step_update (tool call)
    ev_tool, res_tool = parse_stream_json_item(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-abc-1",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "wechat-kb.search_articles",
                    "text_delta": "",
                },
            }
        )
    )
    assert ev_tool is not None
    assert ev_tool.event_type == "step_update"
    assert ev_tool.step_type == "tool"
    assert ev_tool.tool_name == "wechat-kb.search_articles"
    assert ev_tool.state == "ACTIVE"
    assert res_tool is None

    # 3. step_update (text delta)
    ev_text, _ = parse_stream_json_item(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-abc-1",
                    "step_type": "agent_response",
                    "state": "ACTIVE",
                    "text_delta": "你好，我是你的个人助手。",
                },
            }
        )
    )
    assert ev_text is not None
    assert ev_text.text_delta == "你好，我是你的个人助手。"

    # 4. result event
    ev_res, res_payload = parse_stream_json_item(
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-abc-1",
                    "status": "SUCCESS",
                    "response": "你好，我是你的个人助手。",
                    "num_turns": 1,
                    "duration_seconds": 1.25,
                    "usage": {"input_tokens": 1200, "output_tokens": 180, "total_tokens": 1380},
                },
            }
        )
    )
    assert ev_res is not None
    assert ev_res.event_type == "result"
    assert ev_res.conversation_id == "conv-abc-1"
    assert res_payload is not None
    assert res_payload["status"] == "SUCCESS"
    assert res_payload["usage"]["input_tokens"] == 1200

    # 5. Non-JSON / empty lines are safely skipped
    assert parse_stream_json_item("") == (None, None)
    assert parse_stream_json_item("not valid json log line") == (None, None)


def test_should_upgrade_to_deep_and_model_aliases() -> None:
    assert should_upgrade_to_deep("这个问题请用更好的模型帮我仔细推演") is True
    assert should_upgrade_to_deep("请深度分析一下这个分布式锁方案") is True
    assert should_upgrade_to_deep("切到 high 帮我看看这段架构") is True
    assert should_upgrade_to_deep("复杂任务：重构整个调度器") is True
    assert should_upgrade_to_deep("今天晚饭吃什么好呢") is False

    default = "gemini-4-neon-medium"
    assert resolve_model_name(None, default) == default
    assert resolve_model_name("reset", default) == default
    assert resolve_model_name("neon-med", default) == "gemini-4-neon-medium"
    assert resolve_model_name("neon-high", default) == "gemini-4-neon-high"
    assert resolve_model_name("hydrogen", default) == "gemini-4-hydrogen-xhigh"
    assert resolve_model_name("hydrogen-medium", default) == "gemini-4-hydrogen-medium"
    assert resolve_model_name("flash", default) == "gemini-4-hydrogen-xhigh"
    assert resolve_model_name("carbon", default) == "gemini-4-carbon-medium"
    assert resolve_model_name("sonnet", default) == "claude-sonnet-5-5-medium"
    assert resolve_model_name("opus", default) == "claude-opus-5-5-medium"
    assert resolve_model_name("custom-model-v2", default) == "custom-model-v2"


async def test_agy_runner_stream_persistence_reset_model_switch_and_deep_upgrade(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        agy_workspace=tmp_path / "workspace",
        agy_user="",
        agy_chat_model="gemini-4-neon-medium",
        agy_deep_model="gemini-4-neon-high",
        agy_routine_model="gemini-4-hydrogen-xhigh",
        agy_compact_token_threshold=80000,
    )
    calls: list[dict[str, Any]] = []

    async def fake_stream_runner(
        *,
        cmd: list[str],
        prompt: str,
        env: dict[str, str],
        cwd: Path,
        chat_id: int,
        model: str,
        conversation_id: str | None,
    ):
        calls.append(
            {
                "cmd": list(cmd),
                "prompt": prompt,
                "env": dict(env),
                "cwd": cwd,
                "chat_id": chat_id,
                "model": model,
                "conversation_id": conversation_id,
            }
        )
        assigned_conv = conversation_id or f"conv-{len(calls)}"
        yield json.dumps({"event": "init", "conversation_id": assigned_conv})
        yield json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": assigned_conv,
                    "step_type": "tool",
                    "tool_name": "wechat-kb.search_articles",
                    "state": "ACTIVE",
                },
            }
        )
        yield json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": assigned_conv,
                    "step_type": "agent_response",
                    "state": "ACTIVE",
                    "text_delta": f"reply:{prompt}",
                },
            }
        )
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": assigned_conv,
                    "status": "SUCCESS",
                    "response": f"reply:{prompt}",
                    "num_turns": len(calls),
                    "duration_seconds": 0.4,
                    "usage": {"input_tokens": 1500, "output_tokens": 200, "total_tokens": 1700},
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=fake_stream_runner)
    runner.init_db()

    events: list[AgyStreamEvent] = []

    async def on_event(ev: AgyStreamEvent) -> None:
        events.append(ev)

    # Turn 1: fresh session -> creates conv-1 with default model
    r1 = await runner.run_turn(777001, "第一轮你好", on_event=on_event)
    assert r1.status == "SUCCESS"
    assert r1.conversation_id == "conv-1"
    assert r1.model == "gemini-4-neon-medium"
    assert r1.upgraded_to_deep is False
    assert r1.input_tokens == 1500
    assert [e.event_type for e in events] == ["init", "step_update", "step_update", "result"]
    assert calls[0]["conversation_id"] is None
    assert "--conversation" not in calls[0]["cmd"]

    # Turn 2: reuses persisted conversation_id `conv-1` (even across a fresh runner instance!)
    runner2 = AgyRunner(settings, stream_runner=fake_stream_runner)
    r2 = await runner2.run_turn(777001, "第二轮继续聊")
    assert r2.conversation_id == "conv-1"
    assert calls[1]["conversation_id"] == "conv-1"
    assert "--conversation" in calls[1]["cmd"]
    assert calls[1]["cmd"][calls[1]["cmd"].index("--conversation") + 1] == "conv-1"
    sess = runner2.get_session(777001)
    assert sess.conversation_id == "conv-1"
    assert sess.turn_count == 2

    # Turn 3: complex-task auto-upgrade to gemini-4-neon-high
    r3 = await runner2.run_turn(777001, "请深度分析一下这个并发锁的设计")
    assert r3.model == "gemini-4-neon-high"
    assert r3.upgraded_to_deep is True
    assert calls[2]["model"] == "gemini-4-neon-high"

    # Turn 4: `/model` switch with alias persists for subsequent turns
    switched = runner2.set_model(777001, "hydrogen")
    assert switched == "gemini-4-hydrogen-xhigh"
    r4 = await runner2.run_turn(777001, "普通消息")
    assert r4.model == "gemini-4-hydrogen-xhigh"
    assert r4.upgraded_to_deep is False

    # Reset model back to default
    assert runner2.set_model(777001, None) == "gemini-4-neon-medium"

    # `/new` reset clears conversation_id & counters
    runner2.reset_session(777001)
    after_reset = runner2.get_session(777001)
    assert after_reset.conversation_id is None
    assert after_reset.turn_count == 0
    assert after_reset.last_input_tokens == 0

    r5 = await runner2.run_turn(777001, "新对话第一轮")
    assert calls[4]["conversation_id"] is None
    assert r5.conversation_id == "conv-5"


async def test_agy_runner_per_chat_serialization_lock(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", agy_user="")
    timeline: list[str] = []

    async def slow_runner(*, prompt: str, conversation_id: str | None, **_: Any):
        timeline.append(f"start:{prompt}")
        await asyncio.sleep(0.08)
        timeline.append(f"end:{prompt}")
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": conversation_id or "conv-lock",
                    "status": "SUCCESS",
                    "response": f"ok:{prompt}",
                    "usage": {"input_tokens": 100},
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=slow_runner)
    runner.init_db()

    t1 = asyncio.create_task(runner.run_turn(42, "first"))
    await asyncio.sleep(0.01)
    t2 = asyncio.create_task(runner.run_turn(42, "second"))
    r1, r2 = await asyncio.gather(t1, t2)

    assert r1.status == "SUCCESS"
    assert r2.status == "SUCCESS"
    # Strictly serialized: first must finish completely before second starts
    assert timeline == ["start:first", "end:first", "start:second", "end:second"]


async def test_agy_runner_delegates_auto_compact_tracks_context_tokens_and_lightweight_manual_compact(
    tmp_path: Path,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        agy_user="",
        agy_chat_model="gemini-4-neon-medium",
        agy_routine_model="gemini-4-hydrogen-xhigh",
        agy_compact_model="gemini-4-hydrogen-medium",
        agy_compact_token_threshold=80000,
    )
    recorded_calls: list[dict[str, Any]] = []

    async def mock_runner(
        *, cmd: list[str], prompt: str, model: str, conversation_id: str | None, **_: Any
    ):
        recorded_calls.append(
            {
                "cmd": list(cmd),
                "prompt": prompt,
                "model": model,
                "conversation_id": conversation_id,
            }
        )
        if prompt.startswith("/compact"):
            yield json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_type": "agent_response",
                        "state": "DONE",
                        "usage": {"input_tokens": 1800, "cache_read_tokens": 10200},
                    },
                }
            )
            yield json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conversation_id,
                        "status": "SUCCESS",
                        "response": "已压缩上下文。",
                        "usage": {"input_tokens": 92000},
                    },
                }
            )
            return

        yield json.dumps({"event": "init", "conversation_id": "conv-heavy"})
        yield json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-heavy",
                    "step_type": "agent_response",
                    "state": "DONE",
                    "text_delta": "这是一轮很长的回答。",
                    "usage": {"input_tokens": 3500, "cache_read_tokens": 24000},
                },
            }
        )
        # Trailing checkpoint step must NOT overwrite the real context window size.
        yield json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-heavy",
                    "step_type": "checkpoint",
                    "state": "DONE",
                    "usage": {"input_tokens": 120, "cache_read_tokens": 0},
                },
            }
        )
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-heavy",
                    "status": "SUCCESS",
                    "response": "这是一轮很长的回答。",
                    "usage": {"input_tokens": 85000, "output_tokens": 1200, "total_tokens": 86200},
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=mock_runner)
    runner.init_db()

    # Cumulative result.input_tokens >= 80000 must NOT trigger external auto-compact.
    result = await runner.run_turn(777001, "继续展开聊")
    assert result.status == "SUCCESS"
    assert result.input_tokens == 85000
    assert result.context_tokens == 27500
    assert len(recorded_calls) == 1

    # Session tracks real context window size (input_tokens + cache_read_tokens), not cumulative tokens.
    sess = runner.get_session(777001)
    assert sess.conversation_id == "conv-heavy"
    assert sess.last_input_tokens == 27500

    # Manual /compact uses lightweight compact model and stores post-compaction context tokens directly.
    compact_res = await runner.compact_session(777001)
    assert compact_res.status == "SUCCESS"
    assert len(recorded_calls) == 2
    compact_call = recorded_calls[1]
    assert compact_call["model"] == "gemini-4-hydrogen-medium"
    assert compact_call["conversation_id"] == "conv-heavy"
    assert compact_call["prompt"].startswith("/compact")
    assert "-r" in compact_call["cmd"]
    assert "conv-heavy" in compact_call["cmd"]
    assert "--disable-slash-commands" not in compact_call["cmd"]
    assert runner.get_session(777001).last_input_tokens == 12000


def test_auto_compact_override_env_passthrough_and_runuser_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agy_runner import wrap_command_for_agy_user

    settings_empty = Settings(agy_user="assistant", agy_cli_auto_compact_override="")
    env_empty = build_sanitized_env(settings_empty, base_env={"PATH": "/usr/bin"})
    assert "AGY_CLI_AUTO_COMPACT_OVERRIDE" not in env_empty

    settings_set = Settings(agy_user="assistant", agy_cli_auto_compact_override="75%")
    env_set = build_sanitized_env(settings_set, base_env={"PATH": "/usr/bin"})
    assert env_set["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "75%"

    monkeypatch.setattr("app.agy_runner.should_run_as_agy_user", lambda _s: True)
    wrapped = wrap_command_for_agy_user(["agy", "--version"], settings_set, env_set)
    assert "AGY_CLI_AUTO_COMPACT_OVERRIDE=75%" in wrapped


async def test_agy_runner_interactive_and_background_lane_isolation(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        agy_user="",
        agy_interactive_concurrency=2,
        agy_background_concurrency=1,
    )
    bg_started = asyncio.Event()
    bg_release = asyncio.Event()
    int1_started = asyncio.Event()
    int2_started = asyncio.Event()
    int_release = asyncio.Event()

    async def lane_runner(*, session_key: str, prompt: str, conversation_id: str | None, **_: Any):
        if prompt == "bg-job":
            bg_started.set()
            await bg_release.wait()
        elif prompt == "int-1":
            int1_started.set()
            await int_release.wait()
        elif prompt == "int-2":
            int2_started.set()
            await int_release.wait()
        yield json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": conversation_id or f"conv-{session_key}",
                    "status": "SUCCESS",
                    "response": prompt,
                    "usage": {"input_tokens": 50},
                },
            }
        )

    runner = AgyRunner(settings, stream_runner=lane_runner)
    runner.init_db()

    # 1. Background job holding _background_semaphore does NOT block interactive turns.
    bg_task = asyncio.create_task(runner.run_turn("telegram:1", "bg-job", stateless=True))
    await asyncio.wait_for(bg_started.wait(), timeout=2.0)
    assert runner.active_session_key == "telegram:1"

    # 2. Two distinct interactive sessions run concurrently up to agy_interactive_concurrency=2,
    #    and active_session_key prioritizes interactive turns over background jobs.
    t1 = asyncio.create_task(runner.run_turn("qq:c2c:user1", "int-1"))
    await asyncio.wait_for(int1_started.wait(), timeout=2.0)
    assert runner.active_session_key == "qq:c2c:user1"

    t2 = asyncio.create_task(runner.run_turn("telegram:2", "int-2"))
    await asyncio.wait_for(int2_started.wait(), timeout=2.0)
    assert runner.active_session_key in {"qq:c2c:user1", "telegram:2"}

    # Finish interactive turns while background job is still running: active_session_key falls back cleanly.
    int_release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.status == "SUCCESS"
    assert r2.status == "SUCCESS"
    assert runner.active_session_key == "telegram:1"

    bg_release.set()
    r_bg = await bg_task
    assert r_bg.status == "SUCCESS"
    assert runner.active_session_key is None

    # 3. External holder of _background_semaphore (e.g., AgyEnricher) does NOT block interactive run_turn.
    async with runner._background_semaphore:
        r_fast = await asyncio.wait_for(runner.run_turn("qq:c2c:user1", "fast-chat"), timeout=2.0)
        assert r_fast.status == "SUCCESS"


async def test_agy_runner_real_subprocess_env_sanitization_and_stop_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "777:DO_NOT_LEAK")
    monkeypatch.setenv("WEB_PASSWORD", "pw-secret")
    monkeypatch.setenv("SESSION_SECRET", "sess-secret")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "mcp-secret")

    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    # Script 1: verifies real child subprocess environment & NDJSON stream parsing
    env_check_script = tmp_path / "fake_agy_env.py"
    env_check_script.write_text(
        """
import json, os, sys

prompt = sys.stdin.read()
for forbidden in ("TELEGRAM_BOT_TOKEN", "WEB_PASSWORD", "SESSION_SECRET", "MCP_BEARER_TOKEN"):
    if forbidden in os.environ:
        sys.stderr.write(f"LEAKED:{forbidden}\\n")
        sys.exit(99)

assert os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true"
assert os.environ.get("NO_PROXY") == "localhost,127.0.0.1,::1"
assert os.environ.get("HTTP_PROXY") == "http://127.0.0.1:7890"

print(json.dumps({"event": "init", "conversation_id": "conv-subproc-1"}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {"conversation_id": "conv-subproc-1", "step_type": "agent_response", "state": "ACTIVE", "text_delta": "clean-env-ok"}
}), flush=True)
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": "conv-subproc-1",
        "status": "SUCCESS",
        "response": f"clean-env-ok:{prompt.strip()}",
        "usage": {"input_tokens": 500, "output_tokens": 50, "total_tokens": 550}
    }
}), flush=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )

    settings = Settings(
        data_dir=tmp_path / "data",
        agy_bin=sys.executable,
        agy_user="",
        agy_workspace=workspace,
        http_proxy="http://127.0.0.1:7890",
        agy_turn_timeout_seconds=30,
        agy_persistent_sessions=False,
    )
    runner = AgyRunner(settings)
    runner.init_db()

    monkeypatch.setattr(
        runner,
        "_build_turn_command",
        lambda **kwargs: [sys.executable, str(env_check_script)],
    )
    res_env = await runner.run_turn(1001, "hello subproc")
    assert res_env.status == "SUCCESS"
    assert res_env.response == "clean-env-ok:hello subproc"
    assert res_env.conversation_id == "conv-subproc-1"

    # Script 2: long-running child process cancelled via `/stop` (`cancel_chat`)
    slow_script = tmp_path / "fake_agy_slow.py"
    slow_script.write_text(
        """
import json, sys, time
print(json.dumps({"event": "init", "conversation_id": "conv-cancel-1"}), flush=True)
time.sleep(30)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        runner,
        "_build_turn_command",
        lambda **kwargs: [sys.executable, str(slow_script)],
    )

    started_evt = asyncio.Event()

    async def on_ev(ev: AgyStreamEvent) -> None:
        if ev.event_type == "init":
            started_evt.set()

    turn_task = asyncio.create_task(runner.run_turn(1002, "slow job", on_event=on_ev))
    await asyncio.wait_for(started_evt.wait(), timeout=5.0)

    cancelled = await runner.cancel_chat(1002)
    assert cancelled is True
    turn_res = await asyncio.wait_for(turn_task, timeout=5.0)
    assert turn_res.status == "INTERRUPTED"

    # Calling cancel_chat when idle returns False
    assert await runner.cancel_chat(1002) is False


def _write_fake_persistent_agy(tmp_path: Path) -> Path:
    script = tmp_path / "fake_persistent_agy.py"
    script.write_text(
        """
import json, os, sys, time

args = sys.argv[1:]
log_path = os.environ["FAKE_AGY_LOG"]

def _arg_val(flag: str):
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None

conv_id = _arg_val("--conversation") or _arg_val("-r") or f"conv-pid-{os.getpid()}"
model = _arg_val("--model") or "unknown"
is_persistent = _arg_val("--input-format") == "stream-json"
compact_prompt = _arg_val("-p")

for forbidden in (
    "TELEGRAM_BOT_TOKEN",
    "WEB_PASSWORD",
    "SESSION_SECRET",
    "MCP_BEARER_TOKEN",
    "QQ_BOT_APP_ID",
    "QQ_BOT_APP_SECRET",
):
    if forbidden in os.environ:
        sys.stderr.write(f"LEAKED:{forbidden}\\n")
        sys.exit(99)

with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({
        "event": "spawn",
        "pid": os.getpid(),
        "persistent": is_persistent,
        "conversation_id": conv_id,
        "model": model,
        "compact_prompt": compact_prompt,
        "args": args,
    }) + "\\n")

if compact_prompt is not None:
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": conv_id,
            "step_type": "agent_response",
            "state": "DONE",
            "usage": {"input_tokens": 1000, "cache_read_tokens": 4000},
        },
    }), flush=True)
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": "compacted-ok",
            "num_turns": 1,
            "duration_seconds": 0.2,
            "usage": {"input_tokens": 1000, "output_tokens": 50, "total_tokens": 1050},
        },
    }), flush=True)
    sys.exit(0)

if not is_persistent:
    prompt = sys.stdin.read()
    print(json.dumps({"event": "init", "conversation_id": conv_id}), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": conv_id,
            "step_type": "agent_response",
            "state": "DONE",
            "text_delta": f"oneshot:{model}:{prompt.strip()}",
            "usage": {"input_tokens": 300, "cache_read_tokens": 700},
        },
    }), flush=True)
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": f"oneshot:{model}:{prompt.strip()}",
            "num_turns": 1,
            "duration_seconds": 0.3,
            "usage": {"input_tokens": 300, "output_tokens": 30, "total_tokens": 330},
        },
    }), flush=True)
    sys.exit(0)

# Persistent stream-json mode: emit init ONCE on startup
print(json.dumps({"event": "init", "conversation_id": conv_id}), flush=True)
cum_in = 0
cum_out = 0
cum_tot = 0
turn_idx = 0
crash_marker = os.environ.get("FAKE_AGY_CRASH_ONCE_FILE")

while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    assert msg.get("event") == "user", f"Unexpected event: {msg}"
    content = msg["message"]["content"]
    if content.startswith("/"):
        print(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": conv_id,
                "status": "ERROR",
                "response": "",
                "error": "slash command unsupported in stream-json",
            },
        }), flush=True)
        sys.exit(2)

    if crash_marker and os.path.exists(crash_marker):
        os.remove(crash_marker)
        sys.stderr.write("simulated crash before output\\n")
        sys.exit(1)

    if content.startswith("[SLEEP:"):
        secs = float(content.split(":", 1)[1].rstrip("]"))
        print(json.dumps({
            "event": "step_update",
            "step_update": {"conversation_id": conv_id, "step_type": "tool", "state": "ACTIVE"},
        }), flush=True)
        time.sleep(secs)

    turn_idx += 1
    turn_in = 1000 + turn_idx * 100
    turn_out = 50 + turn_idx * 10
    turn_tot = turn_in + turn_out
    cum_in += turn_in
    cum_out += turn_out
    cum_tot += turn_tot

    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "event": "turn",
            "pid": os.getpid(),
            "turn": turn_idx,
            "model": model,
            "prompt": content,
        }) + "\\n")

    reply = f"pid={os.getpid()}|turn={turn_idx}|model={model}|{content}"
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": conv_id,
            "step_type": "agent_response",
            "state": "DONE",
            "text_delta": reply,
            "usage": {"input_tokens": turn_in, "cache_read_tokens": 5000},
        },
    }), flush=True)
    # Intentionally emit cumulative usage & inflated cumulative duration_seconds
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "SUCCESS",
            "response": reply,
            "num_turns": turn_idx,
            "duration_seconds": 999.5,
            "usage": {
                "input_tokens": cum_in,
                "output_tokens": cum_out,
                "total_tokens": cum_tot,
            },
        },
    }), flush=True)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return script


def _make_persistent_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: Path,
    log_path: Path,
    *,
    idle_ttl: float = 1200.0,
    max_workers: int = 2,
    timeout_seconds: int = 10,
) -> AgyRunner:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FAKE_AGY_LOG", str(log_path))
    settings = Settings(
        data_dir=tmp_path / "data",
        agy_bin=sys.executable,
        agy_user="",
        agy_workspace=workspace,
        agy_chat_model="gemini-4-neon-medium",
        agy_deep_model="gemini-4-neon-high",
        agy_turn_timeout_seconds=timeout_seconds,
        agy_persistent_sessions=True,
        agy_session_idle_ttl_seconds=idle_ttl,
        agy_max_persistent_sessions=max_workers,
    )
    runner = AgyRunner(settings)
    runner.init_db()
    orig_build = runner._build_turn_command

    def _patched_build_turn_command(**kwargs: Any) -> list[str]:
        cmd = orig_build(**kwargs)
        return [sys.executable, str(script), *cmd[1:]]

    monkeypatch.setattr(runner, "_build_turn_command", _patched_build_turn_command)
    return runner


def _read_fake_log(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def test_persistent_worker_reuses_process_and_computes_per_turn_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-tg")
    monkeypatch.setenv("QQ_BOT_APP_SECRET", "secret-qq")
    script = _write_fake_persistent_agy(tmp_path)
    log_path = tmp_path / "fake.jsonl"
    runner = _make_persistent_runner(tmp_path, monkeypatch, script, log_path)

    events_t1: list[str] = []
    events_t2: list[str] = []
    try:
        r1 = await runner.run_turn(
            "qq:c2c:u1",
            "hello one",
            on_event=lambda ev: _append_event(events_t1, ev.event_type),
        )
        r2 = await runner.run_turn(
            "qq:c2c:u1",
            "hello two",
            on_event=lambda ev: _append_event(events_t2, ev.event_type),
        )
        assert r1.status == "SUCCESS"
        assert r2.status == "SUCCESS"
        assert r1.conversation_id == r2.conversation_id
        assert events_t1 == ["init", "step_update", "result"]
        assert events_t2 == ["step_update", "result"]

        spawns = [e for e in _read_fake_log(log_path) if e["event"] == "spawn"]
        turns = [e for e in _read_fake_log(log_path) if e["event"] == "turn"]
        assert len(spawns) == 1
        assert spawns[0]["persistent"] is True
        assert [t["pid"] for t in turns] == [spawns[0]["pid"], spawns[0]["pid"]]

        # Must compute per-turn deltas & wall-clock duration rather than cumulative values
        assert r1.input_tokens == 1100
        assert r2.input_tokens == 1200
        assert r2.output_tokens == 70
        assert r2.total_tokens == 1270
        assert r1.duration_seconds < 5.0
        assert r2.duration_seconds < 5.0
        assert r2.context_tokens == 6200
        assert runner.get_session("qq:c2c:u1").last_input_tokens == 6200
    finally:
        await runner.shutdown()


async def _append_event(target: list[str], event_type: str) -> None:
    target.append(event_type)


async def test_persistent_worker_idle_ttl_evicts_and_resumes_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _write_fake_persistent_agy(tmp_path)
    log_path = tmp_path / "fake.jsonl"
    runner = _make_persistent_runner(tmp_path, monkeypatch, script, log_path, idle_ttl=0.15)
    try:
        r1 = await runner.run_turn("qq:c2c:u1", "first")
        assert r1.status == "SUCCESS"
        assert len(runner._workers) == 1

        await asyncio.sleep(0.35)
        assert len(runner._workers) == 0

        r2 = await runner.run_turn("qq:c2c:u1", "second")
        assert r2.status == "SUCCESS"
        spawns = [e for e in _read_fake_log(log_path) if e["event"] == "spawn"]
        assert len(spawns) == 2
        assert spawns[1]["pid"] != spawns[0]["pid"]
        assert "--conversation" in spawns[1]["args"]
        assert r1.conversation_id in spawns[1]["args"]
    finally:
        await runner.shutdown()


async def test_persistent_worker_lru_eviction_and_busy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _write_fake_persistent_agy(tmp_path)
    log_path = tmp_path / "fake.jsonl"
    runner = _make_persistent_runner(tmp_path, monkeypatch, script, log_path, max_workers=1)
    try:
        r1 = await runner.run_turn("qq:c2c:u1", "alpha")
        assert r1.status == "SUCCESS"
        assert list(runner._workers) == ["qq:c2c:u1"]

        # Starting a second session evicts the idle first worker due to max_workers=1
        r2 = await runner.run_turn("telegram:99", "beta")
        assert r2.status == "SUCCESS"
        assert list(runner._workers) == ["telegram:99"]

        # If all worker slots are busy with an active turn, overflow falls back to one-shot
        busy_started = asyncio.Event()

        async def _on_ev(ev: AgyStreamEvent) -> None:
            if ev.event_type == "step_update":
                busy_started.set()

        t_busy = asyncio.create_task(runner.run_turn("telegram:99", "[SLEEP:0.4]", on_event=_on_ev))
        await asyncio.wait_for(busy_started.wait(), timeout=3.0)

        r_overflow = await runner.run_turn("qq:c2c:u2", "gamma")
        assert r_overflow.status == "SUCCESS"
        assert r_overflow.response.startswith("oneshot:")
        assert (await asyncio.wait_for(t_busy, timeout=5.0)).status == "SUCCESS"
    finally:
        await runner.shutdown()


async def test_persistent_worker_reset_set_model_deep_and_compact_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _write_fake_persistent_agy(tmp_path)
    log_path = tmp_path / "fake.jsonl"
    runner = _make_persistent_runner(tmp_path, monkeypatch, script, log_path)
    try:
        r1 = await runner.run_turn("qq:c2c:u1", "normal 1")
        pid1 = _read_fake_log(log_path)[-1]["pid"]

        # /model switch evicts old worker and spawns with new model
        runner.set_model("qq:c2c:u1", "flash")
        r2 = await runner.run_turn("qq:c2c:u1", "after model")
        assert r2.model == "gemini-4-hydrogen-xhigh"
        pid2 = _read_fake_log(log_path)[-1]["pid"]
        assert pid2 != pid1

        # /deep (force_deep=True) evicts persistent worker and runs one-shot
        r_deep = await runner.run_turn("qq:c2c:u1", "deep question", force_deep=True)
        assert r_deep.response.startswith("oneshot:gemini-4-neon-high:")
        assert "qq:c2c:u1" not in runner._workers

        # Next normal turn spawns fresh persistent worker preserving conversation_id
        r3 = await runner.run_turn("qq:c2c:u1", "normal 2")
        assert r3.conversation_id == r1.conversation_id
        assert "qq:c2c:u1" in runner._workers

        # /compact evicts persistent worker before running one-shot compact
        r_compact = await runner.compact_session("qq:c2c:u1", "keep key facts")
        assert r_compact.status == "SUCCESS"
        assert r_compact.response == "compacted-ok"
        assert "qq:c2c:u1" not in runner._workers

        # /new reset clears conversation_id and evicts any warm worker
        await runner.run_turn("qq:c2c:u1", "warm again")
        assert "qq:c2c:u1" in runner._workers
        runner.reset_session("qq:c2c:u1")
        assert "qq:c2c:u1" not in runner._workers
        r_fresh = await runner.run_turn("qq:c2c:u1", "brand new")
        assert r_fresh.conversation_id != r1.conversation_id
    finally:
        await runner.shutdown()


async def test_persistent_worker_stop_timeout_crash_respawn_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_file = tmp_path / "crash_once"
    monkeypatch.setenv("FAKE_AGY_CRASH_ONCE_FILE", str(crash_file))
    script = _write_fake_persistent_agy(tmp_path)
    log_path = tmp_path / "fake.jsonl"
    runner = _make_persistent_runner(tmp_path, monkeypatch, script, log_path, timeout_seconds=1)
    try:
        # 1. Idle worker does NOT make /stop return True
        r1 = await runner.run_turn("qq:c2c:u1", "warm up")
        assert r1.status == "SUCCESS"
        assert await runner.cancel_chat("qq:c2c:u1") is False

        # 2. Crash before output on Turn 2 auto-respawns once and succeeds
        crash_file.write_text("1", encoding="utf-8")
        r2 = await runner.run_turn("qq:c2c:u1", "after crash")
        assert r2.status == "SUCCESS"
        assert r2.conversation_id == r1.conversation_id
        spawns = [e for e in _read_fake_log(log_path) if e["event"] == "spawn"]
        assert len(spawns) == 2

        # 3. /stop during an active persistent turn cancels & evicts worker
        started = asyncio.Event()

        async def _on_ev(ev: AgyStreamEvent) -> None:
            if ev.event_type == "step_update":
                started.set()

        t_slow = asyncio.create_task(runner.run_turn("qq:c2c:u1", "[SLEEP:10]", on_event=_on_ev))
        await asyncio.wait_for(started.wait(), timeout=3.0)
        assert await runner.cancel_chat("qq:c2c:u1") is True
        r_stop = await asyncio.wait_for(t_slow, timeout=5.0)
        assert r_stop.status == "INTERRUPTED"
        assert "qq:c2c:u1" not in runner._workers
        assert await runner.cancel_chat("qq:c2c:u1") is False

        # 4. Turn timeout evicts worker and returns ERROR
        r_to = await runner.run_turn("qq:c2c:u1", "[SLEEP:3]")
        assert r_to.status == "ERROR"
        assert r_to.error and "timed out" in r_to.error
        assert "qq:c2c:u1" not in runner._workers

        # 5. shutdown() terminates remaining warm workers cleanly
        r_warm = await runner.run_turn("qq:c2c:u1", "stay warm")
        assert r_warm.status == "SUCCESS"
        worker = runner._workers["qq:c2c:u1"]
        await runner.shutdown()
        assert len(runner._workers) == 0
        assert worker.proc.returncode is not None
    finally:
        await runner.shutdown()
