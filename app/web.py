from __future__ import annotations

import hmac
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from uuid import uuid4

import markdown as md_lib
from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field

from app.config import Settings
from app.mcp_server import verify_mcp_bearer_token
from app.service import ArticleService

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "kb_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 days
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_SCRIPT_TAG_RE = re.compile(
    r"<\s*script\b[^>]*>.*?<\s*/\s*script\s*>", re.IGNORECASE | re.DOTALL
)
_INLINE_EVENT_RE = re.compile(
    r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE
)
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class CaptureAPIRequest(BaseModel):
    url: str = Field(..., min_length=1)
    note: str | None = None
    force_refresh: bool = False


class BatchImportItem(BaseModel):
    url: str = Field(..., min_length=1)
    title: str = ""
    official_account: str = ""
    sent_at: str = ""
    note: str = ""


class BatchImportRequest(BaseModel):
    items: list[BatchImportItem] = Field(..., min_length=1)
    archive_delay_min: float = 2.5
    archive_delay_max: float = 3.8
    enrich_delay: float = 4.0
    enrich_limit: int = 0
    skip_enrich: bool = False
    quota_wait_minutes: int = 125
    max_quota_waits: int = 6


def _make_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="wechat-kb-session")


def _create_session_token(settings: Settings) -> str:
    serializer = _make_serializer(settings)
    return serializer.dumps({"auth": True, "v": 1})


