from __future__ import annotations

import argparse
import hmac
import json
import logging
import sys
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.config import Settings, get_settings
from app.models import ArticleDetail, ArticleSummary
from app.storage import ArticleStorage

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SERVER_INFO = {
    "name": "wechat-article-kb",
    "version": "0.1.0",
}

DEFAULT_MAX_CHARS = 12000
MAX_LIMIT = 100

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_official_accounts",
        "description": (
            "List all WeChat Official Accounts in the Knowledge Base with their "
            "article counts, total capture counts (resonance), and latest capture time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "search_articles",
        "description": (
            "Search and filter archived Articles by full-text query, Official Account, "
            "tag, or enrichment status. Returns compact metadata and summaries without "
            "full article bodies; call get_article to read the full Markdown content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional full-text search keyword(s) matching title, summary, tags, body, or annotations.",
                },
                "account": {
                    "type": "string",
                    "description": "Optional Official Account name filter.",
                },
                "tag": {
                    "type": "string",
                    "description": "Optional tag filter.",
                },
                "status": {
                    "type": "string",
                    "description": "Optional enrichment status filter (e.g. 'enriched', 'unenriched', 'failed').",
                },
                "sort": {
                    "type": "string",
                    "enum": ["recent", "resonance"],
                    "default": "recent",
                    "description": "Sort by most recently captured ('recent') or highest Re-capture count ('resonance').",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_LIMIT,
                    "default": 20,
                    "description": "Maximum number of articles to return (1-100).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_article",
        "description": (
            "Retrieve a single Article's complete metadata, Annotations, and paginated "
            "original Markdown content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "article_id": {
                    "type": "string",
                    "description": "The unique ID of the Article.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Character offset into the original Markdown body.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "default": DEFAULT_MAX_CHARS,
                    "description": "Maximum characters of Markdown body to return per call (default 12000).",
                },
            },
            "required": ["article_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_unenriched",
        "description": (
            "List archived Articles that are still awaiting Enrichment or whose "
            "Enrichment previously failed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_LIMIT,
                    "default": 20,
                    "description": "Maximum number of unenriched articles to return.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "update_article_metadata",
        "description": (
            "Write back or refine an Article's Enrichment metadata (summary, key takeaways, "
            "tags, reuse contexts, topic) without modifying the preserved original Markdown body."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "article_id": {
                    "type": "string",
                    "description": "The unique ID of the Article to update.",
                },
                "summary": {
                    "type": "string",
                    "description": "Concise summary / TL;DR of the Article.",
                },
                "key_takeaways": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Key takeaways extracted from the Article.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Free-form tags classifying the Article.",
                },
                "reuse_contexts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Scenarios or tasks where this Article can be reused.",
                },
                "topic": {
                    "type": "string",
                    "description": "Broad topic label for the Article.",
                },
            },
            "required": ["article_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "add_annotation",
        "description": (
            "Attach a personal or agent Annotation to a specific Article."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "article_id": {
                    "type": "string",
                    "description": "The unique ID of the target Article.",
                },
                "content": {
                    "type": "string",
                    "description": "The Annotation text to bind to the Article.",
                },
            },
            "required": ["article_id", "content"],
            "additionalProperties": False,
        },
    },
]


def _article_web_url(settings: Settings, article_id: str) -> str:
    base = settings.public_base_url.rstrip("/")
    return f"{base}/articles/{article_id}"


def _serialize_compact_article(
    article: ArticleSummary, settings: Settings
) -> dict[str, Any]:
    return {
        "id": article.id,
        "title": article.title,
        "official_account": article.official_account,
        "capture_count": article.capture_count,
        "tags": list(article.tags),
        "summary": article.summary,
        "reuse_contexts": list(article.reuse_contexts),
        "status": article.status,
        "last_captured_at": article.last_captured_at,
        "web_url": _article_web_url(settings, article.id),
    }


