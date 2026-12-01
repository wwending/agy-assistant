"""Streamable HTTP MCP router (`/mcp/briefings`) exposing Daily Briefing archive tools (ADR-0011)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.briefings import BriefingStore, shanghai_today_str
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

logger = logging.getLogger(__name__)

BRIEFING_MCP_SERVER_INFO = {
    "name": "daily-briefing",
    "version": "0.1.0",
}

BRIEFING_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_recent_briefings",
        "description": (
            "List recent archived Daily Briefings (newest first) with their date, title, "
            "daily knowledge topic, tags, and teaser. Consult this before writing a new "
            "Daily Briefing to avoid repeating recent knowledge concepts or stale stories."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 60,
                    "default": 14,
                    "description": "Maximum number of recent editions to return (default 14).",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword filter across archived briefings.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_daily_briefing",
        "description": (
            "Read the full archived Markdown of a Daily Briefing by `date` (YYYY-MM-DD). "
            "When `date` is omitted, returns the latest archived edition."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "Optional calendar date in Asia/Shanghai (YYYY-MM-DD).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "save_daily_briefing",
        "description": (
            "Persist a complete Daily Briefing edition into the archive (SQLite + Markdown). "
            "Strictly idempotent per calendar day: if an edition already exists for `date`, "
            "returns `already_exists=true` without overwriting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "Calendar date in Asia/Shanghai (YYYY-MM-DD). Defaults to today.",
                },
                "title": {
                    "type": "string",
                    "description": "Edition title, e.g. '每日晨间简报｜2026-12-02'.",
                },
                "teaser": {
                    "type": "string",
                    "description": (
                        "Concise single-message chat teaser (strictly <= 1200 chars) summarizing "
                        "the edition highlights and inviting the user to reply `/brief` for full text."
                    ),
                },
                "body_markdown": {
                    "type": "string",
                    "description": "Full 8-10 minute Daily Briefing body in Markdown.",
                },
                "knowledge_topic": {
                    "type": "string",
                    "description": "Canonical name of today's '每日值得学习的知识' concept (for 14-day deduplication).",
                },
                "topics": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Short keywords/tags covered in this edition.",
                },
            },
            "required": ["title", "teaser", "body_markdown"],
            "additionalProperties": False,
        },
    },
]


class BriefingMCPHandler:
    """JSON-RPC 2.0 MCP handler for `/mcp/briefings`."""

    def __init__(self, settings: Settings, store: BriefingStore) -> None:
        self.settings = settings
        self.store = store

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
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": BRIEFING_MCP_SERVER_INFO,
            }
            return None if is_notification else _jsonrpc_result(req_id, result)

        if method == "ping":
            return None if is_notification else _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return (
                None if is_notification else _jsonrpc_result(req_id, {"tools": BRIEFING_MCP_TOOLS})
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
                logger.exception("Unhandled error in briefing MCP tool %s", tool_name)
                tool_result = _tool_error(f"Tool execution failed: {exc}")
            return None if is_notification else _jsonrpc_result(req_id, tool_result)

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "list_recent_briefings":
            raw_limit = args.get("limit", 14)
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                return _tool_error("'limit' must be an integer")
            query = args.get("query")
            if query is not None and not isinstance(query, str):
                return _tool_error("'query' must be a string")
            items = self.store.list_briefings(limit=max(1, min(limit, 60)), query=query)
            return _tool_success(
                {
                    "briefings": [item.model_dump() for item in items],
                    "count": len(items),
                }
            )

        if name == "get_daily_briefing":
            raw_date = args.get("date")
            if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
                detail = self.store.get_latest_briefing()
                if detail is None:
                    return _tool_error("No Daily Briefings archived yet")
                return _tool_success({"briefing": detail.model_dump()})
            if not isinstance(raw_date, str):
                return _tool_error("'date' must be a YYYY-MM-DD string")
            try:
                detail = self.store.get_briefing(raw_date)
            except ValueError as exc:
                return _tool_error(str(exc))
            if detail is None:
                return _tool_error(f"Daily Briefing not found for date: {raw_date.strip()}")
            return _tool_success({"briefing": detail.model_dump()})

        if name == "save_daily_briefing":
            raw_date = args.get("date")
            if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
                date_str = shanghai_today_str()
            elif isinstance(raw_date, str):
                date_str = raw_date.strip()
            else:
                return _tool_error("'date' must be a YYYY-MM-DD string")

            title = args.get("title")
            teaser = args.get("teaser")
            body_markdown = args.get("body_markdown")
            knowledge_topic = args.get("knowledge_topic", "")
            topics = args.get("topics")

            if not isinstance(title, str) or not title.strip():
                return _tool_error("'title' must be a non-empty string")
            if not isinstance(teaser, str) or not teaser.strip():
                return _tool_error("'teaser' must be a non-empty string")
            if not isinstance(body_markdown, str) or not body_markdown.strip():
                return _tool_error("'body_markdown' must be a non-empty string")
            if not isinstance(knowledge_topic, str):
                return _tool_error("'knowledge_topic' must be a string")
            if topics is not None and not isinstance(topics, list):
                return _tool_error("'topics' must be a list of strings")

            try:
                saved, created = self.store.save_briefing(
                    date=date_str,
                    title=title,
                    teaser=teaser,
                    body_markdown=body_markdown,
                    knowledge_topic=knowledge_topic,
                    topics=[str(t) for t in topics] if isinstance(topics, list) else None,
                    model=self.settings.resolved_daily_briefing_model,
                    overwrite=False,
                )
            except ValueError as exc:
                return _tool_error(str(exc))

            return _tool_success(
                {
                    "created": created,
                    "already_exists": not created,
                    "briefing": saved.model_dump(),
                }
            )

        return _tool_error(f"Unknown tool: {name}")


def create_briefing_mcp_router(
    settings: Settings,
    store: BriefingStore,
) -> APIRouter:
    """Create the FastAPI router serving Streamable HTTP MCP at `/mcp/briefings`."""
    router = APIRouter()
    handler = BriefingMCPHandler(settings=settings, store=store)

    @router.post("/mcp/briefings")
    async def briefing_mcp_post(request: Request) -> Response:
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

    @router.get("/mcp/briefings")
    async def briefing_mcp_get(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()
        return JSONResponse(
            {
                "error": "method_not_allowed",
                "detail": "Streamable HTTP MCP uses POST /mcp/briefings for JSON-RPC requests.",
            },
            status_code=405,
            headers={"Allow": "POST, DELETE"},
        )

    @router.delete("/mcp/briefings")
    async def briefing_mcp_delete(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()
        return JSONResponse({"ok": True}, status_code=200)

    return router
