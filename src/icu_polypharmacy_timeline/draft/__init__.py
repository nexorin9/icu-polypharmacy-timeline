"""草稿（draft）层 —— 出站 FHIR 资源构建 + 幂等键。

当前子包职责：

- ``idempotency`` —— ``compute_idempotency_key(order_id, effective_at, dose_value)``
  算 SHA-256 前 32 字符十六进制串，作为 FHIR
  ``MedicationAdministration.identifier`` 唯一值，避免重复 POST。
  哈希口径与 spec.md 第 2.3 节「去重」条目对齐：``SHA-256(order_id +
  effectiveDateTime + dose_value)``，取前 32 字符。

- ``fhir_resource`` —— ``build_medication_administration(event)`` 按 FHIR R4
  规范构造 ``MedicationAdministration`` 资源（必填 ``status`` /
  ``medicationCodeableConcept`` / ``subject.reference`` / ``effectiveDateTime``
  / ``dosage.dose`` / ``dosage.doseUnit`` / ``request``），并把上面的
  idempotency key 写入 ``identifier`` 字段，便于服务端去重；
  ``to_json(resource)`` 把资源序列化为 ``application/fhir+json`` 字符串。

- ``fhir_validate`` —— ``validate_medication_administration(resource)`` 用
  jsonschema Draft 7 本地子集做结构校验（在 ``outbound/fhir_post.py`` 发
  POST **之前**调用），失败抛 :class:`FHIRValidationError` 含字段路径与
  jsonschema 错误清单；避免把明显错误的请求丢到服务端产生「无意义 4xx」。

后续 ``outbound/fhir_post.py``（T19）会调本子包的 ``build_medication_administration``
生成资源 + ``compute_idempotency_key`` 填 ``identifier``，并先调
``validate_medication_administration()`` 做本地 schema 校验，再走 OAuth2
token 缓存 + POST 出站；本子包不依赖 ``httpx`` / ``fhirclient``，纯内存
构建 + 校验，便于单测。
"""
from icu_polypharmacy_timeline.draft.fhir_resource import (
    ATC_SYSTEM,
    FHIR_MIME_TYPE,
    build_medication_administration,
    to_json,
)
from icu_polypharmacy_timeline.draft.fhir_validate import (
    FHIRValidationError,
    get_schema,
    validate_medication_administration,
)
from icu_polypharmacy_timeline.draft.idempotency import (
    IDEMPOTENCY_KEY_LENGTH,
    compute_idempotency_key,
)

__all__ = [
    "build_medication_administration",
    "to_json",
    "compute_idempotency_key",
    "validate_medication_administration",
    "FHIRValidationError",
    "get_schema",
    "ATC_SYSTEM",
    "FHIR_MIME_TYPE",
    "IDEMPOTENCY_KEY_LENGTH",
]
