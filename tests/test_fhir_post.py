"""outbound 包测试 —— 用本地 aiohttp 服务器模拟 FHIR / OAuth2 端点。

覆盖
----

1. ``test_2xx_marks_confirmed``：200 响应带 ``id`` → ``confirmed_event`` 行 +
   ``merged_event.state='CONFIRMED'``。
2. ``test_5xx_marks_failed_no_retry``：500 响应 → ``failed_event`` 行 + 不重试。
3. ``test_idempotency_key_duplicate_skipped``：同一 ``idempotency_key`` 第二次
   POST 直接返回 ``status='duplicate'``，不发 HTTP。
4. ``test_token_cache_refreshes_before_expiry``：设置 ``expires_in=2`` +
   ``token_refresh_skew_seconds=1`` → 1.2s 后 ``get_token()`` 自动重刷，
   而 0.5s 时仍返回旧 token。
5. ``test_auth_failed_marks_failed``：401 → ``failed_event`` 且 token 被
   ``invalidate()``。
6. ``test_timeout_marks_failed``：服务端 hang → ``error_code=FHIR_TIMEOUT`` →
   ``failed_event``。
7. ``test_4xx_marks_failed``：422 → ``error_code=FHIR_4XX`` → ``failed_event``。

所有 case 跑独立临时 DB，结束后清理；FHIR / OAuth2 端点用 aiohttp 启动在
随机端口。
"""
from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pytest
import pytest_asyncio

from icu_polypharmacy_timeline import db as db_mod
from icu_polypharmacy_timeline.config import FHIRConfig
from icu_polypharmacy_timeline.db import init_db
from icu_polypharmacy_timeline.outbound.fhir_post import (
    ERROR_FHIR_4XX,
    ERROR_FHIR_5XX,
    ERROR_FHIR_AUTH_FAILED,
    ERROR_FHIR_TIMEOUT,
    post_medication_administration,
)
from icu_polypharmacy_timeline.outbound.token_cache import (
    DEFAULT_OAUTH_SCOPE,
    TokenCache,
)


# ---------------------------------------------------------------------------
# 测试基础设施：本地 FHIR + OAuth2 aiohttp 服务器
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _LocalFhirServer:
    """极简本地 FHIR + OAuth2 服务器。

    行为由 ``scenario`` 控制：

    - "ok"：POST → 200 + ``{"id": "ma-<seq>"}``；token → 200 + 默认 expires_in
    - "server_5xx"：POST → 500
    - "client_4xx"：POST → 422
    - "auth_fail"：POST → 401
    - "hang"：POST 永不响应
    - token 端点可由 ``token_issue_fail`` 控制（4xx）
    """

    def __init__(
        self,
        scenario: str = "ok",
        expires_in: int = 3600,
        token_issue_fail: bool = False,
    ) -> None:
        self.scenario = scenario
        self.expires_in = expires_in
        self.token_issue_fail = token_issue_fail
        self.post_calls: List[Dict[str, Any]] = []
        self.token_calls: List[Dict[str, Any]] = []
        self._seq: int = 0
        self._runner: Optional[aiohttp.web.AppRunner] = None
        self._site: Optional[aiohttp.web.TCPSite] = None
        self.base_url: str = ""
        self.token_url: str = ""

    async def start(self) -> None:
        from aiohttp import web

        app = web.Application()
        app.router.add_post("/token", self._handle_token)
        app.router.add_post("/MedicationAdministration", self._handle_post)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        port = _free_port()
        self._site = web.TCPSite(self._runner, "127.0.0.1", port)
        await self._site.start()
        self.base_url = f"http://127.0.0.1:{port}"
        self.token_url = f"{self.base_url}/token"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_token(self, request):
        from aiohttp import web

        form = dict(await request.post())
        self.token_calls.append({"form": dict(form)})
        if self.token_issue_fail:
            return web.json_response({"error": "invalid_client"}, status=400)
        return web.json_response(
            {
                "access_token": f"tok-{len(self.token_calls)}",
                "expires_in": self.expires_in,
                "token_type": "Bearer",
                "scope": form.get("scope", DEFAULT_OAUTH_SCOPE),
            }
        )

    async def _handle_post(self, request):
        from aiohttp import web

        body = await request.text()
        headers = dict(request.headers)
        self._seq += 1
        self.post_calls.append({"body": body, "headers": headers, "seq": self._seq})

        if self.scenario == "hang":
            # 永远不响应
            await asyncio.Event().wait()
            return web.Response()  # unreachable

        if self.scenario == "server_5xx":
            return web.json_response(
                {"resourceType": "OperationOutcome", "issue": [{"severity": "error"}]},
                status=500,
            )
        if self.scenario == "client_4xx":
            return web.json_response(
                {"resourceType": "OperationOutcome", "issue": [{"severity": "error"}]},
                status=422,
            )
        if self.scenario == "auth_fail":
            return web.json_response(
                {"resourceType": "OperationOutcome", "issue": [{"severity": "error"}]},
                status=401,
            )
        # ok
        return web.json_response(
            {
                "resourceType": "MedicationAdministration",
                "id": f"ma-{self._seq}",
                "status": "completed",
            },
            status=201,
        )


