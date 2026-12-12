"""FHIR R4 ``MedicationAdministration`` 资源构建。

**核心职责**

把 ``merge/align.py`` 产出的 ``merged_event`` 行（``dict`` 形态，schema 与
``PERSIST_COLUMNS`` 对齐）按 **FHIR R4** 规范构造
``MedicationAdministration`` 资源，写入
``outbound/fhir_post.py`` 即将 POST 出站（spec.md 第 2.3 节）。

**必填字段**（FHIR R4 ``MedicationAdministration`` 卡控）：

1. ``resourceType`` —— 固定为 ``"MedicationAdministration"``；
2. ``status`` —— 给药执行状态；本项目从 ``event["source_type"]`` 映射：
   HL7 → ``"completed"``（实时给药回报），HIS → ``"in-progress"``（医嘱计划）；
3. ``medicationCodeableConcept.coding[0]`` —— ATC 编码
   （``system="http://www.whocc.no/atc"``，``code`` = ATC 码，``display`` = 药品名）；
4. ``subject.reference`` —— ``"Patient/{patient_id}"``；
5. ``effectiveDateTime`` —— ``event["effective_at"]``（ISO 8601）；
6. ``dosage.dose`` —— ``Quantity(value=<dose_value>, unit=<dose_unit>)``；
7. ``dosage.route`` —— 给药途径（HL7 RAS^O17 的 RXR-1 / HIS vital_drug_order.route_code）；
8. ``request.reference`` —— ``"MedicationRequest/{order_id}"``；
9. ``identifier[0]`` —— 幂等键（``compute_idempotency_key`` 的产物）

**为什么不用 ``fhirclient`` / ``fhir.resources``**

- ``fhirclient`` / ``fhir.resources`` 把 FHIR 资源绑死在固定 Pydantic 类上，
  本项目用 polars DataFrame 装配，``dict`` → JSON 序列化即可；
- 本子包只做「构建 + 序列化」，不做 IO；IO 在 ``outbound/fhir_post.py``（T19），
  这样单测不需要起 HTTP 服务；
- 字段命名（``camelCase``）严格遵循 FHIR JSON 规范，避免依赖库版本漂移。

**边界**

1. **必填键缺失**（``patient_id`` / ``order_id`` / ``effective_at`` /
   ``dose_value`` 任一为 ``None``）→ ``ValueError``，由调用方在
   ``outbound/fhir_post.py`` 转为「跳过该事件、写 ``failed_event``」；
2. **空 dict 输入** → ``ValueError``，同上；
3. **``effective_at`` 非 ISO 8601 串** → 不做格式校验，FHIR 服务端自检；
   本地仅透传；
4. **``route_code`` 缺失** → ``dosage.route`` 字段整体省略（FHIR 允许），不
   强行填 ``"unknown"`` 误导审方。
"""
from __future__ import annotations

import json
from icu_polypharmacy_timeline.log import get_logger
from typing import Any, Dict, Optional


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# FHIR MIME type（spec.md 第 2.3 节）
FHIR_MIME_TYPE: str = "application/fhir+json"

# ATC 编码 system（WHO Collaborating Centre for Drug Statistics Methodology）
ATC_SYSTEM: str = "http://www.whocc.no/atc"

# HL7 给药单位（UCUM，与 FHIR Quantity.unit 对齐）
UCUM_SYSTEM: str = "http://unitsofmeasure.org"

# 资源类型
RESOURCE_TYPE: str = "MedicationAdministration"

# source_type → MedicationAdministration.status 映射
_STATUS_BY_SOURCE: Dict[str, str] = {
    "HL7": "completed",      # HL7 RAS^O17 / ORU^R40 实时给药回报 → 已完成
    "HIS": "in-progress",    # HIS 视图医嘱计划 → 执行中
}


# ---------------------------------------------------------------------------
# 核心 API 1：build_medication_administration
# ---------------------------------------------------------------------------


