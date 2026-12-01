from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import subprocess
import sys
import time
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

from app.briefings import BriefingStore, extract_markdown_toc, validate_briefing_date
from app.channels.qq.manager import QQChannelManager
from app.channels.qq.onboarding import QQOnboardingError
from app.config import Settings
from app.enrichment_diagnostics import sanitize_enrichment_error
from app.mcp_server import verify_mcp_bearer_token
from app.service import ArticleService
from app.web_auth import MIN_PASSWORD_LENGTH, WebAuthStore

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "kb_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 days
RECOVERY_WINDOW_SECONDS = 60 * 10  # 10 minutes
CSRF_MAX_AGE_SECONDS = 60 * 60 * 24  # 24 hours
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_SCRIPT_TAG_RE = re.compile(r"<\s*script\b[^>]*>.*?<\s*/\s*script\s*>", re.IGNORECASE | re.DOTALL)
_INLINE_EVENT_RE = re.compile(r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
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


def _make_csrf_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="qq-settings-csrf")


def _session_csrf_binding(request: Request) -> str:
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
    return hashlib.sha256(raw_cookie.encode("utf-8")).hexdigest()[:32]


def _create_csrf_token(
    request: Request,
    settings: Settings,
    *,
    session_version: int,
) -> str:
    serializer = _make_csrf_serializer(settings)
    return serializer.dumps(
        {
            "sv": int(session_version),
            "sb": _session_csrf_binding(request),
            "n": secrets.token_hex(8),
        }
    )


