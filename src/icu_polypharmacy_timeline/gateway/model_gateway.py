"""OpenAI-compatible 单一 ModelGateway 实现（ai_role=core 配套）。

本模块是项目里 **唯一** 对外调用 LLM 的入口 —— 业务层（``outbound/fhir_post.py``
的草稿润色、未来的报告生成等）只调 ``safe_complete_json`` 与
``deterministic_fallback``，**不**直接接触 aiohttp 客户端或厂商 SDK。

设计目标
--------

1. **OpenAI Chat Completions 单一协议**（plan.md 第 6 节硬约束）：
   ``POST {base_url}/chat/completions``，请求体含
   ``response_format={"type":"json_object"}``；
2. **配置驱动**：``base_url / api_key / model / timeout`` 全部从
   ``config.OpenAIConfig`` 注入，源码零硬编码（生产 / 离线替身用同一份代码）；
3. **失败可降级**：网络异常 / 超时 / 解析失败 / 非 2xx → 返回 ``None``，并
   写 ``model_call_log``；**不**抛异常到业务层（业务层若想抛可显式
   ``raise ModelGatewayUnavailable(...)``）；
4. **业务层契约清晰**：
   - ``complete_json`` 严格返回 ``dict``，**不抛**业务层无关异常；
   - ``safe_complete_json`` 接受业务层 prompt，**总是**返回 ``(dict | None)``；
   - ``deterministic_fallback`` 完全离线，规则化模板填充，**不**调用任何
     外部网络；
5. **审计与可观测**：每次调用落 ``prompt_hash / response_hash / latency_ms /
   status_code / error_code``；模块内置内存级 ``model_call_log`` 便于测试断言。

为什么是 OpenAI-compatible 而非 Anthropic-compatible
---------------------------------------------------

- spec.md 第 7 行「ai_role：core（硬约束），OpenAI-compatible ModelGateway」；
- 院内常见自建 LLM 网关均提供 OpenAI Chat Completions 兼容端点；
- Anthropic 与 OpenAI 协议语义差别大，**硬塞两个**会引入更多配置面与
  兼容测试，与本轮 ``MIN_TASKS`` 预算不匹配。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from icu_polypharmacy_timeline.log import get_logger
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

import aiohttp

from icu_polypharmacy_timeline.config import OpenAIConfig, get_config


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# Chat Completions 端点路径（OpenAI 协议固定）
_CHAT_COMPLETIONS_PATH: str = "/chat/completions"

# 错误码（与 outbound/fhir_post.py 的 error_code 风格保持一致，便于统一告警）
ERR_NONE: str = ""  # 成功
ERR_TIMEOUT: str = "MODEL_TIMEOUT"
ERR_NETWORK: str = "MODEL_NETWORK_UNREACHABLE"
ERR_HTTP_NON2XX: str = "MODEL_HTTP_NON_2XX"
ERR_JSON_PARSE: str = "MODEL_JSON_PARSE_FAILED"
ERR_INVALID_RESPONSE: str = "MODEL_INVALID_RESPONSE_SHAPE"
ERR_NOT_CONFIGURED: str = "MODEL_NOT_CONFIGURED"
ERR_SCHEMA_VALIDATION: str = "MODEL_SCHEMA_VALIDATION_FAILED"

# 成功 / 失败分隔
_OUTCOME_OK: str = "ok"
_OUTCOME_FAIL: str = "fail"


# ---------------------------------------------------------------------------
# 异常类（业务层主动 raise 用；complete_json / safe_complete_json 不抛）
# ---------------------------------------------------------------------------


class ModelGatewayUnavailable(RuntimeError):
    """ModelGateway 不可用 —— 网络 / 超时 / 解析失败 / 端点未配置。

    业务层在「想强制 raise 而非 silent return None」的场景下用；
    默认入口 ``safe_complete_json`` **不**抛。
    """


# ---------------------------------------------------------------------------
# 审计日志数据结构
# ---------------------------------------------------------------------------


@dataclass
class ModelCallLog:
    """一次 LLM 调用的完整元信息（用于等保审计 / 调试 / 失败定位）。

    字段
    ----
    prompt_hash : str
        SHA-256(prompt)[:32]
    response_hash : str
        SHA-256(response_text)[:32]；失败时为 ``""``
    latency_ms : int
        从发起 POST 到拿到最终响应的整毫秒数
    status_code : int | None
        HTTP 状态码；网络层失败时为 ``None``
    error_code : str
        见本模块顶部 ``ERR_*`` 常量；成功时为 ``ERR_NONE``（空串）
    model : str
        实际请求的模型名（与 ``OpenAIConfig.model`` 一致）
    base_url : str
        实际请求的 base URL（脱敏后写到日志）
    prompt_chars : int
        提示文本字符数（不存原文，避免大 prompt 占审计表）
    response_chars : int
        响应文本字符数
    outcome : str
        ``ok`` 或 ``fail``
    at : str
        ISO 8601 UTC 时间戳
    """

    prompt_hash: str
    response_hash: str
    latency_ms: int
    status_code: Optional[int]
    error_code: str
    model: str
    base_url: str
    prompt_chars: int
    response_chars: int
    outcome: str
    at: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# 进程内审计日志（测试可断言；生产可重定向到 SQLite / 文件）
# ---------------------------------------------------------------------------


_audit_log: List[ModelCallLog] = []


def get_default_audit_log() -> List[ModelCallLog]:
    """返回进程级 ``model_call_log`` 引用（**不复制**，便于测试清空）。"""
    return _audit_log


def clear_default_audit_log() -> None:
    """清空进程级审计日志（仅测试 / 重置用）。"""
    _audit_log.clear()


def audit_log_to_dict() -> List[Dict[str, Any]]:
    """把审计日志转成 ``[dict, ...]``，便于 JSON 序列化。"""
    return [entry.to_dict() for entry in _audit_log]


# ---------------------------------------------------------------------------
# 业务层契约：safe_complete_json / deterministic_fallback
# ---------------------------------------------------------------------------


async def safe_complete_json(
    prompt: str,
    schema: Optional[Dict[str, Any]] = None,
    *,
    config: Optional[OpenAIConfig] = None,
    session: Optional[aiohttp.ClientSession] = None,
) -> Optional[Dict[str, Any]]:
    """业务层主调入口 —— 任何情况下都返回 ``(dict | None)``，不抛异常。

    参数
    ----
    prompt : str
        业务层提示词（不必带 JSON 指令；本函数自动加 ``response_format``）
    schema : dict | None
        可选的 JSON schema；当前实现仅在内部做「顶层键存在性」轻校验
        （不引入 jsonschema 依赖以减小失败面）；失败时仍返回 ``None``
    config : OpenAIConfig | None
        注入自定义配置（默认 ``get_config().openai``）
    session : aiohttp.ClientSession | None
        注入测试用 ClientSession；不传则函数内自建自关

    返回
    ----
    dict | None
        成功 + 解析成功 + 顶层键校验通过 → dict；其余情况 → ``None``。
        失败原因已写入 ``model_call_log``。
    """
    cfg = config or get_config().openai
    gateway = ModelGateway(cfg, session=session)
    try:
        return await gateway.complete_json(prompt, schema)
    except ModelGatewayUnavailable:
        # 业务层不要求 raise；按 None 处理
        return None
    except asyncio.TimeoutError:
        # 极端情况下 complete_json 内部未捕获到（极少见）—— 防御性兜底
        logger.warning("safe_complete_json: asyncio.TimeoutError leaked from gateway")
        return None
    except ConnectionError as exc:
        # 同上：底层 socket 层 ConnectionError（极少见）—— 防御性兜底
        logger.warning("safe_complete_json: ConnectionError leaked from gateway: %s", exc)
        return None
    except json.JSONDecodeError as exc:
        # 同上：content JSON 解析失败（极少见）—— 防御性兜底
        logger.warning("safe_complete_json: JSONDecodeError leaked from gateway: %s", exc)
        return None
    except Exception as exc:  # pragma: no cover - 兜底
        logger.warning("safe_complete_json: unexpected error: %s", exc)
        return None


def deterministic_fallback(event: Dict[str, Any]) -> Dict[str, Any]:
    """完全离线的 FHIR 草稿构造 —— 模型不可达时业务层显式调用。

    设计原则
    --------
    1. **零网络**：只读入参 ``event`` 字典，纯本地模板填充；
    2. **复用 ``build_medication_administration``**：保证 LLM 路径与降级路径
       输出的 FHIR 资源 **结构完全一致**，业务层无须分支判断；
    3. **必填键缺失时抛 ``ValueError``**：业务层在调用前应做最浅校验（参考
       ``fhir_resource.build_medication_administration`` 的必填列表）。

    参数
    ----
    event : dict
        与 ``fhir_resource.build_medication_administration`` 入参同 schema

    返回
    ----
    dict
        FHIR R4 ``MedicationAdministration`` 资源（dict 形态）

    抛出
    ----
    ValueError
        必填键缺失时由 ``build_medication_administration`` 抛出
    """
    # 局部 import：避免本模块顶层 import 引发循环依赖
    from icu_polypharmacy_timeline.draft.fhir_resource import (
        build_medication_administration,
    )

    return build_medication_administration(event)


# ---------------------------------------------------------------------------
# ModelGateway 主体
# ---------------------------------------------------------------------------


class ModelGateway:
    """OpenAI-compatible 单一 ``ModelGateway``（硬约束）。

    业务层用 ``safe_complete_json`` 即可，**不**必直接 new 本类；
    注入自定义 ``OpenAIConfig`` / ``aiohttp.ClientSession`` 用于测试。

    使用示例（生产）::

        result = await safe_complete_json(prompt, schema)
        if result is None:
            resource = deterministic_fallback(event)
        else:
            resource = enrich_with_llm(result, event)

    使用示例（测试，注入本地 aiohttp mock server）::

        async with aiohttp.ClientSession() as session:
            cfg = OpenAIConfig(base_url="http://127.0.0.1:8123",
                               api_key="test",
                               model="gpt-4o-mini",
                               timeout_seconds=5.0)
            result = await safe_complete_json("...", config=cfg, session=session)
    """

    def __init__(
        self,
        config: Optional[OpenAIConfig] = None,
        *,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        self._config = config or get_config().openai
        self._owned_session = session is None
        self._session = session  # type: ignore[assignment]

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------

    async def complete_json(
        self,
        prompt: str,
        schema: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """强 JSON 模式调用；任何失败返回 ``None`` + 写审计日志。

        参数
        ----
        prompt : str
            业务层提示词
        schema : dict | None
            可选的 JSON schema；本实现做「顶层键存在性」轻校验

        返回
        ----
        dict | None
            成功且可解析且键齐 → ``dict``；否则 ``None``
        """
        start = time.monotonic()
        prompt_hash = _sha256_short(prompt)
        prompt_chars = len(prompt)

        # ---- 1) 端点未配置 → 立即落审计 + 返回 None ----
        if not self._config.base_url or not self._config.api_key:
            self._record(
                prompt_hash=prompt_hash,
                response_hash="",
                latency_ms=_elapsed_ms(start),
                status_code=None,
                error_code=ERR_NOT_CONFIGURED,
                prompt_chars=prompt_chars,
                response_chars=0,
                outcome=_OUTCOME_FAIL,
            )
            logger.info(
                "ModelGateway: OPENAI_BASE_URL/OPENAI_API_KEY 未配置；走 deterministic fallback"
            )
            return None

        # ---- 2) 拼请求体 + 调端点 ----
        url = self._config.base_url.rstrip("/") + _CHAT_COMPLETIONS_PATH
        payload: Dict[str, Any] = {
            "model": self._config.model,
            "messages": [
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.0,
        }
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
        }

        session = await self._ensure_session()
        try:
            timeout = aiohttp.ClientTimeout(total=self._config.timeout_seconds)
            async with session.post(
                url, json=payload, headers=headers, timeout=timeout
            ) as resp:
                status = resp.status
                text = await resp.text()
        except asyncio.TimeoutError:
            self._record(
                prompt_hash=prompt_hash,
                response_hash="",
                latency_ms=_elapsed_ms(start),
                status_code=None,
                error_code=ERR_TIMEOUT,
                prompt_chars=prompt_chars,
                response_chars=0,
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: timeout after %.1fs", self._config.timeout_seconds)
            return None
        except aiohttp.ClientError as exc:
            self._record(
                prompt_hash=prompt_hash,
                response_hash="",
                latency_ms=_elapsed_ms(start),
                status_code=None,
                error_code=ERR_NETWORK,
                prompt_chars=prompt_chars,
                response_chars=0,
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: network error: %s", exc)
            return None

        # ---- 3) 非 2xx → 审计 + 返回 None ----
        if not (200 <= status < 300):
            self._record(
                prompt_hash=prompt_hash,
                response_hash=_sha256_short(text),
                latency_ms=_elapsed_ms(start),
                status_code=status,
                error_code=ERR_HTTP_NON2XX,
                prompt_chars=prompt_chars,
                response_chars=len(text),
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: HTTP %d, body[:200]=%s", status, text[:200])
            return None

        # ---- 4) 解析 JSON ----
        try:
            outer = json.loads(text)
        except json.JSONDecodeError as exc:
            self._record(
                prompt_hash=prompt_hash,
                response_hash=_sha256_short(text),
                latency_ms=_elapsed_ms(start),
                status_code=status,
                error_code=ERR_JSON_PARSE,
                prompt_chars=prompt_chars,
                response_chars=len(text),
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: JSON parse failed: %s", exc)
            return None

        # ---- 5) 提取 ``choices[0].message.content`` ----
        try:
            content = outer["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            self._record(
                prompt_hash=prompt_hash,
                response_hash=_sha256_short(text),
                latency_ms=_elapsed_ms(start),
                status_code=status,
                error_code=ERR_INVALID_RESPONSE,
                prompt_chars=prompt_chars,
                response_chars=len(text),
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: invalid response shape: %s", exc)
            return None

        if not isinstance(content, str):
            self._record(
                prompt_hash=prompt_hash,
                response_hash=_sha256_short(text),
                latency_ms=_elapsed_ms(start),
                status_code=status,
                error_code=ERR_INVALID_RESPONSE,
                prompt_chars=prompt_chars,
                response_chars=len(text),
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: content is not str, got %s", type(content).__name__)
            return None

        # ---- 6) 解析 content JSON ----
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            self._record(
                prompt_hash=prompt_hash,
                response_hash=_sha256_short(text),
                latency_ms=_elapsed_ms(start),
                status_code=status,
                error_code=ERR_JSON_PARSE,
                prompt_chars=prompt_chars,
                response_chars=len(text),
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: content JSON parse failed: %s", exc)
            return None

        if not isinstance(data, dict):
            self._record(
                prompt_hash=prompt_hash,
                response_hash=_sha256_short(text),
                latency_ms=_elapsed_ms(start),
                status_code=status,
                error_code=ERR_INVALID_RESPONSE,
                prompt_chars=prompt_chars,
                response_chars=len(text),
                outcome=_OUTCOME_FAIL,
            )
            logger.warning("ModelGateway: parsed content is not dict, got %s", type(data).__name__)
            return None

        # ---- 7) 顶层键校验（轻量） ----
        if schema is not None and isinstance(schema, dict):
            required_top = schema.get("required") or []
            if isinstance(required_top, list):
                missing = [k for k in required_top if k not in data]
                if missing:
                    self._record(
                        prompt_hash=prompt_hash,
                        response_hash=_sha256_short(text),
                        latency_ms=_elapsed_ms(start),
                        status_code=status,
                        error_code=ERR_SCHEMA_VALIDATION,
                        prompt_chars=prompt_chars,
                        response_chars=len(text),
                        outcome=_OUTCOME_FAIL,
                    )
                    logger.warning(
                        "ModelGateway: schema top-level keys missing: %s", missing
                    )
                    return None

        # ---- 8) 成功 → 审计 ----
        self._record(
            prompt_hash=prompt_hash,
            response_hash=_sha256_short(content),
            latency_ms=_elapsed_ms(start),
            status_code=status,
            error_code=ERR_NONE,
            prompt_chars=prompt_chars,
            response_chars=len(text),
            outcome=_OUTCOME_OK,
        )
        return data

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def aclose(self) -> None:
        """关闭自有 session（仅当 ``__init__`` 未注入 session 时）。"""
        if self._owned_session and self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def _record(
        self,
        *,
        prompt_hash: str,
        response_hash: str,
        latency_ms: int,
        status_code: Optional[int],
        error_code: str,
        prompt_chars: int,
        response_chars: int,
        outcome: str,
    ) -> None:
        from datetime import datetime, timezone

        entry = ModelCallLog(
            prompt_hash=prompt_hash,
            response_hash=response_hash,
            latency_ms=latency_ms,
            status_code=status_code,
            error_code=error_code,
            model=self._config.model,
            base_url=_redact_base_url(self._config.base_url),
            prompt_chars=prompt_chars,
            response_chars=response_chars,
            outcome=outcome,
            at=datetime.now(timezone.utc).isoformat(),
        )
        _audit_log.append(entry)
        logger.debug("model_call_log: %s", entry.to_dict())


# ---------------------------------------------------------------------------
# 模块级辅助
# ---------------------------------------------------------------------------


def _sha256_short(payload: str) -> str:
    """SHA-256 截前 32 字符（与 ``idempotency_key`` 长度对齐）。"""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _redact_base_url(base_url: str) -> str:
    """保留 scheme + host + 端口，路径里如有 key/query 截断（仅防御性）。"""
    if not base_url:
        return ""
    # 不做复杂解析；只截断 ``?`` 之后，避免日志里出现 ``?key=xxx``
    return base_url.split("?", 1)[0]


__all__ = [
    "ModelGateway",
    "ModelGatewayUnavailable",
    "ModelCallLog",
    "safe_complete_json",
    "deterministic_fallback",
    "get_default_audit_log",
    "clear_default_audit_log",
    "audit_log_to_dict",
    # 错误码常量（供测试 / 业务层引用）
    "ERR_NONE",
    "ERR_TIMEOUT",
    "ERR_NETWORK",
    "ERR_HTTP_NON2XX",
    "ERR_JSON_PARSE",
    "ERR_INVALID_RESPONSE",
    "ERR_NOT_CONFIGURED",
    "ERR_SCHEMA_VALIDATION",
]
