"""``merge/validate.py`` 测试：仿 mimic-code ``compare_concepts`` 思路。

覆盖：

- ``test_row_count_matches_union`` —— 全部 merged 行数 == HL7 + HIS 行数时
  ``is_all_ok``，per_patient_mismatches 为空。
- ``test_row_count_mismatch_per_patient`` —— HL7+HIS=5 但 merged=3，触发
  ``PatientCountMismatch``，该 patient 所有行打 ``row_count_mismatch`` 原因。
- ``test_missing_required_field_marked_invalid`` —— ``drug_code_atc`` / ``dose_value``
  为 NULL 时行被标 ``missing_field``，落库后 ``validation_status`` 同步。
- ``test_state_machine_consistency`` —— ``state='COLLECTED'``（schema 允许但
  语义错位）被标 ``state_inconsistent``。
- ``test_validation_report_persists`` —— ``mark_validation_status`` 落库后
  通过行 ``validation_status='ok'``，失败行保留原因字段。
- ``test_validate_then_mark_idempotent`` —— 连续两次 ``mark`` 产生稳定结果。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import pytest

from icu_polypharmacy_timeline import db as db_mod
from icu_polypharmacy_timeline.db import (
    STATE_COLLECTED,
    STATE_MERGED,
    _reset_for_tests,
    init_db,
    upsert_merged_event,
)
from icu_polypharmacy_timeline.merge.event_order import (
    SOURCE_HIS,
    SOURCE_HL7,
)
from icu_polypharmacy_timeline.merge.validate import (
    REQUIRED_MERGED_FIELDS,
    VALIDATION_INVALID,
    VALIDATION_MISSING_FIELD,
    VALIDATION_OK,
    VALIDATION_ROW_COUNT_MISMATCH,
    VALIDATION_STATE_INCONSISTENT,
    ValidationReport,
    mark_validation_status,
    validate_merged_vs_union,
)


# ---------------------------------------------------------------------------
# 测试隔离
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> str:
    p = tmp_path / "validate_test.db"
    db_mod._pool = None
    init_db(str(p))
    yield str(p)
    if db_mod._pool is not None:
        db_mod._pool.close_all()
        db_mod._pool = None
    try:
        p.unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# 样例数据
# ---------------------------------------------------------------------------


PATIENT_A = "P-ICU-A"
PATIENT_B = "P-ICU-B"
ORDER_X = "ORD-DOP-X"
ORDER_Y = "ORD-NOR-Y"

T0 = datetime(2026, 10, 16, 8, 0, 0, tzinfo=timezone.utc)


def _row(
    patient: str,
    order: str,
    minutes_offset: int,
    *,
    source: str = SOURCE_HL7,
    drug: str = "C01CA04",
    dose: float = 5.0,
    seq: int = 1,
) -> dict:
    return {
        "source_type": source,
        "patient_id": patient,
        "order_id": order,
        "drug_code_atc": drug,
        "drug_name": "Dopamine",
        "dose_value": dose,
        "dose_unit": "ug/kg/min",
        "route_code": "IV",
        "effective_at": (T0 + timedelta(minutes=minutes_offset)).isoformat(),
        "arrival_at": (T0 + timedelta(minutes=minutes_offset)).isoformat(),
        "sequence_no": seq,
    }


def _insert_merged(
    tmp_db_path: str,
    rows: List[dict],
    *,
    state: str = STATE_MERGED,
) -> List[int]:
    """通过 ``upsert_merged_event`` 直接插 merged_event（跳过 order_events / persist）。"""
    ids: List[int] = []
    for r in rows:
        nid = upsert_merged_event(
            patient_id=r["patient_id"],
            order_id=r["order_id"],
            sequence_no=r["sequence_no"],
            source_type=r["source_type"],
            arrival_at=r["arrival_at"],
            effective_at=r["effective_at"],
            drug_code_atc=r.get("drug_code_atc"),
            drug_name=r.get("drug_name", "Dopamine"),
            dose_value=r.get("dose_value"),
            dose_unit=r.get("dose_unit", "ug/kg/min"),
            route_code=r.get("route_code", "IV"),
            state=state,
        )
        ids.append(nid)
    return ids


def _read_validation_status(tmp_db_path: str, merged_id: int) -> str:
    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT validation_status FROM merged_event WHERE id = ?",
            (merged_id,),
        ).fetchone()
        return str(row["validation_status"] or "") if row else ""
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# test_row_count_matches_union
# ---------------------------------------------------------------------------


def test_row_count_matches_union(tmp_db_path: str):
    """每 patient 的 merged_count == hl7_count + his_count 时，is_all_ok。"""
    rows = [
        # PATIENT_A: 2 HL7 + 1 HIS → 3 merged
        _row(PATIENT_A, ORDER_X, 0, source=SOURCE_HL7, seq=1),
        _row(PATIENT_A, ORDER_X, 30, source=SOURCE_HL7, seq=2),
        _row(PATIENT_A, ORDER_X, 60, source=SOURCE_HIS, seq=3),
        # PATIENT_B: 1 HL7 + 1 HIS → 2 merged
        _row(PATIENT_B, ORDER_X, 15, source=SOURCE_HL7, seq=1),
        _row(PATIENT_B, ORDER_X, 45, source=SOURCE_HIS, seq=2),
    ]
    _insert_merged(tmp_db_path, rows)

    hl7_count = {PATIENT_A: 2, PATIENT_B: 1}
    his_count = {PATIENT_A: 1, PATIENT_B: 1}

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, hl7_count, his_count)

    assert report.total_rows == 5
    assert report.is_all_ok, (
        f"expected is_all_ok=True, got per_patient_mismatches="
        f"{[m.patient_id for m in report.per_patient_mismatches]}"
    )
    assert report.ok_count == 5
    assert report.invalid_count == 0
    assert report.per_patient_mismatches == []


def test_empty_merged_event_is_all_ok(tmp_db_path: str):
    """merged_event 表为空时 report.total_rows=0, is_all_ok=True。"""
    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, {}, {})

    assert report.total_rows == 0
    assert report.is_all_ok
    assert report.ok_count == 0
    assert report.invalid_count == 0


# ---------------------------------------------------------------------------
# test_row_count_mismatch_per_patient
# ---------------------------------------------------------------------------


def test_row_count_mismatch_per_patient(tmp_db_path: str):
    """merged_count=3 但 HL7+HIS=5 → 1 个 PatientCountMismatch，该 patient 3 行
    全部打 row_count_mismatch 原因。"""
    rows = [
        _row(PATIENT_A, ORDER_X, 0, seq=1),
        _row(PATIENT_A, ORDER_X, 30, seq=2),
        _row(PATIENT_A, ORDER_X, 60, seq=3),
    ]
    _insert_merged(tmp_db_path, rows)

    hl7_count = {PATIENT_A: 3}
    his_count = {PATIENT_A: 2}  # 期望 5，merged 只有 3

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, hl7_count, his_count)

    assert not report.is_all_ok
    assert len(report.per_patient_mismatches) == 1
    mm = report.per_patient_mismatches[0]
    assert mm.patient_id == PATIENT_A
    assert mm.merged_count == 3
    assert mm.hl7_count == 3
    assert mm.his_count == 2
    assert mm.expected_count == 5
    assert mm.is_mismatch

    # 3 行都打 row_count_mismatch 原因
    assert report.invalid_count == 3
    assert report.row_count_mismatch_count == 3


def test_row_count_mismatch_raw_only_patient_flagged(tmp_db_path: str):
    """raw 侧有但 merged 侧缺失的 patient → 0 vs N 触发 mismatch。"""
    rows = [
        _row(PATIENT_A, ORDER_X, 0, seq=1),
        _row(PATIENT_A, ORDER_X, 30, seq=2),
    ]
    _insert_merged(tmp_db_path, rows)

    # PATIENT_B 在 raw 侧有 3 行 HL7，但 merged 侧无 → merged_count=0, expected=3
    hl7_count = {PATIENT_A: 1, PATIENT_B: 3}
    his_count = {PATIENT_A: 1}

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, hl7_count, his_count)

    mismatch_pids = {m.patient_id for m in report.per_patient_mismatches}
    assert PATIENT_B in mismatch_pids
    assert PATIENT_A not in mismatch_pids  # A 是 2 vs 1+1=2，对得上


# ---------------------------------------------------------------------------
# test_missing_required_field_marked_invalid
# ---------------------------------------------------------------------------


def test_missing_required_field_marked_invalid(tmp_db_path: str):
    """``drug_code_atc`` / ``dose_value`` 为 NULL → 行标 missing_field，落库后
    ``validation_status='missing_field'``。"""
    rows = [
        _row(PATIENT_A, ORDER_X, 0, seq=1),
        _row(PATIENT_A, ORDER_X, 30, seq=2),
        _row(PATIENT_A, ORDER_X, 60, seq=3, drug=None, dose=None),  # 缺字段
    ]
    ids = _insert_merged(tmp_db_path, rows)

    hl7_count = {PATIENT_A: 3}
    his_count: dict = {}

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, hl7_count, his_count)

    assert report.invalid_count == 1
    assert report.missing_field_count == 1
    assert ids[2] in report.invalid_merged_ids
    assert ids[0] not in report.invalid_merged_ids
    assert ids[1] not in report.invalid_merged_ids

    # 落库：缺字段行 validation_status='missing_field'
    with db_mod.db_connection() as conn:
        n_updated = mark_validation_status(conn, report)

    assert n_updated == 3
    assert _read_validation_status(tmp_db_path, ids[0]) == VALIDATION_OK
    assert _read_validation_status(tmp_db_path, ids[1]) == VALIDATION_OK
    assert _read_validation_status(tmp_db_path, ids[2]) == VALIDATION_MISSING_FIELD


def test_missing_field_lists_specific_columns(tmp_db_path: str):
    """RowReason.missing_fields 精确列出哪些字段为空。"""
    rows = [
        # drug_code_atc=None, dose_value=5.0 → 只缺 drug_code_atc
        _row(PATIENT_A, ORDER_X, 0, seq=1, drug=None, dose=5.0),
    ]
    [mid] = _insert_merged(tmp_db_path, rows)

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, {PATIENT_A: 1}, {})

    assert report.missing_field_count == 1
    reason = report.per_row_reasons[mid]
    assert "drug_code_atc" in reason.missing_fields
    assert "dose_value" not in reason.missing_fields


# ---------------------------------------------------------------------------
# test_state_machine_consistency
# ---------------------------------------------------------------------------


def test_state_machine_consistency(tmp_db_path: str):
    """``state='COLLECTED'``（schema 允许但语义错位） → 行标 state_inconsistent。"""
    rows = [
        _row(PATIENT_A, ORDER_X, 0, seq=1),
    ]
    [mid_ok] = _insert_merged(tmp_db_path, rows[:0] if not rows else rows[:0] + [
        _row(PATIENT_A, ORDER_X, 0, seq=1)
    ], state=STATE_COLLECTED)

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, {PATIENT_A: 1}, {})

    assert report.invalid_count == 1
    assert report.state_inconsistent_count == 1
    assert mid_ok in report.invalid_merged_ids
    reason = report.per_row_reasons[mid_ok]
    assert reason.invalid_state is True
    assert reason.missing_fields == []

    # 落库
    with db_mod.db_connection() as conn:
        mark_validation_status(conn, report)
    assert _read_validation_status(tmp_db_path, mid_ok) == VALIDATION_STATE_INCONSISTENT


def test_state_mixed_valid_states_all_pass(tmp_db_path: str):
    """所有合法 merged_event 状态（MERGED / PENDING_CONFIRM / CONFIRMED /
    WRITE_FAILED）都不应触发 state_inconsistent。"""
    from icu_polypharmacy_timeline.db import (
        STATE_CONFIRMED,
        STATE_PENDING_CONFIRM,
        STATE_WRITE_FAILED,
    )

    rows = [
        (_row(PATIENT_A, ORDER_X, 0, seq=1), STATE_MERGED),
        (_row(PATIENT_A, ORDER_X, 15, seq=2), STATE_PENDING_CONFIRM),
        (_row(PATIENT_A, ORDER_X, 30, seq=3), STATE_CONFIRMED),
        (_row(PATIENT_A, ORDER_X, 45, seq=4), STATE_WRITE_FAILED),
    ]
    for r, st in rows:
        _insert_merged(tmp_db_path, [r], state=st)

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, {PATIENT_A: 4}, {})

    assert report.state_inconsistent_count == 0
    assert report.is_all_ok


# ---------------------------------------------------------------------------
# test_validation_report_persists
# ---------------------------------------------------------------------------


def test_validation_report_persists(tmp_db_path: str):
    """整链路：``_insert_merged``（5 行）→ ``validate`` → ``mark`` → 重读。

    注：``persist_event_order`` 是窄版前序（只 7 列，不带 drug/dose），
    故"完整列"路径走 ``upsert_merged_event`` 直接插入；行数比对则对应
    真实 HL7+HIS 原始视图。"""
    rows = [
        _row(PATIENT_A, ORDER_X, 0, source=SOURCE_HL7, seq=1),
        _row(PATIENT_A, ORDER_X, 30, source=SOURCE_HL7, seq=2),
        _row(PATIENT_A, ORDER_X, 60, source=SOURCE_HL7, seq=3),
        _row(PATIENT_A, ORDER_X, 15, source=SOURCE_HIS, seq=4),
        _row(PATIENT_A, ORDER_X, 45, source=SOURCE_HIS, seq=5),
    ]
    new_ids = _insert_merged(tmp_db_path, rows)

    # HL7 3 行 + HIS 2 行，与 merged 行数对得上
    hl7_count = {PATIENT_A: 3}
    his_count = {PATIENT_A: 2}

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, hl7_count, his_count)
        assert report.is_all_ok
        n_updated = mark_validation_status(conn, report)

    assert n_updated == 5
    for mid in new_ids:
        assert _read_validation_status(tmp_db_path, mid) == VALIDATION_OK


def test_validation_report_persists_failure_marks_correctly(tmp_db_path: str):
    """4 行：2 行 ok + 1 行缺字段 + 1 行 state=COLLECTED，最终落库分类正确。"""
    [mid_ok1, mid_ok2, mid_missing] = _insert_merged(
        tmp_db_path,
        [
            _row(PATIENT_A, ORDER_X, 0, source=SOURCE_HL7, seq=1, drug="C01CA04", dose=5.0),
            _row(PATIENT_A, ORDER_X, 30, source=SOURCE_HL7, seq=2, drug="C01CA04", dose=6.0),
            _row(PATIENT_A, ORDER_X, 60, source=SOURCE_HL7, seq=3, drug=None, dose=None),
        ],
    )
    [mid_state] = _insert_merged(
        tmp_db_path,
        [_row(PATIENT_A, ORDER_X, 90, source=SOURCE_HL7, seq=4)],
        state=STATE_COLLECTED,
    )

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, {PATIENT_A: 4}, {})

    assert not report.is_all_ok
    assert report.ok_count == 2
    assert report.invalid_count == 2
    assert report.missing_field_count == 1
    assert report.state_inconsistent_count == 1

    with db_mod.db_connection() as conn:
        mark_validation_status(conn, report)

    assert _read_validation_status(tmp_db_path, mid_ok1) == VALIDATION_OK
    assert _read_validation_status(tmp_db_path, mid_ok2) == VALIDATION_OK
    assert _read_validation_status(tmp_db_path, mid_missing) == VALIDATION_MISSING_FIELD
    assert _read_validation_status(tmp_db_path, mid_state) == VALIDATION_STATE_INCONSISTENT


# ---------------------------------------------------------------------------
# test_validate_then_mark_idempotent
# ---------------------------------------------------------------------------


def test_validate_then_mark_idempotent(tmp_db_path: str):
    """连续两次 ``validate → mark`` 产生稳定结果。"""
    rows = [
        _row(PATIENT_A, ORDER_X, 0, seq=1),
        _row(PATIENT_A, ORDER_X, 30, seq=2),
    ]
    ids = _insert_merged(tmp_db_path, rows)

    with db_mod.db_connection() as conn:
        report1 = validate_merged_vs_union(conn, {PATIENT_A: 2}, {})
        mark_validation_status(conn, report1)
        report2 = validate_merged_vs_union(conn, {PATIENT_A: 2}, {})
        mark_validation_status(conn, report2)

    assert report1.is_all_ok == report2.is_all_ok
    assert report1.ok_count == report2.ok_count
    for mid in ids:
        assert _read_validation_status(tmp_db_path, mid) == VALIDATION_OK


# ---------------------------------------------------------------------------
# test_multi_failure_collapses_to_invalid
# ---------------------------------------------------------------------------


def test_multi_failure_collapses_to_invalid(tmp_db_path: str):
    """同一行同时缺字段 + 状态非法 → validation_status='invalid'。"""
    [mid] = _insert_merged(
        tmp_db_path,
        [_row(PATIENT_A, ORDER_X, 0, seq=1, drug=None, dose=None)],
        state=STATE_COLLECTED,
    )

    with db_mod.db_connection() as conn:
        report = validate_merged_vs_union(conn, {PATIENT_A: 1}, {})
        mark_validation_status(conn, report)

    assert report.invalid_count == 1
    assert _read_validation_status(tmp_db_path, mid) == VALIDATION_INVALID


# ---------------------------------------------------------------------------
# test_required_merged_fields_constant
# ---------------------------------------------------------------------------


def test_required_merged_fields_constant_exposes_four_fields():
    """REQUIRED_MERGED_FIELDS 包含四字段且顺序稳定。"""
    assert REQUIRED_MERGED_FIELDS == ("patient_id", "order_id", "drug_code_atc", "dose_value")


def test_validation_report_dataclass_defaults_empty():
    """ValidationReport() 默认 total_rows=0, is_all_ok=True。"""
    r = ValidationReport()
    assert r.total_rows == 0
    assert r.is_all_ok is True
    assert r.ok_count == 0
    assert r.invalid_count == 0
    assert r.per_patient_mismatches == []
    assert r.per_row_reasons == {}
