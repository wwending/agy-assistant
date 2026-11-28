"""Official Tencent QQ agent QR onboarding service and pure-Python SVG QR renderer (ADR-0010)."""

from __future__ import annotations

import base64
import binascii
import io
import logging
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

import httpx
import segno
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

CREATE_BIND_TASK_URL = "https://q.qq.com/lite/create_bind_task"
POLL_BIND_RESULT_URL = "https://q.qq.com/lite/poll_bind_result"
CONNECT_URL_TEMPLATE = "https://q.qq.com/qqbot/openclaw/connect.html?task_id={task_id}&_wv=2"
DEFAULT_BIND_TASK_TTL_SECONDS = 300
MAX_IN_FLIGHT_TASKS = 32
_AESGCM_KEY_LEN = 32
_AESGCM_NONCE_LEN = 12
_AESGCM_TAG_LEN = 16

BindStatus = Literal["none", "pending", "completed", "expired"]

_STATUS_MAP: dict[int, BindStatus] = {
    0: "none",
    1: "pending",
    2: "completed",
    3: "expired",
}


class QQOnboardingError(RuntimeError):
    """Sanitized error raised when Tencent QR bind API calls or decryption fail."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _to_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def render_qr_svg(url: str) -> str:
    """Render a URL into an inline `<svg>...</svg>` QR code without XML declaration."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("QR code URL must not be empty")
    qr = segno.make(cleaned)
    buffer = io.BytesIO()
    qr.save(
        buffer,
        kind="svg",
        xmldecl=False,
        scale=6,
        border=2,
        dark="#111827",
        light="#ffffff",
    )
    return buffer.getvalue().decode("utf-8").strip()


@dataclass(frozen=True)
class QRBindTaskView:
    """Public view of an active Tencent QQ QR bind task."""

    task_id: str
    connect_url: str
    qr_svg: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class QRBindPollResult:
    """Result of polling Tencent QQ QR bind task status."""

    task_id: str
    status: BindStatus
    bot_appid: str | None = None
    bot_secret: str | None = field(default=None, repr=False)
    user_openid: str | None = None
    message: str | None = None


@dataclass
class _BindTaskRecord:
    task_id: str
    key: bytearray
    expires_mono: float
    consumed: bool = False


def _wipe_key(buf: bytearray) -> None:
    for idx in range(len(buf)):
        buf[idx] = 0
    buf.clear()


def _non_empty_str(value: object) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _extract_bind_credentials(data: dict[str, Any]) -> tuple[str, str, str | None]:
    """Defensively extract (bot_appid, bot_encrypt_secret, user_openid) from poll data."""
    outer_openid = _non_empty_str(data.get("user_openid")) or _non_empty_str(data.get("openid"))

    candidates: list[dict[str, Any]] = [data]
    for list_key in ("bots", "bot_list", "credentials", "list", "items", "data"):
        nested = data.get(list_key)
        if isinstance(nested, list):
            for entry in nested:
                if isinstance(entry, dict):
                    candidates.append(entry)
        elif isinstance(nested, dict):
            candidates.append(nested)
    if isinstance(data.get("bot"), dict):
        candidates.append(data["bot"])

    for item in candidates:
        app_id = (
            _non_empty_str(item.get("bot_appid"))
            or _non_empty_str(item.get("app_id"))
            or _non_empty_str(item.get("appid"))
        )
        enc_secret = _non_empty_str(item.get("bot_encrypt_secret")) or _non_empty_str(
            item.get("encrypt_secret")
        )
        if app_id and enc_secret:
            item_openid = (
                _non_empty_str(item.get("user_openid"))
                or _non_empty_str(item.get("openid"))
                or outer_openid
            )
            return app_id, enc_secret, item_openid or None

    raise QQOnboardingError("扫码绑定已完成，但返回结果缺少机器人凭证字段。")


