"""FHIR POST 失败模式深测 —— 5xx / 超时 / 401 / payload 保留。

**目的**

主路径在 ``post_medication_administration`` 出错时 **不 raise**，统一走
``db.mark_failed`` 写 ``failed_event``（保留 ``request_payload`` 全文 +
``http_status_code`` + ``error_code`` + 截断 500 字符的 ``error_body``）。
本文件是 ``tests/test_fhir_post.py`` 的姊妹测试，**专门**覆盖失败模式，
用于：

1. **生产事件复盘**：当运营问「这条输液 503 之后为什么没有重试？为什么
   落了一条 WRITE_FAILED？」时，本文件能直接给出可引用的行为契约。
2. **配置错误定位**：401/403 → ``error_code=FHIR_AUTH_FAILED`` +
   ``TokenCache.invalidate()``（避免「配置错误被无限重试」）。
3. **审计可核对**：失败行必须保留原始 FHIR JSON、HTTP 状态码与错误体前
   500 字符，便于事后人工对账与申诉材料撰写。

**4 个测试**（与 task.json Task 20 一一对应）：

- ``test_5xx_marks_failed_no_retry``：参数化 500/502/503/504，断言
  ``failed_event`` 落 1 行 + ``error_code=FHIR_5XX`` + ``merged_event.state
  == WRITE_FAILED`` + **只发 1 次 POST**（不静默重试）。
- ``test_timeout_marks_failed``：服务端 hang 触发 ``asyncio.TimeoutError``
  → ``error_code=FHIR_TIMEOUT`` + ``http_status_code IS NULL``。
- ``test_401_does_not_retry_logs_config_error``：401 →
  ``error_code=FHIR_AUTH_FAILED`` + ``TokenCache._cached`` 被清空
  （说明已 ``invalidate()``）+ **只发 1 次 POST**（「配置错误不重试」）。
- ``test_failed_event_preserves_payload_and_status_code``：发送 503 响应
  并验证 ``failed_event`` 行的 ``request_payload`` 是完整 FHIR JSON 字符串
  （反序列化后 ``resourceType == MedicationAdministration``）+ 状态码
  ``http_status_code == 503`` + ``error_body`` 含服务端 503 body 摘要。

**与 ``test_fhir_post.py`` 关系**：本文件不依赖其 helper（避免跨测试文件
耦合）；本地服务器、临时 DB、合并事件、幂等键等均自包含。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional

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
# 本地 FHIR + OAuth2 aiohttp 服务器（按 status code 区分的失败场景）
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _LocalFhirServer:
    """按 ``status_code`` 控制 POST 响应的本地 FHIR + OAuth2 服务器。

    - ``status_code=2xx``：返回 ``{"id": "ma-<seq>"}`` 模拟成功。
    - ``status_code=5xx``：返回 ``{"resourceType": "OperationOutcome", ...}``
      模拟服务端故障。
    - ``status_code=4xx``：同上，模拟客户端语义错误。
    - ``status_code=401``：模拟配置错误。
    - ``status_code=hang``：永不响应（用于触发 asyncio.TimeoutError）。

    **不**触发 aiohttp 内部 raise_for_status —— 由客户端根据 ``resp.status``
    自己分类。
    """

    def __init__(
        self,
        *,
        status_code: int = 201,
        error_body_text: str = "service unavailable",
        scenario: str = "explicit",
    ) -> None:
        self.status_code = status_code
        self.error_body_text = error_body_text
        self.scenario = scenario  # "explicit" | "hang"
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
        return web.json_response(
            {
                "access_token": f"tok-{len(self.token_calls)}",
                "expires_in": 3600,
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
            await asyncio.Event().wait()
            return web.Response()  # unreachable

        # 通用 4xx/5xx：返回明确 body（用于 test_failed_event_preserves_payload）
        if self.status_code >= 400:
            payload = {
                "resourceType": "OperationOutcome",
                "issue": [
                    {
                        "severity": "error",
                        "code": "exception",
                        "diagnostics": self.error_body_text,
                    }
                ],
            }
            return web.json_response(payload, status=self.status_code)

        # 2xx：成功
        return web.json_response(
            {
                "resourceType": "MedicationAdministration",
                "id": f"ma-{self._seq}",
                "status": "completed",
            },
            status=self.status_code,
        )


# ---------------------------------------------------------------------------
# Fixture：临时 DB
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> str:
    p = str(tmp_path / "icu_failure_modes_test.db")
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
                "value": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
            }
        ],
    }


def _sample_idempotency_key() -> str:
    return "a1b2c3d4e5f60718293a4b5c6d7e8f90"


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
# Test 1: 5xx → failed_event，不静默重试（参数化 500/502/503/504）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
@pytest.mark.asyncio
async def test_5xx_marks_failed_no_retry(
    tmp_db_path: str, status_code: int
) -> None:
    """5xx 响应 → ``failed_event`` 落 1 行 + **只发 1 次 POST**（不重试）。

    **生产语义**：服务端暂时不可用时（如 HIS 升级、网关过载），本端不无限
    重试，避免「服务端恢复后被堆积请求打爆」。每条失败的合并事件落
    ``failed_event`` + 状态机推到 ``WRITE_FAILED``，由「待处理失败」页面
    或「主动重发」CLI 接管。
    """
    server = _LocalFhirServer(
        status_code=status_code,
        error_body_text=f"upstream {status_code} from gateway",
    )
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

            # 返回值：status=failed + error_code=FHIR_5XX + 状态码
            assert result["status"] == "failed"
            assert result["fhir_resource_id"] is None
            assert result["error_code"] == ERROR_FHIR_5XX
            assert result["http_status_code"] == status_code

            # DB 侧：failed_event 落 1 行 + state=WRITE_FAILED
            with db_mod.db_connection() as conn:
                rows = conn.execute(
                    "SELECT error_code, http_status_code, idempotency_key, state "
                    "FROM failed_event WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchall()
                assert len(rows) == 1, f"expected 1 failed_event, got {len(rows)}"
                f_row = rows[0]
                assert f_row[0] == ERROR_FHIR_5XX
                assert f_row[1] == status_code
                assert f_row[2] == _sample_idempotency_key()
                assert f_row[3] == "WRITE_FAILED"

                m_state = conn.execute(
                    "SELECT state FROM merged_event WHERE id = ?", (merged_event_id,)
                ).fetchone()[0]
                assert m_state == "WRITE_FAILED"

            # 关键断言：不静默重试 —— POST 端点只被调 1 次
            assert len(server.post_calls) == 1, (
                f"5xx 不应触发重试，但 POST 端点被调了 {len(server.post_calls)} 次"
            )
            # token 端点也只调 1 次（不会被反复刷 token）
            assert len(server.token_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Test 2: 超时 → failed_event，error_code=FHIR_TIMEOUT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_marks_failed(tmp_db_path: str) -> None:
    """服务端 hang → ``asyncio.TimeoutError`` → ``error_code=FHIR_TIMEOUT``。

    **生产语义**：网络抖动 / 服务端 hang 死时，客户端不无限等待。timeout
    配置项（``FHIRConfig.timeout_seconds``）由环境变量注入；超时后
    ``failed_event.http_status_code IS NULL``（无 HTTP 状态可记），
    ``error_body`` 记超时时长。
    """
    server = _LocalFhirServer(scenario="hang")
    await server.start()
    try:
        # 调到 0.5s 让测试快一些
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

            # 返回值：status=failed + error_code=FHIR_TIMEOUT + http_status_code=None
            assert result["status"] == "failed"
            assert result["fhir_resource_id"] is None
            assert result["error_code"] == ERROR_FHIR_TIMEOUT
            assert result["http_status_code"] is None

            # DB 侧：failed_event 落 1 行
            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code, error_body, state "
                    "FROM failed_event WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_TIMEOUT
                assert f_row[1] is None
                # error_body 应包含 "timeout" 字样与时长
                assert "timeout" in f_row[2].lower()
                assert "0.5" in f_row[2]
                assert f_row[3] == "WRITE_FAILED"

                m_state = conn.execute(
                    "SELECT state FROM merged_event WHERE id = ?", (merged_event_id,)
                ).fetchone()[0]
                assert m_state == "WRITE_FAILED"

            # POST 端点被调 1 次（aiohttp 内部重试由 timeout 控制）
            assert len(server.post_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Test 3: 401 → FHIR_AUTH_FAILED + token cache invalidate + 不重试
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_401_does_not_retry_logs_config_error(tmp_db_path: str) -> None:
    """401 → ``error_code=FHIR_AUTH_FAILED`` + token 被清空 + **只发 1 次 POST**。

    **生产语义**：401/403 通常是 ``FHIR_CLIENT_ID`` / ``FHIR_CLIENT_SECRET``
    配置错误（**不是**「网络瞬时不通」），不应无限重试。失败行
    ``error_code=FHIR_AUTH_FAILED`` + ``http_status_code=401`` 留给值班人员
    排错（更新环境变量后由「主动重发」按钮接管）。
    """
    server = _LocalFhirServer(status_code=401, error_body_text="invalid token")
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            # 先预热一次 token（让 _cached 非空，便于后续断言 invalidate 把它清空）
            await cache.get_token()
            assert cache._cached is not None, "预热 token 失败"
            assert cache._cached.access_token == "tok-1"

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

            # 返回值：status=failed + error_code=FHIR_AUTH_FAILED
            assert result["status"] == "failed"
            assert result["fhir_resource_id"] is None
            assert result["error_code"] == ERROR_FHIR_AUTH_FAILED
            assert result["http_status_code"] == 401

            # 关键：token 缓存已被 invalidate() 清空（下次 get_token 会重刷）
            assert cache._cached is None, (
                "401 后 TokenCache.invalidate() 未生效，_cached 仍非空"
            )

            # DB 侧：failed_event 落 1 行
            with db_mod.db_connection() as conn:
                f_row = conn.execute(
                    "SELECT error_code, http_status_code FROM failed_event "
                    "WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert f_row is not None
                assert f_row[0] == ERROR_FHIR_AUTH_FAILED
                assert f_row[1] == 401

            # 关键：401 不重试 —— POST 端点只被调 1 次
            assert len(server.post_calls) == 1, (
                f"401 不应触发重试，但 POST 端点被调了 {len(server.post_calls)} 次"
            )
            # token 端点：第 1 次预热 + 第 2 次因 invalidate 后续 get_token
            # （注意：post_medication_administration 内不主动刷新，只 invalidate。
            # 所以 token_calls == 1，仅来自 get_token 的预热。）
            assert len(server.token_calls) == 1
        finally:
            await cache.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Test 4: failed_event 保留原始 payload + 状态码 + 错误体（503 真实场景）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_event_preserves_payload_and_status_code(
    tmp_db_path: str,
) -> None:
    """失败行 **必须** 保留：原始 FHIR JSON、HTTP 状态码、错误体摘要。

    **生产语义**：「失败不静默改数据」的可核对证据：

    1. ``request_payload`` —— 完整 FHIR JSON 字符串（反序列化后
       ``resourceType == MedicationAdministration``），便于事后人工对账
       / 申诉 / 重发时不需要再回查源数据。
    2. ``http_status_code`` —— 服务端实际响应的状态码（503）。
    3. ``error_body`` —— 服务端响应体前 500 字符（含 OperationOutcome
       diagnostics），便于排错。
    4. ``request_sha256`` —— 64 字符 SHA-256，用于幂等键交叉验证 + 审计
       去重（同一资源不同字段顺序应生成不同 hash）。
    """
    server = _LocalFhirServer(
        status_code=503,
        error_body_text="upstream gateway temporarily unavailable",
    )
    await server.start()
    try:
        config = _build_config(server)
        cache = TokenCache(config)
        try:
            merged_event_id = _make_merged_event(
                tmp_db_path, patient_id="P-002", order_id="ORD-503"
            )
            resource = _sample_resource()
            idem = _sample_idempotency_key()

            result = await post_medication_administration(
                resource=resource,
                idempotency_key=idem,
                merged_event_id=merged_event_id,
                patient_id="P-002",
                order_id="ORD-503",
                config=config,
                token_cache=cache,
            )

            # 返回值侧断言
            assert result["status"] == "failed"
            assert result["error_code"] == ERROR_FHIR_5XX
            assert result["http_status_code"] == 503

            # DB 侧：失败行必须有完整 payload + 状态码 + 错误体
            with db_mod.db_connection() as conn:
                row = conn.execute(
                    "SELECT error_code, http_status_code, error_body, "
                    "request_payload, request_sha256, idempotency_key, state "
                    "FROM failed_event WHERE merged_event_id = ?",
                    (merged_event_id,),
                ).fetchone()
                assert row is not None, "failed_event 未落库"
                (
                    error_code,
                    http_status_code,
                    error_body,
                    request_payload,
                    request_sha256,
                    db_idem,
                    state,
                ) = row

                # (1) error_code + http_status_code
                assert error_code == ERROR_FHIR_5XX
                assert http_status_code == 503

                # (2) request_payload —— 完整 FHIR JSON，反序列化后能读到字段
                assert isinstance(request_payload, str)
                assert len(request_payload) > 0
                parsed = json.loads(request_payload)
                assert parsed["resourceType"] == "MedicationAdministration"
                assert parsed["medicationCodeableConcept"]["coding"][0]["code"] == (
                    "C01CA04"
                )
                # _sample_resource() 内 hardcode P-001/ORD-001（与外部传参解耦：
                # request_payload 是 _sample_resource() 序列化结果，patient_id/order_id
                # 是 post_medication_administration 的元数据栏，写入 failed_event
                # 的 patient_id/order_id 字段；二者独立）
                assert parsed["subject"]["reference"] == "Patient/P-001"
                assert parsed["request"]["reference"] == "MedicationRequest/ORD-001"

                # (3) request_sha256 —— 64 字符 hex 摘要
                assert isinstance(request_sha256, str)
                assert len(request_sha256) == 64
                expected_sha = hashlib.sha256(request_payload.encode("utf-8")).hexdigest()
                assert request_sha256 == expected_sha, (
                    f"request_sha256 不匹配：db={request_sha256} expected={expected_sha}"
                )

                # (4) error_body —— 含服务端响应体摘要
                assert error_body is not None
                assert "upstream gateway temporarily unavailable" in error_body
                assert len(error_body) <= 500, "error_body 应被截断到 500 字符"

                # (5) 幂等键 + 状态机
                assert db_idem == idem
                assert state == "WRITE_FAILED"

                # (6) 关联的 merged_event 状态也必须是 WRITE_FAILED
                m_state = conn.execute(
                    "SELECT state FROM merged_event WHERE id = ?", (merged_event_id,)
                ).fetchone()[0]
                assert m_state == "WRITE_FAILED"

            # 服务端实际收到的请求体应当是发送前的 FHIR JSON（request_payload 完整）
            assert len(server.post_calls) == 1
            sent_body = server.post_calls[0]["body"]
            assert json.loads(sent_body)["resourceType"] == (
                "MedicationAdministration"
            )
        finally:
            await cache.close()
    finally:
        await server.stop()
