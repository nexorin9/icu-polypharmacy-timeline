"""LLM 统一出口 —— OpenAI-compatible 单一协议 ``ModelGateway``（硬约束）。

本子包只承担 **模型调用** 一件事：把上游业务层送来的「prompt + JSON schema」
POST 给 OpenAI-compatible 端点（``/chat/completions``），强制
``response_format={"type":"json_object"}`` 让模型输出可被 ``json.loads()``，
并对超时 / 解析失败 / 非 2xx **统一返回 ``None``**，由业务层走 spec 约定的
**确定性方案**（基于规则的草稿）。**禁止**静默把异常吞掉再继续推进业务状态。

设计原则
--------

1. **OpenAI-compatible 单一协议**：本项目只与 OpenAI Chat Completions 兼容
   端点对接；Anthropic-compatible 协议不在本轮实现范围；
2. **凭据零硬编码**：`base_url / api_key / model / timeout` 全部由
   ``config.OpenAIConfig`` 从环境变量读入，源码零字面量；
3. **失败可审计**：每次调用（无论成败）落 ``model_call_log``，含
   ``prompt_hash / response_hash / latency_ms / status_code / error_code``；
4. **业务层契约**：
   - ``complete_json(prompt, schema) -> dict`` — 强类型契约，**不抛**网络 /
     解析异常，由 ``ModelGatewayUnavailable`` 包成 ``None``；
   - ``safe_complete_json(...) -> (dict | None)`` — 业务层主调入口；
   - ``deterministic_fallback(event) -> dict`` — 规则化 FHIR 草稿，**完全离线**，
     模型不可达时由业务层显式调用，**不**走模型路径。
"""

from icu_polypharmacy_timeline.gateway.model_gateway import (
    ModelGateway,
    ModelGatewayUnavailable,
    audit_log_to_dict,
    deterministic_fallback,
    get_default_audit_log,
    safe_complete_json,
)

__all__ = [
    "ModelGateway",
    "ModelGatewayUnavailable",
    "safe_complete_json",
    "deterministic_fallback",
    "audit_log_to_dict",
    "get_default_audit_log",
]