def _serialize_article_detail(
    article: ArticleDetail,
    settings: Settings,
    offset: int = 0,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    full_markdown = article.markdown_content or ""
    total_chars = len(full_markdown)
    safe_offset = max(0, offset)
    safe_max = max(1, max_chars)
    chunk = full_markdown[safe_offset : safe_offset + safe_max]
    next_pos = safe_offset + len(chunk)
    has_more = next_pos < total_chars

    return {
        "id": article.id,
        "title": article.title,
        "official_account": article.official_account,
        "publish_time": article.publish_time,
        "canonical_url": article.canonical_url,
        "original_url": article.original_url,
        "source_type": article.source_type,
        "status": article.status,
        "capture_count": article.capture_count,
        "first_captured_at": article.first_captured_at,
        "last_captured_at": article.last_captured_at,
        "summary": article.summary,
        "key_takeaways": list(article.key_takeaways),
        "tags": list(article.tags),
        "reuse_contexts": list(article.reuse_contexts),
        "topic": article.topic,
        "image_count": article.image_count,
        "enrichment_error": article.enrichment_error,
        "web_url": _article_web_url(settings, article.id),
        "annotations": [
            {
                "id": ann.id,
                "content": ann.content,
                "source": ann.source,
                "created_at": ann.created_at,
            }
            for ann in article.annotations
        ],
        "markdown_content": chunk,
        "offset": safe_offset,
        "max_chars": safe_max,
        "total_chars": total_chars,
        "has_more": has_more,
        "next_offset": next_pos if has_more else None,
    }


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any, code: int, message: str, data: Any | None = None
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_success(payload: Any) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "structuredContent": payload if isinstance(payload, dict) else {"items": payload},
        "isError": False,
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps({"error": message}, ensure_ascii=False),
            }
        ],
        "isError": True,
    }


def _clamp_limit(raw_limit: Any, default: int = 20) -> int:
    if raw_limit is None:
        return default
    try:
        val = int(raw_limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_LIMIT, val))


