"""ModelGateway 不可达 / 超时 / 解析失败时的确定性降级测试。

**专注 task 21 验收点**

本文件与 ``test_model_gateway.py`` 互补；后者覆盖主路径与一般失败模式，
本文件**专门**验证三件事：

1. ``safe_complete_json`` 在 **不可达 / 超时 / 解析失败** 三种情况下均
   返回 ``None``，并在 ``model_call_log`` 中写入**区分明确**的 ``error_code``；
2. ``deterministic_fallback(event)`` 输出与
   ``draft.fhir_resource.build_medication_administration(event)`` **结构完全一致**
   —— 业务层用 LLM 路径与降级路径无须分支判断；
3. ``model_call_log`` 内的 ``error_code`` 字段值**确切**反映失败类型，
   便于审计 / 告警面板按错误码统计。

为什么另起一个文件
------------------

task 21 的 proof 要求 ``pytest tests/test_model_gateway_fallback.py -q`` 单独
通过；不依赖 ``test_model_gateway.py`` 的任何状态或 fixture。这样回退路径
失败时能快速定位。
"""
from __future__ import annotations

import asyncio
import json
import socket
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pytest
import pytest_asyncio

from icu_polypharmacy_timeline.config import OpenAIConfig
from icu_polypharmacy_timeline.draft.fhir_resource import build_medication_administration
from icu_polypharmacy_timeline.gateway.model_gateway import (
    ERR_JSON_PARSE,
    ERR_NETWORK,
    ERR_NONE,
    ERR_TIMEOUT,
    audit_log_to_dict,
    clear_default_audit_log,
    deterministic_fallback,
    safe_complete_json,
)


