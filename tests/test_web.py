from __future__ import annotations

import sqlite3
from contextlib import closing
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.enricher import CodexEnricher
from app.main import create_app
from app.models import EnrichmentResult
from app.scraper import ArticleScraper, ScrapedArticle
from app.service import ArticleService
from app.storage import ArticleStorage, canonicalize_url


class MockWebScraper(ArticleScraper):
    async def fetch_article(self, url: str, article_id: str) -> ScrapedArticle:
        images_dir = self.data_dir / "articles" / article_id / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / "img_001.png").write_bytes(b"\x89PNG\r\n\x1a\nlocal-img-bytes")
        return ScrapedArticle(
            title="Web 端测试文章",
            official_account="前端与工程",
            publish_time="2026-04-12T10:00:00+08:00",
            source_type="wechat",
            markdown_content="# 正文标题\n\n这里有一张本地化图片：\n\n![配图](/media/"
            + article_id
            + "/img_001.png)",
            image_count=1,
            canonical_url=canonicalize_url(url),
            original_url=url,
        )


def _setup_web_app(tmp_path: Path) -> tuple[TestClient, ArticleStorage, Settings]:
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        public_base_url="https://kb.example.com",
        web_password="my-private-password",
        session_secret="my-session-secret",
        mcp_bearer_token="my-bearer-token",
        telegram_bot_token="",
    )
    storage = ArticleStorage(data_dir)
    storage.init_db()
    scraper = MockWebScraper(data_dir)

    async def fake_enrich(prompt: str) -> dict:
        return {
            "summary": "重新整理后的摘要",
            "key_takeaways": ["要点A"],
            "tags": ["Web测试"],
            "reuse_contexts": ["UI回归测试"],
            "topic": "工程",
        }

    service = ArticleService(
        settings=settings,
        storage=storage,
        scraper=scraper,
        enricher=CodexEnricher(settings, runner=fake_enrich),
    )
    app = create_app(settings=settings, service=service)
    return TestClient(app), storage, settings