def _ensure_str_list(value: Any, field_name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError(f"'{field_name}' must be a list of strings")
    return [x.strip() for x in value if x.strip()]


class MCPHandler:
    """Protocol handler for Streamable HTTP and stdio MCP JSON-RPC 2.0 requests."""

    def __init__(self, storage: ArticleStorage, settings: Settings) -> None:
        self.storage = storage
        self.settings = settings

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
                "serverInfo": MCP_SERVER_INFO,
            }
            return None if is_notification else _jsonrpc_result(req_id, result)

        if method == "ping":
            return None if is_notification else _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return (
                None
                if is_notification
                else _jsonrpc_result(req_id, {"tools": MCP_TOOLS})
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
                logger.exception("Unhandled error in MCP tool %s", tool_name)
                tool_result = _tool_error(f"Tool execution failed: {exc}")
            return None if is_notification else _jsonrpc_result(req_id, tool_result)

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "list_official_accounts":
            accounts = self.storage.list_official_accounts()
            return _tool_success(
                {
                    "accounts": [acc.model_dump() for acc in accounts],
                    "count": len(accounts),
                }
            )

        if name == "search_articles":
            query = args.get("query")
            account = args.get("account")
            tag = args.get("tag")
            status = args.get("status")
            sort = args.get("sort") or "recent"
            if sort not in ("recent", "resonance"):
                return _tool_error("Invalid 'sort': must be 'recent' or 'resonance'")
            limit = _clamp_limit(args.get("limit"), default=20)
            articles = self.storage.list_articles(
                query=query if isinstance(query, str) and query.strip() else None,
                account=account if isinstance(account, str) and account.strip() else None,
                tag=tag if isinstance(tag, str) and tag.strip() else None,
                status=status if isinstance(status, str) and status.strip() else None,
                sort=sort,
                limit=limit,
                offset=0,
            )
            items = [_serialize_compact_article(a, self.settings) for a in articles]
            return _tool_success({"articles": items, "count": len(items)})

        if name == "get_article":
            article_id = args.get("article_id")
            if not isinstance(article_id, str) or not article_id.strip():
                return _tool_error("'article_id' is required")
            article = self.storage.get_article(article_id.strip())
            if article is None:
                return _tool_error(f"Article not found: {article_id}")
            try:
                offset = int(args.get("offset", 0) or 0)
                max_chars = int(args.get("max_chars", DEFAULT_MAX_CHARS) or DEFAULT_MAX_CHARS)
            except (TypeError, ValueError):
                return _tool_error("'offset' and 'max_chars' must be integers")
            return _tool_success(
                _serialize_article_detail(
                    article,
                    self.settings,
                    offset=offset,
                    max_chars=max_chars,
                )
            )

        if name == "list_unenriched":
            limit = _clamp_limit(args.get("limit"), default=20)
            articles = self.storage.list_unenriched(limit=limit)
            items = [_serialize_compact_article(a, self.settings) for a in articles]
            return _tool_success({"articles": items, "count": len(items)})

        if name == "update_article_metadata":
            article_id = args.get("article_id")
            if not isinstance(article_id, str) or not article_id.strip():
                return _tool_error("'article_id' is required")
            article_id = article_id.strip()
            existing = self.storage.get_article(article_id)
            if existing is None:
                return _tool_error(f"Article not found: {article_id}")
            try:
                summary = args.get("summary")
                if summary is not None and not isinstance(summary, str):
                    raise ValueError("'summary' must be a string")
                topic = args.get("topic")
                if topic is not None and not isinstance(topic, str):
                    raise ValueError("'topic' must be a string")
                key_takeaways = _ensure_str_list(args.get("key_takeaways"), "key_takeaways")
                tags = _ensure_str_list(args.get("tags"), "tags")
                reuse_contexts = _ensure_str_list(args.get("reuse_contexts"), "reuse_contexts")
            except ValueError as exc:
                return _tool_error(str(exc))

            updated = self.storage.update_metadata(
                article_id=article_id,
                summary=summary,
                key_takeaways=key_takeaways,
                tags=tags,
                reuse_contexts=reuse_contexts,
                topic=topic,
            )
            return _tool_success(
                {
                    "id": updated.id,
                    "title": updated.title,
                    "official_account": updated.official_account,
                    "summary": updated.summary,
                    "key_takeaways": list(updated.key_takeaways),
                    "tags": list(updated.tags),
                    "reuse_contexts": list(updated.reuse_contexts),
                    "topic": updated.topic,
                    "status": updated.status,
                    "web_url": _article_web_url(self.settings, updated.id),
                }
            )

        if name == "add_annotation":
            article_id = args.get("article_id")
            content = args.get("content")
            if not isinstance(article_id, str) or not article_id.strip():
                return _tool_error("'article_id' is required")
            if not isinstance(content, str) or not content.strip():
                return _tool_error("'content' must be a non-empty string")
            article_id = article_id.strip()
            article = self.storage.get_article(article_id)
            if article is None:
                return _tool_error(f"Article not found: {article_id}")
            annotation = self.storage.add_annotation(
                article_id=article_id,
                content=content.strip(),
                source="mcp",
            )
            return _tool_success(
                {
                    "annotation": annotation.model_dump(),
                    "article_id": article.id,
                    "article_title": article.title,
                    "web_url": _article_web_url(self.settings, article.id),
                }
            )

        return _tool_error(f"Unknown tool: {name}")


def verify_mcp_bearer_token(request: Request, settings: Settings) -> bool:
    """Verify static Bearer token without emitting OAuth WWW-Authenticate headers (ADR-0003)."""
    expected = (settings.mcp_bearer_token or "").strip()
    if not expected:
        return False
    auth_header = request.headers.get("authorization", "")
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _unauthorized_json_response() -> JSONResponse:
    # CRITICAL (ADR-0003): Never include WWW-Authenticate header on /mcp 401 responses.
    return JSONResponse({"error": "unauthorized"}, status_code=401)


def create_mcp_router(settings: Settings, storage: ArticleStorage) -> APIRouter:
    router = APIRouter()
    handler = MCPHandler(storage=storage, settings=settings)

    @router.post("/mcp")
    async def mcp_post(request: Request) -> Response:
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

    @router.get("/mcp")
    async def mcp_get(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()
        return JSONResponse(
            {
                "error": "method_not_allowed",
                "detail": "Streamable HTTP MCP uses POST /mcp for JSON-RPC requests.",
            },
            status_code=405,
            headers={"Allow": "POST, DELETE"},
        )

    @router.delete("/mcp")
    async def mcp_delete(request: Request) -> Response:
        if not verify_mcp_bearer_token(request, settings):
            return _unauthorized_json_response()
        return JSONResponse({"ok": True}, status_code=200)

    return router


def run_stdio_server(settings: Settings | None = None) -> None:
    """Run MCP JSON-RPC 2.0 over stdin/stdout directly against local ArticleStorage."""
    cfg = settings or get_settings()
    storage = ArticleStorage(cfg.data_dir)
    storage.init_db()
    handler = MCPHandler(storage=storage, settings=cfg)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            resp = _jsonrpc_error(None, -32700, "Parse error: invalid JSON")
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp = handler.handle_payload(payload)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="WeChat Article Knowledge Base MCP server"
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="Run MCP server over stdin/stdout instead of HTTP.",
    )
    args = parser.parse_args(argv)
    if args.stdio:
        run_stdio_server()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
