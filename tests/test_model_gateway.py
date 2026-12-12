"""``gateway.model_gateway`` 测试 —— 用本地 aiohttp 服务器模拟
OpenAI-compatible 端点。

覆盖（Task 12 必答 5 例）
------------------------

1. ``test_2xx_returns_parsed_dict``：2xx + ``response_format=json_object`` + 顶层
   JSON 解析成功 + 顶层键齐 → 返回 ``dict`` 且 ``choices[0].message.content`` 解析无误。
2. ``test_timeout_returns_none``：服务端挂起 → ``safe_complete_json`` 返回
   ``None``，审计 ``error_code=MODEL_TIMEOUT``。
3. ``test_malformed_response_returns_none``：返回非 JSON 或顶层结构异常 →
   返回 ``None``，审计 ``error_code=MODEL_JSON_PARSE_FAILED`` 或
   ``MODEL_INVALID_RESPONSE_SHAPE``。
4. ``test_deterministic_fallback_when_unavailable``：端点未配置 / 网络不可达 →
   ``safe_complete_json`` 返回 ``None``，业务层调 ``deterministic_fallback(event)``
   拿回与 LLM 路径 **结构完全一致** 的 FHIR 资源。
5. ``test_audit_log_records_call_metadata``：每次调用都进
   ``model_call_log``，含 ``prompt_hash / response_hash / latency_ms /
   status_code / error_code / model / outcome``。

每例跑独立临时配置 + 本地 aiohttp 端点；测试结束清空进程级审计日志。
"""
from __future__ import annotations

import asyncio
import json
import socket
from typing import Any, Dict, List, Optional

import aiohttp
import pytest
import pytest_asyncio

from icu_polypharmacy_timeline.config import OpenAIConfig
from icu_polypharmacy_timeline.gateway.model_gateway import (
    ERR_HTTP_NON2XX,
    ERR_INVALID_RESPONSE,
    ERR_JSON_PARSE,
    ERR_NOT_CONFIGURED,
    ERR_SCHEMA_VALIDATION,
    ERR_TIMEOUT,
    ModelGateway,
    ModelGatewayUnavailable,
    audit_log_to_dict,
    clear_default_audit_log,
    deterministic_fallback,
    get_default_audit_log,
    safe_complete_json,
)


# ---------------------------------------------------------------------------
# 测试基础设施：本地 OpenAI-compatible aiohttp 服务器
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _LocalOpenAIMock:
    """极简 OpenAI Chat Completions 兼容端点。

    行为由 ``scenario`` 控制：

    - ``"ok"``：POST /chat/completions → 200 + 合法 OpenAI 形态；
    - ``"hang"``：永远不响应（用于触发 timeout）；
    - ``"non2xx"``：POST → 500 + ``{"error": "internal"}``；
    - ``"bad_json"``：POST → 200 + 非 JSON body；
    - ``"bad_shape"``：POST → 200 + 合法 JSON 但 ``choices`` 缺字段；
    - ``"content_not_json"``：POST → 200 + OpenAI 形态但 ``content`` 不是合法 JSON；
    - ``"content_not_dict"``：POST → 200 + OpenAI 形态但 ``content`` 是 ``[]`` 数组。
    """

    def __init__(self, scenario: str = "ok") -> None:
        self.scenario = scenario
        self.post_calls: List[Dict[str, Any]] = []
        self._runner: Optional[aiohttp.web.AppRunner] = None
        self._site: Optional[aiohttp.web.TCPSite] = None
        self.base_url: str = ""

    async def start(self) -> None:
        from aiohttp import web

        app = web.Application()
        app.router.add_post("/chat/completions", self._handle_post)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        port = _free_port()
        self._site = web.TCPSite(self._runner, "127.0.0.1", port)
        await self._site.start()
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_post(self, request):
        from aiohttp import web

        body = await request.text()
        headers = dict(request.headers)
        self.post_calls.append({"body": body, "headers": headers})

        if self.scenario == "hang":
            # 永远不响应，触发 aiohttp ClientTimeout
            await asyncio.Event().wait()
            return web.Response()  # unreachable

        if self.scenario == "non2xx":
            return web.json_response({"error": {"message": "internal"}}, status=500)

        if self.scenario == "bad_json":
            return web.Response(
                text="<html>not json</html>",
                content_type="text/html",
                status=200,
            )

        if self.scenario == "bad_shape":
            # 合法 JSON，但缺 choices 字段
            return web.json_response({"id": "no-choices"}, status=200)

        if self.scenario == "content_not_json":
            return web.json_response(
                {
                    "id": "cmpl-1",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "not-json"},
                            "finish_reason": "stop",
                        }
                    ],
                },
                status=200,
            )

        if self.scenario == "content_not_dict":
            return web.json_response(
                {
                    "id": "cmpl-2",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "[]"},
                            "finish_reason": "stop",
                        }
                    ],
                },
                status=200,
            )

        # ok —— 返回 OpenAI 形态 + content 是合法 JSON dict
        return web.json_response(
            {
                "id": "cmpl-ok",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "summary": "多巴胺剂量调整 ≥30%",
                                    "action": "review",
                                    "confidence": 0.91,
                                }
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            },
            status=200,
        )


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_audit_log():
    """每个 case 前后清空进程级审计日志。"""
    clear_default_audit_log()
    yield
    clear_default_audit_log()


