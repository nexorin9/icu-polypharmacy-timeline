"""FHIR R4 出站包 —— OAuth2 client-credentials + MedicationAdministration POST。

**职责**

1. ``token_cache.TokenCache``：用 ``asyncio.Lock`` 串行化 OAuth2
   client-credentials 刷新，token 在 ``expires_at - token_refresh_skew_seconds``
   提前刷新，避免请求过程中过期。
2. ``fhir_post.post_medication_administration``：发送 FHIR R4 资源到
   ``{base_url}/MedicationAdministration``（Content-Type: application/fhir+json）；
   **2xx** 走 ``db.mark_confirmed``；**非 2xx / 超时** 走 ``db.mark_failed``，
   不静默重试、保留原始 payload + HTTP 状态码 + error_code。
3. 幂等键短路：发送前先查 ``confirmed_event.idempotency_key``，命中直接返回旧
   ``fhir_resource_id``，避免重复 POST（与 ``db.confirmed_event.idempotency_key``
   的唯一约束保持一致）。

**凭据零硬编码**：所有凭据从 ``config.FHIRConfig``（环境变量）读取。
**与 GitHub 灵感库关系**：本模块实现了 spec.md 第 2.4 节「出站回写」与
``scripts/ci_post_fhir.sh`` 描述的 OAuth2 + POST 主路径。**禁止**在任何文档
或注释中出现源仓库名；仅以方法/技术（如「OAuth2 client-credentials」「FHIR
R4 MedicationAdministration」）描述。
"""
from __future__ import annotations

from icu_polypharmacy_timeline.outbound.fhir_post import (
    ERROR_FHIR_4XX,
    ERROR_FHIR_5XX,
    ERROR_FHIR_AUTH_FAILED,
    ERROR_FHIR_TIMEOUT,
    ERROR_FHIR_VALIDATION_FAILED,
    FHIRPostError,
    confirm_event,
    fail_event,
    post_medication_administration,
)
from icu_polypharmacy_timeline.outbound.token_cache import (
    DEFAULT_OAUTH_GRANT_TYPE,
    DEFAULT_OAUTH_SCOPE,
    OAuth2TokenError,
    TokenCache,
)

__all__ = [
    "TokenCache",
    "OAuth2TokenError",
    "DEFAULT_OAUTH_GRANT_TYPE",
    "DEFAULT_OAUTH_SCOPE",
    "post_medication_administration",
    "confirm_event",
    "fail_event",
    "FHIRPostError",
    "ERROR_FHIR_4XX",
    "ERROR_FHIR_5XX",
    "ERROR_FHIR_AUTH_FAILED",
    "ERROR_FHIR_TIMEOUT",
    "ERROR_FHIR_VALIDATION_FAILED",
]
