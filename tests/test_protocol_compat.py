"""``tests/test_protocol_compat.py`` —— ModelGateway 与 OpenAI Chat Completions
协议兼容性测试（Task 13 第二段）。

本测试是 **协议级** 验收：不关心具体业务返回，只校验

1. **请求体形态**：``POST {base_url}/chat/completions`` 必含
   ``model / messages[0].role=user / messages[0].content=prompt / response_format={type:json_object}``；
2. **请求头形态**：``Authorization: Bearer <api_key>`` + ``Content-Type: application/json``；
3. **响应解析形态**：服务端返回 ``{choices:[{message:{content: "<json string>"}}]}``
   → ``safe_complete_json`` 解析出 ``dict``；
4. **路径与协议无关性**：本测试不与仓库里其他 mock（HL7 MLLP、FHIR JWT 等）共享
   任何协议细节，**只**校验 OpenAI Chat Completions。

为什么单开一个文件
==================

- 协议兼容性失败（请求体漏字段 / 解析点写错）属于 **业务层不可见** 的 bug：业务
  层只看到 ``None``，不会精确报错位置。本文件做 **白盒断言**：把
  ``request.json()`` 全文读出来逐字段校验；
- 协议层是 **接入新模型厂商** 的唯一接触面 —— 后切换厂商 / 自建 LLM 网关时
  跑本文件即可定位。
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
    audit_log_to_dict,
    clear_default_audit_log,
    safe_complete_json,
)


# ---------------------------------------------------------------------------
# 测试基础设施：本地 OpenAI Chat Completions mock（与 test_model_gateway.py 复用 _LocalOpenAIMock）
# ---------------------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getgetsockname()[1] if False else s.getsockname()[1]  # noqa
    s.close()
    return port


class _ProtocolMock:
    """严格模拟 OpenAI Chat Completions 端点。

    - 记录每次请求 ``body / headers / path / method``，供白盒断言；
    - 行为由 ``scenario`` 控制：
        * ``"ok"``：200 + 合法 OpenAI Chat Completions 形态；
        * ``"missing_choices"``：200 + 合法 JSON 但缺 ``choices``；
        * ``"content_wrong_type"``：200 + ``content`` 是非字符串；
        * ``"content_not_json"``：200 + ``content`` 是字符串但不是合法 JSON；
        * ``"content_is_array"``：200 + ``content`` 是合法 JSON 但解析后是 ``list``；
        * ``"non2xx_500"``：500 + 错误体；
        * ``"non2xx_429"``：429 + 错误体（节流语义）；
        * ``"hang"``：永远不响应（用于触发 timeout）。
    """

    def __init__(self, scenario: str = "ok") -> None:
        self.scenario = scenario
        self.requests: List[Dict[str, Any]] = []
        self._runner: Optional[aiohttp.web.AppRunner] = None
        self._site: Optional[aiohttp.web.TCPSite] = None
        self.base_url: str = ""

    async def start(self) -> None:
        from aiohttp import web

        app = web.Application()
        # OpenAI 协议固定路径
        app.router.add_post("/chat/completions", self._handle_post)
        # 显式拒绝其他路径 —— 防止 base_url 配置错时静默走通
        app.router.add_route("*", "/{tail:.*}", self._handle_other)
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

        body_text = await request.text()
        try:
            body_json = json.loads(body_text) if body_text else {}
        except json.JSONDecodeError:
            body_json = None
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "headers": dict(request.headers),
                "body_text": body_text,
                "body_json": body_json,
            }
        )

        if self.scenario == "hang":
            await asyncio.Event().wait()
            return web.Response()  # unreachable

        if self.scenario == "non2xx_500":
            return web.json_response(
                {"error": {"message": "internal_error", "type": "server_error"}},
                status=500,
            )

        if self.scenario == "non2xx_429":
            return web.json_response(
                {"error": {"message": "rate_limited", "type": "rate_limit_error"}},
                status=429,
            )

        if self.scenario == "missing_choices":
            return web.json_response(
                {
                    "id": "cmpl-bad",
                    "object": "chat.completion",
                    "model": "gpt-4o-mini",
                },
                status=200,
            )

        if self.scenario == "content_wrong_type":
            return web.json_response(
                {
                    "id": "cmpl-c1",
                    "object": "chat.completion",
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": 12345}}
                    ],
                },
                status=200,
            )

        if self.scenario == "content_not_json":
            return web.json_response(
                {
                    "id": "cmpl-c2",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "not a json"},
                        }
                    ],
                },
                status=200,
            )

        if self.scenario == "content_is_array":
            return web.json_response(
                {
                    "id": "cmpl-c3",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "[]"},
                        }
                    ],
                },
                status=200,
            )

        # default: ok —— 标准 OpenAI 形态
        return web.json_response(
            {
                "id": "cmpl-protocol-ok",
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
                                    "summary": "协议校验通过",
                                    "action": "ok",
                                    "confidence": 1.0,
                                },
                                ensure_ascii=False,
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 9,
                    "total_tokens": 21,
                },
            },
            status=200,
        )

    async def _handle_other(self, request):
        from aiohttp import web

        # 任何打到 mock 但不是 /chat/completions 的请求都应被 ModelGateway 拒绝；
        # 但作为 mock 自身，我们要返回 404 让测试能看到「走到了奇怪路径」。
        # 同时记到 self.requests，供白盒断言「打到了哪条路径」。
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "headers": dict(request.headers),
                "body_text": "",
                "body_json": None,
            }
        )
        return web.json_response(
            {"error": "not_found", "path": request.path},
            status=404,
        )


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_audit_log():
    clear_default_audit_log()
    yield
    clear_default_audit_log()


@pytest_asyncio.fixture
async def ok_server() -> _ProtocolMock:
    s = _ProtocolMock("ok")
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


def _make_config(server: _ProtocolMock, **overrides: Any) -> OpenAIConfig:
    base = dict(
        base_url=server.base_url,
        api_key="protocol-test-key",
        model="gpt-4o-mini",
        timeout_seconds=3.0,
    )
    base.update(overrides)
    return OpenAIConfig(**base)


# ---------------------------------------------------------------------------
# 测试 1：请求体协议形态（白盒）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_body_matches_openai_chat_completions(
    ok_server: _ProtocolMock,
) -> None:
    """POST /chat/completions 请求体必须严格符合 OpenAI 协议：

    - 顶层 ``model / messages / response_format / temperature``；
    - ``messages[0]`` 是 ``{"role": "user", "content": <prompt>}``；
    - ``response_format == {"type": "json_object"}``；
    - 路径恰好是 ``/chat/completions``。
    """
    cfg = _make_config(ok_server)
    prompt = "把以下给药事件润色为 FHIR 草稿"

    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json(prompt, config=cfg, session=session)

    assert result is not None, "协议层应解析成功"
    assert result["summary"] == "协议校验通过"

    # ---- 协议层白盒断言 ----
    assert len(ok_server.requests) == 1, "应恰好 1 次 POST"
    req = ok_server.requests[0]

    # (a) HTTP 方法 + 路径
    assert req["method"] == "POST", f"必须是 POST，实际 {req['method']}"
    assert req["path"] == "/chat/completions", (
        f"必须打到 /chat/completions，实际 {req['path']}"
    )

    # (b) 解析后的 JSON 必含关键键
    body = req["body_json"]
    assert isinstance(body, dict), f"请求体必须为 JSON object，实际 {type(body).__name__}"
    assert set(body.keys()) >= {"model", "messages", "response_format"}, (
        f"请求体缺关键键：{set(body.keys())}"
    )

    # (c) model 与 OpenAIConfig.model 一致
    assert body["model"] == "gpt-4o-mini", f"model 字段错：{body['model']}"

    # (d) messages 结构：[{role: user, content: <prompt>}]
    assert isinstance(body["messages"], list)
    assert len(body["messages"]) == 1
    msg0 = body["messages"][0]
    assert msg0["role"] == "user"
    assert msg0["content"] == prompt, (
        f"messages[0].content 必须**原样**传业务层 prompt；"
        f"实际={msg0['content']!r} 期望={prompt!r}"
    )

    # (e) response_format 固定为 json_object
    assert body["response_format"] == {"type": "json_object"}, (
        f"response_format 必须 == {{type:json_object}}，实际 {body['response_format']}"
    )

    # (f) temperature 固定 0.0（决定性）
    assert body.get("temperature") == 0.0, (
        f"temperature 应固定为 0.0 保持决定性；实际 {body.get('temperature')}"
    )


# ---------------------------------------------------------------------------
# 测试 2：请求头协议形态
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_headers_match_openai_protocol(
    ok_server: _ProtocolMock,
) -> None:
    """必含 ``Authorization: Bearer <api_key>`` + ``Content-Type: application/json``。"""
    cfg = _make_config(ok_server)
    async with aiohttp.ClientSession() as session:
        await safe_complete_json("ping", config=cfg, session=session)

    req = ok_server.requests[0]
    headers = {k.lower(): v for k, v in req["headers"].items()}

    # (a) Authorization
    assert "authorization" in headers, f"缺 Authorization 头：{headers}"
    assert headers["authorization"] == "Bearer protocol-test-key", (
        f"Authorization 头形态错：{headers['authorization']}"
    )

    # (b) Content-Type
    ct = headers.get("content-type", "")
    assert "application/json" in ct, f"Content-Type 应含 application/json；实际 {ct!r}"


# ---------------------------------------------------------------------------
# 测试 3：响应解析形态（白盒）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_response_parsed_via_choices_message_content(
    ok_server: _ProtocolMock,
) -> None:
    """服务端返回的 OpenAI 形态响应必须被解析为业务 dict：

    - ``choices[0].message.content`` 是 JSON 字符串；
    - 解析后是 ``dict``；
    - 业务层拿到 ``dict``，**不**再二次解析。
    """
    cfg = _make_config(ok_server)
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json("anything", config=cfg, session=session)

    # 业务层契约：直接返回 dict
    assert isinstance(result, dict)
    assert result["summary"] == "协议校验通过"
    assert result["action"] == "ok"
    assert result["confidence"] == 1.0

    # 审计：成功 + HTTP 200
    log = audit_log_to_dict()
    assert len(log) == 1
    assert log[0]["status_code"] == 200
    assert log[0]["outcome"] == "ok"
    assert log[0]["error_code"] == ""


# ---------------------------------------------------------------------------
# 测试 4：响应解析错误形态（4 个 malformed 子场景）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,expected_error_code",
    [
        ("missing_choices", ERR_INVALID_RESPONSE),
        ("content_wrong_type", ERR_INVALID_RESPONSE),
        ("content_not_json", ERR_JSON_PARSE),
        ("content_is_array", ERR_INVALID_RESPONSE),
    ],
)
async def test_response_malformed_returns_none_and_correct_error_code(
    scenario: str, expected_error_code: str
) -> None:
    """4 种响应形态错误必须返回 ``None`` 并写入对应 ``error_code``。"""
    server = _ProtocolMock(scenario)
    await server.start()
    try:
        cfg = _make_config(server)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None, f"scenario={scenario} 应返回 None"
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == expected_error_code, (
            f"scenario={scenario} 期望 error_code={expected_error_code}，"
            f"实际 {log[0]['error_code']}"
        )
        # 注意：所有 4 个子场景 HTTP 都是 200（协议层错误，非传输层）
        assert log[0]["status_code"] == 200
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 测试 5：非 2xx HTTP 状态码（500 / 429）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario,http_status", [("non2xx_500", 500), ("non2xx_429", 429)])
async def test_non2xx_returns_none(scenario: str, http_status: int) -> None:
    """非 2xx 状态码必须返回 ``None`` 且 ``error_code=MODEL_HTTP_NON_2XX``。"""
    server = _ProtocolMock(scenario)
    await server.start()
    try:
        cfg = _make_config(server)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_HTTP_NON2XX
        assert log[0]["status_code"] == http_status
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 测试 6：超时
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_returns_none_with_correct_error_code() -> None:
    """服务端挂起 → ``safe_complete_json`` 返回 ``None`` + ``MODEL_TIMEOUT``。"""
    server = _ProtocolMock("hang")
    await server.start()
    try:
        cfg = _make_config(server, timeout_seconds=0.5)
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_TIMEOUT
        assert log[0]["status_code"] is None
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# 测试 7：schema 顶层键缺失（HTTP 200 但 content 缺业务键）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schema_top_level_keys_validation(ok_server: _ProtocolMock) -> None:
    """HTTP 200 + content 解析成功 + 顶层缺业务键 → ``None`` + ``MODEL_SCHEMA_VALIDATION``。"""
    cfg = _make_config(ok_server)
    schema = {
        "type": "object",
        "required": ["summary", "action", "missing_business_key"],
    }
    async with aiohttp.ClientSession() as session:
        result = await safe_complete_json(
            "x", schema=schema, config=cfg, session=session
        )
    assert result is None
    log = audit_log_to_dict()
    assert len(log) == 1
    assert log[0]["error_code"] == ERR_SCHEMA_VALIDATION
    # HTTP 是 200，只是 JSON 顶层缺键
    assert log[0]["status_code"] == 200


# ---------------------------------------------------------------------------
# 测试 8：未配置端点（base_url / api_key 空）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unconfigured_returns_none_immediately() -> None:
    """``base_url`` / ``api_key`` 任一为空 → 立即返回 ``None`` + ``MODEL_NOT_CONFIGURED``，无网络调用。"""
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


# ---------------------------------------------------------------------------
# 测试 9：路径无关性 —— 打到 /chat/completions 之外的路径会被 ModelGateway 拒收
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrong_path_treated_as_non2xx() -> None:
    """若 base_url 配置错带上了 ``/v1/``（或其它额外前缀），
    ModelGateway 拼上 ``/chat/completions`` 实际会打到 ``/v1/chat/completions``
    —— 本 mock 仅在 ``/chat/completions`` 注册了 200 handler，其它路径走
    兜底 404 → 协议层视为非 2xx → ``None`` + ``MODEL_HTTP_NON_2XX``。
    """
    server = _ProtocolMock("ok")
    await server.start()
    try:
        # base_url 故意带 /v1/ 前缀，让 ModelGateway 拼出 /v1/chat/completions
        # mock 端未注册该路径 → 404 → 非 2xx
        cfg = OpenAIConfig(
            base_url=server.base_url + "/v1",
            api_key="x",
            model="gpt-4o-mini",
            timeout_seconds=2.0,
        )
        async with aiohttp.ClientSession() as session:
            result = await safe_complete_json("x", config=cfg, session=session)
        # mock 在 /v1/chat/completions 上是 404 兜底，ModelGateway 视为非 2xx
        assert result is None
        log = audit_log_to_dict()
        assert len(log) == 1
        assert log[0]["error_code"] == ERR_HTTP_NON2XX
        # 实际打到了错误的路径（白盒证据：mock 端记到了 /v1/chat/completions）
        assert any(r["path"] == "/v1/chat/completions" for r in server.requests), (
            f"应打到 /v1/chat/completions，实际 {server.requests}"
        )
    finally:
        await server.stop()