def _decrypt_bind_secret(bot_encrypt_secret: str, local_key: bytes) -> str:
    try:
        raw = base64.b64decode(bot_encrypt_secret.strip(), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise QQOnboardingError("解密 QQ 机器人密钥失败：密文编码无效。") from exc
    if len(raw) < _AESGCM_NONCE_LEN + _AESGCM_TAG_LEN:
        raise QQOnboardingError("解密 QQ 机器人密钥失败：密文长度无效。")
    nonce = raw[:_AESGCM_NONCE_LEN]
    ciphertext = raw[_AESGCM_NONCE_LEN:]
    try:
        plaintext = AESGCM(local_key).decrypt(nonce, ciphertext, None).decode("utf-8").strip()
    except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
        raise QQOnboardingError("解密 QQ 机器人密钥失败：密钥校验不通过。") from exc
    if not plaintext:
        raise QQOnboardingError("解密 QQ 机器人密钥失败：解密结果为空。")
    return plaintext


class QQOnboardingService:
    """Implements Tencent's official QQ Bot QR bind task creation and polling."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient | None = None,
        ttl_seconds: int = DEFAULT_BIND_TASK_TTL_SECONDS,
        max_tasks: int = MAX_IN_FLIGHT_TASKS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if ttl_seconds <= 0 or max_tasks <= 0:
            raise ValueError("ttl_seconds and max_tasks must be positive")
        self._http_client = http_client
        self._ttl_seconds = ttl_seconds
        self._max_tasks = max_tasks
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._tasks: OrderedDict[str, _BindTaskRecord] = OrderedDict()

    def _prune_locked(self, now_mono: float) -> None:
        expired_ids = [
            tid for tid, rec in self._tasks.items() if rec.consumed or now_mono >= rec.expires_mono
        ]
        for tid in expired_ids:
            rec = self._tasks.pop(tid)
            _wipe_key(rec.key)
            rec.consumed = True

    def clear_tasks(self) -> None:
        """Wipe and discard all in-memory QR bind task keys."""
        with self._lock:
            while self._tasks:
                _, rec = self._tasks.popitem(last=False)
                _wipe_key(rec.key)
                rec.consumed = True

    async def _post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            if self._http_client is not None:
                response = await self._http_client.post(url, json=payload)
            else:
                async with httpx.AsyncClient(trust_env=False, timeout=15.0) as client:
                    response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            logger.warning("QQ onboarding HTTP request failed (%s)", type(exc).__name__)
            raise QQOnboardingError("无法连接腾讯 QQ 开放平台扫码接口，请检查网络连通性。") from exc

        if response.status_code != 200:
            logger.warning("QQ onboarding API returned HTTP %s", response.status_code)
            raise QQOnboardingError(
                f"腾讯 QQ 扫码接口返回异常 HTTP 状态码 ({response.status_code})。"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise QQOnboardingError("腾讯 QQ 扫码接口返回了无效的 JSON 响应。") from exc

        if not isinstance(data, dict):
            raise QQOnboardingError("腾讯 QQ 扫码接口返回了非对象响应。")
        return data

    async def start_bind_task(self) -> QRBindTaskView:
        """Create a new Tencent QR bind task and retain its local 32-byte AES-256-GCM key."""
        key_bytes = secrets.token_bytes(_AESGCM_KEY_LEN)
        key_b64 = base64.b64encode(key_bytes).decode("ascii")
        body = await self._post_json(CREATE_BIND_TASK_URL, {"key": key_b64})

        retcode = body.get("retcode")
        if retcode != 0:
            logger.warning("QQ create_bind_task returned non-zero retcode=%r", retcode)
            raise QQOnboardingError(f"创建 QQ 扫码绑定任务失败 (retcode={retcode})。")

        data = body.get("data")
        if not isinstance(data, dict):
            raise QQOnboardingError("创建 QQ 扫码绑定任务失败：响应缺少 data 字段。")
        task_id = _non_empty_str(data.get("task_id"))
        if not task_id:
            raise QQOnboardingError("创建 QQ 扫码绑定任务失败：响应缺少 task_id。")

        connect_url = CONNECT_URL_TEMPLATE.format(task_id=quote(task_id, safe=""))
        qr_svg = render_qr_svg(connect_url)

        now_mono = self._clock()
        now_wall = self._wall_clock()
        expires_wall = now_wall + timedelta(seconds=self._ttl_seconds)

        with self._lock:
            self._prune_locked(now_mono)
            existing = self._tasks.pop(task_id, None)
            if existing is not None:
                _wipe_key(existing.key)
                existing.consumed = True
            while len(self._tasks) >= self._max_tasks:
                _, oldest = self._tasks.popitem(last=False)
                _wipe_key(oldest.key)
                oldest.consumed = True
            self._tasks[task_id] = _BindTaskRecord(
                task_id=task_id,
                key=bytearray(key_bytes),
                expires_mono=now_mono + self._ttl_seconds,
            )

        return QRBindTaskView(
            task_id=task_id,
            connect_url=connect_url,
            qr_svg=qr_svg,
            created_at=_to_iso(now_wall),
            expires_at=_to_iso(expires_wall),
        )

    async def poll_bind_task(self, task_id: str) -> QRBindPollResult:
        """Poll Tencent for QR bind completion and decrypt the returned bot secret on completion."""
        cleaned_id = (task_id or "").strip()
        if not cleaned_id:
            return QRBindPollResult(
                task_id="",
                status="expired",
                message="扫码任务 ID 不能为空。",
            )

        now_mono = self._clock()
        with self._lock:
            self._prune_locked(now_mono)
            record = self._tasks.get(cleaned_id)
            if record is None or record.consumed or now_mono >= record.expires_mono:
                return QRBindPollResult(
                    task_id=cleaned_id,
                    status="expired",
                    message="扫码任务不存在或已过期，请重新生成二维码。",
                )

        body = await self._post_json(POLL_BIND_RESULT_URL, {"task_id": cleaned_id})
        retcode = body.get("retcode")
        if retcode != 0:
            logger.warning("QQ poll_bind_result returned non-zero retcode=%r", retcode)
            raise QQOnboardingError(f"查询 QQ 扫码状态失败 (retcode={retcode})。")

        data = body.get("data")
        if not isinstance(data, dict):
            raise QQOnboardingError("查询 QQ 扫码状态失败：响应缺少 data 字段。")

        raw_status = data.get("status")
        if (
            not isinstance(raw_status, int)
            or isinstance(raw_status, bool)
            or raw_status not in _STATUS_MAP
        ):
            raise QQOnboardingError(f"查询 QQ 扫码状态失败：未知状态码 ({raw_status!r})。")

        status = _STATUS_MAP[raw_status]
        if status in ("none", "pending"):
            return QRBindPollResult(task_id=cleaned_id, status=status)

        if status == "expired":
            with self._lock:
                rec = self._tasks.pop(cleaned_id, None)
                if rec is not None:
                    _wipe_key(rec.key)
                    rec.consumed = True
            return QRBindPollResult(
                task_id=cleaned_id,
                status="expired",
                message="扫码二维码已过期，请重新生成。",
            )

        # status == "completed": atomically consume and wipe local key before returning credentials.
        with self._lock:
            rec = self._tasks.pop(cleaned_id, None)
            if rec is None or rec.consumed:
                return QRBindPollResult(
                    task_id=cleaned_id,
                    status="expired",
                    message="该扫码任务已被消费或已过期。",
                )
            local_key = bytes(rec.key)
            _wipe_key(rec.key)
            rec.consumed = True

        bot_appid, bot_encrypt_secret, user_openid = _extract_bind_credentials(data)
        bot_secret = _decrypt_bind_secret(bot_encrypt_secret, local_key)
        logger.info(
            "QQ QR bind completed (bot_appid=%s, owner_present=%s)",
            bot_appid,
            bool(user_openid),
        )
        return QRBindPollResult(
            task_id=cleaned_id,
            status="completed",
            bot_appid=bot_appid,
            bot_secret=bot_secret,
            user_openid=user_openid,
        )