def build_medication_administration(event: Dict[str, Any]) -> Dict[str, Any]:
    """按 FHIR R4 规范构造 ``MedicationAdministration`` 资源。

    参数
    ----
    event : dict
        必含字段：``patient_id`` / ``order_id`` / ``effective_at`` /
        ``dose_value`` / ``dose_unit`` / ``drug_code_atc`` / ``drug_name`` /
        ``source_type``。
        可选字段：``route_code``（缺失则 ``dosage.route`` 字段整体省略）、
        ``idempotency_key``（缺失则自动调 ``compute_idempotency_key`` 算）。

    返回
    ----
    dict —— FHIR R4 ``MedicationAdministration`` 资源，可直接 ``json.dumps()``。

    抛出
    ----
    ValueError —— ``event`` 为空 / 必填键缺失。
    """
    if not event:
        raise ValueError("build_medication_administration: event is empty")

    # ---- 1) 必填键校验 ----
    required = (
        "patient_id",
        "order_id",
        "effective_at",
        "dose_value",
        "dose_unit",
        "drug_code_atc",
        "drug_name",
        "source_type",
    )
    missing = [k for k in required if k not in event or event[k] in (None, "")]
    if missing:
        raise ValueError(
            f"build_medication_administration: missing required fields {missing}"
        )

    # ---- 2) 资源骨架 ----
    resource: Dict[str, Any] = {
        "resourceType": RESOURCE_TYPE,
        "status": _STATUS_BY_SOURCE.get(
            str(event["source_type"]), "completed"
        ),
        "medicationCodeableConcept": _build_medication(event),
        "subject": {
            "reference": _build_subject_reference(str(event["patient_id"])),
        },
        "effectiveDateTime": str(event["effective_at"]),
        "dosage": _build_dosage(event),
        "request": {
            "reference": _build_request_reference(str(event["order_id"])),
        },
    }

    # ---- 3) identifier（幂等键） ----
    idem_key = event.get("idempotency_key") or _compute_idem_key(event)
    if idem_key:
        resource["identifier"] = [
            {
                "system": "urn:icu-polypharmacy-timeline:idempotency",
                "value": str(idem_key),
            }
        ]

    # ---- 4) route 可选 ----
    route = resource["dosage"].pop("route", None)
    if route is not None:
        resource["dosage"]["route"] = route

    return resource


def _build_medication(event: Dict[str, Any]) -> Dict[str, Any]:
    """构造 ``medicationCodeableConcept``（ATC coding）。"""
    return {
        "coding": [
            {
                "system": ATC_SYSTEM,
                "code": str(event["drug_code_atc"]),
                "display": str(event["drug_name"]),
            }
        ]
    }


def _build_subject_reference(patient_id: str) -> str:
    """构造 ``subject.reference`` —— ``Patient/{patient_id}``。"""
    return f"Patient/{patient_id}"


def _build_request_reference(order_id: str) -> str:
    """构造 ``request.reference`` —— ``MedicationRequest/{order_id}``。"""
    return f"MedicationRequest/{order_id}"


def _build_dosage(event: Dict[str, Any]) -> Dict[str, Any]:
    """构造 ``dosage`` 子对象。

    字段：

    - ``dose``：``{ value, unit, system, code }``；
    - ``route``（可选）：``{ coding: [{ system, code, display }] }``。
    """
    dose_value = event["dose_value"]
    dose_unit = str(event["dose_unit"])

    dosage: Dict[str, Any] = {
        "dose": {
            "value": float(dose_value) if not isinstance(dose_value, (int, float)) else dose_value,
            "unit": dose_unit,
            "system": UCUM_SYSTEM,
            "code": dose_unit,
        },
    }

    route_code = event.get("route_code")
    if route_code is not None and str(route_code) != "":
        dosage["route"] = {
            "coding": [
                {
                    "system": "http://hl7.org/fhir/RouteOfAdministration",
                    "code": str(route_code),
                    "display": str(route_code),
                }
            ]
        }

    return dosage


def _compute_idem_key(event: Dict[str, Any]) -> Optional[str]:
    """懒计算幂等键（避免本模块顶层 import 引发循环依赖）。"""
    # 局部 import：单测不调本函数时不需要 import idempotency
    from icu_polypharmacy_timeline.draft.idempotency import compute_idempotency_key

    return compute_idempotency_key(
        order_id=str(event.get("order_id") or ""),
        effective_at=str(event.get("effective_at") or ""),
        dose_value=event.get("dose_value"),
    )


# ---------------------------------------------------------------------------
# 核心 API 2：to_json
# ---------------------------------------------------------------------------


def to_json(resource: Dict[str, Any]) -> str:
    """把 FHIR 资源序列化为 JSON 字符串（``ensure_ascii=False`` 保留中文药品名）。

    参数
    ----
    resource : dict
        ``build_medication_administration()`` 产物。

    返回
    ----
    str —— UTF-8 JSON 字符串（``ensure_ascii=False``，便于药品名 / 患者名
    含中文时不丢信息；FHIR JSON 规范允许 UTF-8）。

    抛出
    ----
    TypeError —— ``resource`` 不可 JSON 序列化。
    """
    return json.dumps(resource, ensure_ascii=False, separators=(",", ":"))


__all__ = [
    "build_medication_administration",
    "to_json",
    "FHIR_MIME_TYPE",
    "ATC_SYSTEM",
]
