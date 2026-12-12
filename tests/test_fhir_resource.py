"""``draft/fhir_resource.py`` 测试：FHIR R4 MedicationAdministration 资源构建。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from icu_polypharmacy_timeline.draft.fhir_resource import (
    ATC_SYSTEM,
    FHIR_MIME_TYPE,
    build_medication_administration,
    to_json,
)


# ---------------------------------------------------------------------------
# 基础样本 event
# ---------------------------------------------------------------------------


def _sample_event() -> dict:
    """返回一份完整的 ``merged_event`` 样本（HL7 实时给药回报）。"""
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


# ---------------------------------------------------------------------------
# 测试 1：必填字段齐全
# ---------------------------------------------------------------------------


def test_resource_has_required_fields() -> None:
    """构造出的资源必须含 FHIR R4 卡控的 9 类必填字段。"""
    event = _sample_event()
    resource = build_medication_administration(event)

    assert resource["resourceType"] == "MedicationAdministration"
    assert resource["status"] in {"in-progress", "completed", "stopped", "on-hold"}
    assert "medicationCodeableConcept" in resource
    assert "subject" in resource
    assert "reference" in resource["subject"]
    assert "effectiveDateTime" in resource
    assert "dosage" in resource
    assert "dose" in resource["dosage"]
    assert "request" in resource
    assert "reference" in resource["request"]
    # identifier 由 compute_idempotency_key 计算后填入
    assert "identifier" in resource
    assert resource["identifier"][0]["system"] == (
        "urn:icu-polypharmacy-timeline:idempotency"
    )
    assert len(resource["identifier"][0]["value"]) == 32


# ---------------------------------------------------------------------------
# 测试 2：ATC 编码在 medicationCodeableConcept.coding[0]
# ---------------------------------------------------------------------------


def test_atc_in_medication_codeable_concept() -> None:
    """ATC 编码与 system 必须出现在 ``medicationCodeableConcept.coding[0]``。"""
    event = _sample_event()
    resource = build_medication_administration(event)

    coding = resource["medicationCodeableConcept"]["coding"]
    assert isinstance(coding, list) and len(coding) >= 1
    assert coding[0]["system"] == ATC_SYSTEM
    assert coding[0]["code"] == "C01CA04"
    assert coding[0]["display"] == "多巴酚丁胺"


# ---------------------------------------------------------------------------
# 测试 3：subject.reference = "Patient/<patient_id>"
# ---------------------------------------------------------------------------


def test_subject_reference_uses_patient_id() -> None:
    """``subject.reference`` 必须是 ``Patient/<patient_id>`` 字面拼接。"""
    event = _sample_event()
    resource = build_medication_administration(event)

    assert resource["subject"]["reference"] == "Patient/ICU-2026-0001"


# ---------------------------------------------------------------------------
# 测试 4：effectiveDateTime 是 ISO 8601 串
# ---------------------------------------------------------------------------


def test_effective_datetime_iso8601() -> None:
    """``effectiveDateTime`` 必须是 ISO 8601 字符串（允许 ``+08:00`` 偏移）。"""
    event = _sample_event()
    resource = build_medication_administration(event)

    eff = resource["effectiveDateTime"]
    assert isinstance(eff, str)
    # ISO 8601 串可被 datetime.fromisoformat 解析（Python 3.11+ 支持 offset）
    parsed = datetime.fromisoformat(eff)
    # 解析后时区应保留
    assert parsed.tzinfo is not None
    # 时间点应与原始 effective_at 一致
    assert parsed.astimezone(timezone.utc) == datetime(
        2026, 10, 16, 1, 31, 0, tzinfo=timezone.utc
    )


# ---------------------------------------------------------------------------
# 补充：JSON 序列化
# ---------------------------------------------------------------------------


def test_to_json_keeps_chinese_characters() -> None:
    """``to_json`` 必须保留中文药品名（``ensure_ascii=False``）。"""
    event = _sample_event()
    resource = build_medication_administration(event)
    raw = to_json(resource)

    assert isinstance(raw, str)
    assert "多巴酚丁胺" in raw
    assert "MedicationAdministration" in raw
    assert FHIR_MIME_TYPE.split("/")[-1].split("+")[0] == "fhir"  # 防止常量漂移


# ---------------------------------------------------------------------------
# 补充：必填键缺失 → ValueError
# ---------------------------------------------------------------------------


def test_missing_required_field_raises() -> None:
    """``order_id`` 缺失必须抛 ``ValueError``。"""
    event = _sample_event()
    del event["order_id"]
    with pytest.raises(ValueError):
        build_medication_administration(event)


# ---------------------------------------------------------------------------
# 补充：source_type 决定 status
# ---------------------------------------------------------------------------


def test_status_maps_source_type() -> None:
    """HL7 → ``completed``，HIS → ``in-progress``。"""
    hl7_event = _sample_event()
    hl7_event["source_type"] = "HL7"
    assert build_medication_administration(hl7_event)["status"] == "completed"

    his_event = _sample_event()
    his_event["source_type"] = "HIS"
    assert build_medication_administration(his_event)["status"] == "in-progress"