# ---------------------------------------------------------------------------
# Fixture：临时 DB + 服务 + TokenCache + 资源 + 幂等键
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> str:
    p = str(tmp_path / "icu_test.db")
    db_mod._pool = None
    init_db(p)
    yield p
    if db_mod._pool is not None:
        db_mod._pool.close_all()
        db_mod._pool = None
    try:
        Path(p).unlink()
    except FileNotFoundError:
        pass


def _make_merged_event(tmp_db_path: str, *, patient_id: str, order_id: str) -> int:
    """在 merged_event 表里塞一行，返回 rowid。"""
    from icu_polypharmacy_timeline.db import upsert_merged_event, STATE_MERGED

    rid = upsert_merged_event(
        patient_id=patient_id,
        order_id=order_id,
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T08:00:01Z",
        effective_at="2026-10-16T08:00:00Z",
        drug_code_atc="C01CA04",
        drug_name="多巴胺",
        dose_value=5.0,
        dose_unit="mg/h",
        route_code="IV",
        prev_effective_at=None,
        prev_dose_value=None,
        time_delta_min=None,
        dose_delta_pct=None,
        alert=False,
        alert_reason=None,
        validation_status="ok",
        state=STATE_MERGED,
    )
    return int(rid)


def _sample_resource() -> Dict[str, Any]:
    """与 ``build_medication_administration()`` 产物字段对齐的最小合法资源。

    须通过 ``draft.fhir_validate.validate_medication_administration`` 校验
    （T33 起 fhir_post.py 在 POST 前先调 validate）。
    """
    return {
        "resourceType": "MedicationAdministration",
        "id": None,
        "status": "completed",
        "medicationCodeableConcept": {
            "coding": [
                {
                    "system": "http://www.whocc.no/atc",
                    "code": "C01CA04",
                    "display": "多巴胺",
                }
            ]
        },
        "subject": {"reference": "Patient/P-001"},
        "effectiveDateTime": "2026-10-16T08:00:00Z",
        "dosage": {
            "dose": {
                "value": 5.0,
                "unit": "mg/h",
                "system": "http://unitsofmeasure.org",
                "code": "mg/h",
            },
            "doseUnit": {"coding": [{"code": "mg/h"}]},
            "route": {
                "coding": [
                    {
                        "system": "http://hl7.org/fhir/RouteOfAdministration",
                        "code": "IV",
                        "display": "IV",
                    }
                ]
            },
        },
        "request": {"reference": "MedicationRequest/ORD-001"},
        "identifier": [
            {
                "system": "urn:icu-polypharmacy-timeline:idempotency",
                "value": "0123456789abcdef0123456789abcdef",
            }
        ],
    }


def _sample_idempotency_key() -> str:
    return "0123456789abcdef0123456789abcdef"


