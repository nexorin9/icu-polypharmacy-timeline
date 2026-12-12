"""FHIR R4 ``MedicationAdministration`` 资源 jsonschema 校验。

**职责**

在 ``outbound/fhir_post.py`` 发 POST **之前**，对
``build_medication_administration()`` 产物做 **本地 jsonschema Draft 7**
结构校验，提前发现「服务端必定 4xx」的请求：

1. **必填字段**（``resourceType`` / ``status`` / ``medicationCodeableConcept``
   / ``subject.reference`` / ``effectiveDateTime`` / ``dosage.dose`` /
   ``request.reference`` / ``identifier[0]``）必须存在且非空；
2. ``status`` 必须是 FHIR R4 ``MedicationAdministration.status`` value set
   子集；本项目实际只发 ``"completed"`` / ``"in-progress"``，但校验器对其他
   合法值也保持兼容，便于未来扩展；
3. ``subject.reference`` 必须匹配 ``Patient/<id>`` 形态；
4. ``request.reference`` 必须匹配 ``MedicationRequest/<id>`` 形态；
5. ``dosage.dose.value`` 必须是 ``number``，``unit`` / ``system`` / ``code``
   必须是非空字符串；
6. ``dosage.route``（如存在）必须有 ``coding[0]``，且 ``system`` / ``code``
   非空；
7. ``medicationCodeableConcept.coding[0].system`` / ``code`` / ``display``
   非空。

**失败处理**

- 校验失败抛 :class:`FHIRValidationError`，含字段路径（点号或数组下标）、
  期望值 / 实际值、jsonschema 错误清单，便于调用方把诊断写进
  ``failed_event``。
- 调用方（``outbound/fhir_post.py``）捕获后按
  ``error_code=FHIR_4XX`` 落 ``failed_event``，**不发 HTTP**；避免把明显
  错误的请求丢到服务端产生「无意义 4xx + 错误日志」。

**为什么不直接用 ``fhir.resources``**

- 本项目自维护 ``build_medication_administration`` 的字段语义，加一个
  自描述的 schema 便于单测与人工审计；
- jsonschema 是项目既有依赖（``requirements.txt`` 已固定），避免引入
  新库。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from jsonschema import Draft7Validator
from jsonschema.exceptions import ValidationError

from icu_polypharmacy_timeline.log import get_logger
from icu_polypharmacy_timeline.draft.fhir_resource import (
    ATC_SYSTEM,
    RESOURCE_TYPE,
    UCUM_SYSTEM,
)


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class FHIRValidationError(ValueError):
    """FHIR R4 MedicationAdministration 资源 schema 校验失败。

    字段
    ----
    message : str
        人读一句话描述。
    field_path : str
        jsonschema 错误路径，用点号分隔；如 ``status``、
        ``medicationCodeableConcept.coding.0.code``、``dosage.dose.value``。
    expected : Optional[str]
        期望值/类型/形态描述（来自 jsonschema validator）。
    actual : Optional[str]
        实际值/类型简述（来自 ``repr(instance)`` 截断）。
    errors : List[Dict[str, Any]]
        全部 jsonschema 错误的字段化字典（便于审计日志）。
    """

    def __init__(
        self,
        message: str,
        *,
        field_path: str = "",
        expected: Optional[str] = None,
        actual: Optional[str] = None,
        errors: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.field_path = field_path
        self.expected = expected
        self.actual = actual
        self.errors = errors or []

    def to_dict(self) -> Dict[str, Any]:
        """转可 JSON 序列化的诊断字典，写 ``failed_event.error_body`` 用。"""
        return {
            "message": str(self),
            "field_path": self.field_path,
            "expected": self.expected,
            "actual": self.actual,
            "errors": self.errors,
        }


# ---------------------------------------------------------------------------
# FHIR R4 MedicationAdministration value set 摘录
# ---------------------------------------------------------------------------


# FHIR R4 MedicationAdministration.status value set（spec.md 第 2.3 节约定
# 本项目只用 completed / in-progress；保留全集以便未来扩展且保证 schema
# 严格不漏 valid case）。
_STATUS_VALUES: List[str] = [
    "in-progress",
    "not-done",
    "on-hold",
    "completed",
    "entered-in-error",
    "stopped",
    "unknown",
]


# ---------------------------------------------------------------------------
# jsonschema Draft 7 schema —— MedicationAdministration 本项目子集
# ---------------------------------------------------------------------------


_MEDICATION_ADMINISTRATION_SCHEMA: Dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "MedicationAdministration (icu-polypharmacy-timeline subset)",
    "type": "object",
    "required": [
        "resourceType",
        "status",
        "medicationCodeableConcept",
        "subject",
        "effectiveDateTime",
        "dosage",
        "request",
        "identifier",
    ],
    "additionalProperties": True,
    "properties": {
        "resourceType": {"const": RESOURCE_TYPE},
        "status": {"type": "string", "enum": _STATUS_VALUES},
        "medicationCodeableConcept": {
            "type": "object",
            "required": ["coding"],
            "additionalProperties": True,
            "properties": {
                "coding": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["system", "code", "display"],
                        "additionalProperties": True,
                        "properties": {
                            "system": {
                                "type": "string",
                                "minLength": 1,
                                "pattern": r"^https?://.+",
                            },
                            "code": {"type": "string", "minLength": 1},
                            "display": {"type": "string", "minLength": 1},
                        },
                    },
                },
                "text": {"type": "string"},
            },
        },
        "subject": {
            "type": "object",
            "required": ["reference"],
            "additionalProperties": True,
            "properties": {
                "reference": {
                    "type": "string",
                    "minLength": 1,
                    "pattern": r"^Patient/[A-Za-z0-9._-]+$",
                },
                "display": {"type": "string"},
            },
        },
        "effectiveDateTime": {
            "type": "string",
            "minLength": 1,
            # ISO 8601 简化匹配：YYYY-MM-DD 开头，可含 T/时区/小数秒。
            # FHIR 服务端会做更严格的 spec 校验；本端只挡肉眼可见的脏数据。
            "pattern": r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$",
        },
        "dosage": {
            "type": "object",
            "required": ["dose"],
            "additionalProperties": True,
            "properties": {
                "dose": {
                    "type": "object",
                    "required": ["value", "unit", "system", "code"],
                    "additionalProperties": True,
                    "properties": {
                        "value": {"type": "number"},
                        "unit": {"type": "string", "minLength": 1},
                        "system": {
                            "type": "string",
                            "minLength": 1,
                            "pattern": r"^https?://.+",
                        },
                        "code": {"type": "string", "minLength": 1},
                    },
                },
                "route": {
                    "type": "object",
                    "required": ["coding"],
                    "additionalProperties": True,
                    "properties": {
                        "coding": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "required": ["system", "code", "display"],
                                "additionalProperties": True,
                                "properties": {
                                    "system": {
                                        "type": "string",
                                        "minLength": 1,
                                        "pattern": r"^https?://.+",
                                    },
                                    "code": {"type": "string", "minLength": 1},
                                    "display": {"type": "string", "minLength": 1},
                                },
                            },
                        },
                        "text": {"type": "string"},
                    },
                },
            },
        },
        "request": {
            "type": "object",
            "required": ["reference"],
            "additionalProperties": True,
            "properties": {
                "reference": {
                    "type": "string",
                    "minLength": 1,
                    "pattern": r"^MedicationRequest/[A-Za-z0-9._-]+$",
                },
                "display": {"type": "string"},
            },
        },
        "identifier": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["value"],
                "additionalProperties": True,
                "properties": {
                    "system": {"type": "string"},
                    "value": {"type": "string", "minLength": 1},
                },
            },
        },
    },
}


_VALIDATOR: Draft7Validator = Draft7Validator(_MEDICATION_ADMINISTRATION_SCHEMA)


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------


def _format_path(error: ValidationError) -> str:
    """把 jsonschema ``absolute_path`` 渲染成点号字符串。

    数组下标在 jsonschema 里是 ``int``，渲染时加 ``.<n>`` 后缀。

    对于 ``required`` 校验器，jsonschema 把 ``absolute_path`` 指向**父对象**而非
    缺失字段（``validator_value`` 是该对象 required 列表）。当父对象其它字段
    也被删除时，jsonschema 会**把整个 required 列表**作为 ``validator_value``
    报一次（而非每个缺失字段单独报），所以需要与父对象实际 keys 求差集
    找出真正缺失的字段。父对象可由 ``error.instance`` 拿到。
    """
    base_parts: List[str] = []
    for p in error.absolute_path:
        if isinstance(p, int):
            base_parts.append(f"[{p}]")
        else:
            base_parts.append(str(p))
    base = ".".join(base_parts)

    if error.validator == "required":
        declared = error.validator_value
        if isinstance(declared, (list, tuple)) and declared:
            parent = error.instance
            if isinstance(parent, dict):
                present = set(parent.keys())
                actual_missing = [k for k in declared if k not in present]
            else:
                actual_missing = list(declared)
            if actual_missing:
                first = str(actual_missing[0])
                if base:
                    return f"{base}.{first}"
                return first
            # 全部 present（schema 内部嵌套 required），退回 base
            return base or "<root>"
        return base or "<root>"

    return base or "<root>"


def _summarize_errors(errors: List[ValidationError]) -> List[Dict[str, Any]]:
    """把 jsonschema 错误压缩成可 JSON 序列化的字段化字典。"""
    out: List[Dict[str, Any]] = []
    for e in errors:
        out.append(
            {
                "field_path": _format_path(e),
                "validator": e.validator,
                "validator_value": e.validator_value
                if isinstance(e.validator_value, (str, int, float, bool, list, dict, type(None)))
                else repr(e.validator_value),
                "message": e.message,
            }
        )
    return out


def validate_medication_administration(resource: Dict[str, Any]) -> None:
    """校验 FHIR R4 MedicationAdministration 资源。

    参数
    ----
    resource : dict
        ``build_medication_administration()`` 产物。

    抛出
    ----
    FHIRValidationError —— 资源不满足本项目 jsonschema 子集。
    """
    if not isinstance(resource, dict):
        raise FHIRValidationError(
            f"resource must be dict, got {type(resource).__name__}",
            field_path="<root>",
            expected="dict",
            actual=type(resource).__name__,
        )

    errors: List[ValidationError] = sorted(
        _VALIDATOR.iter_errors(resource), key=lambda e: list(e.absolute_path)
    )
    if not errors:
        return

    first = errors[0]
    field_path = _format_path(first)
    # 截断 actual 防止巨大 dict 把日志刷爆
    try:
        actual = repr(first.instance)
        if len(actual) > 200:
            actual = actual[:200] + "...(truncated)"
    except Exception:  # pragma: no cover - 防御性
        actual = "<unrepresentable>"
    expected = first.validator
    if first.validator_value is not None:
        expected = f"{first.validator}={first.validator_value!r}"

    diag = _summarize_errors(errors)
    logger.warning(
        "fhir_validate_failed",
        extra={"field_path": field_path, "error_count": len(errors)},
    )
    raise FHIRValidationError(
        f"FHIR MedicationAdministration schema 校验失败: {first.message} (path={field_path})",
        field_path=field_path,
        expected=expected,
        actual=actual,
        errors=diag,
    )


def get_schema() -> Dict[str, Any]:
    """返回底层 jsonschema 副本（便于审计 / 文档化）。"""
    import copy

    return copy.deepcopy(_MEDICATION_ADMINISTRATION_SCHEMA)


__all__ = [
    "FHIRValidationError",
    "validate_medication_administration",
    "get_schema",
    "ATC_SYSTEM",
    "UCUM_SYSTEM",
    "RESOURCE_TYPE",
]
