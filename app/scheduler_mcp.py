"""Streamable HTTP MCP router (`/mcp/scheduler`) exposing Proactive Jobs to `agy` (ADR-0004)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.agy_runner import normalize_session_key
from app.config import Settings
from app.mcp_server import (
    MCP_PROTOCOL_VERSION,
    _jsonrpc_error,
    _jsonrpc_result,
    _tool_error,
    _tool_success,
    _unauthorized_json_response,
    verify_mcp_bearer_token,
)
from app.scheduler import SHANGHAI_TZ, ProactiveScheduler, ScheduledJob

logger = logging.getLogger(__name__)

SCHEDULER_MCP_SERVER_INFO = {
    "name": "agy-scheduler",
    "version": "0.1.0",
}

SCHEDULER_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_scheduled_jobs",
        "description": (
            "List all persisted Proactive Jobs (one-shot reminders and recurring schedules) "
            "including their IDs, schedule expressions, enabled status, and next run times."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {
                    "type": "integer",
                    "description": "Optional Telegram chat ID filter.",
                },
                "target_session_key": {
                    "type": "string",
                    "description": "Optional session key filter.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "create_reminder",
        "description": (
            "Create a one-shot Proactive Job reminder in Asia/Shanghai (UTC+8). "
            "Provide either `delay_minutes` (relative to now) or `run_at` (ISO-8601 timestamp)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Short descriptive name for the reminder.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Instruction or reminder message for the Assistant to execute when due.",
                },
                "delay_minutes": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Trigger after this many minutes from now.",
                },
                "run_at": {
                    "type": "string",
                    "description": "ISO-8601 timestamp in Asia/Shanghai (e.g. '2026-11-27T09:00:00+08:00' or '2026-11-27 09:00').",
                },
                "chat_id": {
                    "type": "integer",
                    "description": "Optional target Telegram chat ID.",
                },
                "target_session_key": {
                    "type": "string",
                    "description": "Optional destination session key. Defaults to the originating session or primary allowed Telegram user.",
                },
                "delivery_targets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of destination session keys to receive identical proactive output (e.g. ['telegram:123', 'qq:c2c:openid']).",
                },
            },
            "required": ["name", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_recurring_job",
        "description": (
            "Create a recurring Proactive Job evaluated in Asia/Shanghai (UTC+8). "
            "Supports 'HH:MM', 'mon,wed,fri HH:MM', or standard 5-field cron 'M H DOM MON DOW'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Short descriptive name for the recurring job.",
                },
                "schedule": {
                    "type": "string",
                    "description": "Schedule expression in Asia/Shanghai (e.g. '08:30', 'mon,wed,fri 20:00', or '30 8 * * *').",
                },
                "prompt": {
                    "type": "string",
                    "description": "Instruction for the Assistant to execute on each scheduled run.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override or alias (defaults to routine model).",
                },
                "chat_id": {
                    "type": "integer",
                    "description": "Optional target Telegram chat ID.",
                },
                "target_session_key": {
                    "type": "string",
                    "description": "Optional destination session key. Defaults to the originating session or primary allowed Telegram user.",
                },
                "delivery_targets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of destination session keys to receive identical proactive output (e.g. ['telegram:123', 'qq:c2c:openid']).",
                },
            },
            "required": ["name", "schedule", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_scheduled_job",
        "description": "Delete a persisted Proactive Job by its `job_id`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Unique ID of the scheduled job to delete.",
                },
            },
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
]


def _serialize_job(job: ScheduledJob) -> dict[str, Any]:
    data = job.model_dump()
    next_local: str | None = None
    if job.next_run_at:
        try:
            dt = datetime.fromisoformat(job.next_run_at.replace("Z", "+00:00"))
            next_local = dt.astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")
        except ValueError:
            next_local = None
    data["next_run_shanghai"] = next_local
    return data


class SchedulerMCPHandler:
    """JSON-RPC 2.0 MCP handler for `/mcp/scheduler`."""

    def __init__(self, settings: Settings, scheduler: ProactiveScheduler) -> None:
        self.settings = settings
        self.scheduler = scheduler

    def handle_payload(self, payload: Any) -> Any | None:
        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, -32600, "Invalid Request: empty batch")
            responses = []
            for item in payload:
                resp = self._handle_single(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        if isinstance(payload, dict):
            return self._handle_single(payload)
        return _jsonrpc_error(None, -32600, "Invalid Request")

    def _handle_single(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request")

        req_id = req.get("id")
        is_notification = "id" not in req
        method = req.get("method")
        params = req.get("params")

        if req.get("jsonrpc") != "2.0" or not isinstance(method, str):
            if is_notification:
                return None
            return _jsonrpc_error(req_id, -32600, "Invalid Request")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if is_notification:
                return None
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")

        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": SCHEDULER_MCP_SERVER_INFO,
            }
            return None if is_notification else _jsonrpc_result(req_id, result)

        if method == "ping":
            return None if is_notification else _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return (
                None if is_notification else _jsonrpc_result(req_id, {"tools": SCHEDULER_MCP_TOOLS})
            )

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return (
                    None
                    if is_notification
                    else _jsonrpc_error(
                        req_id,
                        -32602,
                        "Invalid params: 'name' (str) and 'arguments' (object) required",
                    )
                )
            try:
                tool_result = self._call_tool(tool_name, arguments)
            except Exception as exc:
                logger.exception("Unhandled error in scheduler MCP tool %s", tool_name)
                tool_result = _tool_error(f"Tool execution failed: {exc}")
            return None if is_notification else _jsonrpc_result(req_id, tool_result)

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _explicit_target_session_key(args: dict[str, Any]) -> str | None:
        if "target_session_key" in args:
            target = args["target_session_key"]
            if not isinstance(target, str) or not target.strip():
                raise ValueError("'target_session_key' must be a non-empty string")
            return normalize_session_key(target)
        if "chat_id" in args:
            chat_id = args["chat_id"]
            if not isinstance(chat_id, int) or isinstance(chat_id, bool):
                raise ValueError("'chat_id' must be an integer")
            return normalize_session_key(chat_id)
        return None

    @staticmethod
    def _explicit_delivery_targets(args: dict[str, Any]) -> list[str] | None:
        if "delivery_targets" not in args:
            return None
        raw = args["delivery_targets"]
        if not isinstance(raw, list) or not raw:
            raise ValueError("'delivery_targets' must be a non-empty list of session keys")
        targets: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("'delivery_targets' entries must be non-empty strings")
            targets.append(normalize_session_key(item))
        return targets

    def _resolve_target_and_targets(
        self, args: dict[str, Any]
    ) -> tuple[str | None, list[str] | None]:
        explicit_primary = self._explicit_target_session_key(args)
        explicit_targets = self._explicit_delivery_targets(args)
        if explicit_primary is not None:
            combined = (
                [explicit_primary, *explicit_targets] if explicit_targets is not None else None
            )
            return explicit_primary, combined
        if explicit_targets is not None:
            return explicit_targets[0], explicit_targets
        active_session_key = self.scheduler.runner.active_session_key
        if isinstance(active_session_key, str) and active_session_key.strip():
            return normalize_session_key(active_session_key), None
        return self.scheduler.default_session_key, None

    def _resolve_target_session_key(self, args: dict[str, Any]) -> str | None:
        primary, _ = self._resolve_target_and_targets(args)
        return primary

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "list_scheduled_jobs":
            try:
                target_session_key = self._explicit_target_session_key(args)
            except ValueError as exc:
                return _tool_error(str(exc))
            jobs = self.scheduler.list_jobs(target_session_key=target_session_key)
            return _tool_success(
                {
                    "jobs": [_serialize_job(job) for job in jobs],
                    "count": len(jobs),
                }
            )

        if name == "create_reminder":
            job_name = args.get("name")
            prompt = args.get("prompt")
            if not isinstance(job_name, str) or not job_name.strip():
                return _tool_error("'name' must be a non-empty string")
            if not isinstance(prompt, str) or not prompt.strip():
                return _tool_error("'prompt' must be a non-empty string")

            try:
                target_session_key, delivery_targets = self._resolve_target_and_targets(args)
            except ValueError as exc:
                return _tool_error(str(exc))
            if target_session_key is None:
                return _tool_error(
                    "No target session available. Pass target_session_key or chat_id, or configure ALLOWED_TELEGRAM_USER_IDS."
                )

            run_at = args.get("run_at")
            delay_minutes = args.get("delay_minutes")

            if isinstance(run_at, str) and run_at.strip():
                run_at_iso = run_at.strip()
            elif delay_minutes is not None:
                try:
                    mins = int(delay_minutes)
                except (TypeError, ValueError):
                    return _tool_error("'delay_minutes' must be a positive integer")
                if mins <= 0:
                    return _tool_error("'delay_minutes' must be greater than 0")
                target_dt = datetime.now(SHANGHAI_TZ) + timedelta(minutes=mins)
                run_at_iso = target_dt.isoformat(timespec="seconds")
            else:
                return _tool_error("Either 'delay_minutes' or 'run_at' is required")

            try:
                job = self.scheduler.add_once_job(
                    target_session_key=target_session_key,
                    delivery_targets=delivery_targets,
                    name=job_name.strip(),
                    run_at_iso=run_at_iso,
                    prompt=prompt.strip(),
                )
            except ValueError as exc:
                return _tool_error(str(exc))

            return _tool_success({"job": _serialize_job(job)})

        if name == "create_recurring_job":
            job_name = args.get("name")
            schedule = args.get("schedule")
            prompt = args.get("prompt")
            model = args.get("model")

            if not isinstance(job_name, str) or not job_name.strip():
                return _tool_error("'name' must be a non-empty string")
            if not isinstance(schedule, str) or not schedule.strip():
                return _tool_error("'schedule' must be a non-empty string")
            if not isinstance(prompt, str) or not prompt.strip():
                return _tool_error("'prompt' must be a non-empty string")
            if model is not None and not isinstance(model, str):
                return _tool_error("'model' must be a string")

            try:
                target_session_key, delivery_targets = self._resolve_target_and_targets(args)
            except ValueError as exc:
                return _tool_error(str(exc))
            if target_session_key is None:
                return _tool_error(
                    "No target session available. Pass target_session_key or chat_id, or configure ALLOWED_TELEGRAM_USER_IDS."
                )

            try:
                job = self.scheduler.add_cron_job(
                    target_session_key=target_session_key,
                    delivery_targets=delivery_targets,
                    name=job_name.strip(),
                    cron_expr=schedule.strip(),
                    prompt=prompt.strip(),
                    model=model.strip() if isinstance(model, str) and model.strip() else None,
                )
            except ValueError as exc:
                return _tool_error(str(exc))

            return _tool_success({"job": _serialize_job(job)})

        if name == "delete_scheduled_job":
            job_id = args.get("job_id")
            if not isinstance(job_id, str) or not job_id.strip():
                return _tool_error("'job_id' must be a non-empty string")
            cleaned_id = job_id.strip()
            deleted = self.scheduler.delete_job(cleaned_id)
            if not deleted:
                return _tool_error(f"Scheduled job not found: {cleaned_id}")
            return _tool_success({"deleted": True, "job_id": cleaned_id})

        return _tool_error(f"Unknown tool: {name}")


def create_scheduler_mcp_router(
    settings: Settings,
    scheduler: ProactiveScheduler,
) -> APIRouter:
    """Create the FastAPI router serving Streamable HTTP MCP at `/mcp/scheduler`."""
    router = APIRouter()
    handler = SchedulerMCPHandler(settings=settings, scheduler=scheduler)

    @router.post("/mcp/scheduler")
    async def scheduler_mcp_post(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                _jsonrpc_error(None, -32700, "Parse error: invalid JSON"),
                status_code=400,
                headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
            )

        result = handler.handle_payload(payload)
        if result is None:
            return Response(
                status_code=202,
                headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
            )

        return JSONResponse(
            content=result,
            status_code=200,
            headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
        )

    @router.get("/mcp/scheduler")
    async def scheduler_mcp_get(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()
        return JSONResponse(
            {
                "error": "method_not_allowed",
                "detail": "Streamable HTTP MCP uses POST /mcp/scheduler for JSON-RPC requests.",
            },
            status_code=405,
            headers={"Allow": "POST, DELETE"},
        )

    @router.delete("/mcp/scheduler")
    async def scheduler_mcp_delete(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()
        return JSONResponse({"ok": True}, status_code=200)

    return router