def _build_config(server: _LocalFhirServer, **overrides: Any) -> FHIRConfig:
    base = dict(
        base_url=server.base_url,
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
# 1) 2xx 落 confirmed_event + 推进状态机
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_2xx_marks_confirmed(tmp_db_path: str) -> None:
    server = _LocalFhirServer(scenario="ok")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            merged_event_id = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            result = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=_sample_idempotency_key(),
                merged_event_id=merged_event_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert result["status"] == "confirmed"
            assert result["fhir_resource_id"] == "ma-1"
            assert result["http_status_code"] == 201
            assert result["error_code"] is None

            # DB 侧：confirmed_event 落了一行，merged_event 推到 CONFIRMED
            with db_mod.db_connection() as conn:
                c_row = conn.execute(
                    "SELECT fhir_resource_id, http_status_code, idempotency_key, state "
                    "FROM confirmed_event WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert c_row is not None
                assert c_row[0] == "ma-1"
                assert c_row[1] == 201
                assert c_row[2] == _sample_idempotency_key()
                assert c_row[3] == "CONFIRMED"

                m_state = conn.execute(
                    "SELECT state FROM merged_event WHERE id = ?", (merged_event_id,)
                ).fetchone()[0]
                assert m_state == "CONFIRMED"

            # HTTP 侧：POST 收到 1 次，token 端点 1 次
            assert len(server.post_calls) == 1
            assert len(server.token_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 2) 5xx 落 failed_event，不静默重试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_5xx_marks_failed_no_retry(tmp_db_path: str) -> None:
    server = _LocalFhirServer(scenario="server_5xx")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            merged_event_id = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            result = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=_sample_idempotency_key(),
                merged_event_id=merged_event_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert result["status"] == "failed"
            assert result["fhir_resource_id"] is None
            assert result["http_status_code"] == 500
            assert result["error_code"] == ERROR_FHIR_5XX

            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code, idempotency_key, state, "
                    "request_payload, request_sha256 "
                    "FROM failed_event WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_5XX
                assert f_row[1] == 500
                assert f_row[2] == _sample_idempotency_key()
                assert f_row[3] == "WRITE_FAILED"
                # request_payload 保留原始 FHIR 资源 JSON
                payload = json.loads(f_row[4])
                assert payload["resourceType"] == "MedicationAdministration"
                # 哈希非空
                assert isinstance(f_row[5], str) and len(f_row[5]) == 64

                m_state = conn.execute(
                    "SELECT state FROM merged_event WHERE id = ?", (merged_event_id,)
                ).fetchone()[0]
                assert m_state == "WRITE_FAILED"

            # 不重试：仅 1 次 POST
            assert len(server.post_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 3) 幂等键冲突：第二次 POST 直接返回 duplicate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotency_key_duplicate_skipped(tmp_db_path: str) -> None:
    server = _LocalFhirServer(scenario="ok")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            merged_event_id_1 = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            merged_event_id_2 = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-002"
            )
            idem = _sample_idempotency_key()

            r1 = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=idem,
                merged_event_id=merged_event_id_1,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert r1["status"] == "confirmed"
            assert r1["fhir_resource_id"] == "ma-1"

            # 第二次：同 idempotency_key，应直接 short-circuit 返回旧 id
            r2 = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=idem,
                merged_event_id=merged_event_id_2,
                patient_id="P-001",
                order_id="ORD-002",
                config=config,
                token_cache=cache,
            )
            assert r2["status"] == "duplicate"
            assert r2["fhir_resource_id"] == "ma-1"
            assert r2["http_status_code"] == 200
            assert r2["error_code"] is None

            # 关键：第二次没发 HTTP
            assert len(server.post_calls) == 1
            # token 端点也只调了 1 次
            assert len(server.token_calls) == 1

            # confirmed_event 表只有 1 行（与第一次对应）
            with db_mod.db_connection() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) FROM confirmed_event WHERE idempotency_key = ?",
                    (idem,),
                ).fetchone()[0]
                assert count == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 4) Token 缓存：expires_in=2 + skew=1 → 0.5s 不重刷，1.2s 重刷
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_cache_refreshes_before_expiry() -> None:
    server = _LocalFhirServer(scenario="ok", expires_in=2)
    await server.start()
    try:
        # skew=1 → expires_at=2 时仍有效（>= 2-1=1 之前），now=1.2 视为过期
        config = _build_config(server, token_refresh_skew_seconds=1)
        cache = TokenCache(config)
        try:
            t1 = await cache.get_token()
            t2 = await cache.get_token()
            # 0.5s 内：仍用同一 token，没刷新
            assert t1 == t2
            initial_token_calls = len(server.token_calls)
            assert initial_token_calls == 1

            # 等到过期窗口
            await asyncio.sleep(1.3)
            t3 = await cache.get_token()
            # 已重刷
            assert t3 != t1
            assert len(server.token_calls) == initial_token_calls + 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 5) 401 → mark_failed + token 被 invalidate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_failed_marks_failed(tmp_db_path: str) -> None:
    server = _LocalFhirServer(scenario="auth_fail")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            # 先预热一次 token（让 _cached 非空）
            await cache.get_token()

            merged_event_id = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            result = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=_sample_idempotency_key(),
                merged_event_id=merged_event_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert result["status"] == "failed"
            assert result["error_code"] == ERROR_FHIR_AUTH_FAILED
            assert result["http_status_code"] == 401

            # token 缓存已被清空
            # （通过 get_token 不抛异常 + 重新拉一次来间接验证）
            assert cache._cached is None

            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code FROM failed_event "
                    "WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_AUTH_FAILED
                assert f_row[1] == 401
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 6) 超时 → mark_failed（FHIR_TIMEOUT）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_marks_failed(tmp_db_path: str) -> None:
    server = _LocalFhirServer(scenario="hang")
    await server.start()
    try:
        # timeout 调到 0.5s 让测试快一些
        config = _build_config(server, timeout_seconds=0.5)
        cache = TokenCache(config)
        try:
            merged_event_id = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            result = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=_sample_idempotency_key(),
                merged_event_id=merged_event_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert result["status"] == "failed"
            assert result["error_code"] == ERROR_FHIR_TIMEOUT
            assert result["http_status_code"] is None

            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code FROM failed_event "
                    "WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_TIMEOUT
                assert f_row[1] is None
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 7) 422 → mark_failed（FHIR_4XX，不重试）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_4xx_marks_failed(tmp_db_path: str) -> None:
    server = _LocalFhirServer(scenario="client_4xx")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            merged_event_id = _make_merged_event(
                tmp_db_path, patient_id="P-001", order_id="ORD-001"
            )
            result = await post_medication_administration(
                resource=_sample_resource(),
                idempotency_key=_sample_idempotency_key(),
                merged_event_id=merged_event_id,
                patient_id="P-001",
                order_id="ORD-001",
                config=config,
                token_cache=cache,
            )
            assert result["status"] == "failed"
            assert result["error_code"] == ERROR_FHIR_4XX
            assert result["http_status_code"] == 422

            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code FROM failed_event "
                    "WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_4XX
                assert f_row[1] == 422

            assert len(server.post_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()