def test_strictly_private_routes_require_auth_and_health_is_minimal(tmp_path: Path) -> None:
    client, storage, _ = _setup_web_app(tmp_path)

    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/PrivateArt01",
        original_url="https://mp.weixin.qq.com/s/PrivateArt01",
        title="绝密私人文章标题",
        official_account="私人公众号",
        markdown_content="私人内容不可公开访问",
    )
    img_dir = storage.articles_dir / art.id / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "img_001.png").write_bytes(b"secret-image")

    # /health returns minimal ok with NO private data
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    # All Web pages and media MUST redirect to /login when unauthenticated
    for path in ("/", "/accounts", f"/articles/{art.id}", f"/media/{art.id}/img_001.png"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code in (302, 303, 307, 401), (
            f"Expected redirect/401 for {path}, got {resp.status_code}"
        )
        if resp.status_code in (302, 303, 307):
            assert resp.headers["location"].startswith("/login")
        assert "绝密私人文章标题" not in resp.text

    # Unauthenticated POST actions must also be rejected
    for post_path, data in (
        (f"/articles/{art.id}/annotations", {"content": "hacked"}),
        (f"/articles/{art.id}/reenrich", {}),
        (f"/articles/{art.id}/delete", {}),
    ):
        resp = client.post(post_path, data=data, follow_redirects=False)
        assert resp.status_code in (302, 303, 401)
        if resp.status_code in (302, 303):
            assert resp.headers["location"].startswith("/login")

    # Unauthenticated /api/capture returns 401 JSON
    api_resp = client.post("/api/capture", json={"url": "https://mp.weixin.qq.com/s/NoAuth"})
    assert api_resp.status_code == 401
    assert api_resp.json() == {"error": "unauthorized"}


def test_login_api_capture_article_rendering_media_and_annotations(tmp_path: Path) -> None:
    client, storage, _ = _setup_web_app(tmp_path)

    # 1. Capture via /api/capture using Bearer token (with optional note)
    cap_resp = client.post(
        "/api/capture",
        headers={"Authorization": "Bearer my-bearer-token"},
        json={
            "url": "https://mp.weixin.qq.com/s/WebFlow01?chksm=123",
            "note": "通过快捷指令顺手记录的批注",
        },
    )
    assert cap_resp.status_code == 200
    cap_data = cap_resp.json()
    article_id = cap_data["article"]["id"]
    assert cap_data["is_recapture"] is False
    assert cap_data["annotation"]["content"] == "通过快捷指令顺手记录的批注"

    # Enrich the article so Web detail page renders full AI enrichment panel
    storage.update_enrichment(
        article_id,
        EnrichmentResult(
            summary="这是展示在页面上的摘要",
            key_takeaways=["第一条核心要点", "第二条核心要点"],
            tags=["工程实践", "知识库"],
            reuse_contexts=["后续写文章时参考"],
            topic="工程实践",
        ),
        status="enriched",
    )

    # Re-capture once via /api/capture so capture_count == 2
    recap_resp = client.post(
        "/api/capture",
        headers={"Authorization": "Bearer my-bearer-token"},
        json={"url": "https://mp.weixin.qq.com/s/WebFlow01?scene=126"},
    )
    assert recap_resp.status_code == 200
    assert recap_resp.json()["is_recapture"] is True
    assert recap_resp.json()["article"]["capture_count"] == 2

    # 2. Wrong password returns 401
    bad_login = client.post(
        "/login",
        data={"password": "wrong-password", "next": "/"},
        follow_redirects=False,
    )
    assert bad_login.status_code == 401

    # 3. Correct password sets HttpOnly signed cookie and redirects to /
    good_login = client.post(
        "/login",
        data={"password": "my-private-password", "next": "/"},
        follow_redirects=False,
    )
    assert good_login.status_code == 303
    assert good_login.headers["location"] == "/"
    set_cookie = good_login.headers.get("set-cookie", "").lower()
    assert "kb_session=" in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie

    # 4. Authenticated index, accounts, and article detail pages render expected content
    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert "Web 端测试文章" in index_resp.text
    assert "前端与工程" in index_resp.text
    assert "×2" in index_resp.text

    accounts_resp = client.get("/accounts")
    assert accounts_resp.status_code == 200
    assert "前端与工程" in accounts_resp.text

    detail_resp = client.get(f"/articles/{article_id}")
    assert detail_resp.status_code == 200
    assert "Web 端测试文章" in detail_resp.text
    assert f"/media/{article_id}/img_001.png" in detail_resp.text
    assert "通过快捷指令顺手记录的批注" in detail_resp.text
    assert "这是展示在页面上的摘要" in detail_resp.text
    assert "第一条核心要点" in detail_resp.text

    # 5. Authenticated /media/{id}/{filename} serves localized image bytes
    media_resp = client.get(f"/media/{article_id}/img_001.png")
    assert media_resp.status_code == 200
    assert media_resp.content == b"\x89PNG\r\n\x1a\nlocal-img-bytes"

    # Path traversal attempt must fail (400 or 404)
    traversal_resp = client.get(f"/media/{article_id}/..%2Farticle.md")
    assert traversal_resp.status_code in (400, 404)

    # 6. Web form adds a new annotation
    add_ann_resp = client.post(
        f"/articles/{article_id}/annotations",
        data={"content": "在网页阅读器里补充的批注"},
        follow_redirects=False,
    )
    assert add_ann_resp.status_code == 303
    detail_after = client.get(f"/articles/{article_id}")
    assert "在网页阅读器里补充的批注" in detail_after.text

    # 7. Reenrich route updates enrichment metadata
    reenrich_resp = client.post(f"/articles/{article_id}/reenrich", follow_redirects=False)
    assert reenrich_resp.status_code == 303
    reloaded = storage.get_article(article_id)
    assert reloaded is not None
    assert reloaded.summary == "重新整理后的摘要"

    # 8. Logout clears session cookie
    logout_resp = client.post("/logout", follow_redirects=False)
    assert logout_resp.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303


def test_app_lifespan_starts_and_stops_cleanly(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        web_password="pw",
        session_secret="sec",
        mcp_bearer_token="tok",
        telegram_bot_token="",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert app.state.service.worker_running is True
    assert app.state.service.worker_running is False


@pytest.mark.parametrize(
    "stored_error, expected, prior_summary",
    [
        (
            "整理结果格式无效（Extra data at line 31 column 1, char 1222）",
            "整理结果格式无效（Extra data at line 31 column 1, char 1222）",
            "",
        ),
        (
            "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
            "preview=LEGACY_MODEL_OUTPUT",
            "整理结果格式无效（Extra data at line 31 column 1, char 1222）",
            "",
        ),
        (
            "AGY CLI 'response' field is not valid JSON: Extra data: line 31 column 1 (char 1222); "
            "preview='LEGACY_MODEL_OUTPUT_FIRST\nLEGACY_MODEL_OUTPUT_SECOND'",
            "整理结果格式无效（Extra data at line 31 column 1, char 1222）",
            "此前整理的摘要",
        ),
        (
            "AGY CLI returned invalid JSON: Expecting value: line 1 column 1 (char 0)"
            " LEGACY_MODEL_OUTPUT",
            "整理结果格式无效（Outer JSON: Expecting value at line 1 column 1, char 0）",
            "",
        ),
        ("AGY CLI failed (exit 1): LEGACY_MODEL_OUTPUT", "自动整理失败（AGY exit code: 1）", ""),
        (
            "AGY CLI JSON envelope contained an empty 'response' (status=SUCCESS, stderr: "
            'Print mode: soft-denying tool confirmation "ReadFile", CancelCascadeInvocation requested, '
            "noise: LEGACY_MODEL_OUTPUT).; preview=hidden",
            "整理结果格式无效（Empty response; AGY status: SUCCESS; signals: "
            'Print mode: soft-denying tool confirmation "ReadFile", CancelCascadeInvocation requested）',
            "",
        ),
        ("codex cli timed out", "自动整理超时", ""),
    ],
)
def test_web_article_and_capture_expose_only_safe_enrichment_error(
    tmp_path: Path, stored_error: str, expected: str, prior_summary: str
) -> None:
    client, storage, _ = _setup_web_app(tmp_path)
    art, _ = storage.upsert_captured_article(
        canonical_url="https://mp.weixin.qq.com/s/ErrDisplay01",
        original_url="https://mp.weixin.qq.com/s/ErrDisplay01",
        title="整理异常提示测试",
        official_account="测试号",
        markdown_content="完整原文",
    )
    # Simulate an existing database row written before diagnostic sanitization.
    with closing(sqlite3.connect(storage.db_path)) as conn, conn:
        conn.execute(
            "UPDATE articles SET summary = ?, enrichment_error = ? WHERE id = ?",
            (prior_summary, stored_error, art.id),
        )

    client.post("/login", data={"password": "my-private-password", "next": "/"})
    detail = client.get(f"/articles/{art.id}")
    assert detail.status_code == 200
    if prior_summary:
        assert prior_summary in detail.text
        assert f"上次重新整理失败：{expected}" in unescape(detail.text)
    else:
        assert f"上次整理失败：{expected}" in unescape(detail.text)
    assert "LEGACY_MODEL_OUTPUT" not in detail.text
    assert "preview=" not in detail.text

    recapture = client.post("/api/capture", json={"url": art.canonical_url, "note": "重新收录"})
    assert recapture.status_code == 200
    assert recapture.json()["is_recapture"] is True
    assert recapture.json()["article"]["enrichment_error"] == expected
    assert "LEGACY_MODEL_OUTPUT" not in recapture.text
    assert "preview=" not in recapture.text