@pytest_asyncio.fixture
async def ok_server() -> _LocalOpenAIMock:
    s = _LocalOpenAIMock("ok")
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


def _make_config(server: _LocalOpenAIMock, **overrides: Any) -> OpenAIConfig:
    base = dict(
        base_url=server.base_url,
        api_key="test-key",
        model="gpt-4o-mini",
        timeout_seconds=2.0,
        use_when_available=True,
    )
    base.update(overrides)
    return OpenAIConfig(**base)


def _sample_event() -> Dict[str, Any]:
    """与 ``fhir_resource.build_medication_administration`` 兼容的最小 event。"""
    return {
        "patient_id": "EXAMPLE_PATIENT_001",
        "order_id": "EXAMPLE_ORDER_001",
        "effective_at": "2026-10-16T08:00:00Z",
        "dose_value": 5.0,
        "dose_unit": "mg/h",
        "drug_code_atc": "EXAMPLE_ATC",
        "drug_name": "示例药品",
        "source_type": "HL7",
        "route_code": "IV",
    }


# ---------------------------------------------------------------------------
# 1) test_2xx_returns_parsed_dict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_2xx_returns_parsed_dict(ok_server: _LocalOpenAIMock) -> None:
    """2xx 响应 → 返回 ``dict``，且 ``choices[0].message.content`` 解析无误。"""
    cfg = _make_config(ok_server)
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json(
            "请描述剂量变化", config=cfg, session=session
        )
    assert result is not None
    assert isinstance(result, dict)
    assert result["summary"] == "多巴胺剂量调整 ≥30%"
    assert result["action"] == "review"
    assert result["confidence"] == pytest.approx(0.91)

    # 审计：1 条 ok 记录
    log = audit_log_to_dict()
    assert len(log) == 1
    entry = log[0]
    assert entry["outcome"] == "ok"
    assert entry["error_code"] == ""
    assert entry["status_code"] == 200
    assert entry["model"] == "gpt-4o-mini"
    assert entry["prompt_chars"] == len("请描述剂量变化")
    assert entry["response_chars"] > 0
    assert entry["prompt_hash"]  # 32 chars
    assert len(entry["prompt_hash"]) == 32
    assert len(entry["response_hash"]) == 32