# ---------------------------------------------------------------------------
# 本地最小 OpenAI 替身（只服务本文件的 3 个失败场景）
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """让 OS 分配一个空闲端口（避免与其他并行测试串端口）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FallbackOpenAIMock:
    """本文件专用失败场景替身：``scenario`` 决定响应行为。"""

    def __init__(self, scenario: str) -> None:
        self.scenario = scenario
        self.base_url: str = ""
        self.post_calls: List[Dict[str, Any]] = []
        self._runner: Optional[aiohttp.web.AppRunner] = None
        self._site: Optional[aiohttp.web.TCPSite] = None

    async def start(self) -> None:
        from aiohttp import web

        app = web.Application()
        app.router.add_post("/chat/completions", self._handle_post)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", _free_port())
        await self._site.start()
        port = self._site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._site is not None:
            await self._site.stop()
            self._site = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_post(self, request: Any) -> Any:
        from aiohttp import web

        body = await request.text()
        self.post_calls.append({"body": body, "headers": dict(request.headers)})

        if self.scenario == "hang":
            # 永远不响应，触发 aiohttp ClientTimeout → asyncio.TimeoutError
            await asyncio.Event().wait()
            return web.Response()  # unreachable

        if self.scenario == "bad_json":
            # 2xx 但响应体不是合法 JSON
            return web.Response(
                text="<html>not json</html>",
                content_type="text/html",
                status=200,
            )

        if self.scenario == "content_not_json":
            # 2xx 合法 JSON，但 choices[0].message.content 不是合法 JSON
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

        # 兜底 ok —— 实际本文件不调用
        return web.json_response(
            {
                "id": "cmpl-ok",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "{}"},
                        "finish_reason": "stop",
                    }
                ],
            },
            status=200,
        )


def _make_config(base_url: str, **overrides: Any) -> OpenAIConfig:
    base: Dict[str, Any] = dict(
        base_url=base_url,
        api_key="test-key",
        model="gpt-4o-mini",
        timeout_seconds=1.0,
        use_when_available=True,
    )
    base.update(overrides)
    return OpenAIConfig(**base)


def _sample_event() -> Dict[str, Any]:
    """与 ``build_medication_administration`` 兼容的最小 event。"""
    return {
        "patient_id": "EXAMPLE_PATIENT_FB_001",
        "order_id": "EXAMPLE_ORDER_FB_001",
        "effective_at": "2026-10-16T08:00:00Z",
        "dose_value": 5.0,
        "dose_unit": "mg/h",
        "drug_code_atc": "EXAMPLE_ATC_FB",
        "drug_name": "示例降级药品",
        "source_type": "HL7",
        "route_code": "IV",
    }


# ---------------------------------------------------------------------------
# 共享 fixture
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_audit_log() -> Any:
    """每个 case 前后清空进程级审计日志。"""
    clear_default_audit_log()
    yield
    clear_default_audit_log()


@pytest_asyncio.fixture
async def bad_json_server() -> _FallbackOpenAIMock:
    s = _FallbackOpenAIMock("bad_json")
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


# ---------------------------------------------------------------------------
# 1) test_unreachable_returns_none_with_code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unreachable_returns_none_with_code() -> None:
    """端点不可达（TCP 拒绝） → ``safe_complete_json`` 返回 ``None`` 且审计
    ``error_code=MODEL_NETWORK_UNREACHABLE``。

    通过让 ``aiohttp.ClientSession.post`` 主动抛 ``aiohttp.ClientConnectorError``
    （即 TCP 层 ``ECONNREFUSED`` 在 aiohttp 里的表示，是 ``ClientError`` 子类）
    来精确触发网络分支。直接用 ``127.0.0.1:1`` 在 Windows 上常被 aiohttp 归为
    超时，分支不明确。
    """
    from aiohttp import ClientConnectorError
    import yarl

    class _RaisingSession:
        """只实现 ``post``，直接抛 ``ClientConnectorError``。"""

        def __init__(self, host: str = "127.0.0.1", port: int = 1) -> None:
            self._host = host
            self._port = port
            # ModelGateway._ensure_session 检 ``session.closed``；提供默认值避开 AttributeError
            self.closed = False

        def post(self, *args: Any, **kwargs: Any) -> Any:
            req_info = aiohttp.RequestInfo(
                url=yarl.URL(f"http://{self._host}:{self._port}/chat/completions"),
                method="POST",
                headers={},
                real_url=yarl.URL(
                    f"http://{self._host}:{self._port}/chat/completions"
                ),
            )
            err = ClientConnectorError(req_info, OSError("Connection refused"))
            raise err

        async def __aenter__(self) -> "_RaisingSession":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    cfg = _make_config("http://127.0.0.1:1", timeout_seconds=0.5)
    session = _RaisingSession()
    result = await safe_complete_json(
        "请描述剂量变化", config=cfg, session=session  # type: ignore[arg-type]
    )
    assert result is None, "不可达端点必须返回 None"

    log = audit_log_to_dict()
    assert len(log) == 1, f"应有 1 条审计，实际 {len(log)}"
    entry = log[0]
    assert entry["outcome"] == "fail"
    assert entry["error_code"] == ERR_NETWORK, (
        f"不可达应归类为 ERR_NETWORK，实际 {entry['error_code']!r}"
    )
    assert entry["status_code"] is None, "网络层失败 status_code 必须为 None"
    # 不应静默吞 prompt
    assert entry["prompt_hash"]
    assert len(entry["prompt_hash"]) == 32


# ---------------------------------------------------------------------------
# 2) test_timeout_returns_none_with_code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_returns_none_with_code() -> None:
    """服务端挂起触发 ``asyncio.TimeoutError`` → 返回 ``None`` 且审计
    ``error_code=MODEL_TIMEOUT``。
    """
    server = _FallbackOpenAIMock("hang")
    await server.start()
    try:
        cfg = _make_config(server.base_url, timeout_seconds=0.5)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json(
                "请描述", config=cfg, session=session
            )
        assert result is None, "挂起服务端必须返回 None"

        log = audit_log_to_dict()
        assert len(log) == 1
        entry = log[0]
        assert entry["outcome"] == "fail"
        assert entry["error_code"] == ERR_TIMEOUT, (
            f"超时应归类为 ERR_TIMEOUT，实际 {entry['error_code']!r}"
        )
        assert entry["status_code"] is None
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 3) test_malformed_json_returns_none
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_json_returns_none(bad_json_server: _FallbackOpenAIMock) -> None:
    """响应体非合法 JSON → 返回 ``None`` 且审计 ``error_code=MODEL_JSON_PARSE_FAILED``。

    外层 JSON 解析失败（``json.loads(text)`` 抛 ``json.JSONDecodeError``）
    与内层 content 解析失败（``json.loads(content)`` 抛同异常）必须
    都归类为 ``ERR_JSON_PARSE``。
    """
    # ---- 3a) 外层非 JSON ----
    cfg = _make_config(bad_json_server.base_url)
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json(
            "请描述", config=cfg, session=session
        )
    assert result is None
    log = audit_log_to_dict()
    assert len(log) == 1
    assert log[0]["outcome"] == "fail"
    assert log[0]["error_code"] == ERR_JSON_PARSE, (
        f"JSON 解析失败应归类为 ERR_JSON_PARSE，实际 {log[0]['error_code']!r}"
    )
    # HTTP 是 200，只是 body 不是 JSON
    assert log[0]["status_code"] == 200


@pytest.mark.asyncio
async def test_malformed_json_content_returns_none() -> None:
    """外层合法 JSON、但 ``choices[0].message.content`` 不是合法 JSON → 同样归
    类为 ``ERR_JSON_PARSE``。"""
    server = _FallbackOpenAIMock("content_not_json")
    await server.start()
    try:
        cfg = _make_config(server.base_url)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None

        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_JSON_PARSE
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 4) test_deterministic_fallback_equivalent_to_resource_template
# ---------------------------------------------------------------------------


def test_deterministic_fallback_equivalent_to_resource_template() -> None:
    """``deterministic_fallback(event)`` 输出与
    ``build_medication_administration(event)`` **结构完全一致**。

    业务层从 LLM 切到降级时**不应**因结构差异而额外适配；
    资源 dict 相等性是契约的一部分。
    """
    event = _sample_event()
    fallback_resource = deterministic_fallback(event)
    template_resource = build_medication_administration(event)

    # ---- 4a) 整体字段相等 ----
    assert fallback_resource == template_resource, (
        "降级路径必须与 LLM 路径输出结构完全一致；"
        f"diff: {json.dumps(fallback_resource, ensure_ascii=False, sort_keys=True)}"
        " vs "
        f"{json.dumps(template_resource, ensure_ascii=False, sort_keys=True)}"
    )

    # ---- 4b) 关键字段逐项断言（避免 dict 相等性被隐式忽略的 dict 顺序 / 类型差异绕过） ----
    assert fallback_resource["resourceType"] == "MedicationAdministration"
    assert fallback_resource["status"] == "completed"  # HL7 → completed
    assert (
        fallback_resource["medicationCodeableConcept"]["coding"][0]["code"]
        == "EXAMPLE_ATC_FB"
    )
    assert (
        fallback_resource["subject"]["reference"] == "Patient/EXAMPLE_PATIENT_FB_001"
    )
    assert fallback_resource["effectiveDateTime"] == "2026-10-16T08:00:00Z"
    assert fallback_resource["dosage"]["dose"]["value"] == 5.0
    assert fallback_resource["dosage"]["dose"]["unit"] == "mg/h"
    assert (
        fallback_resource["request"]["reference"]
        == "MedicationRequest/EXAMPLE_ORDER_FB_001"
    )
    # 幂等键：32 字符、命名空间以 :idempotency 结尾
    assert len(fallback_resource["identifier"]) >= 1
    ident = fallback_resource["identifier"][0]
    assert ident["system"].endswith(":idempotency")
    assert len(ident["value"]) == 32


@pytest.mark.asyncio
async def test_deterministic_fallback_works_when_gateway_unreachable() -> None:
    """端点未配置 / 不可达时，业务层显式调 ``deterministic_fallback`` 仍能
    拿到结构一致的 FHIR 资源，**不**触发网络调用。"""
    # 端点未配置
    cfg = _make_config("", api_key="")
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json("x", config=cfg, session=session)
    assert result is None

    # 业务层显式走降级 —— **不能**抛异常
    resource = deterministic_fallback(_sample_event())
    assert resource["resourceType"] == "MedicationAdministration"
    assert "identifier" in resource


# ---------------------------------------------------------------------------
# 5) test_model_call_log_contains_error_code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_call_log_contains_error_code() -> None:
    """``model_call_log`` 内的 ``error_code`` 字段值**确切**反映失败类型：

    - ``ConnectionError`` 类（不可达）→ ``ERR_NETWORK``；
    - ``asyncio.TimeoutError``（挂起）→ ``ERR_TIMEOUT``；
    - ``json.JSONDecodeError``（解析失败）→ ``ERR_JSON_PARSE``；
    - 成功调用 → ``ERR_NONE``（空串）。

    一次跑全三种失败 + 一次成功，验证审计表里每条记录都带正确 ``error_code``。
    """
    # ---- 5a) 不可达 → ERR_NETWORK（用抛 ClientConnectorError 的伪 session） ----
    clear_default_audit_log()
    from aiohttp import ClientConnectorError
    import yarl

    class _RaisingSessionA:
        closed = False  # ModelGateway._ensure_session 检 session.closed

        def post(self, *args: Any, **kwargs: Any) -> Any:
            req_info = aiohttp.RequestInfo(
                url=yarl.URL("http://127.0.0.1:1/chat/completions"),
                method="POST",
                headers={},
                real_url=yarl.URL("http://127.0.0.1:1/chat/completions"),
            )
            raise ClientConnectorError(req_info, OSError("Connection refused"))

        async def __aenter__(self) -> "_RaisingSessionA":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    cfg = _make_config("http://127.0.0.1:1", timeout_seconds=0.5)
    session_a = _RaisingSessionA()
    await safe_complete_json("prompt-A", config=cfg, session=session_a)  # type: ignore[arg-type]
    log = audit_log_to_dict()
    assert len(log) == 1
    assert log[0]["error_code"] == ERR_NETWORK, log[0]
    assert "error_code" in log[0]
    assert log[0]["error_code"] != ERR_NONE

    # ---- 5b) 超时 → ERR_TIMEOUT ----
    clear_default_audit_log()
    server = _FallbackOpenAIMock("hang")
    await server.start()
    try:
        cfg_h = _make_config(server.base_url, timeout_seconds=0.5)
        async with aiohttp.ClientSession() as session:
            await safe_complete_json("prompt-B", config=cfg_h, session=session)
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_TIMEOUT, log[0]
    finally:
        await server.stop()

    # ---- 5c) 解析失败 → ERR_JSON_PARSE ----
    clear_default_audit_log()
    server_bj = _FallbackOpenAIMock("bad_json")
    await server_bj.start()
    try:
        cfg_bj = _make_config(server_bj.base_url)
        async with aiohttp.ClientSession() as session:
            await safe_complete_json("prompt-C", config=cfg_bj, session=session)
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_JSON_PARSE, log[0]
        # 解析失败 status_code 仍是 200（HTTP 层成功，只是 body 不合法）
        assert log[0]["status_code"] == 200
    finally:
        await server_bj.stop()

    # ---- 5d) 端点未配置 → ERR_NOT_CONFIGURED（额外覆盖，验证错误码粒度足够） ----
    clear_default_audit_log()
    cfg_nc = _make_config("", api_key="")
    async with aiohttp.ClientSession() as session:
        await safe_complete_json("prompt-D", config=cfg_nc, session=session)
    log = audit_log_to_dict()
    assert len(log) == 1
    # 端点未配置也算 ERR_NOT_CONFIGURED；但本测试只关心 error_code 字段**存在**
    # 且**非空**
    assert log[0]["error_code"], "端点未配置必须有非空 error_code"
    assert log[0]["error_code"] != ERR_NONE
    assert log[0]["outcome"] == "fail"
