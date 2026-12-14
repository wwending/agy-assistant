"""Core Antigravity (`agy` CLI) bridge for the AGY Personal Assistant (ADR-0004)."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.channels.base import extract_legacy_telegram_chat_id as extract_legacy_telegram_chat_id
from app.channels.base import normalize_session_key as normalize_session_key
from app.config import Settings

logger = logging.getLogger(__name__)

# Secret env vars that MUST NEVER leak into child `agy` processes (ADR-0004).
STRIPPED_SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {
        "TELEGRAM_BOT_TOKEN",
        "WEB_PASSWORD",
        "SESSION_SECRET",
        "MCP_BEARER_TOKEN",
        "QQ_BOT_APP_ID",
        "QQ_BOT_APP_SECRET",
    }
)

# Short user-friendly aliases accepted by `/model` and `AgyRunner.set_model()`.
MODEL_ALIASES: dict[str, str] = {
    "neon-low": "gemini-4-neon-low",
    "neon-med": "gemini-4-neon-medium",
    "neon-medium": "gemini-4-neon-medium",
    "med": "gemini-4-neon-medium",
    "medium": "gemini-4-neon-medium",
    "neon-high": "gemini-4-neon-high",
    "high": "gemini-4-neon-high",
    "deep": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "xhigh": "gemini-4-neon-xhigh",
    "hydrogen": "gemini-4-hydrogen-xhigh",
    "hydrogen-low": "gemini-4-hydrogen-low",
    "hydrogen-med": "gemini-4-hydrogen-medium",
    "hydrogen-medium": "gemini-4-hydrogen-medium",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "hydrogen-xhigh": "gemini-4-hydrogen-xhigh",
    "flash": "gemini-4-hydrogen-xhigh",
    "flash-med": "gemini-4-hydrogen-medium",
    "flash-medium": "gemini-4-hydrogen-medium",
    "flash-low": "gemini-4-hydrogen-low",
    "flash-high": "gemini-4-hydrogen-high",
    "carbon": "gemini-4-carbon-medium",
    "carbon-low": "gemini-4-carbon-low",
    "carbon-med": "gemini-4-carbon-medium",
    "carbon-medium": "gemini-4-carbon-medium",
    "carbon-high": "gemini-4-carbon-high",
    "sonnet": "claude-sonnet-5-5-medium",
    "sonnet-med": "claude-sonnet-5-5-medium",
    "sonnet-high": "claude-sonnet-5-5-high",
    "opus": "claude-opus-5-5-medium",
    "opus-med": "claude-opus-5-5-medium",
    "opus-high": "claude-opus-5-5-high",
}

_DEEP_UPGRADE_TRIGGERS: tuple[str, ...] = (
    "用更好的模型",
    "换更好的模型",
    "切到 high",
    "切到high",
    "切换高阶",
    "高阶模型",
    "深度思考",
    "深度分析",
    "认真分析",
    "仔细推演",
    "复杂任务",
    "neon-high",
    "gemini-4-neon-high",
)

_SUBPROCESS_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB per NDJSON line


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class AgyStreamEvent:
    """Single parsed streaming event emitted by `agy --output-format stream-json`."""

    event_type: str
    text_delta: str = ""
    tool_name: str = ""
    step_type: str = ""
    state: str = ""
    conversation_id: str | None = None
    input_tokens: int = 0
    cache_read_tokens: int = 0
    raw: dict[str, Any] | None = None


@dataclass
class AgyTurnResult:
    """Final outcome of one `agy` headless turn."""

    conversation_id: str | None
    response: str
    status: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    context_tokens: int = 0
    num_turns: int = 0
    duration_seconds: float = 0.0
    error: str | None = None
    upgraded_to_deep: bool = False


@dataclass
class ChatSession:
    """Persisted per-chat Assistant Session state."""

    session_key: str
    conversation_id: str | None
    active_model: str
    last_input_tokens: int
    turn_count: int
    updated_at: str
    chat_id: int | None = None

    def __post_init__(self) -> None:
        self.session_key = normalize_session_key(self.session_key)
        if self.chat_id is None:
            self.chat_id = extract_legacy_telegram_chat_id(self.session_key)


@dataclass
class _PersistentWorker:
    """Long-lived per-session `agy --input-format stream-json` subprocess state."""

    session_key: str
    proc: asyncio.subprocess.Process
    model: str
    conversation_id: str | None
    disable_slash_commands: bool
    stderr_lines: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    stderr_task: asyncio.Task[None] | None = None
    idle_timer: asyncio.Task[None] | None = None
    busy: bool = False
    last_used_at: float = field(default_factory=time.monotonic)
    turns_completed: int = 0
    cumulative_input_tokens: int = 0
    cumulative_output_tokens: int = 0
    cumulative_total_tokens: int = 0


def resolve_model_name(model: str | None, default_model: str) -> str:
    """Resolve short model aliases (or reset keywords) to concrete `agy` model slugs."""
    if model is None:
        return default_model
    raw = model.strip()
    if not raw or raw.lower() in {"reset", "default"}:
        return default_model
    return MODEL_ALIASES.get(raw.lower(), raw)


def should_upgrade_to_deep(prompt: str) -> bool:
    """Return True when the user's prompt explicitly asks for deep reasoning or a higher model."""
    lowered = (prompt or "").strip().lower()
    if not lowered:
        return False
    return any(trigger in lowered for trigger in _DEEP_UPGRADE_TRIGGERS)


def _lookup_posix_user(username: str) -> tuple[str, int | None]:
    """Return `(home_dir, uid)` for `username` on POSIX, with safe fallback."""
    fallback_home = f"/home/{username}"
    if sys.platform != "win32":
        try:
            import pwd

            entry = pwd.getpwnam(username)
            return entry.pw_dir or fallback_home, entry.pw_uid
        except Exception:
            pass
    return fallback_home, None


def should_run_as_agy_user(settings: Settings) -> bool:
    """Return True when child `agy` processes should drop privileges via `runuser`."""
    user = (settings.agy_user or "").strip()
    if not user or os.name == "nt":
        return False
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return False
    try:
        return int(geteuid()) == 0
    except Exception:
        return False


