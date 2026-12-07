"""SQLite-persisted Proactive Jobs scheduler for the AGY Personal Assistant (ADR-0004)."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import sqlite3
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

from pydantic import BaseModel, Field, model_validator

from app.agy_runner import AgyRunner, resolve_model_name
from app.backends import ChatBackend, get_backend_name, is_backend_enabled
from app.briefing_service import (
    DAILY_BRIEFING_JOB_NAME,
    DEFAULT_DAILY_BRIEFING_PROMPT,
)
from app.channels.base import (
    extract_legacy_telegram_chat_id,
    normalize_session_key,
    parse_session_key,
)
from app.config import Settings

if TYPE_CHECKING:
    from app.briefing_service import DailyBriefingService

logger = logging.getLogger(__name__)

# Asia/Shanghai (UTC+8, no DST) — fixed offset avoids missing tzdata on Windows.
SHANGHAI_TZ = timezone(timedelta(hours=8))

_WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}

# Standard cron DOW uses 0/7=Sun, 1=Mon .. 6=Sat.
_CRON_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

_CRON_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

DEFAULT_MORNING_BRIEF_PROMPT = (
    "请执行早报例行任务（参考 morning-brief 技能）："
    "结合 MEMORY.md、昨天的 memory/YYYY-MM-DD.md、wechat-kb 近期收藏的文章与 agy-scheduler 今天的提醒，"
    "用温暖精炼的语言整理一份今日早报发给用户。"
    "如果确实没有任何值得打扰的信息，仅回复 HEARTBEAT_OK。"
)

DEFAULT_NIGHTLY_MEMORY_PROMPT = (
    "请执行夜间记忆整理任务（参考 memory-distill 技能）："
    "检查今天（以及必要时昨天）的 memory/YYYY-MM-DD.md，"
    "将真正长期稳定、值得记住的新事实、偏好或活跃项目进展精炼同步到 MEMORY.md（保持 MEMORY.md 严格小于 6 KB），"
    "不要重复堆砌琐碎流水账。完成后如无需主动打扰用户，仅回复 HEARTBEAT_OK。"
)


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(UTC)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=UTC)
    return now_utc.astimezone(UTC)


def _utc_now_iso(now_utc: datetime | None = None) -> str:
    return _utc_now(now_utc).isoformat(timespec="seconds")


def _canonical_session_key(session_key: str) -> tuple[str, str | None, str]:
    channel, scope, target = parse_session_key(session_key)
    return (channel.strip().lower(), scope.strip().lower() if scope else None, target)


def _normalize_delivery_targets(primary: str, targets: Sequence[str] | None = None) -> list[str]:
    result: list[str] = []
    seen: set[tuple[str, str | None, str]] = set()
    candidates: list[str] = []
    if primary.strip():
        candidates.append(primary)
    if targets:
        candidates.extend(targets)
    for raw in candidates:
        normalized = normalize_session_key(raw)
        canon = _canonical_session_key(normalized)
        if canon not in seen:
            seen.add(canon)
            result.append(normalized)
    return result


class ScheduledJob(BaseModel):
    """A persisted one-shot reminder or recurring Proactive Job."""

    id: str
    chat_id: int = 0
    target_session_key: str = ""
    delivery_targets: list[str] = Field(default_factory=list)
    name: str
    job_type: str  # "once" | "cron"
    schedule_expr: str
    prompt: str
    model: str
    enabled: bool = True
    next_run_at: str | None = None
    last_run_at: str | None = None
    created_at: str

    @model_validator(mode="after")
    def sync_target(self) -> Self:
        normalized_targets = _normalize_delivery_targets("", self.delivery_targets)
        if self.target_session_key:
            self.target_session_key = normalize_session_key(self.target_session_key)
        elif self.chat_id != 0:
            self.target_session_key = normalize_session_key(self.chat_id)
        elif normalized_targets:
            self.target_session_key = normalized_targets[0]

        if self.target_session_key:
            self.delivery_targets = _normalize_delivery_targets(
                self.target_session_key, normalized_targets
            )
            self.chat_id = extract_legacy_telegram_chat_id(self.target_session_key) or 0
        else:
            self.delivery_targets = []
            self.chat_id = 0
        return self


def _parse_hhmm(raw: str) -> tuple[int, int]:
    match = _HHMM_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Invalid HH:MM time expression: {raw!r}")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range in expression: {raw!r}")
    return hour, minute


def _parse_weekday_spec(spec: str) -> set[int]:
    token = spec.strip().lower()
    if token in {"daily", "everyday", "*"}:
        return {0, 1, 2, 3, 4, 5, 6}
    if token in {"weekdays", "weekday"}:
        return {0, 1, 2, 3, 4}
    if token in {"weekends", "weekend"}:
        return {5, 6}

    days: set[int] = set()
    for part in token.split(","):
        item = part.strip()
        if not item:
            continue
        if "-" in item:
            start_s, end_s = item.split("-", 1)
            if start_s not in _WEEKDAY_MAP or end_s not in _WEEKDAY_MAP:
                raise ValueError(f"Unknown weekday range: {item!r}")
            s = _WEEKDAY_MAP[start_s]
            e = _WEEKDAY_MAP[end_s]
            if s <= e:
                days.update(range(s, e + 1))
            else:
                days.update(range(s, 7))
                days.update(range(0, e + 1))
        else:
            if item not in _WEEKDAY_MAP:
                raise ValueError(f"Unknown weekday: {item!r}")
            days.add(_WEEKDAY_MAP[item])
    if not days:
        raise ValueError(f"Empty weekday specification: {spec!r}")
    return days


def _parse_cron_field(
    field: str,
    min_val: int,
    max_val: int,
    *,
    names: dict[str, int] | None = None,
    wrap_seven_to_zero: bool = False,
) -> tuple[set[int], bool]:
    """Parse one standard cron field into `(allowed_values, is_wildcard)`."""
    raw = field.strip().lower()
    if not raw:
        raise ValueError("Empty cron field")

    if raw == "*":
        return set(range(min_val, max_val + 1)), True

    def _parse_atom(atom: str) -> int:
        if names and atom in names:
            val = names[atom]
        else:
            val = int(atom)
        if wrap_seven_to_zero and val == 7:
            val = 0
        if not (min_val <= val <= max_val):
            raise ValueError(f"Cron value {val} out of range [{min_val}, {max_val}]")
        return val

    values: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Empty item in cron field {field!r}")

        step = 1
        if "/" in part:
            range_part, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron step must be positive in {field!r}")
        else:
            range_part = part

        if range_part == "*":
            start, end = min_val, max_val
        elif "-" in range_part:
            start_s, end_s = range_part.split("-", 1)
            start = _parse_atom(start_s)
            end = _parse_atom(end_s)
            if start > end:
                raise ValueError(f"Cron range start > end in {field!r}")
        else:
            val = _parse_atom(range_part)
            if "/" in part:
                start, end = val, max_val
            else:
                values.add(val)
                continue

        values.update(range(start, end + 1, step))

    if not values:
        raise ValueError(f"Cron field produced no values: {field!r}")
    return values, False


def _next_five_field_cron(expr: str, now_local: datetime) -> datetime:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5 cron fields, got {len(parts)}: {expr!r}")

    minutes, _ = _parse_cron_field(parts[0], 0, 59)
    hours, _ = _parse_cron_field(parts[1], 0, 23)
    doms, dom_wild = _parse_cron_field(parts[2], 1, 31)
    months, _ = _parse_cron_field(parts[3], 1, 12, names=_CRON_MONTH_NAMES)
    cron_dows, dow_wild = _parse_cron_field(
        parts[4], 0, 6, names=_CRON_DOW_NAMES, wrap_seven_to_zero=True
    )
    # Map cron DOW (0=Sun, 1=Mon..6=Sat) to Python weekday (0=Mon..6=Sun).
    py_dows = {(d - 1) % 7 for d in cron_dows}

    sorted_minutes = sorted(minutes)
    sorted_hours = sorted(hours)

    start = now_local.replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_year = start.year + 5

    candidate = start
    while candidate.year <= max_year:
        if candidate.month not in months:
            if candidate.month == 12:
                candidate = candidate.replace(
                    year=candidate.year + 1, month=1, day=1, hour=0, minute=0
                )
            else:
                candidate = candidate.replace(month=candidate.month + 1, day=1, hour=0, minute=0)
            continue

        dom_match = candidate.day in doms
        dow_match = candidate.weekday() in py_dows
        if dom_wild and dow_wild:
            day_ok = True
        elif dom_wild:
            day_ok = dow_match
        elif dow_wild:
            day_ok = dom_match
        else:
            day_ok = dom_match or dow_match

        if not day_ok:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if candidate.hour not in hours:
            next_hours = [h for h in sorted_hours if h > candidate.hour]
            if next_hours:
                candidate = candidate.replace(hour=next_hours[0], minute=sorted_minutes[0])
            else:
                candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        next_mins = [m for m in sorted_minutes if m >= candidate.minute]
        if next_mins:
            return candidate.replace(minute=next_mins[0])

        next_hours = [h for h in sorted_hours if h > candidate.hour]
        if next_hours:
            candidate = candidate.replace(hour=next_hours[0], minute=sorted_minutes[0])
        else:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)

    raise ValueError(f"Could not find next occurrence for cron expression: {expr!r}")


def _parse_once_timestamp(schedule_expr: str) -> datetime:
    raw = schedule_expr.strip()
    if not raw:
        raise ValueError("Empty timestamp for 'once' job")
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO timestamp for 'once' job: {schedule_expr!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(UTC)


def compute_next_run(
    job_type: str,
    schedule_expr: str,
    now_utc: datetime | None = None,
) -> str | None:
    """Compute the next UTC ISO-8601 run timestamp in Asia/Shanghai (`UTC+8`) semantics.

    Supported formats:
    - `once`: ISO-8601 timestamp (naive timestamps interpreted as Asia/Shanghai).
    - `cron`:
      - `"HH:MM"` (daily in Asia/Shanghai)
      - `"mon,wed,fri HH:MM"` / `"weekdays HH:MM"` (weekly days + time in Asia/Shanghai)
      - Standard 5-field cron `"M H DOM MON DOW"` (evaluated in Asia/Shanghai)
    """
    ref_utc = _utc_now(now_utc)
    kind = (job_type or "").strip().lower()
    expr = (schedule_expr or "").strip()
    if not expr:
        raise ValueError("Schedule expression must not be empty")

    if kind == "once":
        target_utc = _parse_once_timestamp(expr)
        return target_utc.isoformat(timespec="seconds")

    if kind != "cron":
        raise ValueError(f"Unsupported job_type: {job_type!r}")

    now_local = ref_utc.astimezone(SHANGHAI_TZ)

    # Format 1: daily "HH:MM"
    if _HHMM_RE.match(expr):
        hour, minute = _parse_hhmm(expr)
        candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now_local:
            candidate += timedelta(days=1)
        return candidate.astimezone(UTC).isoformat(timespec="seconds")

    tokens = expr.split()

    # Format 2: "<weekdays> HH:MM" (e.g. "mon,wed,fri 09:00")
    if len(tokens) == 2 and _HHMM_RE.match(tokens[1]):
        weekdays = _parse_weekday_spec(tokens[0])
        hour, minute = _parse_hhmm(tokens[1])
        base = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        for day_offset in range(0, 8):
            candidate = base + timedelta(days=day_offset)
            if candidate.weekday() in weekdays and candidate > now_local:
                return candidate.astimezone(UTC).isoformat(timespec="seconds")
        raise ValueError(f"Could not compute next run for weekly expression: {expr!r}")

    # Format 3: standard 5-field cron "M H DOM MON DOW"
    if len(tokens) == 5:
        candidate = _next_five_field_cron(expr, now_local)
        return candidate.astimezone(UTC).isoformat(timespec="seconds")

    raise ValueError(
        f"Unsupported cron schedule expression {expr!r}. "
        "Use 'HH:MM', 'mon,wed,fri HH:MM', or standard 5-field 'M H DOM MON DOW'."
    )


def should_suppress_proactive_output(text: str) -> bool:
    """Return True when a Proactive Job response is empty or the `HEARTBEAT_OK` sentinel."""
    cleaned = (text or "").strip().strip("`\"'").strip()
    if not cleaned:
        return True
    normalized = cleaned.rstrip(".。!！").strip().upper()
    return normalized == "HEARTBEAT_OK"


class ProactiveScheduler:
    """SQLite-backed Proactive Job scheduler sharing `AgyRunner`'s global concurrency lock."""

    def __init__(
        self,
        settings: Settings,
        runner: ChatBackend | AgyRunner,
        notify_callback: Callable[[int, str], Awaitable[bool | None]]
        | Callable[[str, str], Awaitable[bool | None]]
        | None = None,
        poll_interval_seconds: float = 15.0,
        *,
        notify_session_callback: Callable[[str, str], Awaitable[None]] | None = None,
        notify_targets_callback: Callable[[list[str], str], Awaitable[None]] | None = None,
        briefing_service: DailyBriefingService | None = None,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.notify_callback = notify_callback
        self.notify_session_callback = notify_session_callback
        self.notify_targets_callback = notify_targets_callback
        self.briefing_service = briefing_service
        self.poll_interval_seconds = max(0.5, float(poll_interval_seconds))

        self._db_lock = threading.RLock()
        self._db_initialized = False
        self._task: asyncio.Task[None] | None = None
        self._retry_tasks: set[asyncio.Task[None]] = set()

    @property
    def db_path(self) -> Path:
        return self.settings.assistant_db_path

    @property
    def default_chat_id(self) -> int | None:
        """Return the first configured Telegram user ID in deterministic order, if any."""
        for part in (self.settings.allowed_telegram_user_ids or "").split(","):
            raw = part.strip()
            if not raw:
                continue
            try:
                return int(raw)
            except ValueError:
                continue
        return None

    @property
    def default_session_key(self) -> str | None:
        return self.settings.primary_telegram_session_key

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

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
        """Initialize the `proactive_jobs` table in `assistant.sqlite3`."""
        with self._db_lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS proactive_jobs (
                        id TEXT PRIMARY KEY,
                        chat_id INTEGER NOT NULL DEFAULT 0,
                        target_session_key TEXT NOT NULL DEFAULT '',
                        delivery_targets TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL,
                        job_type TEXT NOT NULL,
                        schedule_expr TEXT NOT NULL,
                        prompt TEXT NOT NULL,
                        model TEXT NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        next_run_at TEXT,
                        last_run_at TEXT,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(proactive_jobs)")}
                if "target_session_key" not in columns:
                    conn.execute("ALTER TABLE proactive_jobs ADD COLUMN target_session_key TEXT")
                if "delivery_targets" not in columns:
                    conn.execute(
                        "ALTER TABLE proactive_jobs ADD COLUMN delivery_targets TEXT NOT NULL DEFAULT ''"
                    )
                conn.execute(
                    """
                    UPDATE proactive_jobs
                    SET target_session_key = 'telegram:' || CAST(chat_id AS TEXT)
                    WHERE target_session_key IS NULL OR target_session_key = ''
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_proactive_jobs_due
                    ON proactive_jobs(enabled, next_run_at);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_proactive_jobs_target
                    ON proactive_jobs(target_session_key);
                    """
                )
            self._db_initialized = True

    def _ensure_db(self) -> None:
        if not self._db_initialized:
            self.init_db()

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> ScheduledJob:
        raw_targets = row["delivery_targets"] if "delivery_targets" in row.keys() else ""
        parsed_targets: list[str] = []
        if isinstance(raw_targets, str) and raw_targets.strip():
            try:
                loaded = json.loads(raw_targets)
                if isinstance(loaded, list):
                    parsed_targets = [
                        item.strip() for item in loaded if isinstance(item, str) and item.strip()
                    ]
            except ValueError:
                parsed_targets = []
        return ScheduledJob(
            id=str(row["id"]),
            chat_id=int(row["chat_id"]),
            target_session_key=row["target_session_key"],
            delivery_targets=parsed_targets,
            name=str(row["name"]),
            job_type=str(row["job_type"]),
            schedule_expr=str(row["schedule_expr"]),
            prompt=str(row["prompt"]),
            model=str(row["model"]),
            enabled=bool(row["enabled"]),
            next_run_at=row["next_run_at"] or None,
            last_run_at=row["last_run_at"] or None,
            created_at=str(row["created_at"]),
        )

    def seed_default_jobs(self) -> list[ScheduledJob]:
        """Seed default Proactive Jobs (`morning-brief`, `nightly-memory-distill`, opt-in `daily-briefing`)."""
        self._ensure_db()
        existing_by_name = {job.name: job for job in self.list_jobs()}
        seeded: list[ScheduledJob] = []

        morning_targets = self.settings.resolved_morning_brief_targets
        if "morning-brief" not in existing_by_name:
            if morning_targets:
                job = self._insert_job(
                    target_session_key=morning_targets[0],
                    delivery_targets=morning_targets,
                    name="morning-brief",
                    job_type="cron",
                    schedule_expr=self.settings.morning_brief_time,
                    prompt=DEFAULT_MORNING_BRIEF_PROMPT,
                    model=self.settings.agy_routine_model,
                    enabled=bool(self.settings.morning_brief_enabled),
                )
                seeded.append(job)
        elif self.settings.morning_brief_target_session_keys.strip() and morning_targets:
            existing_morning = existing_by_name["morning-brief"]
            existing_canons = [
                _canonical_session_key(target) for target in existing_morning.delivery_targets
            ]
            desired_canons = [_canonical_session_key(target) for target in morning_targets]
            if existing_canons != desired_canons:
                self.update_job_targets(existing_morning.id, morning_targets)
                logger.info(
                    "Updated morning-brief delivery targets to %s",
                    ", ".join(morning_targets),
                )

        nightly_target = self.default_session_key or self.settings.primary_qq_session_key
        if nightly_target is not None and "nightly-memory-distill" not in existing_by_name:
            job = self._insert_job(
                target_session_key=nightly_target,
                name="nightly-memory-distill",
                job_type="cron",
                schedule_expr=self.settings.nightly_memory_time,
                prompt=DEFAULT_NIGHTLY_MEMORY_PROMPT,
                model=self.settings.agy_routine_model,
                enabled=True,
            )
            seeded.append(job)

        briefing_target = self.settings.resolved_daily_briefing_target
        if (
            self.settings.daily_briefing_enabled
            and briefing_target is not None
            and DAILY_BRIEFING_JOB_NAME not in existing_by_name
        ):
            job = self._insert_job(
                target_session_key=briefing_target,
                name=DAILY_BRIEFING_JOB_NAME,
                job_type="cron",
                schedule_expr=self.settings.daily_briefing_time,
                prompt=DEFAULT_DAILY_BRIEFING_PROMPT,
                model=self.settings.resolved_daily_briefing_model,
                enabled=True,
            )
            seeded.append(job)

        return seeded

    def _insert_job(
        self,
        *,
        target_session_key: str | None,
        chat_id: int | str | None = None,
        delivery_targets: Sequence[str] | None = None,
        name: str,
        job_type: str,
        schedule_expr: str,
        prompt: str,
        model: str | None = None,
        enabled: bool = True,
    ) -> ScheduledJob:
        normalized_extra = (
            _normalize_delivery_targets("", delivery_targets) if delivery_targets else []
        )
        target = target_session_key if target_session_key is not None else chat_id
        if target is None:
            if not normalized_extra:
                raise ValueError("A target_session_key or chat_id is required")
            session_key = normalized_extra[0]
        else:
            session_key = normalize_session_key(target)
        resolved_targets = _normalize_delivery_targets(session_key, normalized_extra)
        self._ensure_db()
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Job name must not be empty")
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise ValueError("Job prompt must not be empty")

        next_run_at = compute_next_run(job_type, schedule_expr)
        resolved_model = resolve_model_name(model, self.settings.agy_routine_model)
        now_iso = _utc_now_iso()
        job = ScheduledJob(
            id=f"job_{uuid.uuid4().hex[:8]}",
            target_session_key=session_key,
            delivery_targets=resolved_targets,
            name=cleaned_name,
            job_type=job_type,
            schedule_expr=schedule_expr.strip(),
            prompt=cleaned_prompt,
            model=resolved_model,
            enabled=enabled,
            next_run_at=next_run_at,
            last_run_at=None,
            created_at=now_iso,
        )

        with self._db_lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO proactive_jobs (
                        id, chat_id, target_session_key, delivery_targets, name, job_type,
                        schedule_expr, prompt, model, enabled, next_run_at, last_run_at, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.id,
                        job.chat_id,
                        job.target_session_key,
                        json.dumps(job.delivery_targets, ensure_ascii=False),
                        job.name,
                        job.job_type,
                        job.schedule_expr,
                        job.prompt,
                        job.model,
                        1 if job.enabled else 0,
                        job.next_run_at,
                        job.last_run_at,
                        job.created_at,
                    ),
                )
        return job

    def update_job_targets(
        self, job_id: str, delivery_targets: Sequence[str]
    ) -> ScheduledJob | None:
        """Update the delivery targets for an existing Proactive Job."""
        targets = _normalize_delivery_targets("", delivery_targets)
        if not targets:
            raise ValueError("At least one delivery target is required")
        self._ensure_db()
        primary = targets[0]
        chat_id = extract_legacy_telegram_chat_id(primary) or 0
        serialized = json.dumps(targets, ensure_ascii=False)
        with self._db_lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE proactive_jobs
                    SET chat_id = ?, target_session_key = ?, delivery_targets = ?
                    WHERE id = ?
                    """,
                    (chat_id, primary, serialized, job_id),
                )
                if cur.rowcount == 0:
                    return None
        return self.get_job(job_id)

    def list_jobs(
        self, chat_id: int | str | None = None, *, target_session_key: str | None = None
    ) -> list[ScheduledJob]:
        """List persisted Proactive Jobs, optionally filtered by destination."""
        target = target_session_key if target_session_key is not None else chat_id
        self._ensure_db()
        with self._db_lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM proactive_jobs
                    ORDER BY created_at ASC, id ASC
                    """
                ).fetchall()
        jobs = [self._row_to_job(row) for row in rows]
        if target is None:
            return jobs
        target_canon = _canonical_session_key(normalize_session_key(target))
        return [
            job
            for job in jobs
            if any(_canonical_session_key(item) == target_canon for item in job.delivery_targets)
        ]

    def get_job(self, job_id: str) -> ScheduledJob | None:
        """Fetch a single Proactive Job by ID, or None if not found."""
        self._ensure_db()
        with self._db_lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM proactive_jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def add_once_job(
        self,
        chat_id: int | str | None = None,
        name: str = "",
        run_at_iso: str = "",
        prompt: str = "",
        model: str | None = None,
        *,
        target_session_key: str | None = None,
        delivery_targets: Sequence[str] | None = None,
    ) -> ScheduledJob:
        """Create and persist a one-shot Proactive Job."""
        return self._insert_job(
            chat_id=chat_id,
            target_session_key=target_session_key,
            delivery_targets=delivery_targets,
            name=name,
            job_type="once",
            schedule_expr=run_at_iso,
            prompt=prompt,
            model=model,
            enabled=True,
        )

    def add_cron_job(
        self,
        chat_id: int | str | None = None,
        name: str = "",
        cron_expr: str = "",
        prompt: str = "",
        model: str | None = None,
        *,
        target_session_key: str | None = None,
        delivery_targets: Sequence[str] | None = None,
    ) -> ScheduledJob:
        """Create and persist a recurring Proactive Job."""
        return self._insert_job(
            chat_id=chat_id,
            target_session_key=target_session_key,
            delivery_targets=delivery_targets,
            name=name,
            job_type="cron",
            schedule_expr=cron_expr,
            prompt=prompt,
            model=model,
            enabled=True,
        )

    def delete_job(self, job_id: str) -> bool:
        """Delete a Proactive Job by ID. Returns True if a row was deleted."""
        self._ensure_db()
        with self._db_lock:
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM proactive_jobs WHERE id = ?", (job_id,))
                return cur.rowcount > 0

    def toggle_job(self, job_id: str) -> ScheduledJob | None:
        """Enable or disable a Proactive Job by ID, recomputing `next_run_at` when re-enabled."""
        self._ensure_db()
        job = self.get_job(job_id)
        if job is None:
            return None

        new_enabled = not job.enabled
        next_run_at = job.next_run_at
        if new_enabled:
            if job.job_type == "cron":
                next_run_at = compute_next_run("cron", job.schedule_expr)
            elif not next_run_at:
                next_run_at = compute_next_run("once", job.schedule_expr)

        with self._db_lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE proactive_jobs
                    SET enabled = ?, next_run_at = ?
                    WHERE id = ?
                    """,
                    (1 if new_enabled else 0, next_run_at, job_id),
                )
        return self.get_job(job_id)

    def _mark_job_scheduled_run(self, job: ScheduledJob, now_utc: datetime) -> None:
        now_iso = _utc_now_iso(now_utc)
        if job.job_type == "once":
            new_enabled = 0
            next_run = None
        else:
            new_enabled = 1 if job.enabled else 0
            next_run = compute_next_run("cron", job.schedule_expr, now_utc=now_utc)

        with self._db_lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE proactive_jobs
                    SET enabled = ?, next_run_at = ?, last_run_at = ?
                    WHERE id = ?
                    """,
                    (new_enabled, next_run, now_iso, job.id),
                )

    def _touch_last_run(self, job_id: str, now_utc: datetime) -> None:
        with self._db_lock:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE proactive_jobs SET last_run_at = ? WHERE id = ?",
                    (_utc_now_iso(now_utc), job_id),
                )

    async def _notify_job(self, job: ScheduledJob, output: str) -> None:
        targets = (
            list(job.delivery_targets)
            if job.delivery_targets
            else ([job.target_session_key] if job.target_session_key else [])
        )
        if not targets:
            return

        if self.notify_targets_callback is not None:
            await self.notify_targets_callback(targets, output)
            return

        if self.notify_session_callback is not None:
            for target in targets:
                try:
                    await self.notify_session_callback(target, output)
                except Exception as exc:
                    logger.warning(
                        "Proactive notification failed for job %s (session %s): %s",
                        job.id,
                        target,
                        exc,
                    )
            return

        callback = self.notify_callback
        if callback is None:
            return
        try:
            first_param = next(
                (
                    param
                    for param in inspect.signature(callback).parameters.values()
                    if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
                ),
                None,
            )
        except (TypeError, ValueError):
            first_param = None

        annotation = first_param.annotation if first_param is not None else None
        session_aware = first_param is not None and (
            first_param.name in {"session_key", "target_session_key"} or annotation in (str, "str")
        )
        for target in targets:
            legacy_chat_id = extract_legacy_telegram_chat_id(target)
            try:
                if not session_aware and legacy_chat_id is not None:
                    await cast(Callable[[int, str], Awaitable[bool | None]], callback)(
                        legacy_chat_id, output
                    )
                elif not session_aware and annotation in (int, "int"):
                    logger.warning(
                        "Skipping Telegram callback for job %s targeting %s", job.id, target
                    )
                else:
                    await cast(Callable[[str, str], Awaitable[bool | None]], callback)(
                        target, output
                    )
            except Exception as exc:
                logger.warning(
                    "Proactive notification failed for job %s (session %s): %s",
                    job.id,
                    target,
                    exc,
                )

    def _schedule_briefing_retry(self, job: ScheduledJob, *, delay_seconds: float) -> None:
        delay = max(0.0, float(delay_seconds))

        async def _retry() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                await self._execute_job(job, advance_schedule=False, allow_retry=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Daily Briefing retry failed for job %s: %s", job.id, exc)

        task = asyncio.create_task(_retry(), name=f"daily-briefing-retry-{job.id}")
        self._retry_tasks.add(task)
        task.add_done_callback(self._retry_tasks.discard)

    async def _execute_job(
        self,
        job: ScheduledJob,
        *,
        advance_schedule: bool,
        now_utc: datetime | None = None,
        allow_retry: bool = True,
    ) -> str:
        run_ts = _utc_now(now_utc)
        if advance_schedule:
            self._mark_job_scheduled_run(job, run_ts)
        else:
            self._touch_last_run(job.id, run_ts)

        if not is_backend_enabled(self.runner):
            logger.info(
                "Skipping proactive job %s (%s): AI backend %r is disabled.",
                job.id,
                job.name,
                get_backend_name(self.runner),
            )
            return ""

        if job.name == DAILY_BRIEFING_JOB_NAME and self.briefing_service is not None:
            gen = await self.briefing_service.generate_for_date(
                target_session_key=job.target_session_key,
                prompt=job.prompt,
                model_override=job.model,
                now_utc=run_ts,
            )
            if gen.status == "already_exists":
                logger.info(
                    "Skipping Daily Briefing proactive delivery for %s: edition already archived.",
                    gen.date,
                )
                return ""
            if gen.status == "failed":
                if advance_schedule and allow_retry:
                    delay = float(self.settings.daily_briefing_retry_delay_seconds)
                    logger.warning(
                        "Daily Briefing %s failed (%s); scheduling one automatic retry in %.0fs.",
                        gen.date,
                        gen.error,
                        delay,
                    )
                    self._schedule_briefing_retry(job, delay_seconds=delay)
                return ""
            if gen.status == "disabled" or not gen.teaser:
                return ""
            try:
                await self._notify_job(job, gen.teaser)
            except Exception as exc:
                logger.warning(
                    "Proactive notification failed for job %s (session %s): %s",
                    job.id,
                    job.target_session_key,
                    exc,
                )
            return gen.teaser

        result = await self.runner.run_turn(
            job.target_session_key,
            job.prompt,
            model_override=job.model,
            stateless=True,
        )
        output = (result.response or "").strip()

        if result.status not in {"SUCCESS", "OK"} and not output:
            logger.warning(
                "Proactive job %s (%s) finished with status=%s error=%s",
                job.id,
                job.name,
                result.status,
                result.error,
            )
            return ""

        if should_suppress_proactive_output(output):
            logger.info("Proactive job %s (%s) suppressed (%r)", job.id, job.name, output[:60])
            return output

        try:
            await self._notify_job(job, output)
        except Exception as exc:
            logger.warning(
                "Proactive notification failed for job %s (session %s): %s",
                job.id,
                job.target_session_key,
                exc,
            )

        return output

    async def run_job_now(self, job_id: str) -> str:
        """Immediately trigger a Proactive Job by ID and return its response text."""
        job = self.get_job(job_id)
        if job is None:
            raise KeyError(f"Scheduled job not found: {job_id}")
        return await self._execute_job(job, advance_schedule=False)

    async def run_due_jobs(self, now_utc: datetime | None = None) -> list[str]:
        """Find and execute all enabled jobs whose `next_run_at <= now_utc`."""
        self._ensure_db()
        ref_utc = _utc_now(now_utc)
        ref_iso = _utc_now_iso(ref_utc)

        with self._db_lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM proactive_jobs
                    WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?
                    ORDER BY next_run_at ASC, id ASC
                    """,
                    (ref_iso,),
                ).fetchall()

        executed: list[str] = []
        for row in rows:
            job = self._row_to_job(row)
            try:
                await self._execute_job(job, advance_schedule=True, now_utc=ref_utc)
                executed.append(job.id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Proactive job %s (%s) raised error: %s", job.id, job.name, exc)
        return executed

    async def _loop(self) -> None:
        logger.info(
            "ProactiveScheduler background loop started (interval=%.1fs).",
            self.poll_interval_seconds,
        )
        while True:
            try:
                await self.run_due_jobs()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unexpected error in ProactiveScheduler loop: %s", exc)
            await asyncio.sleep(self.poll_interval_seconds)

    def start(self) -> None:
        """Initialize the database and launch the background polling task."""
        self.init_db()
        if self.running:
            return
        self._task = asyncio.create_task(self._loop(), name="proactive-scheduler")

    async def stop(self) -> None:
        """Gracefully cancel and await the background polling and retry tasks."""
        retry_tasks = list(self._retry_tasks)
        self._retry_tasks.clear()
        for retry_task in retry_tasks:
            retry_task.cancel()
        for retry_task in retry_tasks:
            try:
                await retry_task
            except asyncio.CancelledError:
                pass

        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