# ---------------------------------------------------------------------------
# 2) test_timeout_returns_none
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_returns_none() -> None:
    """服务端挂起 → 返回 ``None``，审计 ``error_code=MODEL_TIMEOUT``。"""
    server = _LocalOpenAIMock("hang")
    await server.start()
    try:
        cfg = _make_config(server, timeout_seconds=0.5)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json(
                "请描述", config=cfg, session=session
            )
        assert result is None

        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["outcome"] == "fail"
        assert log[0]["error_code"] == ERR_TIMEOUT
        assert log[0]["status_code"] is None
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 3) test_malformed_response_returns_none
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_response_returns_none() -> None:
    """3 个 malformed 子场景全部返回 ``None``：

    a) 响应体非 JSON；
    b) 响应体合法 JSON 但缺 ``choices``；
    c) ``choices[0].message.content`` 不是合法 JSON。
    """
    # ---- a) 响应体非 JSON ----
    clear_default_audit_log()
    server = _LocalOpenAIMock("bad_json")
    await server.start()
    try:
        cfg = _make_config(server)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_JSON_PARSE
    finally:
        await server.stop()

    # ---- b) 响应体合法 JSON 但缺 ``choices`` ----
    clear_default_audit_log()
    server = _LocalOpenAIMock("bad_shape")
    await server.start()
    try:
        cfg = _make_config(server)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_INVALID_RESPONSE
    finally:
        await server.stop()

    # ---- c) content 不是合法 JSON ----
    clear_default_audit_log()
    server = _LocalOpenAIMock("content_not_json")
    await server.start()
    try:
        cfg = _make_config(server)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_JSON_PARSE
    finally:
        await server.stop()

    # ---- d) content 是合法 JSON 但不是 dict（[]） ----
    clear_default_audit_log()
    server = _LocalOpenAIMock("content_not_dict")
    await server.start()
    try:
        cfg = _make_config(server)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_INVALID_RESPONSE
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 4) test_deterministic_fallback_when_unavailable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deterministic_fallback_when_unavailable() -> None:
    """端点未配置 + 业务层显式调 ``deterministic_fallback`` → 返回与 LLM 路径
    **结构完全一致** 的 FHIR 资源。"""
    # ---- 4a) base_url / api_key 全空 → 立即降级 + 审计 NOT_CONFIGURED ----
    cfg = OpenAIConfig(
        base_url="",
        api_key="",
        model="gpt-4o-mini",
        timeout_seconds=2.0,
    )
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json("x", config=cfg, session=session)
    assert result is None
    log = audit_log_to_dict()
    assert len(log) == 1
    assert log[0]["error_code"] == ERR_NOT_CONFIGURED
    assert log[0]["status_code"] is None

    # ---- 4b) deterministic_fallback 走纯本地路径，返回 FHIR 资源 ----
    event = _sample_event()
    resource = deterministic_fallback(event)
    assert resource["resourceType"] == "MedicationAdministration"
    assert resource["subject"]["reference"] == "Patient/EXAMPLE_PATIENT_001"
    assert resource["request"]["reference"] == "MedicationRequest/EXAMPLE_ORDER_001"
    assert resource["effectiveDateTime"] == "2026-10-16T08:00:00Z"
    assert resource["dosage"]["dose"]["value"] == 5.0
    assert resource["dosage"]["dose"]["unit"] == "mg/h"
    # ATC 透传
    assert resource["medicationCodeableConcept"]["coding"][0]["code"] == "EXAMPLE_ATC"
    # HL7 → completed
    assert resource["status"] == "completed"
    # 幂等键
    assert resource["identifier"][0]["system"].endswith(":idempotency")
    assert len(resource["identifier"][0]["value"]) == 32

    # ---- 4c) 端点不可达（不存在的 IP） → 降级 + 业务层回退 ----
    clear_default_audit_log()
    cfg = OpenAIConfig(
        base_url="http://127.0.0.1:1",  # 几乎必然 connection refused
        api_key="x",
        model="gpt-4o-mini",
        timeout_seconds=0.5,
    )
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json("y", config=cfg, session=session)
    assert result is None
    # 业务层显式调 fallback —— 仍返回结构一致的 FHIR 资源
    fallback_resource = deterministic_fallback(_sample_event())
    assert fallback_resource["resourceType"] == "MedicationAdministration"
    assert "identifier" in fallback_resource