def build_sanitized_env(
    settings: Settings,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a sanitized environment dict for child `agy` processes.

    Strips configured host secret keys and keys ending in `_BOT_SECRET` or
    `_APP_SECRET` case-insensitively, disables CLI auto-update locking, configures
    proxy and loopback `NO_PROXY`, and sets `HOME`/`USER` when configured.
    """
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {
        key: value
        for key, value in source.items()
        if key.upper() not in STRIPPED_SECRET_ENV_KEYS
        and not key.upper().endswith(("_BOT_SECRET", "_APP_SECRET"))
    }

    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    env["no_proxy"] = "localhost,127.0.0.1,::1"

    auto_compact_override = (settings.agy_cli_auto_compact_override or "").strip()
    if auto_compact_override:
        env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = auto_compact_override

    proxy = (settings.http_proxy or "").strip()
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy

    agy_user = (settings.agy_user or "").strip()
    if agy_user:
        home_dir, uid = _lookup_posix_user(agy_user)
        env["HOME"] = home_dir
        env["USER"] = agy_user
        env["LOGNAME"] = agy_user
        if uid is not None:
            runtime_dir = Path(f"/run/user/{uid}")
            bus_path = runtime_dir / "bus"
            if bus_path.exists():
                env["XDG_RUNTIME_DIR"] = str(runtime_dir)
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    return env


def _resolve_posix_binary(name: str, fallbacks: tuple[str, ...]) -> str:
    """Resolve a system binary from PATH or well-known sbin/bin fallback paths."""
    found = shutil.which(name)
    if found:
        return found
    for candidate in fallbacks:
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return name


def wrap_command_for_agy_user(
    cmd: list[str],
    settings: Settings,
    env: dict[str, str],
) -> list[str]:
    """Wrap `cmd` with `runuser -u <agy_user> -- env ...` when running as root on POSIX."""
    if not should_run_as_agy_user(settings):
        return list(cmd)

    agy_user = settings.agy_user.strip()
    runuser_bin = _resolve_posix_binary("runuser", ("/usr/sbin/runuser", "/sbin/runuser"))
    env_bin = _resolve_posix_binary("env", ("/usr/bin/env", "/bin/env"))
    propagated_keys = (
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "AGY_CLI_DISABLE_AUTO_UPDATE",
        "AGY_CLI_AUTO_COMPACT_OVERRIDE",
        "NO_PROXY",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "LANG",
        "LC_ALL",
    )
    env_args: list[str] = []
    for key in propagated_keys:
        if key in env and env[key] != "":
            env_args.append(f"{key}={env[key]}")

    return [runuser_bin, "-u", agy_user, "--", env_bin, *env_args, *cmd]


def parse_stream_json_item(
    item: str | dict[str, Any] | AgyStreamEvent,
) -> tuple[AgyStreamEvent | None, dict[str, Any] | None]:
    """Parse one NDJSON line or dict from `agy --output-format stream-json`.

    Returns `(event, result_payload)` where `result_payload` is non-None only
    for terminal `result` events.
    """
    if isinstance(item, AgyStreamEvent):
        raw = item.raw if isinstance(item.raw, dict) else None
        if item.event_type == "result" and raw is not None:
            res_obj = raw.get("result") if isinstance(raw.get("result"), dict) else raw
            return item, res_obj
        return item, None

    if isinstance(item, str):
        stripped = item.strip()
        if not stripped:
            return None, None
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            logger.debug("Skipping non-JSON agy output line: %r", stripped[:200])
            return None, None
    elif isinstance(item, dict):
        data = item
    else:
        return None, None

    if not isinstance(data, dict):
        return None, None

    event_type = str(data.get("event") or "").strip()

    if event_type == "init":
        init_obj = data.get("init")
        if not isinstance(init_obj, dict):
            init_obj = {}
        conv_id = data.get("conversation_id") or init_obj.get("conversation_id")
        return (
            AgyStreamEvent(
                event_type="init",
                conversation_id=str(conv_id) if conv_id else None,
                raw=data,
            ),
            None,
        )

    if event_type == "step_update":
        step_update = data.get("step_update")
        su = step_update if isinstance(step_update, dict) else data
        tool_info = su.get("tool_info")
        if not isinstance(tool_info, dict):
            tool_info = {}
        tool_name = str(su.get("tool_name") or tool_info.get("name") or "")
        text_delta = str(su.get("text_delta") or "")
        step_type = str(su.get("step_type") or "")
        state = str(su.get("state") or "")
        conv_id = su.get("conversation_id") or data.get("conversation_id")
        usage = su.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        return (
            AgyStreamEvent(
                event_type="step_update",
                text_delta=text_delta,
                tool_name=tool_name,
                step_type=step_type,
                state=state,
                conversation_id=str(conv_id) if conv_id else None,
                input_tokens=int(usage_dict.get("input_tokens") or 0),
                cache_read_tokens=int(usage_dict.get("cache_read_tokens") or 0),
                raw=data,
            ),
            None,
        )

    if event_type == "result":
        result = data.get("result")
        res = result if isinstance(result, dict) else data
        conv_id = res.get("conversation_id") or data.get("conversation_id")
        return (
            AgyStreamEvent(
                event_type="result",
                state=str(res.get("status") or ""),
                conversation_id=str(conv_id) if conv_id else None,
                raw=data,
            ),
            res,
        )

    # Support flat `--output-format json` result objects if emitted directly.
    if "status" in data and ("response" in data or "error" in data):
        conv_id = data.get("conversation_id")
        return (
            AgyStreamEvent(
                event_type="result",
                state=str(data.get("status") or ""),
                conversation_id=str(conv_id) if conv_id else None,
                raw=data,
            ),
            data,
        )

    return None, None


@dataclass
class _TurnAccumulator:
    """Per-turn NDJSON stream state shared between one-shot and persistent executions."""

    session_key: str
    seen_conv_id: str | None
    on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None
    text_chunks: list[str] = field(default_factory=list)
    result_payload: dict[str, Any] | None = None
    last_context_tokens: int = 0
    saw_activity: bool = False

    async def consume(self, item: str | dict[str, Any] | AgyStreamEvent) -> bool:
        """Consume one parsed stream item and return True when a terminal `result` arrives."""
        event, res = parse_stream_json_item(item)
        if event is None:
            return False
        if event.conversation_id:
            self.seen_conv_id = event.conversation_id
        if event.text_delta:
            self.text_chunks.append(event.text_delta)
            self.saw_activity = True
        if event.event_type == "step_update":
            if event.step_type in {"agent_response", "tool"}:
                self.saw_activity = True
            if event.step_type == "agent_response":
                step_context = event.input_tokens + event.cache_read_tokens
                if step_context > 0:
                    self.last_context_tokens = step_context
        if res is not None:
            self.result_payload = res
            self.saw_activity = True
        if self.on_event is not None:
            try:
                await self.on_event(event)
            except Exception as exc:
                logger.warning("on_event callback failed for session %s: %s", self.session_key, exc)
        return res is not None


class AgyRunner:
    """Manages isolated per-turn `agy` CLI invocations, Sessions, locking, and compaction."""

    def __init__(
        self,
        settings: Settings,
        stream_runner: Callable[..., Any] | None = None,
    ) -> None:
        self.settings = settings
        self._stream_runner = stream_runner
        self._db_lock = threading.RLock()
        self._db_initialized = False

        self._chat_locks: dict[str, asyncio.Lock] = {}
        interactive_limit = max(1, int(settings.agy_interactive_concurrency))
        background_limit = max(1, int(settings.agy_background_concurrency))
        self._interactive_semaphore = asyncio.Semaphore(interactive_limit)
        self._background_semaphore = asyncio.Semaphore(background_limit)
        # Backwards-compatible alias used by Enrichment and tests.
        self._global_semaphore = self._background_semaphore
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._workers: dict[str, _PersistentWorker] = {}
        self._closing_tasks: set[asyncio.Task[None]] = set()
        self._cancelled_chats: set[str] = set()
        self._active_interactive_sessions: list[tuple[int, str]] = []
        self._active_background_sessions: list[tuple[int, str]] = []
        self._manual_active_session_key: str | None = None
        self._active_session_seq: int = 0

    @property
    def active_session_key(self) -> str | None:
        """Current active session key, prioritizing interactive turns over background jobs."""
        if self._active_interactive_sessions:
            return self._active_interactive_sessions[-1][1]
        if self._active_background_sessions:
            return self._active_background_sessions[-1][1]
        return self._manual_active_session_key

    @active_session_key.setter
    def active_session_key(self, value: str | None) -> None:
        self._manual_active_session_key = value

    @contextmanager
    def _track_active_session(self, session_key: str, *, interactive: bool) -> Iterator[None]:
        self._active_session_seq += 1
        token = self._active_session_seq
        target = (
            self._active_interactive_sessions if interactive else self._active_background_sessions
        )
        target.append((token, session_key))
        try:
            yield
        finally:
            for idx, (entry_token, _) in enumerate(target):
                if entry_token == token:
                    target.pop(idx)
                    break

    @property
    def db_path(self) -> Path:
        return self.settings.assistant_db_path

    def _get_chat_lock(self, chat_id: int | str) -> asyncio.Lock:
        session_key = normalize_session_key(chat_id)
        lock = self._chat_locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[session_key] = lock
        return lock

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Initialize or migrate the SQLite `chat_sessions` table."""
        with self._db_lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(chat_sessions)")}
                migrate = bool(columns) and "session_key" not in columns
                table_name = "chat_sessions_migrated" if migrate else "chat_sessions"
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {table_name} (
                        session_key TEXT PRIMARY KEY,
                        chat_id INTEGER,
                        conversation_id TEXT,
                        active_model TEXT NOT NULL,
                        last_input_tokens INTEGER NOT NULL DEFAULT 0,
                        turn_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                if migrate:
                    conn.execute(
                        """
                        INSERT INTO chat_sessions_migrated (
                            session_key, chat_id, conversation_id, active_model,
                            last_input_tokens, turn_count, updated_at
                        )
                        SELECT 'telegram:' || CAST(chat_id AS TEXT), chat_id, conversation_id,
                               active_model, last_input_tokens, turn_count, updated_at
                        FROM chat_sessions
                        """
                    )
                    conn.execute("DROP TABLE chat_sessions")
                    conn.execute("ALTER TABLE chat_sessions_migrated RENAME TO chat_sessions")
            self._db_initialized = True

    def _ensure_db(self) -> None:
        if not self._db_initialized:
            self.init_db()

    def get_session(self, chat_id: int | str) -> ChatSession:
        """Return the persisted session, or default state if new."""
        session_key = normalize_session_key(chat_id)
        self._ensure_db()
        with self._db_lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM chat_sessions WHERE session_key = ?",
                    (session_key,),
                ).fetchone()

        if row is None:
            return ChatSession(
                session_key=session_key,
                conversation_id=None,
                active_model=self.settings.agy_chat_model,
                last_input_tokens=0,
                turn_count=0,
                updated_at=_utc_now_iso(),
            )

        return self._row_to_session(row)

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> ChatSession:
        return ChatSession(
            session_key=row["session_key"],
            chat_id=row["chat_id"],
            conversation_id=row["conversation_id"],
            active_model=row["active_model"],
            last_input_tokens=row["last_input_tokens"],
            turn_count=row["turn_count"],
            updated_at=row["updated_at"],
        )

    def list_sessions(self) -> list[ChatSession]:
        """Return persisted sessions in reverse chronological order."""
        self._ensure_db()
        with self._db_lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM chat_sessions ORDER BY updated_at DESC, session_key ASC"
                ).fetchall()
        return [self._row_to_session(row) for row in rows]

    def _save_session(self, chat_id: int | str, session: ChatSession) -> None:
        session_key = normalize_session_key(chat_id)
        self._ensure_db()
        with self._db_lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO chat_sessions (
                        session_key, chat_id, conversation_id, active_model,
                        last_input_tokens, turn_count, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_key) DO UPDATE SET
                        chat_id = excluded.chat_id,
                        conversation_id = excluded.conversation_id,
                        active_model = excluded.active_model,
                        last_input_tokens = excluded.last_input_tokens,
                        turn_count = excluded.turn_count,
                        updated_at = excluded.updated_at
                    """,
                    (
                        session_key,
                        extract_legacy_telegram_chat_id(session_key),
                        session.conversation_id,
                        session.active_model,
                        session.last_input_tokens,
                        session.turn_count,
                        session.updated_at,
                    ),
                )

    def reset_session(self, chat_id: int | str) -> None:
        """Clear the active `conversation_id` and counters for `chat_id` (`/new`)."""
        session_key = normalize_session_key(chat_id)
        session = self.get_session(session_key)
        session.conversation_id = None
        session.last_input_tokens = 0
        session.turn_count = 0
        session.updated_at = _utc_now_iso()
        self._save_session(session_key, session)
        self._evict_worker_sync(session_key)

    def set_model(self, chat_id: int | str, model: str | None) -> str:
        """Switch the default model for `chat_id` (None / 'reset' restores default)."""
        session_key = normalize_session_key(chat_id)
        resolved = resolve_model_name(model, self.settings.agy_chat_model)
        session = self.get_session(session_key)
        session.active_model = resolved
        session.updated_at = _utc_now_iso()
        self._save_session(session_key, session)
        worker = self._workers.get(session_key)
        if worker is not None and worker.model != resolved:
            self._evict_worker_sync(session_key)
        return resolved

    async def cancel_chat(self, chat_id: int | str) -> bool:
        """Cancel any active `agy` subprocess running for `chat_id` (`/stop`).

        Sends SIGINT (or terminate on Windows), waits up to 2s, and escalates to
        SIGKILL on the child process group if still alive.
        """
        session_key = normalize_session_key(chat_id)
        proc = self._active_procs.get(session_key)
        if proc is None or proc.returncode is not None:
            return False

        self._cancelled_chats.add(session_key)
        worker = self._workers.get(session_key)
        if worker is not None and worker.proc is proc:
            self._workers.pop(session_key, None)
            self._cancel_idle_timer(worker)
        self._signal_process(proc, force=False)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            self._signal_process(proc, force=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
        return True

    @staticmethod
    def _signal_process(proc: asyncio.subprocess.Process, *, force: bool) -> None:
        if proc.returncode is not None:
            return
        if sys.platform != "win32":
            sig = signal.SIGKILL if force else signal.SIGINT
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, sig)
                return
            except ProcessLookupError:
                return
            except Exception:
                pass
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass
        else:
            try:
                if force:
                    proc.kill()
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass

    def _build_turn_command(
        self,
        *,
        model: str,
        conversation_id: str | None,
        disable_slash_commands: bool,
        compact_prompt: str | None = None,
        timeout_seconds: int | None = None,
        persistent: bool = False,
    ) -> list[str]:
        """Build the raw `agy` CLI command list (before `runuser` wrapping)."""
        effective_timeout = (
            max(5, int(timeout_seconds))
            if timeout_seconds is not None
            else int(self.settings.agy_turn_timeout_seconds)
        )
        cmd: list[str] = [self.settings.agy_bin]
        if persistent and compact_prompt is None:
            if conversation_id:
                cmd.extend(["--conversation", conversation_id])
            cmd.extend(
                [
                    "--input-format",
                    "stream-json",
                    "--output-format",
                    "stream-json",
                    "--model",
                    model,
                    "--print-timeout",
                    "0s",
                ]
            )
            if self.settings.agy_enable_sandbox:
                cmd.append("--sandbox")
            if disable_slash_commands:
                cmd.append("--disable-slash-commands")
            return cmd

        if compact_prompt is not None:
            if conversation_id:
                cmd.extend(["-r", conversation_id])
            cmd.extend(["-p", compact_prompt])
        elif conversation_id:
            cmd.extend(["--conversation", conversation_id])

        cmd.extend(
            [
                "--output-format",
                "stream-json",
                "--model",
                model,
                "--print-timeout",
                f"{effective_timeout}s",
            ]
        )
        if self.settings.agy_enable_sandbox and compact_prompt is None:
            cmd.append("--sandbox")
        if disable_slash_commands and compact_prompt is None:
            cmd.append("--disable-slash-commands")
        return cmd

    @staticmethod
    def _is_worker_alive(worker: _PersistentWorker) -> bool:
        return (
            worker.proc.returncode is None
            and worker.proc.stdin is not None
            and not worker.proc.stdin.is_closing()
            and worker.proc.stdout is not None
        )

    @staticmethod
    def _cancel_idle_timer(worker: _PersistentWorker) -> None:
        timer = worker.idle_timer
        worker.idle_timer = None
        current = asyncio.current_task()
        if timer is not None and timer is not current and not timer.done():
            timer.cancel()

    def _arm_idle_timer(self, worker: _PersistentWorker) -> None:
        self._cancel_idle_timer(worker)
        ttl = float(self.settings.agy_session_idle_ttl_seconds)
        if ttl <= 0:
            return
        worker.idle_timer = asyncio.create_task(
            self._idle_evict(worker.session_key, worker, ttl),
            name=f"agy-idle-{worker.session_key}",
        )

    async def _idle_evict(self, session_key: str, worker: _PersistentWorker, ttl: float) -> None:
        try:
            await asyncio.sleep(ttl)
        except asyncio.CancelledError:
            return
        if worker.idle_timer is asyncio.current_task():
            worker.idle_timer = None
        if self._workers.get(session_key) is not worker or worker.busy:
            return
        chat_lock = self._get_chat_lock(session_key)
        if chat_lock.locked():
            return
        async with chat_lock:
            if self._workers.get(session_key) is not worker or worker.busy:
                return
            self._workers.pop(session_key, None)
            await self._close_worker(worker, force=False)

    async def _close_worker(self, worker: _PersistentWorker, *, force: bool = False) -> None:
        self._cancel_idle_timer(worker)
        proc = worker.proc
        if proc.returncode is None:
            if not force and proc.stdin is not None:
                try:
                    if not proc.stdin.is_closing():
                        proc.stdin.close()
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except Exception:
                    pass
            if proc.returncode is None:
                self._signal_process(proc, force=False)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    self._signal_process(proc, force=True)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        pass
        if worker.stderr_task is not None:
            if not worker.stderr_task.done():
                try:
                    await asyncio.wait_for(worker.stderr_task, timeout=1.0)
                except Exception:
                    worker.stderr_task.cancel()
                    try:
                        await worker.stderr_task
                    except BaseException:
                        pass

    def _evict_worker_sync(self, session_key: str) -> None:
        worker = self._workers.pop(session_key, None)
        if worker is None:
            return
        self._cancel_idle_timer(worker)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and not loop.is_closed():
            task = loop.create_task(self._close_worker(worker, force=False))
            self._closing_tasks.add(task)
            task.add_done_callback(self._closing_tasks.discard)
        else:
            if worker.proc.stdin is not None and not worker.proc.stdin.is_closing():
                try:
                    worker.proc.stdin.close()
                except Exception:
                    pass
            self._signal_process(worker.proc, force=False)
            if worker.stderr_task is not None and not worker.stderr_task.done():
                worker.stderr_task.cancel()

    async def _evict_worker(self, session_key: str, *, force: bool = False) -> None:
        worker = self._workers.pop(session_key, None)
        if worker is not None:
            await self._close_worker(worker, force=force)

    async def _evict_lru_idle_worker_if_needed(self, exclude_session_key: str) -> bool:
        max_workers = max(1, int(self.settings.agy_max_persistent_sessions))
        while len(self._workers) >= max_workers:
            candidate: _PersistentWorker | None = None
            for key, worker in self._workers.items():
                if key == exclude_session_key or worker.busy:
                    continue
                if self._get_chat_lock(key).locked():
                    continue
                if candidate is None or worker.last_used_at < candidate.last_used_at:
                    candidate = worker
            if candidate is None:
                return False
            self._workers.pop(candidate.session_key, None)
            await self._close_worker(candidate, force=False)
        return True

    async def shutdown(self) -> None:
        """Gracefully shut down all persistent session workers and pending close tasks."""
        workers = [self._workers.pop(key) for key in list(self._workers)]
        for worker in workers:
            await self._close_worker(worker, force=False)
        if self._closing_tasks:
            pending = list(self._closing_tasks)
            await asyncio.gather(*pending, return_exceptions=True)

    async def _invoke_mock_stream_runner(
        self,
        *,
        cmd: list[str],
        prompt: str,
        env: dict[str, str],
        cwd: Path,
        session_key: str,
        model: str,
        conversation_id: str | None,
    ) -> AsyncIterable[Any]:
        """Invoke an injected test `stream_runner` supporting flexible signatures."""
        assert self._stream_runner is not None
        runner = self._stream_runner
        sig = inspect.signature(runner)
        legacy_chat_id = extract_legacy_telegram_chat_id(session_key)
        chat_id = legacy_chat_id if legacy_chat_id is not None else session_key
        all_kwargs: dict[str, Any] = {
            "cmd": cmd,
            "prompt": prompt,
            "env": env,
            "cwd": cwd,
            "chat_id": chat_id,
            "session_key": session_key,
            "model": model,
            "conversation_id": conversation_id,
        }

        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        has_varargs = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )

        if has_varkw:
            outcome = runner(**all_kwargs)
        else:
            positional_params = [
                p
                for p in sig.parameters.values()
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            kw_only_params = [
                p for p in sig.parameters.values() if p.kind == inspect.Parameter.KEYWORD_ONLY
            ]
            if all(p.name in all_kwargs for p in positional_params + kw_only_params) and (
                positional_params or kw_only_params
            ):
                call_kwargs = {
                    p.name: all_kwargs[p.name]
                    for p in positional_params + kw_only_params
                    if p.name in all_kwargs
                }
                outcome = runner(**call_kwargs)
            else:
                ordered_args = [cmd, prompt, env, cwd, chat_id]
                if has_varargs:
                    outcome = runner(*ordered_args)
                else:
                    outcome = runner(*ordered_args[: len(positional_params)])

        if inspect.isawaitable(outcome):
            outcome = await outcome

        if isinstance(outcome, AsyncIterable):
            async for chunk in outcome:
                yield chunk
        elif isinstance(outcome, str):
            for line in outcome.splitlines():
                yield line
        elif isinstance(outcome, Iterable):
            for chunk in outcome:
                yield chunk
        else:
            raise TypeError(f"Unsupported stream_runner return type: {type(outcome).__name__}")

    @staticmethod
    async def _drain_worker_stderr(worker: _PersistentWorker) -> None:
        if worker.proc.stderr is None:
            return
        try:
            while True:
                data = await worker.proc.stderr.read(4096)
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                if text:
                    worker.stderr_lines.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _spawn_agy_subprocess(
        self,
        *,
        full_cmd: list[str],
        env: dict[str, str],
        stdin_pipe: int,
        seen_conv_id: str | None,
        model: str,
        started: float,
        upgraded_to_deep: bool,
    ) -> tuple[asyncio.subprocess.Process | None, AgyTurnResult | None]:
        workspace = self.settings.agy_workspace
        cwd_str: str | None = str(workspace) if workspace.exists() else None
        subprocess_kwargs: dict[str, Any] = {
            "stdin": stdin_pipe,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": env,
            "limit": _SUBPROCESS_STREAM_LIMIT,
        }
        if cwd_str is not None:
            subprocess_kwargs["cwd"] = cwd_str
        if os.name != "nt":
            subprocess_kwargs["start_new_session"] = True

        try:
            proc = await asyncio.create_subprocess_exec(*full_cmd, **subprocess_kwargs)
            return proc, None
        except FileNotFoundError as exc:
            missing = exc.filename or (full_cmd[0] if full_cmd else self.settings.agy_bin)
            return None, AgyTurnResult(
                conversation_id=seen_conv_id,
                response="",
                status="ERROR",
                model=model,
                duration_seconds=round(time.monotonic() - started, 3),
                error=f"Required binary not found: '{missing}'",
                upgraded_to_deep=upgraded_to_deep,
            )
        except Exception as exc:
            return None, AgyTurnResult(
                conversation_id=seen_conv_id,
                response="",
                status="ERROR",
                model=model,
                duration_seconds=round(time.monotonic() - started, 3),
                error=f"Failed to launch agy CLI: {exc}",
                upgraded_to_deep=upgraded_to_deep,
            )

    async def _run_cli_turn(
        self,
        *,
        session_key: str,
        prompt: str,
        model: str,
        conversation_id: str | None,
        disable_slash_commands: bool,
        upgraded_to_deep: bool,
        compact_prompt: str | None = None,
        timeout_seconds: int | None = None,
        on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None,
        use_persistent: bool = False,
    ) -> AgyTurnResult:
        if (
            use_persistent
            and self._stream_runner is None
            and compact_prompt is None
            and self.settings.agy_persistent_sessions
        ):
            return await self._run_persistent_turn(
                session_key=session_key,
                prompt=prompt,
                model=model,
                conversation_id=conversation_id,
                disable_slash_commands=disable_slash_commands,
                upgraded_to_deep=upgraded_to_deep,
                timeout_seconds=timeout_seconds,
                on_event=on_event,
            )
        return await self._run_oneshot_cli_turn(
            session_key=session_key,
            prompt=prompt,
            model=model,
            conversation_id=conversation_id,
            disable_slash_commands=disable_slash_commands,
            upgraded_to_deep=upgraded_to_deep,
            compact_prompt=compact_prompt,
            timeout_seconds=timeout_seconds,
            on_event=on_event,
        )

    @staticmethod
    async def _read_persistent_turn_events(
        worker: _PersistentWorker,
        acc: _TurnAccumulator,
    ) -> None:
        assert worker.proc.stdout is not None
        while True:
            raw_line = await worker.proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace")
            if await acc.consume(line):
                break

    async def _run_persistent_turn(
        self,
        *,
        session_key: str,
        prompt: str,
        model: str,
        conversation_id: str | None,
        disable_slash_commands: bool,
        upgraded_to_deep: bool,
        timeout_seconds: int | None = None,
        on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None,
    ) -> AgyTurnResult:
        started = time.monotonic()
        effective_timeout = (
            max(5, int(timeout_seconds))
            if timeout_seconds is not None
            else int(self.settings.agy_turn_timeout_seconds)
        )
        env = build_sanitized_env(self.settings)

        for attempt in range(2):
            worker = self._workers.get(session_key)
            if worker is not None and not (
                self._is_worker_alive(worker)
                and worker.model == model
                and worker.conversation_id == conversation_id
                and worker.disable_slash_commands == disable_slash_commands
            ):
                await self._evict_worker(session_key, force=not self._is_worker_alive(worker))
                worker = None

            reused_worker = worker is not None
            if worker is None:
                has_capacity = await self._evict_lru_idle_worker_if_needed(session_key)
                if not has_capacity:
                    return await self._run_oneshot_cli_turn(
                        session_key=session_key,
                        prompt=prompt,
                        model=model,
                        conversation_id=conversation_id,
                        disable_slash_commands=disable_slash_commands,
                        upgraded_to_deep=upgraded_to_deep,
                        timeout_seconds=timeout_seconds,
                        on_event=on_event,
                    )
                raw_cmd = self._build_turn_command(
                    model=model,
                    conversation_id=conversation_id,
                    disable_slash_commands=disable_slash_commands,
                    persistent=True,
                )
                full_cmd = wrap_command_for_agy_user(raw_cmd, self.settings, env)
                proc, spawn_error = await self._spawn_agy_subprocess(
                    full_cmd=full_cmd,
                    env=env,
                    stdin_pipe=asyncio.subprocess.PIPE,
                    seen_conv_id=conversation_id,
                    model=model,
                    started=started,
                    upgraded_to_deep=upgraded_to_deep,
                )
                if spawn_error is not None:
                    return spawn_error
                assert proc is not None
                worker = _PersistentWorker(
                    session_key=session_key,
                    proc=proc,
                    model=model,
                    conversation_id=conversation_id,
                    disable_slash_commands=disable_slash_commands,
                )
                worker.stderr_task = asyncio.create_task(
                    self._drain_worker_stderr(worker),
                    name=f"agy-stderr-{session_key}",
                )
                self._workers[session_key] = worker

            self._cancel_idle_timer(worker)
            worker.busy = True
            worker.last_used_at = time.monotonic()
            worker.stderr_lines.clear()
            self._cancelled_chats.discard(session_key)
            self._active_procs[session_key] = worker.proc

            acc = _TurnAccumulator(
                session_key=session_key,
                seen_conv_id=conversation_id or worker.conversation_id,
                on_event=on_event,
            )
            timed_out = False

            try:
                payload_line = (
                    json.dumps(
                        {"event": "user", "message": {"content": prompt}},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                assert worker.proc.stdin is not None
                worker.proc.stdin.write(payload_line.encode("utf-8"))
                await worker.proc.stdin.drain()
                await asyncio.wait_for(
                    self._read_persistent_turn_events(worker, acc),
                    timeout=effective_timeout,
                )
            except TimeoutError:
                timed_out = True
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if self._active_procs.get(session_key) is worker.proc:
                    self._active_procs.pop(session_key, None)
                worker.busy = False

            was_cancelled = session_key in self._cancelled_chats
            self._cancelled_chats.discard(session_key)

            if timed_out:
                if self._workers.get(session_key) is worker:
                    self._workers.pop(session_key, None)
                await self._close_worker(worker, force=True)
                return AgyTurnResult(
                    conversation_id=acc.seen_conv_id,
                    response="".join(acc.text_chunks).strip(),
                    status="ERROR",
                    model=model,
                    context_tokens=acc.last_context_tokens,
                    duration_seconds=round(time.monotonic() - started, 3),
                    error=f"agy CLI timed out after {effective_timeout}s",
                    upgraded_to_deep=upgraded_to_deep,
                )

            if acc.result_payload is None:
                if self._workers.get(session_key) is worker:
                    self._workers.pop(session_key, None)
                await self._close_worker(worker, force=True)
                if reused_worker and attempt == 0 and not was_cancelled and not acc.saw_activity:
                    logger.warning(
                        "Persistent agy worker for %s exited before producing output; respawning once",
                        session_key,
                    )
                    continue
                stderr_text = "".join(worker.stderr_lines).strip()
                return self._build_turn_result(
                    result_payload=None,
                    fallback_conv_id=acc.seen_conv_id,
                    fallback_text="".join(acc.text_chunks),
                    model=model,
                    elapsed=time.monotonic() - started,
                    upgraded_to_deep=upgraded_to_deep,
                    returncode=worker.proc.returncode if worker.proc.returncode is not None else -1,
                    stderr_text=stderr_text,
                    was_cancelled=was_cancelled,
                    context_tokens=acc.last_context_tokens,
                )

            turn_elapsed = time.monotonic() - started
            raw_usage = acc.result_payload.get("usage")
            usage = raw_usage if isinstance(raw_usage, dict) else {}
            raw_in = int(usage.get("input_tokens") or 0)
            raw_out = int(usage.get("output_tokens") or 0)
            raw_tot = int(usage.get("total_tokens") or 0)
            turn_in = (
                raw_in - worker.cumulative_input_tokens
                if raw_in >= worker.cumulative_input_tokens
                else raw_in
            )
            turn_out = (
                raw_out - worker.cumulative_output_tokens
                if raw_out >= worker.cumulative_output_tokens
                else raw_out
            )
            turn_tot = (
                raw_tot - worker.cumulative_total_tokens
                if raw_tot >= worker.cumulative_total_tokens
                else raw_tot
            )
            stderr_text = "".join(worker.stderr_lines).strip()
            result = self._build_turn_result(
                result_payload=acc.result_payload,
                fallback_conv_id=acc.seen_conv_id,
                fallback_text="".join(acc.text_chunks),
                model=model,
                elapsed=turn_elapsed,
                upgraded_to_deep=upgraded_to_deep,
                returncode=worker.proc.returncode if worker.proc.returncode is not None else 0,
                stderr_text=stderr_text,
                was_cancelled=was_cancelled,
                context_tokens=acc.last_context_tokens,
                duration_override=round(turn_elapsed, 3),
                usage_override={
                    "input_tokens": turn_in,
                    "output_tokens": turn_out,
                    "total_tokens": turn_tot,
                },
                num_turns_override=1,
            )

            if (
                result.status == "SUCCESS"
                and not was_cancelled
                and self._workers.get(session_key) is worker
                and self._is_worker_alive(worker)
            ):
                worker.cumulative_input_tokens = raw_in
                worker.cumulative_output_tokens = raw_out
                worker.cumulative_total_tokens = raw_tot
                worker.conversation_id = result.conversation_id or worker.conversation_id
                worker.turns_completed += 1
                worker.last_used_at = time.monotonic()
                self._workers[session_key] = self._workers.pop(session_key)
                self._arm_idle_timer(worker)
            else:
                if self._workers.get(session_key) is worker:
                    self._workers.pop(session_key, None)
                await self._close_worker(worker, force=not self._is_worker_alive(worker))
            return result

        raise AssertionError("Unreachable persistent worker loop exit")

    async def _run_oneshot_cli_turn(
        self,
        *,
        session_key: str,
        prompt: str,
        model: str,
        conversation_id: str | None,
        disable_slash_commands: bool,
        upgraded_to_deep: bool,
        compact_prompt: str | None = None,
        timeout_seconds: int | None = None,
        on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None,
    ) -> AgyTurnResult:
        started = time.monotonic()
        effective_timeout = (
            max(5, int(timeout_seconds))
            if timeout_seconds is not None
            else int(self.settings.agy_turn_timeout_seconds)
        )
        env = build_sanitized_env(self.settings)
        raw_cmd = self._build_turn_command(
            model=model,
            conversation_id=conversation_id,
            disable_slash_commands=disable_slash_commands,
            compact_prompt=compact_prompt,
            timeout_seconds=effective_timeout,
            persistent=False,
        )
        full_cmd = wrap_command_for_agy_user(raw_cmd, self.settings, env)
        workspace = self.settings.agy_workspace

        acc = _TurnAccumulator(
            session_key=session_key,
            seen_conv_id=conversation_id,
            on_event=on_event,
        )

        if self._stream_runner is not None:
            try:
                async for item in self._invoke_mock_stream_runner(
                    cmd=full_cmd,
                    prompt=compact_prompt if compact_prompt is not None else prompt,
                    env=env,
                    cwd=workspace,
                    session_key=session_key,
                    model=model,
                    conversation_id=conversation_id,
                ):
                    await acc.consume(item)
            except Exception as exc:
                return AgyTurnResult(
                    conversation_id=acc.seen_conv_id,
                    response="".join(acc.text_chunks).strip(),
                    status="ERROR",
                    model=model,
                    context_tokens=acc.last_context_tokens,
                    duration_seconds=round(time.monotonic() - started, 3),
                    error=str(exc),
                    upgraded_to_deep=upgraded_to_deep,
                )

            return self._build_turn_result(
                result_payload=acc.result_payload,
                fallback_conv_id=acc.seen_conv_id,
                fallback_text="".join(acc.text_chunks),
                model=model,
                elapsed=time.monotonic() - started,
                upgraded_to_deep=upgraded_to_deep,
                returncode=0,
                stderr_text="",
                was_cancelled=False,
                context_tokens=acc.last_context_tokens,
            )

        # Real one-shot subprocess execution
        self._cancelled_chats.discard(session_key)
        proc, spawn_error = await self._spawn_agy_subprocess(
            full_cmd=full_cmd,
            env=env,
            stdin_pipe=asyncio.subprocess.PIPE
            if compact_prompt is None
            else asyncio.subprocess.DEVNULL,
            seen_conv_id=acc.seen_conv_id,
            model=model,
            started=started,
            upgraded_to_deep=upgraded_to_deep,
        )
        if spawn_error is not None:
            return spawn_error
        assert proc is not None

        self._active_procs[session_key] = proc
        stderr_chunks: list[bytes] = []

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            while True:
                data = await proc.stderr.read(4096)
                if not data:
                    break
                stderr_chunks.append(data)

        stderr_task = asyncio.create_task(_drain_stderr())

        async def _stream_stdout() -> None:
            if compact_prompt is None and proc.stdin is not None:
                try:
                    proc.stdin.write(prompt.encode("utf-8"))
                    await proc.stdin.drain()
                    proc.stdin.close()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            if proc.stdout is not None:
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace")
                    await acc.consume(line)

            await proc.wait()

        timed_out = False
        hard_timeout = max(5, effective_timeout) + 15
        try:
            await asyncio.wait_for(_stream_stdout(), timeout=hard_timeout)
        except TimeoutError:
            timed_out = True
            self._signal_process(proc, force=False)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                self._signal_process(proc, force=True)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
        finally:
            if self._active_procs.get(session_key) is proc:
                self._active_procs.pop(session_key, None)
            try:
                await asyncio.wait_for(stderr_task, timeout=2.0)
            except Exception:
                stderr_task.cancel()

        was_cancelled = session_key in self._cancelled_chats
        self._cancelled_chats.discard(session_key)
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()

        if timed_out:
            return AgyTurnResult(
                conversation_id=acc.seen_conv_id,
                response="".join(acc.text_chunks).strip(),
                status="ERROR",
                model=model,
                context_tokens=acc.last_context_tokens,
                duration_seconds=round(time.monotonic() - started, 3),
                error=f"agy CLI timed out after {effective_timeout}s",
                upgraded_to_deep=upgraded_to_deep,
            )

        return self._build_turn_result(
            result_payload=acc.result_payload,
            fallback_conv_id=acc.seen_conv_id,
            fallback_text="".join(acc.text_chunks),
            model=model,
            elapsed=time.monotonic() - started,
            upgraded_to_deep=upgraded_to_deep,
            returncode=proc.returncode if proc.returncode is not None else -1,
            stderr_text=stderr_text,
            was_cancelled=was_cancelled,
            context_tokens=acc.last_context_tokens,
        )

    @staticmethod
    def _build_turn_result(
        *,
        result_payload: dict[str, Any] | None,
        fallback_conv_id: str | None,
        fallback_text: str,
        model: str,
        elapsed: float,
        upgraded_to_deep: bool,
        returncode: int,
        stderr_text: str,
        was_cancelled: bool,
        context_tokens: int = 0,
        duration_override: float | None = None,
        usage_override: dict[str, int] | None = None,
        num_turns_override: int | None = None,
    ) -> AgyTurnResult:
        if result_payload is not None:
            raw_usage = result_payload.get("usage")
            usage = (
                usage_override
                if usage_override is not None
                else (raw_usage if isinstance(raw_usage, dict) else {})
            )
            conv_id = result_payload.get("conversation_id") or fallback_conv_id
            status = str(
                result_payload.get("status") or ("INTERRUPTED" if was_cancelled else "SUCCESS")
            )
            if was_cancelled and status == "SUCCESS":
                status = "INTERRUPTED"
            response = result_payload.get("response")
            if response is None or (isinstance(response, str) and not response and fallback_text):
                response_text = fallback_text
            else:
                response_text = str(response)
            error_val = result_payload.get("error")
            error_text = str(error_val).strip() if error_val else None
            if not error_text and status not in {"SUCCESS", "OK"} and stderr_text:
                error_text = stderr_text[:500]
            duration = (
                duration_override
                if duration_override is not None
                else float(result_payload.get("duration_seconds") or round(elapsed, 3))
            )
            num_turns = (
                num_turns_override
                if num_turns_override is not None
                else int(result_payload.get("num_turns") or 1)
            )
            return AgyTurnResult(
                conversation_id=str(conv_id) if conv_id else None,
                response=response_text.strip(),
                status=status,
                model=model,
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
                context_tokens=context_tokens,
                num_turns=num_turns,
                duration_seconds=duration,
                error=error_text,
                upgraded_to_deep=upgraded_to_deep,
            )

        if was_cancelled:
            return AgyTurnResult(
                conversation_id=fallback_conv_id,
                response=fallback_text.strip(),
                status="INTERRUPTED",
                model=model,
                context_tokens=context_tokens,
                duration_seconds=round(elapsed, 3),
                error="Cancelled by user",
                upgraded_to_deep=upgraded_to_deep,
            )

        if returncode != 0:
            detail = stderr_text or f"agy CLI exited with code {returncode}"
            return AgyTurnResult(
                conversation_id=fallback_conv_id,
                response=fallback_text.strip(),
                status="ERROR",
                model=model,
                context_tokens=context_tokens,
                duration_seconds=round(elapsed, 3),
                error=detail[:500],
                upgraded_to_deep=upgraded_to_deep,
            )

        return AgyTurnResult(
            conversation_id=fallback_conv_id,
            response=fallback_text.strip(),
            status="SUCCESS" if fallback_text.strip() else "ERROR",
            model=model,
            context_tokens=context_tokens,
            num_turns=1 if fallback_text.strip() else 0,
            duration_seconds=round(elapsed, 3),
            error=None if fallback_text.strip() else "agy CLI produced no result event",
            upgraded_to_deep=upgraded_to_deep,
        )

    async def run_turn(
        self,
        chat_id: int | str,
        prompt: str,
        *,
        model_override: str | None = None,
        force_deep: bool = False,
        stateless: bool = False,
        disable_slash_commands: bool = False,
        timeout_seconds: int | None = None,
        on_event: Callable[[AgyStreamEvent], Awaitable[None]] | None = None,
    ) -> AgyTurnResult:
        """Execute a single Assistant turn with per-chat lock & lane-isolated concurrency."""
        session_key = normalize_session_key(chat_id)
        self._ensure_db()

        if stateless:
            async with self._background_semaphore:
                with self._track_active_session(session_key, interactive=False):
                    selected_model = (
                        resolve_model_name(model_override, self.settings.agy_routine_model)
                        if model_override
                        else (
                            self.settings.agy_deep_model
                            if force_deep
                            else self.settings.agy_chat_model
                        )
                    )
                    return await self._run_cli_turn(
                        session_key=session_key,
                        prompt=prompt,
                        model=selected_model,
                        conversation_id=None,
                        disable_slash_commands=disable_slash_commands,
                        upgraded_to_deep=bool(force_deep and not model_override),
                        timeout_seconds=timeout_seconds,
                        on_event=on_event,
                    )

        chat_lock = self._get_chat_lock(session_key)
        async with chat_lock:
            session = self.get_session(session_key)
            upgraded_to_deep = False
            if model_override:
                selected_model = resolve_model_name(model_override, self.settings.agy_chat_model)
            elif force_deep or should_upgrade_to_deep(prompt):
                selected_model = self.settings.agy_deep_model
                upgraded_to_deep = True
            else:
                selected_model = session.active_model or self.settings.agy_chat_model

            async with self._interactive_semaphore:
                with self._track_active_session(session_key, interactive=True):
                    is_one_off_model = bool(model_override) or upgraded_to_deep
                    use_persistent = self.settings.agy_persistent_sessions and not is_one_off_model
                    if not use_persistent:
                        await self._evict_worker(session_key, force=False)
                    result = await self._run_cli_turn(
                        session_key=session_key,
                        prompt=prompt,
                        model=selected_model,
                        conversation_id=session.conversation_id,
                        disable_slash_commands=disable_slash_commands,
                        upgraded_to_deep=upgraded_to_deep,
                        timeout_seconds=timeout_seconds,
                        on_event=on_event,
                        use_persistent=use_persistent,
                    )

            if result.conversation_id:
                session.conversation_id = result.conversation_id
            if result.status == "SUCCESS":
                session.last_input_tokens = (
                    result.context_tokens if result.context_tokens > 0 else result.input_tokens
                )
                session.turn_count += 1
            session.updated_at = _utc_now_iso()
            self._save_session(session_key, session)

        return result

    async def compact_session(
        self,
        chat_id: int | str,
        instructions: str = "保留当前活跃话题、核心结论、待办与关键细节",
    ) -> AgyTurnResult:
        """Compact the active conversation for `chat_id` via headless `/compact`."""
        session_key = normalize_session_key(chat_id)
        self._ensure_db()
        compact_model = resolve_model_name(
            (self.settings.agy_compact_model or "").strip() or None,
            "gemini-4-hydrogen-medium",
        )
        chat_lock = self._get_chat_lock(session_key)
        async with chat_lock:
            session = self.get_session(session_key)
            if not session.conversation_id:
                return AgyTurnResult(
                    conversation_id=None,
                    response="当前尚无活跃对话，无需压缩。",
                    status="NOOP",
                    model=compact_model,
                )

            compact_text = (
                f"/compact {instructions.strip()}" if instructions.strip() else "/compact"
            )
            await self._evict_worker(session_key, force=False)
            async with self._background_semaphore:
                with self._track_active_session(session_key, interactive=False):
                    result = await self._run_cli_turn(
                        session_key=session_key,
                        prompt=compact_text,
                        model=compact_model,
                        conversation_id=session.conversation_id,
                        disable_slash_commands=False,
                        upgraded_to_deep=False,
                        compact_prompt=compact_text,
                    )

            if result.conversation_id:
                session.conversation_id = result.conversation_id
            if result.status == "SUCCESS":
                session.last_input_tokens = (
                    result.context_tokens if result.context_tokens > 0 else result.input_tokens
                )
            session.updated_at = _utc_now_iso()
            self._save_session(session_key, session)
            return result
