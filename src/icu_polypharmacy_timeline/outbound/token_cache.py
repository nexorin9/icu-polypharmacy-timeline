"""OAuth2 client-credentials Token 缓存。

**协议**

- ``grant_type=client_credentials``
- ``scope=fhir.write``（可由 ``FHIRConfig.scope`` 覆盖）
- 请求体：``application/x-www-form-urlencoded``
- 响应：``{"access_token": "...", "expires_in": 3600, "token_type": "Bearer"}``
- 失败：4xx 抛 ``OAuth2TokenError``；5xx / 网络异常 同样抛（调用方决定降级）

**刷新策略**

- token 在 ``expires_at - token_refresh_skew_seconds`` 之前视为有效；
  接近过期时（``expires_at - skew <= now``）立即刷新。
- 首次访问无缓存 → 同步刷新。
- 并发刷新用 ``asyncio.Lock`` 串行化：避免「token 即将过期触发的并发刷新风暴」
  在一个 5xx 重试窗口内发多次 token 请求。

**凭据零硬编码**：「client_id / client_secret / token_url」全部从
``config.FHIRConfig``（环境变量）读取；源码内不出现真实凭据。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Optional

import aiohttp

from icu_polypharmacy_timeline.log import get_logger

from icu_polypharmacy_timeline.config import FHIRConfig

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


DEFAULT_OAUTH_GRANT_TYPE: str = "client_credentials"
DEFAULT_OAUTH_SCOPE: str = "fhir.write"
REQUEST_TIMEOUT_SECONDS: float = 10.0


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class OAuth2TokenError(RuntimeError):
    """OAuth2 token 获取失败。"""


# ---------------------------------------------------------------------------
# 内部数据结构
# ---------------------------------------------------------------------------


@dataclass
class _CachedToken:
    access_token: str
    expires_at: float  # epoch seconds

    def is_expired(self, now: float, skew: float) -> bool:
        return now >= (self.expires_at - skew)


# ---------------------------------------------------------------------------
# TokenCache
# ---------------------------------------------------------------------------


class TokenCache:
    """OAuth2 client-credentials token 缓存 + 提前刷新 + 并发安全。

    用法::

        cache = TokenCache(FHIRConfig(...))
        token = await cache.get_token()
        token2 = await cache.get_token(force_refresh=True)

    凭据全部从 ``FHIRConfig`` 读入；缺 ``client_id / client_secret / token_url``
    立即抛 ``OAuth2TokenError``，避免静默用空串请求远端。
    """

    def __init__(
        self,
        config: FHIRConfig,
        *,
        session: Optional[aiohttp.ClientSession] = None,
        clock: Optional[callable] = None,
    ) -> None:
        self._config = config
        self._session = session
        self._owns_session = session is None
        self._clock = clock or time.monotonic
        self._lock = asyncio.Lock()
        self._cached: Optional[_CachedToken] = None

    # ------------------------------------------------------------------
    # 公开 API
    # ------------------------------------------------------------------

    async def get_token(self, *, force_refresh: bool = False) -> str:
        """取有效 token；过期或显式 force_refresh 时刷新。

        并发安全：多个协程同时调本函数，仅一个真正发 HTTP，其余等待。
        """
        if not self._config.token_url:
            raise OAuth2TokenError("FHIR_TOKEN_URL 未配置")
        if not self._config.client_id or not self._config.client_secret:
            raise OAuth2TokenError("FHIR_CLIENT_ID / FHIR_CLIENT_SECRET 未配置")

        async with self._lock:
            now = self._clock()
            if not force_refresh and self._cached is not None:
                if not self._cached.is_expired(now, self._config.token_refresh_skew_seconds):
                    return self._cached.access_token
            # 走到这里说明：无缓存 / 已过期 / 强制刷新
            token = await self._fetch_new_token()
            return token

    async def invalidate(self) -> None:
        """手动作废缓存的 token（用于 401 后的强制重刷）。"""
        async with self._lock:
            self._cached = None

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    async def _fetch_new_token(self) -> str:
        session = await self._ensure_session()
        form = {
            "grant_type": DEFAULT_OAUTH_GRANT_TYPE,
            "client_id": self._config.client_id,
            "client_secret": self._config.client_secret,
            "scope": self._config.scope or DEFAULT_OAUTH_SCOPE,
        }
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        try:
            async with session.post(
                self._config.token_url, data=form, timeout=timeout
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise OAuth2TokenError(
                        f"OAuth2 token endpoint returned {resp.status}: {body[:200]}"
                    )
                payload = await resp.json(content_type=None)
        except aiohttp.ClientError as e:
            raise OAuth2TokenError(f"OAuth2 token endpoint unreachable: {e}") from e
        except asyncio.TimeoutError as e:
            raise OAuth2TokenError(f"OAuth2 token endpoint timeout: {e}") from e

        access_token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not access_token or expires_in is None:
            raise OAuth2TokenError(
                f"OAuth2 token response missing access_token / expires_in: {payload}"
            )
        try:
            expires_in_f = float(expires_in)
        except (TypeError, ValueError) as e:
            raise OAuth2TokenError(f"OAuth2 expires_in 不是数字：{expires_in}") from e

        now = self._clock()
        # expires_at 用「单调时钟 + expires_in」计算，跨进程也稳定
        self._cached = _CachedToken(
            access_token=str(access_token),
            expires_at=now + expires_in_f,
        )
        logger.info(
            "oauth2_token_refreshed",
            extra={
                "expires_in": expires_in_f,
                "refresh_skew_seconds": self._config.token_refresh_skew_seconds,
            },
        )
        return self._cached.access_token

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session


__all__ = [
    "TokenCache",
    "OAuth2TokenError",
    "DEFAULT_OAUTH_GRANT_TYPE",
    "DEFAULT_OAUTH_SCOPE",
    "REQUEST_TIMEOUT_SECONDS",
]
