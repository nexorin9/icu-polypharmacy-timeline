"""``draft/fhir_validate.py`` 测试：FHIR R4 MedicationAdministration schema 校验。

覆盖
----

1. ``test_valid_resource_passes`` —— ``build_medication_administration()`` 产
   物应通过 ``validate_medication_administration()``，不抛异常。
2. ``test_missing_required_field_raises`` —— 去掉 ``subject`` 必填字段 →
   ``FHIRValidationError`` 含字段路径与 jsonschema 错误清单。
3. ``test_status_enum_violation_raises`` —— ``status="bogus"`` 触发枚举校验
   失败；``field_path == "status"``、``validator == "enum"``。
4. ``test_route_coding_validation`` —— ``dosage.route.coding[0]`` 缺 ``system``
   / ``display`` 触发 ``required`` 失败；字段路径含 ``dosage.route.coding.0``。
5. ``test_non_dict_input_raises`` —— 防御性：传 ``str`` / ``list`` 立即抛
   ``FHIRValidationError``（不进 jsonschema）。
6. ``test_validation_error_to_dict`` —— ``to_dict()`` 包含 message / field_path
   / errors 列表，写 ``failed_event.error_body`` 用。
7. ``test_get_schema_returns_dict`` —— ``get_schema()`` 返回的 schema 至少含
   ``required`` / ``properties`` 字段，且 ``resourceType`` 是 const。
"""
from __future__ import annotations

from typing import Any, Dict

import pytest

from icu_polypharmacy_timeline.draft.fhir_resource import (
    ATC_SYSTEM,
    RESOURCE_TYPE,
    build_medication_administration,
)
from icu_polypharmacy_timeline.draft.fhir_validate import (
    FHIRValidationError,
    get_schema,
    validate_medication_administration,
)


# ---------------------------------------------------------------------------
# 基础样本
# ---------------------------------------------------------------------------


def _sample_event() -> Dict[str, Any]:
    return {
        "patient_id": "ICU-2026-0001",
        "order_id": "ORD-987654",
        "sequence_no": 3,
        "source_type": "HL7",
        "arrival_at": "2026-10-16T09:30:00+08:00",
        "effective_at": "2026-10-16T09:31:00+08:00",
        "drug_code_atc": "C01CA04",
        "drug_name": "多巴酚丁胺",
        "dose_value": 5.0,
        "dose_unit": "mg/kg/min",
        "route_code": "IV",
    }


def _valid_resource() -> Dict[str, Any]:
    """构造一份 schema 校验必过的完整资源。"""
    return build_medication_administration(_sample_event())


# ---------------------------------------------------------------------------
# 1. 正常路径
# ---------------------------------------------------------------------------


def test_valid_resource_passes() -> None:
    """``build_medication_administration()`` 产物必须通过 schema 校验。"""
    resource = _valid_resource()
    # 不抛即通过
    validate_medication_administration(resource)
    # 简单 sanity 断言
    assert resource["resourceType"] == RESOURCE_TYPE
    assert resource["status"] in {"completed", "in-progress"}
    assert resource["medicationCodeableConcept"]["coding"][0]["system"] == ATC_SYSTEM


# ---------------------------------------------------------------------------
# 2. 缺必填字段
# ---------------------------------------------------------------------------


def test_missing_required_field_raises() -> None:
    """去掉 ``subject`` 必填字段 → ``FHIRValidationError``，field_path 含 'subject'。"""
    resource = _valid_resource()
    del resource["subject"]

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)

    err = excinfo.value
    assert err.field_path == "subject", f"expected path 'subject', got {err.field_path!r}"
    assert err.errors, "errors list must be non-empty"
    # 至少有一个错误的 validator 是 'required' 或 path 含 'subject'
    assert any(
        e.get("field_path", "").startswith("subject")
        and e.get("validator") == "required"
        for e in err.errors
    ), f"expected a 'required' error at subject.*, got {err.errors!r}"
    # to_dict 形状
    diag = err.to_dict()
    assert "message" in diag
    assert "field_path" in diag
    assert "errors" in diag
    assert isinstance(diag["errors"], list)


def test_missing_top_level_required_field_raises() -> None:
    """去掉 ``effectiveDateTime`` 必填字段也应抛错。"""
    resource = _valid_resource()
    del resource["effectiveDateTime"]

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    assert excinfo.value.field_path == "effectiveDateTime"


# ---------------------------------------------------------------------------
# 3. status 枚举非法值
# ---------------------------------------------------------------------------


def test_status_enum_violation_raises() -> None:
    """``status="bogus"`` 触发 enum 校验失败，path == 'status'。"""
    resource = _valid_resource()
    resource["status"] = "bogus"

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)

    err = excinfo.value
    assert err.field_path == "status", f"expected 'status', got {err.field_path!r}"
    assert err.errors[0]["validator"] == "enum"
    # 期望值里包含合法 status 集合
    assert isinstance(err.errors[0]["validator_value"], list)
    assert "completed" in err.errors[0]["validator_value"]
    assert "in-progress" in err.errors[0]["validator_value"]


def test_status_valid_values_pass() -> None:
    """所有 FHIR R4 合法 status 值都应通过校验。"""
    for s in ("in-progress", "completed", "stopped", "on-hold"):
        resource = _valid_resource()
        resource["status"] = s
        # 不抛
        validate_medication_administration(resource)


# ---------------------------------------------------------------------------
# 4. dosage.route.coding 校验
# ---------------------------------------------------------------------------