def _verify_csrf_token(
    request: Request,
    settings: Settings,
    *,
    session_version: int,
    token: str | None,
) -> bool:
    cleaned = (token or "").strip()
    if not cleaned:
        return False
    serializer = _make_csrf_serializer(settings)
    try:
        data = serializer.loads(cleaned, max_age=CSRF_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return False
    if not isinstance(data, dict):
        return False
    if data.get("sv") != int(session_version):
        return False
    expected = _session_csrf_binding(request)
    actual = str(data.get("sb") or "")
    return bool(actual) and hmac.compare_digest(actual, expected)


def _parse_bool_flag(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "on", "yes"}


async def _extract_api_csrf_token(request: Request) -> str:
    header_token = (request.headers.get("x-csrf-token") or "").strip()
    if header_token:
        return header_token
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            body = None
        if isinstance(body, dict):
            raw = body.get("csrf_token")
            if isinstance(raw, str):
                return raw.strip()
    elif (
        "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type
    ):
        try:
            form = await request.form()
        except Exception:
            form = None
        if form is not None:
            raw = form.get("csrf_token")
            if isinstance(raw, str):
                return raw.strip()
    return ""


def _qq_state_badge(qq_status: dict[str, Any] | None) -> tuple[str, str]:
    if not qq_status:
        return ("未配置", "status-pending")
    cfg = qq_status.get("config") or {}
    gw = qq_status.get("gateway") or {}
    state = str(gw.get("state") or "stopped")
    if state == "connected":
        return ("已连接", "status-enriched")
    if state == "connecting":
        return ("连接中", "status-warning")
    if state == "reconnecting":
        return ("重连中", "status-warning")
    if state == "error":
        return ("连接异常", "status-failed")
    if not cfg.get("configured"):
        return ("未配置", "status-pending")
    if not cfg.get("enabled"):
        return ("已停用", "status-pending")
    return ("已停止", "status-pending")


def _create_session_token(
    settings: Settings,
    *,
    session_version: int = 1,
    recovery_until: int | None = None,
) -> str:
    serializer = _make_serializer(settings)
    payload: dict[str, Any] = {
        "auth": True,
        "v": 2,
        "sv": int(session_version),
        "sid": secrets.token_hex(8),
    }
    if recovery_until is not None:
        payload["recovery_until"] = int(recovery_until)
    return serializer.dumps(payload)


def _read_session_payload(
    request: Request,
    settings: Settings,
    web_auth: WebAuthStore,
) -> dict[str, Any] | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    serializer = _make_serializer(settings)
    try:
        data = serializer.loads(token, max_age=SESSION_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or data.get("auth") is not True:
        return None
    if data.get("sv") != web_auth.get_session_version():
        return None
    return data


def _is_authenticated_session(
    request: Request,
    settings: Settings,
    web_auth: WebAuthStore,
) -> bool:
    return _read_session_payload(request, settings, web_auth) is not None


def _is_recovery_active(payload: dict[str, Any] | None) -> bool:
    if not payload:
        return False
    recovery_until = payload.get("recovery_until")
    if isinstance(recovery_until, bool) or not isinstance(recovery_until, (int, float)):
        return False
    return int(recovery_until) > int(time.time())


def _recovery_minutes_remaining(payload: dict[str, Any] | None) -> int:
    if not _is_recovery_active(payload) or payload is None:
        return 0
    remaining = int(payload["recovery_until"]) - int(time.time())
    return max(1, math.ceil(remaining / 60))


def _set_session_cookie(
    response: Response,
    request: Request,
    settings: Settings,
    *,
    session_version: int,
    recovery_until: int | None = None,
) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_create_session_token(
            settings,
            session_version=session_version,
            recovery_until=recovery_until,
        ),
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )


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


_HEADING_HTML_RE = re.compile(r"<(h[23])>(.*?)</\1>", re.IGNORECASE | re.DOTALL)


def _render_markdown(markdown_text: str, *, add_section_ids: bool = False) -> str:
    rendered = md_lib.markdown(
        markdown_text or "",
        extensions=["extra", "fenced_code", "tables", "nl2br", "sane_lists"],
    )
    rendered = _SCRIPT_TAG_RE.sub("", rendered)
    rendered = _INLINE_EVENT_RE.sub("", rendered)
    if add_section_ids:
        counter = 0

        def _inject_id(match: re.Match[str]) -> str:
            nonlocal counter
            counter += 1
            return f'<{match.group(1)} id="sec-{counter}">{match.group(2)}</{match.group(1)}>'

        rendered = _HEADING_HTML_RE.sub(_inject_id, rendered)
    return rendered


def _format_timestamp(ts: str | None) -> str:
    if not ts:
        return ""
    cleaned = ts.replace("T", " ").replace("Z", "")
    if "+" in cleaned:
        cleaned = cleaned.split("+", 1)[0]
    return cleaned[:16]


def create_web_router(
    settings: Settings,
    service: ArticleService,
    web_auth: WebAuthStore | None = None,
    qq_manager: QQChannelManager | None = None,
    briefing_store: BriefingStore | None = None,
) -> APIRouter:
    router = APIRouter()
    storage = service.storage
    auth_store = web_auth if web_auth is not None else WebAuthStore(settings)
    if web_auth is None:
        auth_store.init_db()
    b_store = (
        briefing_store
        if briefing_store is not None
        else BriefingStore(settings.assistant_db_path, settings.briefings_dir)
    )
    if briefing_store is None:
        b_store.init_db()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["short_time"] = _format_timestamp

    def _resolve_qq_manager(request: Request) -> QQChannelManager | None:
        if qq_manager is not None:
            return qq_manager
        candidate = getattr(request.app.state, "qq_manager", None)
        return candidate if isinstance(candidate, QQChannelManager) else None

    def _sidebar_context(session_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        accounts = storage.list_official_accounts()
        tags = storage.list_all_tags()
        unenriched = storage.list_unenriched(limit=500)
        total_articles = sum(acc.article_count for acc in accounts)
        total_briefings = b_store.count_briefings()
        return {
            "sidebar_accounts": accounts,
            "sidebar_tags": tags,
            "total_articles": total_articles,
            "unenriched_count": len(unenriched),
            "total_briefings": total_briefings,
            "is_default_password": auth_store.is_using_default_password(),
            "recovery_active": _is_recovery_active(session_payload),
            "recovery_minutes": _recovery_minutes_remaining(session_payload),
        }

    def _settings_context(
        request: Request,
        session_payload: dict[str, Any] | None,
        *,
        notice_text: str | None = None,
        password_error: str | None = None,
    ) -> dict[str, Any]:
        sidebar = _sidebar_context(session_payload)
        ai_backend = (
            getattr(request.app.state, "ai_backend_name", None)
            or getattr(settings, "ai_backend", None)
            or "agy"
        )
        telegram_enabled = bool((settings.telegram_bot_token or "").strip())
        manager = _resolve_qq_manager(request)
        qq_status = manager.get_status_view() if manager is not None else None
        if qq_status is not None:
            qq_cfg = qq_status["config"]
            qq_configured = bool(qq_cfg["configured"])
            qq_enabled = bool(qq_cfg["enabled"] and qq_cfg["configured"])
            qq_sandbox = bool(qq_cfg["sandbox"])
            qq_source = str(qq_cfg["source"])
            qq_state_label, qq_state_class = _qq_state_badge(qq_status)
        else:
            qq_configured = settings.qq_bot_configured
            qq_enabled = settings.qq_bot_configured
            qq_sandbox = settings.qq_bot_sandbox
            qq_source = "env"
            qq_state_label = "已配置" if qq_configured else "未配置"
            qq_state_class = "status-enriched" if qq_configured else "status-pending"

        enabled_channels: list[str] = []
        if telegram_enabled:
            enabled_channels.append("Telegram")
        if qq_enabled:
            enabled_channels.append("QQ")
        return {
            **sidebar,
            "active_nav": "settings",
            "notice_text": notice_text,
            "password_error": password_error,
            "min_password_length": MIN_PASSWORD_LENGTH,
            "has_custom_password": auth_store.has_custom_password(),
            "ai_backend_name": str(ai_backend),
            "telegram_enabled": telegram_enabled,
            "qq_enabled": qq_enabled,
            "qq_configured": qq_configured,
            "qq_sandbox": qq_sandbox,
            "qq_source": qq_source,
            "qq_source_label": "SQLite 运行时配置" if qq_source == "sqlite" else ".env 初始配置",
            "qq_state_label": qq_state_label,
            "qq_state_class": qq_state_class,
            "qq_status": qq_status,
            "enabled_channels": enabled_channels,
            "accounts_count": len(sidebar["sidebar_accounts"]),
        }

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next: str | None = None) -> Response:
        if _is_authenticated_session(request, settings, auth_store):
            return RedirectResponse(url=_safe_next_url(next), status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": None,
                "code_error": None,
                "show_code_panel": False,
                "password_configured": auth_store.is_password_login_configured(),
                "next_url": _safe_next_url(next),
            },
        )

    @router.post("/login", response_class=HTMLResponse)
    async def login_submit(
        request: Request,
        password: str = Form(""),
        next: str = Form("/"),
    ) -> Response:
        if auth_store.verify_password(password):
            resp = RedirectResponse(url=_safe_next_url(next), status_code=303)
            _set_session_cookie(
                resp,
                request,
                settings,
                session_version=auth_store.get_session_version(),
            )
            return resp
        if not auth_store.is_password_login_configured():
            error_msg = (
                "当前未配置网页密码，请先通过 Telegram / QQ 发送 /weblogin 获取一次性登录方式，"
                "或使用命令行工具设置密码。"
            )
        else:
            error_msg = "密码不正确，请重试。"
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": error_msg,
                "code_error": None,
                "show_code_panel": False,
                "password_configured": auth_store.is_password_login_configured(),
                "next_url": _safe_next_url(next),
            },
            status_code=401,
        )

    @router.post("/login/code", response_class=HTMLResponse)
    async def login_code_submit(
        request: Request,
        code: str = Form(""),
        next: str = Form("/"),
    ) -> Response:
        if auth_store.consume_one_time_token(code):
            resp = RedirectResponse(url=_safe_next_url(next), status_code=303)
            _set_session_cookie(
                resp,
                request,
                settings,
                session_version=auth_store.get_session_version(),
                recovery_until=int(time.time()) + RECOVERY_WINDOW_SECONDS,
            )
            return resp
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": None,
                "code_error": "一次性登录码无效、已被使用或已过期，请在 Telegram / QQ 重新发送 /weblogin 获取。",
                "show_code_panel": True,
                "password_configured": auth_store.is_password_login_configured(),
                "next_url": _safe_next_url(next),
            },
            status_code=401,
        )

    @router.get("/login/one-time", response_class=HTMLResponse)
    async def one_time_login_page(
        request: Request,
        token: str = Query(default=""),
    ) -> Response:
        cleaned_token = token.strip()
        valid = auth_store.peek_one_time_token(cleaned_token)
        return templates.TemplateResponse(
            request=request,
            name="one_time_login.html",
            context={
                "valid": valid,
                "token": cleaned_token if valid else "",
                "error": (
                    None
                    if valid
                    else "该一次性登录链接无效、已被使用或已过期。请在 Telegram / QQ 重新发送 /weblogin 获取新链接。"
                ),
            },
        )

    @router.post("/login/one-time", response_class=HTMLResponse)
    async def one_time_login_confirm(
        request: Request,
        token: str = Form(""),
    ) -> Response:
        if auth_store.consume_one_time_token(token):
            resp = RedirectResponse(url="/", status_code=303)
            _set_session_cookie(
                resp,
                request,
                settings,
                session_version=auth_store.get_session_version(),
                recovery_until=int(time.time()) + RECOVERY_WINDOW_SECONDS,
            )
            return resp
        return templates.TemplateResponse(
            request=request,
            name="one_time_login.html",
            context={
                "valid": False,
                "token": "",
                "error": "该一次性登录链接无效、已被使用或已过期。请在 Telegram / QQ 重新发送 /weblogin 获取新链接。",
            },
            status_code=401,
        )

    @router.post("/logout")
    async def logout() -> RedirectResponse:
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return resp

    @router.get("/settings", response_class=HTMLResponse)
    async def settings_page(
        request: Request,
        notice: str | None = Query(default=None),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        notice_text = None
        if notice == "password_updated":
            notice_text = (
                "网页登录密码已更新并持久化保存，所有其他浏览器设备已自动退出"
                "（不影响 Telegram / QQ 机器人和 MCP 访问）。"
            )
        elif notice == "sessions_revoked":
            notice_text = "已退出所有其他浏览器设备（不影响 Telegram / QQ 机器人和 MCP 访问）。"

        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context=_settings_context(request, payload, notice_text=notice_text),
        )

    @router.post("/settings/password", response_class=HTMLResponse)
    async def settings_update_password(
        request: Request,
        current_password: str = Form(""),
        new_password: str = Form(""),
        confirm_password: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        recovery_active = _is_recovery_active(payload)
        if not recovery_active and not auth_store.verify_password(current_password):
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_settings_context(
                    request,
                    payload,
                    password_error="当前密码不正确，请重试。若忘记密码，可在 Telegram / QQ 发送 /weblogin。",
                ),
                status_code=400,
            )

        if len(new_password) < MIN_PASSWORD_LENGTH or not new_password.strip():
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_settings_context(
                    request,
                    payload,
                    password_error=f"新密码长度至少为 {MIN_PASSWORD_LENGTH} 位，且不能为空白字符。",
                ),
                status_code=400,
            )

        if not hmac.compare_digest(new_password, confirm_password):
            return templates.TemplateResponse(
                request=request,
                name="settings.html",
                context=_settings_context(
                    request,
                    payload,
                    password_error="两次输入的新密码不一致，请重新核对。",
                ),
                status_code=400,
            )

        new_version = auth_store.set_password(new_password)
        resp = RedirectResponse(url="/settings?notice=password_updated", status_code=303)
        _set_session_cookie(
            resp,
            request,
            settings,
            session_version=new_version,
            recovery_until=None,
        )
        return resp

    @router.post("/settings/logout-others")
    async def settings_logout_others(request: Request) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        new_version = auth_store.revoke_all_sessions()
        recovery_until = int(payload["recovery_until"]) if _is_recovery_active(payload) else None
        resp = RedirectResponse(url="/settings?notice=sessions_revoked", status_code=303)
        _set_session_cookie(
            resp,
            request,
            settings,
            session_version=new_version,
            recovery_until=recovery_until,
        )
        return resp

    @router.get("/settings/qq", response_class=HTMLResponse)
    async def settings_qq_page(
        request: Request,
        saved: str | None = Query(default=None),
        reset: str | None = Query(default=None),
        reconnected: str | None = Query(default=None),
        toggled: str | None = Query(default=None),
        approved: str | None = Query(default=None),
        removed: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        qq_status = manager.get_status_view()
        state_label, state_class = _qq_state_badge(qq_status)
        csrf_token = _create_csrf_token(
            request,
            settings,
            session_version=int(payload["sv"]),
        )

        notice_text: str | None = None
        if saved:
            notice_text = "QQ 通道配置已加密保存到 SQLite 并完成热重载。"
        elif reset:
            notice_text = "已清除 SQLite 覆盖配置并恢复为 .env 初始默认配置。"
        elif reconnected:
            notice_text = "已触发 QQ 网关重新连接。"
        elif toggled:
            notice_text = (
                "已启用 QQ 通道并触发连接。"
                if qq_status["config"]["enabled"]
                else "已停用 QQ 通道并断开网关连接。"
            )
        elif approved:
            notice_text = "已将该单聊 OpenID 加入白名单，立即生效。"
        elif removed:
            notice_text = "已从单聊白名单移除该 OpenID，立即生效。"

        return templates.TemplateResponse(
            request=request,
            name="settings_qq.html",
            context={
                **_sidebar_context(payload),
                "active_nav": "settings",
                "qq_status": qq_status,
                "qq_state_label": state_label,
                "qq_state_class": state_class,
                "csrf_token": csrf_token,
                "notice_text": notice_text,
                "error_text": (error or "").strip() or None,
            },
        )

    @router.get("/api/settings/qq/status")
    async def api_settings_qq_status(request: Request) -> JSONResponse:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        manager = _resolve_qq_manager(request)
        if manager is None:
            return JSONResponse({"error": "qq_manager_unavailable"}, status_code=503)
        status = manager.get_status_view()
        status["blocked_attempts_html"] = templates.env.get_template(
            "qq_blocked_attempts.html"
        ).render(
            blocked_attempts=status["blocked_attempts"],
            csrf_token=_create_csrf_token(request, settings, session_version=int(payload["sv"])),
        )
        return JSONResponse(status, headers={"Cache-Control": "no-store"})

    @router.post("/settings/qq/config")
    async def settings_qq_save_config(
        request: Request,
        app_id: str = Form(""),
        app_secret: str = Form(""),
        sandbox: str = Form(""),
        enabled: str = Form(""),
        allow_outbound_urls: str = Form(""),
        enable_markdown: str = Form(""),
        csrf_token: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        token = csrf_token.strip() or (request.headers.get("x-csrf-token") or "").strip()
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return HTMLResponse("CSRF 校验失败，请返回并刷新页面后重试。", status_code=403)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        try:
            await manager.save_manual_config(
                app_id=app_id.strip(),
                app_secret=app_secret.strip() or None,
                sandbox=_parse_bool_flag(sandbox),
                enabled=_parse_bool_flag(enabled),
                allow_outbound_urls=_parse_bool_flag(allow_outbound_urls),
                enable_markdown=_parse_bool_flag(enable_markdown),
            )
        except Exception as exc:
            logger.warning("Failed to save manual QQ config (%s)", type(exc).__name__)
            return RedirectResponse(
                url=f"/settings/qq?error={quote('保存或重载 QQ 配置失败，请检查凭证与状态后重试。')}",
                status_code=303,
            )
        return RedirectResponse(url="/settings/qq?saved=1", status_code=303)

    @router.post("/settings/qq/reset")
    async def settings_qq_reset(
        request: Request,
        csrf_token: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        token = csrf_token.strip() or (request.headers.get("x-csrf-token") or "").strip()
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return HTMLResponse("CSRF 校验失败，请返回并刷新页面后重试。", status_code=403)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        try:
            await manager.reset_to_env()
        except Exception as exc:
            logger.warning("Failed to reset QQ config to env (%s)", type(exc).__name__)
            return RedirectResponse(
                url=f"/settings/qq?error={quote('恢复默认配置失败，请稍后重试。')}",
                status_code=303,
            )
        return RedirectResponse(url="/settings/qq?reset=1", status_code=303)

    @router.post("/settings/qq/reconnect")
    async def settings_qq_reconnect(
        request: Request,
        csrf_token: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        token = csrf_token.strip() or (request.headers.get("x-csrf-token") or "").strip()
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return HTMLResponse("CSRF 校验失败，请返回并刷新页面后重试。", status_code=403)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        try:
            await manager.reconnect()
        except Exception as exc:
            logger.warning("Failed to reconnect QQ channel (%s)", type(exc).__name__)
            return RedirectResponse(
                url=f"/settings/qq?error={quote('重连 QQ 网关失败，请检查状态详情。')}",
                status_code=303,
            )
        return RedirectResponse(url="/settings/qq?reconnected=1", status_code=303)

    @router.post("/settings/qq/toggle")
    async def settings_qq_toggle(
        request: Request,
        enabled: str = Form("0"),
        csrf_token: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        token = csrf_token.strip() or (request.headers.get("x-csrf-token") or "").strip()
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return HTMLResponse("CSRF 校验失败，请返回并刷新页面后重试。", status_code=403)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        try:
            await manager.set_enabled(_parse_bool_flag(enabled))
        except Exception as exc:
            logger.warning("Failed to toggle QQ channel (%s)", type(exc).__name__)
            return RedirectResponse(
                url=f"/settings/qq?error={quote('切换 QQ 通道启停状态失败。')}",
                status_code=303,
            )
        return RedirectResponse(url="/settings/qq?toggled=1", status_code=303)

    @router.post("/api/settings/qq/qr-bind/start")
    async def api_settings_qq_qr_bind_start(request: Request) -> JSONResponse:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        token = await _extract_api_csrf_token(request)
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return JSONResponse(
                {"error": "invalid_csrf_token", "detail": "CSRF 校验失败，请刷新页面后重试。"},
                status_code=403,
            )

        manager = _resolve_qq_manager(request)
        if manager is None:
            return JSONResponse({"error": "qq_manager_unavailable"}, status_code=503)

        try:
            task = await manager.start_qr_onboarding()
        except QQOnboardingError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        except Exception as exc:
            logger.warning("Unexpected QR onboarding start failure (%s)", type(exc).__name__)
            return JSONResponse(
                {"error": "创建腾讯官方扫码绑定任务失败，请稍后重试或改用下方手工配置。"},
                status_code=502,
            )

        return JSONResponse(
            {
                "task_id": task.task_id,
                "connect_url": task.connect_url,
                "qr_svg": task.qr_svg,
                "expires_at": task.expires_at,
            },
            status_code=200,
        )

    @router.post("/api/settings/qq/qr-bind/poll")
    async def api_settings_qq_qr_bind_poll(
        request: Request,
        task_id: str = Form(default=""),
    ) -> JSONResponse:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        token = await _extract_api_csrf_token(request)
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return JSONResponse(
                {"error": "invalid_csrf_token", "detail": "CSRF 校验失败，请刷新页面后重试。"},
                status_code=403,
            )

        manager = _resolve_qq_manager(request)
        if manager is None:
            return JSONResponse({"error": "qq_manager_unavailable"}, status_code=503)

        try:
            result = await manager.poll_qr_onboarding(task_id)
        except QQOnboardingError as exc:
            return JSONResponse(
                {
                    "status": "error",
                    "app_id": None,
                    "user_openid": None,
                    "error": str(exc),
                },
                status_code=502,
            )
        except Exception as exc:
            logger.warning("Unexpected QR onboarding poll failure (%s)", type(exc).__name__)
            return JSONResponse(
                {
                    "status": "error",
                    "app_id": None,
                    "user_openid": None,
                    "error": "查询腾讯官方扫码绑定状态失败，请稍后重试。",
                },
                status_code=502,
            )

        return JSONResponse(
            {
                "status": result.status,
                "app_id": result.bot_appid,
                "user_openid": result.user_openid,
                "error": result.message,
            },
            status_code=200,
        )

    @router.post("/api/settings/qq/pairing/start")
    async def api_settings_qq_pairing_start(request: Request) -> JSONResponse:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        token = await _extract_api_csrf_token(request)
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return JSONResponse(
                {"error": "invalid_csrf_token", "detail": "CSRF 校验失败，请刷新页面后重试。"},
                status_code=403,
            )

        manager = _resolve_qq_manager(request)
        if manager is None:
            return JSONResponse({"error": "qq_manager_unavailable"}, status_code=503)

        session = await manager.start_pairing_session()
        return JSONResponse(
            {
                "code": session.code,
                "expires_at": session.expires_at,
                "share_url": session.share_url,
                "qr_svg": session.qr_svg,
                "can_pair_from_qr": session.can_pair_from_qr,
            },
            status_code=200,
        )

    @router.post("/api/settings/qq/pairing/cancel")
    async def api_settings_qq_pairing_cancel(request: Request) -> JSONResponse:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        token = await _extract_api_csrf_token(request)
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return JSONResponse(
                {"error": "invalid_csrf_token", "detail": "CSRF 校验失败，请刷新页面后重试。"},
                status_code=403,
            )

        manager = _resolve_qq_manager(request)
        if manager is None:
            return JSONResponse({"error": "qq_manager_unavailable"}, status_code=503)

        await manager.cancel_pairing_session()
        return JSONResponse({"ok": True}, status_code=200)

    @router.post("/settings/qq/allowlist/approve")
    async def settings_qq_allowlist_approve(
        request: Request,
        openid: str = Form(""),
        kind: str = Form("c2c"),
        csrf_token: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        token = csrf_token.strip() or (request.headers.get("x-csrf-token") or "").strip()
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return HTMLResponse("CSRF 校验失败，请返回并刷新页面后重试。", status_code=403)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        cleaned_openid = openid.strip()
        cleaned_kind = kind.strip().lower()
        if cleaned_kind != "c2c":
            return RedirectResponse(
                url=f"/settings/qq?error={quote('群聊 OpenID 暂不支持自动加入单聊白名单。')}",
                status_code=303,
            )
        if not cleaned_openid:
            return RedirectResponse(
                url=f"/settings/qq?error={quote('OpenID 不能为空。')}",
                status_code=303,
            )

        blocked = manager.pairing.list_blocked_attempts()
        is_group_only = any(
            item.openid == cleaned_openid and item.kind == "group" for item in blocked
        ) and not any(item.openid == cleaned_openid and item.kind == "c2c" for item in blocked)
        if is_group_only:
            return RedirectResponse(
                url=f"/settings/qq?error={quote('群聊 OpenID 暂不支持自动加入单聊白名单。')}",
                status_code=303,
            )

        try:
            await manager.approve_c2c_openid(cleaned_openid)
        except ValueError as exc:
            return RedirectResponse(
                url=f"/settings/qq?error={quote(str(exc))}",
                status_code=303,
            )
        return RedirectResponse(url="/settings/qq?approved=1", status_code=303)

    @router.post("/settings/qq/allowlist/remove")
    async def settings_qq_allowlist_remove(
        request: Request,
        openid: str = Form(""),
        csrf_token: str = Form(""),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        token = csrf_token.strip() or (request.headers.get("x-csrf-token") or "").strip()
        if not _verify_csrf_token(
            request, settings, session_version=int(payload["sv"]), token=token
        ):
            return HTMLResponse("CSRF 校验失败，请返回并刷新页面后重试。", status_code=403)

        manager = _resolve_qq_manager(request)
        if manager is None:
            raise HTTPException(status_code=503, detail="QQ channel manager unavailable")

        cleaned_openid = openid.strip()
        if not cleaned_openid:
            return RedirectResponse(
                url=f"/settings/qq?error={quote('OpenID 不能为空。')}",
                status_code=303,
            )

        try:
            await manager.remove_c2c_openid(cleaned_openid)
        except ValueError as exc:
            return RedirectResponse(
                url=f"/settings/qq?error={quote(str(exc))}",
                status_code=303,
            )
        return RedirectResponse(url="/settings/qq?removed=1", status_code=303)

    @router.post("/api/capture")
    async def api_capture(request: Request, body: CaptureAPIRequest) -> JSONResponse:
        is_bearer = verify_mcp_bearer_token(request, settings)
        is_session = _is_authenticated_session(request, settings, auth_store)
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
                "article": {
                    **article.model_dump(),
                    "enrichment_error": sanitize_enrichment_error(article.enrichment_error),
                },
                "is_recapture": result.is_recapture,
                "enrichment_queued": result.enrichment_queued,
                "annotation": annotation_data,
                "web_url": f"{base}/articles/{article.id}",
            },
            status_code=200,
        )

    @router.post("/api/import")
    async def api_batch_import(request: Request, body: BatchImportRequest) -> JSONResponse:
        is_bearer = verify_mcp_bearer_token(request, settings)
        is_session = _is_authenticated_session(request, settings, auth_store)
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
        is_session = _is_authenticated_session(request, settings, auth_store)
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
        if not _is_authenticated_session(request, settings, auth_store):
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
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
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
            **_sidebar_context(payload),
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
        return templates.TemplateResponse(request=request, name="index.html", context=context)

    @router.get("/accounts", response_class=HTMLResponse)
    async def accounts_page(request: Request) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        sidebar = _sidebar_context(payload)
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
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        article = storage.get_article(article_id)
        if article is None:
            raise HTTPException(status_code=404, detail="Article not found")

        article_html = _render_markdown(article.markdown_content)
        notice_text = None
        if notice == "reenrich_queued":
            notice_text = "已加入重新整理队列，稍后刷新页面查看更新结果。"

        return templates.TemplateResponse(
            request=request,
            name="article.html",
            context={
                **_sidebar_context(payload),
                "article": article.model_copy(
                    update={"enrichment_error": sanitize_enrichment_error(article.enrichment_error)}
                ),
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
        if not _is_authenticated_session(request, settings, auth_store):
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
        if not _is_authenticated_session(request, settings, auth_store):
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
        if not _is_authenticated_session(request, settings, auth_store):
            return _login_redirect(request)

        storage.delete_article(article_id)
        return RedirectResponse(url="/", status_code=303)

    @router.get("/media/{article_id}/{filename}")
    async def serve_article_media(
        request: Request,
        article_id: str,
        filename: str,
    ) -> Response:
        if not _is_authenticated_session(request, settings, auth_store):
            return _login_redirect(request)

        if (
            not _SAFE_SEGMENT_RE.match(article_id)
            or not _SAFE_SEGMENT_RE.match(filename)
            or ".." in article_id
            or ".." in filename
        ):
            raise HTTPException(status_code=400, detail="Invalid media path")

        images_dir = (Path(settings.data_dir) / "articles" / article_id / "images").resolve()
        file_path = (images_dir / filename).resolve()
        try:
            file_path.relative_to(images_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid media path") from exc

        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Media file not found")

        return FileResponse(
            path=file_path,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @router.get("/briefings", response_class=HTMLResponse)
    async def briefings_index(
        request: Request,
        q: str | None = Query(default=None),
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        query_text = (q or "").strip()
        items = b_store.list_briefings(limit=60, query=query_text or None)
        return templates.TemplateResponse(
            request=request,
            name="briefings.html",
            context={
                **_sidebar_context(payload),
                "active_nav": "briefings",
                "query": query_text,
                "briefings": items,
            },
        )

    @router.get("/briefings/{date}", response_class=HTMLResponse)
    async def briefing_detail_page(
        request: Request,
        date: str,
    ) -> Response:
        payload = _read_session_payload(request, settings, auth_store)
        if payload is None:
            return _login_redirect(request)

        try:
            canonical_date = validate_briefing_date(date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid briefing date") from exc

        briefing = b_store.get_briefing(canonical_date)
        if briefing is None:
            raise HTTPException(status_code=404, detail="Briefing not found")

        prev_date, next_date = b_store.get_adjacent_dates(canonical_date)
        toc = extract_markdown_toc(briefing.body_markdown)
        briefing_html = _render_markdown(briefing.body_markdown, add_section_ids=True)
        return templates.TemplateResponse(
            request=request,
            name="briefing_detail.html",
            context={
                **_sidebar_context(payload),
                "active_nav": "briefings",
                "briefing": briefing,
                "briefing_html": briefing_html,
                "toc": toc,
                "prev_date": prev_date,
                "next_date": next_date,
            },
        )

    return router