# ---------------------------------------------------------------------------
# 5) test_audit_log_records_call_metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_log_records_call_metadata(ok_server: _LocalOpenAIMock) -> None:
    """每次调用（含成功 / 失败）都进 ``model_call_log``，字段齐。"""
    cfg = _make_config(ok_server)

    # ---- 5a) 成功调用 → ok + status_code=200 + 哈希非空 ----
    async with aiohttp.ClientSession() as session:
        result_ok = await safe_complete_json("prompt-1", config=cfg, session=session)
    assert result_ok is not None
    log = audit_log_to_dict()
    assert len(log) == 1
    e1 = log[0]
    assert e1["outcome"] == "ok"
    assert e1["status_code"] == 200
    assert e1["error_code"] == ""
    assert e1["model"] == "gpt-4o-mini"
    assert e1["base_url"].startswith("http://127.0.0.1:")
    assert e1["prompt_hash"] != e1["response_hash"]
    assert e1["latency_ms"] >= 0
    assert e1["prompt_chars"] == len("prompt-1")
    assert e1["response_chars"] > 0
    # at 是 ISO 8601 串
    assert "T" in e1["at"] and e1["at"].endswith("+00:00") or e1["at"].endswith("Z")

    # ---- 5b) schema 缺键 → SCHEMA_VALIDATION ----
    clear_default_audit_log()
    schema = {
        "type": "object",
        "required": ["summary", "action", "non_existing_key"],
    }
    async with aiohttp.ClientSession() as session:
        result_schema = await safe_complete_json(
            "prompt-2", schema=schema, config=cfg, session=session
        )
    assert result_schema is None
    log = audit_log_to_dict()
    assert len(log) == 1
    e2 = log[0]
    assert e2["outcome"] == "fail"
    assert e2["error_code"] == ERR_SCHEMA_VALIDATION
    assert e2["status_code"] == 200  # HTTP 是 200，只是 JSON 顶层缺键

    # ---- 5c) 非 2xx → HTTP_NON_2XX + status_code=500 ----
    clear_default_audit_log()
    server_500 = _LocalOpenAIMock("non2xx")
    await server_500.start()
    try:
        cfg_500 = _make_config(server_500)
        async with aiohttp.ClientSession() as session:
            r500 = await safe_complete_json(
                "prompt-3", config=cfg_500, session=session
            )
        assert r500 is None
        log = audit_log_to_dict()
        assert len(log) == 1
        e3 = log[0]
        assert e3["outcome"] == "fail"
        assert e3["error_code"] == ERR_HTTP_NON2XX
        assert e3["status_code"] == 500
    finally:
        await server_500.stop()


# ---------------------------------------------------------------------------
# 扩展：ModelGateway 类的 ``aclose`` / ModelGatewayUnavailable 行为
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_gateway_aclose_releases_owned_session() -> None:
    """``ModelGateway`` 自有 session 在 ``aclose()`` 后能再被 new 出来（不报错）。"""
    cfg = OpenAIConfig(
        base_url="http://127.0.0.1:1",
        api_key="x",
        timeout_seconds=0.5,
    )
    gateway = ModelGateway(cfg)
    # 触发一次失败调用，建立自有 session
    r = await gateway.complete_json("hi")
    assert r is None
    await gateway.aclose()
    # 再调用应能自建新 session 而不抛 RuntimeError
    r2 = await gateway.complete_json("hi2")
    assert r2 is None
    await gateway.aclose()


def test_model_gateway_unavailable_is_runtime_error() -> None:
    """``ModelGatewayUnavailable`` 是 ``RuntimeError`` 子类（业务层可统一 catch）。"""
    err = ModelGatewayUnavailable("test")
    assert isinstance(err, RuntimeError)
    assert "test" in str(err)


@pytest.mark.asyncio
async def test_prompt_hash_stable_for_same_prompt() -> None:
    """同一 prompt 的 prompt_hash 必须稳定（审计可重放校验）。"""
    from icu_polypharmacy_timeline.gateway.model_gateway import _sha256_short

    h1 = _sha256_short("多巴胺 5mg/h 调整")
    h2 = _sha256_short("多巴胺 5mg/h 调整")
    h3 = _sha256_short("多巴胺 5mg/h 调整!")  # 微小差异
    assert h1 == h2
    assert h1 != h3
    assert len(h1) == 32