def test_route_coding_validation() -> None:
    """``dosage.route.coding[0]`` 缺 ``system`` / ``display`` 应抛错，path 含 'dosage.route.coding'。"""
    resource = _valid_resource()
    # 删 dosage.route.coding[0].system 和 display
    resource["dosage"]["route"]["coding"][0].pop("system", None)
    resource["dosage"]["route"]["coding"][0].pop("display", None)
    # 保留 code 即可触发 'required' 错误
    assert "code" in resource["dosage"]["route"]["coding"][0]

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)

    err = excinfo.value
    # field_path 以 dosage.route.coding 开头
    assert err.field_path.startswith("dosage.route.coding"), (
        f"expected path starting with 'dosage.route.coding', got {err.field_path!r}"
    )
    # 错误清单里至少有一条 'required' 错误
    assert any(
        e.get("validator") == "required"
        and e.get("field_path", "").startswith("dosage.route.coding")
        for e in err.errors
    ), f"expected 'required' error at dosage.route.coding.*, got {err.errors!r}"


def test_route_coding_empty_code_raises() -> None:
    """``dosage.route.coding[0].code`` 为空串 → 触发 minLength 校验失败。"""
    resource = _valid_resource()
    resource["dosage"]["route"]["coding"][0]["code"] = ""

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    assert excinfo.value.field_path.startswith("dosage.route.coding")


def test_route_omitted_passes() -> None:
    """route 字段整体省略（FHIR 允许）应通过校验。"""
    resource = _valid_resource()
    del resource["dosage"]["route"]
    validate_medication_administration(resource)


# ---------------------------------------------------------------------------
# 5. 防御性：非 dict 输入
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_input",
    [
        "not a dict",
        ["list", "of", "strings"],
        42,
        None,
    ],
)
def test_non_dict_input_raises(bad_input: Any) -> None:
    """非 dict 输入应立即抛 ``FHIRValidationError``，不进 jsonschema。"""
    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(bad_input)  # type: ignore[arg-type]
    err = excinfo.value
    assert err.field_path == "<root>"
    assert "dict" in str(err).lower() or "dict" in (err.expected or "")


# ---------------------------------------------------------------------------
# 6. to_dict 形状
# ---------------------------------------------------------------------------


def test_validation_error_to_dict_shape() -> None:
    """to_dict() 返回的字典应包含 message / field_path / errors。"""
    resource = _valid_resource()
    del resource["dosage"]["dose"]

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    diag = excinfo.value.to_dict()
    assert isinstance(diag, dict)
    assert isinstance(diag["message"], str) and diag["message"]
    assert isinstance(diag["field_path"], str) and diag["field_path"]
    assert isinstance(diag["errors"], list) and diag["errors"]
    # 每条 error 至少含 validator + field_path
    for e in diag["errors"]:
        assert "validator" in e
        assert "field_path" in e


# ---------------------------------------------------------------------------
# 7. schema 形状
# ---------------------------------------------------------------------------


def test_get_schema_returns_valid_dict() -> None:
    """get_schema() 返回的 schema 至少含 required / properties，且 resourceType const。"""
    schema = get_schema()
    assert isinstance(schema, dict)
    assert "required" in schema
    assert "properties" in schema
    # 必填字段都在
    for key in (
        "resourceType",
        "status",
        "medicationCodeableConcept",
        "subject",
        "effectiveDateTime",
        "dosage",
        "request",
        "identifier",
    ):
        assert key in schema["required"], f"{key} must be in schema required"
    # resourceType const
    assert schema["properties"]["resourceType"].get("const") == RESOURCE_TYPE
    # status enum 含 completed / in-progress
    assert "completed" in schema["properties"]["status"]["enum"]
    assert "in-progress" in schema["properties"]["status"]["enum"]


# ---------------------------------------------------------------------------
# 8. subject / request 形态校验
# ---------------------------------------------------------------------------


def test_subject_reference_invalid_pattern_raises() -> None:
    """``subject.reference`` 不符合 ``Patient/<id>`` 模式应抛错。"""
    resource = _valid_resource()
    resource["subject"]["reference"] = "Encounter/123"  # 不是 Patient

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    assert excinfo.value.field_path == "subject.reference"


def test_request_reference_invalid_pattern_raises() -> None:
    """``request.reference`` 不符合 ``MedicationRequest/<id>`` 模式应抛错。"""
    resource = _valid_resource()
    resource["request"]["reference"] = "ServiceRequest/999"

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    assert excinfo.value.field_path == "request.reference"


# ---------------------------------------------------------------------------
# 9. dose.value 必须为 number
# ---------------------------------------------------------------------------


def test_dose_value_string_raises() -> None:
    """``dosage.dose.value`` 必须是 number；字符串触发 type 校验失败。"""
    resource = _valid_resource()
    resource["dosage"]["dose"]["value"] = "5.0"  # 字符串

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    assert excinfo.value.field_path == "dosage.dose.value"
    assert excinfo.value.errors[0]["validator"] == "type"


# ---------------------------------------------------------------------------
# 10. 实际无效资源触发的 multiple errors 聚合
# ---------------------------------------------------------------------------


def test_multiple_errors_aggregated() -> None:
    """同时违反多条规则 → ``errors`` 列表长度 ≥ 2。"""
    resource = _valid_resource()
    resource["status"] = "bogus"
    resource["dosage"]["dose"]["value"] = "5.0"
    del resource["identifier"]

    with pytest.raises(FHIRValidationError) as excinfo:
        validate_medication_administration(resource)
    # 至少 3 条：status enum + dose.value type + identifier required
    assert len(excinfo.value.errors) >= 3
    paths = {e["field_path"] for e in excinfo.value.errors}
    assert "status" in paths
    assert "dosage.dose.value" in paths
    assert "identifier" in paths