def _is_authenticated_session(request: Request, settings: Settings) -> bool:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return False
    serializer = _make_serializer(settings)
    try:
        data = serializer.loads(token, max_age=SESSION_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return False
    return isinstance(data, dict) and data.get("auth") is True


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    if proto == "https":
        return True
    return request.url.scheme == "https"


def _safe_next_url(next_url: str | None) -> str:
    if not next_url:
        return "/"
    candidate = next_url.strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    return candidate


def _login_redirect(request: Request) -> RedirectResponse:
    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    login_url = f"/login?{urlencode({'next': target})}" if target and target != "/" else "/login"
    return RedirectResponse(url=login_url, status_code=303)


def _render_markdown(markdown_text: str) -> str:
    rendered = md_lib.markdown(
        markdown_text or "",
        extensions=["extra", "fenced_code", "tables", "nl2br", "sane_lists"],
    )
    rendered = _SCRIPT_TAG_RE.sub("", rendered)
    rendered = _INLINE_EVENT_RE.sub("", rendered)
    return rendered


def _format_timestamp(ts: str | None) -> str:
    if not ts:
        return ""
    cleaned = ts.replace("T", " ").replace("Z", "")
    if "+" in cleaned:
        cleaned = cleaned.split("+", 1)[0]
    return cleaned[:16]


def create_web_router(settings: Settings, service: ArticleService) -> APIRouter:
    router = APIRouter()
    storage = service.storage
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["short_time"] = _format_timestamp

    def _sidebar_context() -> dict[str, Any]:
        accounts = storage.list_official_accounts()
        tags = storage.list_all_tags()
        unenriched = storage.list_unenriched(limit=500)
        total_articles = sum(acc.article_count for acc in accounts)
        return {
            "sidebar_accounts": accounts,
            "sidebar_tags": tags,
            "total_articles": total_articles,
            "unenriched_count": len(unenriched),
        }

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str | None = None) -> Response:
        if _is_authenticated_session(request, settings):
            return RedirectResponse(url=_safe_next_url(next), status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": None,
                "next_url": _safe_next_url(next),
            },
        )

    @router.post("/login", response_class=HTMLResponse)
    async def login_submit(
        request: Request,
        password: str = Form(...),
        next: str = Form("/"),
    ) -> Response:
        expected = settings.web_password or ""
        if expected and hmac.compare_digest(password, expected):
            resp = RedirectResponse(url=_safe_next_url(next), status_code=303)
            resp.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=_create_session_token(settings),
                max_age=SESSION_MAX_AGE_SECONDS,
                httponly=True,
                samesite="lax",
                secure=_is_https_request(request),
                path="/",
            )
            return resp
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "密码不正确，请重试。",
                "next_url": _safe_next_url(next),
            },
            status_code=401,
        )

    @router.post("/logout")
    async def logout() -> RedirectResponse:
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return resp

    @router.post("/api/capture")
    async def api_capture(
        request: Request, body: CaptureAPIRequest
    ) -> JSONResponse:
        is_bearer = verify_mcp_bearer_token(request, settings)
        is_session = _is_authenticated_session(request, settings)
        if not (is_bearer or is_session):
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        url = body.url.strip()
        if not url.startswith(("http://", "https://")):
            return JSONResponse(
                {"error": "invalid_url", "detail": "URL must start with http:// or https://"},
                status_code=400,
            )

        source = "api" if is_bearer else "web"
        try:
            result = await service.capture_url(
                url=url,
                source=source,
                force_refresh=body.force_refresh,
            )
        except Exception as exc:
            logger.warning("API capture failed for %s: %s", url, exc)
            return JSONResponse(
                {"error": "capture_failed", "detail": str(exc)},
                status_code=502,
            )

        article = result.article
        annotation_data = None
        if body.note and body.note.strip():
            ann = storage.add_annotation(
                article_id=article.id,
                content=body.note.strip(),
                source=source,
            )
            annotation_data = ann.model_dump()
            refreshed = storage.get_article(article.id)
            if refreshed is not None:
                article = refreshed

        base = settings.public_base_url.rstrip("/")
        return JSONResponse(
            {
                "article": article.model_dump(),
                "is_recapture": result.is_recapture,
                "enrichment_queued": result.enrichment_queued,
                "annotation": annotation_data,
                "web_url": f"{base}/articles/{article.id}",
            },
            status_code=200,
        )

    @router.post("/api/import")
    async def api_batch_import(
        request: Request, body: BatchImportRequest
    ) -> JSONResponse:
        is_bearer = verify_mcp_bearer_token(request, settings)
        is_session = _is_authenticated_session(request, settings)
        if not (is_bearer or is_session):
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        batches_dir = Path(settings.data_dir) / "import_batches"
        batches_dir.mkdir(parents=True, exist_ok=True)
        batch_id = uuid4().hex[:12]
        batch_file = batches_dir / f"batch_{batch_id}.json"
        batch_file.write_text(
            json.dumps([item.model_dump() for item in body.items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        script_path = Path(__file__).resolve().parent.parent / "scripts" / "overnight_import.py"
        if not script_path.is_file():
            return JSONResponse(
                {"error": "importer_missing", "detail": str(script_path)},
                status_code=500,
            )

        log_path = Path(settings.data_dir) / "overnight_import.log"
        cmd = [
            sys.executable,
            str(script_path),
            "--input",
            str(batch_file),
            "--archive-delay-min",
            str(body.archive_delay_min),
            "--archive-delay-max",
            str(body.archive_delay_max),
            "--enrich-delay",
            str(body.enrich_delay),
            "--enrich-limit",
            str(body.enrich_limit),
            "--quota-wait-minutes",
            str(body.quota_wait_minutes),
            "--max-quota-waits",
            str(body.max_quota_waits),
        ]
        if body.skip_enrich:
            cmd.append("--skip-enrich")

        with log_path.open("ab") as log_fp:
            proc = subprocess.Popen(
                cmd,
                cwd=str(script_path.parent.parent),
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        return JSONResponse(
            {
                "status": "started",
                "batch_id": batch_id,
                "pid": proc.pid,
                "total_items": len(body.items),
                "batch_file": str(batch_file),
                "log_file": str(log_path),
            },
            status_code=202,
        )

    @router.get("/api/import/status")
    async def api_batch_import_status(request: Request) -> JSONResponse:
        is_bearer = verify_mcp_bearer_token(request, settings)
        is_session = _is_authenticated_session(request, settings)
        if not (is_bearer or is_session):
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        status_path = Path(settings.data_dir) / "overnight_status.json"
        if not status_path.is_file():
            return JSONResponse({"phase": "idle"}, status_code=200)
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return JSONResponse({"phase": "unknown", "error": str(exc)}, status_code=200)
        return JSONResponse(data, status_code=200)

    @router.post("/capture")
    async def web_capture(
        request: Request,
        url: str = Form(...),
        note: str = Form(""),
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        cleaned_url = url.strip()
        if not cleaned_url.startswith(("http://", "https://")):
            return RedirectResponse(
                url=f"/?error={quote('请输入有效的 http:// 或 https:// 文章链接')}",
                status_code=303,
            )
        try:
            result = await service.capture_url(cleaned_url, source="web")
            if note.strip():
                storage.add_annotation(
                    article_id=result.article.id,
                    content=note.strip(),
                    source="web",
                )
        except Exception as exc:
            logger.warning("Web capture failed for %s: %s", cleaned_url, exc)
            return RedirectResponse(
                url=f"/?error={quote(f'收录失败：{exc}')}",
                status_code=303,
            )
        return RedirectResponse(
            url=f"/articles/{result.article.id}",
            status_code=303,
        )

    @router.get("/", response_class=HTMLResponse)
    async def index_page(
        request: Request,
        q: str | None = Query(default=None),
        account: str | None = Query(default=None),
        tag: str | None = Query(default=None),
        status: str | None = Query(default=None),
        resonance: int = Query(default=0),
        sort: str = Query(default="recent"),
        error: str | None = Query(default=None),
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        clean_q = q.strip() if q and q.strip() else None
        clean_account = account.strip() if account and account.strip() else None
        clean_tag = tag.strip() if tag and tag.strip() else None
        clean_status = status.strip() if status and status.strip() else None
        effective_sort = "resonance" if (sort == "resonance" or resonance) else "recent"

        articles = storage.list_articles(
            query=clean_q,
            account=clean_account,
            tag=clean_tag,
            status=clean_status,
            sort=effective_sort,
            limit=100,
            offset=0,
            min_captures=2 if resonance else None,
        )

        context = {
            **_sidebar_context(),
            "articles": articles,
            "query": clean_q or "",
            "active_account": clean_account,
            "active_tag": clean_tag,
            "active_status": clean_status,
            "active_resonance": bool(resonance),
            "sort": effective_sort,
            "error_message": error,
            "active_nav": (
                "resonance"
                if resonance
                else "unenriched"
                if clean_status == "unenriched"
                else "all"
                if not (clean_account or clean_tag or clean_status)
                else ""
            ),
        }
        return templates.TemplateResponse(
            request=request, name="index.html", context=context
        )

    @router.get("/accounts", response_class=HTMLResponse)
    async def accounts_page(request: Request) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        sidebar = _sidebar_context()
        return templates.TemplateResponse(
            request=request,
            name="accounts.html",
            context={
                **sidebar,
                "accounts": sidebar["sidebar_accounts"],
                "active_nav": "accounts",
            },
        )

    @router.get("/articles/{article_id}", response_class=HTMLResponse)
    async def article_detail_page(
        request: Request,
        article_id: str,
        notice: str | None = Query(default=None),
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        article = storage.get_article(article_id)
        if article is None:
            raise HTTPException(status_code=404, detail="Article not found")

        article_html = _render_markdown(article.markdown_content)
        notice_text = None
        if notice == "reenrich_queued":
            notice_text = "已加入 Codex 重新整理队列，稍后刷新页面查看更新结果。"

        return templates.TemplateResponse(
            request=request,
            name="article.html",
            context={
                **_sidebar_context(),
                "article": article,
                "article_html": article_html,
                "notice_text": notice_text,
                "active_nav": "",
            },
        )

    @router.post("/articles/{article_id}/annotations")
    async def add_article_annotation(
        request: Request,
        article_id: str,
        content: str = Form(...),
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        article = storage.get_article(article_id)
        if article is None:
            raise HTTPException(status_code=404, detail="Article not found")

        cleaned = content.strip()
        if cleaned:
            storage.add_annotation(article_id=article_id, content=cleaned, source="web")
        return RedirectResponse(
            url=f"/articles/{article_id}#annotations",
            status_code=303,
        )

    @router.post("/articles/{article_id}/reenrich")
    async def reenrich_article_route(
        request: Request,
        article_id: str,
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        article = storage.get_article(article_id)
        if article is None:
            raise HTTPException(status_code=404, detail="Article not found")

        await service.reenrich_article(article_id)
        return RedirectResponse(
            url=f"/articles/{article_id}?notice=reenrich_queued",
            status_code=303,
        )

    @router.post("/articles/{article_id}/delete")
    async def delete_article_route(
        request: Request,
        article_id: str,
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        storage.delete_article(article_id)
        return RedirectResponse(url="/", status_code=303)

    @router.get("/media/{article_id}/{filename}")
    async def serve_article_media(
        request: Request,
        article_id: str,
        filename: str,
    ) -> Response:
        if not _is_authenticated_session(request, settings):
            return _login_redirect(request)

        if (
            not _SAFE_SEGMENT_RE.match(article_id)
            or not _SAFE_SEGMENT_RE.match(filename)
            or ".." in article_id
            or ".." in filename
        ):
            raise HTTPException(status_code=400, detail="Invalid media path")

        images_dir = (
            Path(settings.data_dir) / "articles" / article_id / "images"
        ).resolve()
        file_path = (images_dir / filename).resolve()
        try:
            file_path.relative_to(images_dir)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid media path")

        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Media file not found")

        return FileResponse(
            path=file_path,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    return router
