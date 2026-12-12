"""Token 缓存深度测试：60s 提前刷新 + 并发串行化 + 过期触发刷新。

覆盖 token_cache.TokenCache 的三个关键不变量：

1. ``test_refresh_60s_before_expiry``：token 在 ``expires_at - skew`` 之前视为
   有效，跨过边界后立即刷新；通过注入 ``clock`` 避免真实 ``time.sleep``。
2. ``test_concurrent_token_fetch_serialized``：多个协程同时 ``get_token()``
   只发 1 次 HTTP（``asyncio.Lock`` 守护）。
3. ``test_expired_token_in_past_triggers_refresh``：缓存 ``expires_at`` 处于
   过去时，``get_token()`` 必刷新且不抛异常。

本文件不依赖 ``test_fhir_post.py`` 的 helper（避免跨测试文件耦合）；本地
服务器与 mock 时钟自包含。FHIR / OAuth2 端点用 aiohttp 启动在随机端口。
"""
from __future__ import annotations

import asyncio
import socket
from typing import Any, Dict, List, Optional

import aiohttp
import pytest
import pytest_asyncio

from icu_polypharmacy_timeline.config import FHIRConfig
from icu_polypharmacy_timeline.outbound.token_cache import (
    DEFAULT_OAUTH_SCOPE,
    TokenCache,
)


# ---------------------------------------------------------------------------
# 本地 OAuth2 aiohttp 服务器
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _LocalOAuth2Server:
    """极简 OAuth2 client-credentials 端点。

    返回 ``{"access_token": "tok-<seq>", "expires_in": <expires_in>}``，
    token 调用次数计入 ``token_calls``。
    """

    def __init__(self, *, expires_in: int = 3600) -> None:
        self.expires_in = expires_in
        self.token_calls: List[Dict[str, Any]] = []
        self._runner: Optional[aiohttp.web.AppRunner] = None
        self._site: Optional[aiohttp.web.TCPSite] = None
        self.token_url: str = ""

    async def start(self) -> None:
        from aiohttp import web

        app = web.Application()
        app.router.add_post("/token", self._handle_token)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        port = _free_port()
        self._site = web.TCPSite(self._runner, "127.0.0.1", port)
        await self._site.start()
        self.token_url = f"http://127.0.0.1:{port}/token"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_token(self, request):
        from aiohttp import web

        form = dict(await request.post())
        self.token_calls.append({"form": dict(form)})
        return web.json_response(
            {
                "access_token": f"tok-{len(self.token_calls)}",
                "expires_in": self.expires_in,
                "token_type": "Bearer",
                "scope": form.get("scope", DEFAULT_OAUTH_SCOPE),
            }
        )


class _MockClock:
    """可手动推进的单调时钟（实现 ``__call__``，与 ``time.monotonic`` 兼容）。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _build_config(server: _LocalOAuth2Server, **overrides: Any) -> FHIRConfig:
    base = dict(
        base_url="http://unused.local",
        token_url=server.token_url,
        client_id="test-client-id",
        client_secret="test-client-secret",
        scope=DEFAULT_OAUTH_SCOPE,
        timeout_seconds=2.0,
        token_refresh_skew_seconds=60,
    )
    base.update(overrides)
    return FHIRConfig(**base)


# ---------------------------------------------------------------------------
# 1) 60s 提前刷新：注入时钟精确控制 expires_at 边界
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_60s_before_expiry() -> None:
    """expires_in=120, skew=60 → now=expires_at-30 仍用缓存；now=expires_at-65 刷新。

    关键点：``is_expired`` 边界是 ``now >= expires_at - skew``（含等号），
    所以 ``now == expires_at - 60`` 视为已过期。
    """
    server = _LocalOAuth2Server(expires_in=120)
    await server.start()
    try:
        config = _build_config(server, token_refresh_skew_seconds=60)
        clock = _MockClock(start=1000.0)
        cache = TokenCache(config, clock=clock)
        try:
            # t0：首次拉取 → expires_at = 1000 + 120 = 1120，缓存有效至 1060
            t1 = await cache.get_token()
            assert t1 == "tok-1"
            assert len(server.token_calls) == 1

            # now=1030 (距 expires_at 还有 90s，距边界 30s) → 仍用缓存
            clock.advance(30.0)  # now=1030
            t2 = await cache.get_token()
            assert t2 == t1
            assert len(server.token_calls) == 1  # 未刷新

            # now=1070 (距边界 10s) → 触发刷新
            clock.advance(40.0)  # now=1070
            t3 = await cache.get_token()
            assert t3 != t1
            assert t3 == "tok-2"
            assert len(server.token_calls) == 2
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 2) 并发：10 个协程同时 get_token() 只发 1 次 HTTP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_token_fetch_serialized() -> None:
    """``asyncio.Lock`` 守护：并发 get_token() 应只触发 1 次 token 端点调用。

    模拟「token 即将过期触发的并发刷新风暴」场景：10 个协程同时进入
    ``get_token()``，仅 1 个真正发 HTTP；其余在锁内等待，复用首次结果。
    """
    server = _LocalOAuth2Server(expires_in=3600)
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            results = await asyncio.gather(
                *[cache.get_token() for _ in range(10)]
            )
            # 全部返回同一 token（值集合只有 1 个元素）
            assert len(set(results)) == 1
            assert results[0] == "tok-1"
            # 关键：token 端点只被调用 1 次
            assert len(server.token_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 3) 缓存已过期：get_token() 必刷新，不抛异常
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expired_token_in_past_triggers_refresh() -> None:
    """缓存 ``expires_at`` 处于过去 → ``get_token()`` 触发新一次拉取，**不抛**。

    注入时钟让 ``expires_at`` 立即进入过去；再调 ``get_token()`` 必须
    刷新并返回新 token（不能静默返回旧 token，也不能抛 ``OAuth2TokenError``）。
    """
    server = _LocalOAuth2Server(expires_in=120)
    await server.start()
    try:
        config = _build_config(server, token_refresh_skew_seconds=60)
        clock = _MockClock(start=1000.0)
        cache = TokenCache(config, clock=clock)
        try:
            # 首次拉取：expires_at = 1000 + 120 = 1120
            t1 = await cache.get_token()
            assert t1 == "tok-1"
            assert len(server.token_calls) == 1

            # 直接把时钟推进到 expires_at 之后（1120 + 100 = 1220）
            clock.advance(220.0)  # now=1220
            # 此时缓存必视为已过期
            assert cache._cached is not None
            assert cache._cached.is_expired(clock.now, config.token_refresh_skew_seconds)

            # 第二次调用：必须刷新
            t2 = await cache.get_token()
            assert t2 != t1
            assert t2 == "tok-2"
            assert len(server.token_calls) == 2
        finally:
            await cache.close()
    finally:
        await server.stop()
