"""QQ app access token retrieval and caching."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable

import httpx


class QQAuthError(RuntimeError):
    """QQ app authentication failed."""


class QQTokenManager:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        refresh_margin_seconds: float = 60.0,
        token_url: str = "https://bots.qq.com/app/getAppAccessToken",
        timeout: float = 15.0,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._http = http_client
        self._owns_http = http_client is None
        self._clock = clock
        self._margin = refresh_margin_seconds
        self._token_url = token_url
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self._revision = 0

    async def get_token(self, *, force_refresh: bool = False) -> str:
        revision = self._revision
        token = self._token
        if (
            not force_refresh
            and token is not None
            and self._clock() < self._expires_at - self._margin
        ):
            return token
        async with self._lock:
            token = self._token
            if token is not None:
                now = self._clock()
                if self._revision != revision and now < self._expires_at:
                    return token
                if not force_refresh and now < self._expires_at - self._margin:
                    return token
            token, lifetime = await self._fetch_token()
            self._expires_at = self._clock() + lifetime
            self._token = token
            self._revision += 1
            return token

    async def _fetch_token(self) -> tuple[str, float]:
        try:
            if self._http is None:
                self._http = httpx.AsyncClient()
            response = await self._http.post(
                self._token_url,
                json={"appId": self._app_id, "clientSecret": self._app_secret},
                timeout=self._timeout,
            )
        except Exception:
            raise QQAuthError("QQ token request failed") from None
        if not response.is_success:
            raise QQAuthError(f"QQ token request returned HTTP {response.status_code}")
        try:
            data = response.json()
            token = data["access_token"]
            expiry = data["expires_in"]
            if type(expiry) is not int and not isinstance(expiry, str):
                raise ValueError
            lifetime = float(expiry)
            if (
                not isinstance(token, str)
                or not token.strip()
                or not math.isfinite(lifetime)
                or lifetime <= 0
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise QQAuthError("QQ token response has an invalid token or expiry") from None
        return token.strip(), lifetime

    async def authorization_header(self, *, force_refresh: bool = False) -> str:
        return f"QQBot {await self.get_token(force_refresh=force_refresh)}"

    def invalidate(self, expected_token: str | None = None) -> None:
        if expected_token is not None:
            expected_token = expected_token.strip()
            if expected_token.lower().startswith("qqbot "):
                expected_token = expected_token[len("QQBot ") :].strip()
            if self._token != expected_token:
                return
        self._token = None
        self._expires_at = 0.0

    async def aclose(self) -> None:
        async with self._lock:
            self.invalidate()
            if self._owns_http and self._http is not None:
                await self._http.aclose()
                self._http = None
