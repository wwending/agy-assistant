from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.enricher import CodexEnricher
from app.main import create_app
from app.mcp_server import MCPHandler
from app.models import EnrichmentResult
from app.scraper import ArticleScraper
from app.service import ArticleService
from app.storage import ArticleStorage


def _build_test_client(tmp_path: Path) -> tuple[TestClient, ArticleStorage, Settings]:
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        public_base_url="https://kb.example.com",
        web_password="secret-password",
        session_secret="secret-session-key",
        mcp_bearer_token="super-secret-mcp-token",
        telegram_bot_token="",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=ArticleScraper(data_dir),
        enricher=CodexEnricher(settings, runner=lambda p: {}),
    )
    app = create_app(settings=settings, service=service)
    return TestClient(app), storage, settings


def _mcp_headers(token: str = "super-secret-mcp-token") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_mcp_unauthorized_returns_401_without_www_authenticate_header(tmp_path: Path) -> None:
    client, _, _ = _build_test_client(tmp_path)

    # Test missing Authorization, wrong token, and non-Bearer scheme across POST/GET/DELETE
    cases = [
        ("POST", "/mcp", {}),
        ("POST", "/mcp", {"Authorization": "Bearer wrong-token"}),
        ("POST", "/mcp", {"Authorization": "Basic dXNlcjpwYXNz"}),
        ("GET", "/mcp", {}),
        ("DELETE", "/mcp", {}),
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
        # CRITICAL ADR-0003 invariant: NEVER emit WWW-Authenticate on /mcp 401 responses
        header_names_lower = {k.lower() for k in resp.headers.keys()}
        assert "www-authenticate" not in header_names_lower

    # Also verify OAuth discovery endpoint is NOT exposed (ADR-0003)
    oauth_resp = client.get("/.well-known/oauth-protected-resource")
    assert oauth_resp.status_code == 404


def test_mcp_protocol_and_all_six_tools(tmp_path: Path) -> None:
    client, storage, _ = _build_test_client(tmp_path)

    long_body = ("# 长文架构笔记\n\n" + "这是一段用于测试分页读取的中文正文内容。" * 25).strip()
    art1, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/McpArticle1",
        original_url="https://mp.weixin.qq.com/s/McpArticle1",
        title="流式 MCP 协议设计实践",
        official_account="AI工程周刊",
        markdown_content=long_body,
    )
    storage.record_recapture(art1.id, source="telegram")
    storage.update_enrichment(
        art1.id,
        EnrichmentResult(
            summary="总结 Streamable HTTP MCP 的轻量设计要点。",
            key_takeaways=["静态 Bearer Token", "精简 6 个工具"],
            tags=["MCP", "AI工程"],
            reuse_contexts=["接入 Codex 与 Antigravity 时复用"],
            topic="AI工程",
        ),
        status="enriched",
    )

    art2, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/McpArticle2",
        original_url="https://mp.weixin.qq.com/s/McpArticle2",
        title="待整理的 SQLite 笔记",
        official_account="系统底层",
        markdown_content="原文内容尚未整理，等待 MCP 或 Codex 写回。",
    )

    # 1. initialize
    init_resp = client.post(
        "/mcp",
        headers=_mcp_headers(),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "pytest"}},
        },
    )
    assert init_resp.status_code == 200
    assert init_resp.headers.get("mcp-protocol-version") == "2025-03-26"
    init_data = init_resp.json()
    assert init_data["result"]["protocolVersion"] == "2025-03-26"
    assert init_data["result"]["serverInfo"]["name"] == "wechat-article-kb"

    # notifications/initialized -> 202 empty
    notif_resp = client.post(
        "/mcp",
        headers=_mcp_headers(),
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_resp.status_code == 202

    # GET /mcp authorized -> 405, DELETE /mcp authorized -> 200
    assert client.get("/mcp", headers=_mcp_headers()).status_code == 405
    assert client.delete("/mcp", headers=_mcp_headers()).status_code == 200

    # 2. tools/list -> EXACTLY 6 focused tools
    list_resp = client.post(
        "/mcp",
        headers=_mcp_headers(),
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert list_resp.status_code == 200
    tools = list_resp.json()["result"]["tools"]
    assert len(tools) == 6
    tool_names = [t["name"] for t in tools]
    assert tool_names == [
        "list_official_accounts",
        "search_articles",
        "get_article",
        "list_unenriched",
        "update_article_metadata",
        "add_annotation",
    ]

    def call_tool_result(req_id: int, name: str, arguments: dict) -> dict:
        resp = client.post(
            "/mcp",
            headers=_mcp_headers(),
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert resp.status_code == 200
        body = resp.json()["result"]
        assert body["isError"] is False
        return body

    def call_tool(req_id: int, name: str, arguments: dict) -> dict:
        return json.loads(call_tool_result(req_id, name, arguments)["content"][0]["text"])

    # Tool 1: list_official_accounts
    accounts_data = call_tool(3, "list_official_accounts", {})
    assert accounts_data["count"] == 2
    by_acc = {a["name"]: a for a in accounts_data["accounts"]}
    assert by_acc["AI工程周刊"]["total_captures"] == 2
    assert by_acc["系统底层"]["article_count"] == 1

    # Tool 2: search_articles (compact output, MUST NOT dump full markdown_content!)
    search_data = call_tool(4, "search_articles", {"query": "流式", "sort": "resonance"})
    assert search_data["count"] == 1
    hit = search_data["articles"][0]
    assert hit["id"] == art1.id
    assert hit["capture_count"] == 2
    assert hit["web_url"] == f"https://kb.example.com/articles/{art1.id}"
    assert "markdown_content" not in hit

    # Tool 3: get_article with pagination
    chunks: list[str] = []
    offset = 0
    total_chars = None
    pages = 0
    while True:
        page = call_tool(
            10 + pages, "get_article", {"article_id": art1.id, "offset": offset, "max_chars": 120}
        )
        chunks.append(page["markdown_content"])
        total_chars = page["total_chars"]
        pages += 1
        if not page["has_more"]:
            assert page["next_offset"] is None
            break
        assert page["next_offset"] == offset + len(page["markdown_content"])
        offset = page["next_offset"]

    assert pages >= 3
    assert total_chars == len(long_body)
    assert "".join(chunks) == long_body

    legacy_previews = (
        "MCP_LEGACY_MODEL_OUTPUT",
        "'MCP_LEGACY_MODEL_OUTPUT_FIRST\nMCP_LEGACY_MODEL_OUTPUT_SECOND'",
    )
    for req_id, preview in enumerate(legacy_previews, start=30):
        with closing(sqlite3.connect(storage.db_path)) as conn, conn:
            conn.execute(
                "UPDATE articles SET enrichment_error = ? WHERE id = ?",
                (
                    "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
                    f"preview={preview}",
                    art2.id,
                ),
            )
        result = call_tool_result(req_id, "get_article", {"article_id": art2.id})
        text_content = result["content"][0]["text"]
        structured = result["structuredContent"]
        assert json.loads(text_content) == structured
        assert (
            structured["enrichment_error"]
            == "整理结果格式无效（Extra data at line 31 column 1, char 1222）"
        )
        for payload in (text_content, json.dumps(structured)):
            assert "MCP_LEGACY_MODEL_OUTPUT" not in payload
            assert "preview=" not in payload

    # Tool 4: list_unenriched
    unenriched_data = call_tool(20, "list_unenriched", {"limit": 10})
    assert unenriched_data["count"] == 1
    assert unenriched_data["articles"][0]["id"] == art2.id

    # Tool 5: update_article_metadata
    updated_data = call_tool(
        21,
        "update_article_metadata",
        {
            "article_id": art2.id,
            "summary": "由 Agent 通过 MCP 写回的摘要。",
            "key_takeaways": ["FTS5 trigram 适合中文", "WAL 提升并发"],
            "tags": ["SQLite", "全文检索"],
            "reuse_contexts": ["搭建轻量知识库时参考"],
            "topic": "数据库",
        },
    )
    assert updated_data["status"] == "enriched"
    assert updated_data["tags"] == ["SQLite", "全文检索"]
    # Verify original body was not altered and list_unenriched is now empty
    art2_reloaded = storage.get_article(art2.id)
    assert art2_reloaded is not None
    assert art2_reloaded.markdown_content == "原文内容尚未整理，等待 MCP 或 Codex 写回。"
    assert art2_reloaded.enrichment_error is None
    assert call_tool(22, "list_unenriched", {})["count"] == 0

    partial = call_tool(29, "update_article_metadata", {"article_id": art2.id, "tags": []})
    assert partial["tags"] == []
    for field in ("summary", "key_takeaways", "reuse_contexts", "topic", "status"):
        assert partial[field] == updated_data[field]

    # Tool 6: add_annotation
    ann_data = call_tool(
        23,
        "add_annotation",
        {"article_id": art1.id, "content": "来自 Antigravity MCP 的复用批注"},
    )
    assert ann_data["annotation"]["source"] == "mcp"
    assert ann_data["annotation"]["content"] == "来自 Antigravity MCP 的复用批注"

    art1_fetched = call_tool(24, "get_article", {"article_id": art1.id})
    assert len(art1_fetched["annotations"]) == 1
    assert art1_fetched["annotations"][0]["content"] == "来自 Antigravity MCP 的复用批注"


def test_mcp_handler_direct_for_stdio_mode(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir)
    storage = ArticleStorage(data_dir)
    storage.init_db()
    handler = MCPHandler(storage=storage, settings=settings)

    ping_resp = handler.handle_payload({"jsonrpc": "2.0", "id": "p1", "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": "p1", "result": {}}

    list_resp = handler.handle_payload({"jsonrpc": "2.0", "id": "t1", "method": "tools/list"})
    assert len(list_resp["result"]["tools"]) == 6
