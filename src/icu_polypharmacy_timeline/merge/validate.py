"""merged_event 视图校验（仿 mimic-code ``compare_concepts`` 思路）。

**核心职责**

校验 ``merged_event`` 表是否与 HL7 + HIS 原始视图（按 patient 汇聚）
保持一致，并标记字段非空、状态机一致性：

1. **行数比对**（per patient_id）：``merged_event`` 表每个 patient 的行数
   应等于 ``HL7 行数 + HIS 行数``（按 caller 传入的 ``hl7_count_by_patient`` /
   ``his_count_by_patient`` 字典加和）。任何偏差 = ``row_count_mismatch``。

2. **字段非空校验**（per row）：``patient_id`` / ``order_id`` / ``drug_code_atc`` /
   ``dose_value`` 任一为 NULL = ``missing_field``。

3. **状态机一致性**（per row）：``state`` 字段值必须 ∈
   ``{MERGED, PENDING_CONFIRM, CONFIRMED, WRITE_FAILED}``。``COLLECTED`` 虽
   在 schema CHECK 白名单内，但语义上属于 ``raw_event`` 默认态，不应出现在
   ``merged_event``——抓到即 ``state_inconsistent``。

**与 ``merge/align.py`` 的关系**：

``align.merge_sources`` 落库时 ``validation_status`` 默认填 ``"ok"``。
本模块读出所有 ``merged_event`` 行，跑三类检查，**对失败行覆写**
``validation_status`` 为具体原因（``row_count_mismatch`` / ``missing_field`` /
``state_inconsistent``，多重失败标 ``'invalid'``）；通过行保持 ``"ok"``。
``mark_validation_status`` 负责把 ``ValidationReport`` 落回列。

**仿 ``compare_concepts``**：mimic-code 的 ``compare_concepts.sql`` 把构造
视图的行数与 chart / lab / inputevents 等上游概念表行数对齐（per concept
_name），把偏差当数据漂移信号。本模块的 ``hl7_count_by_patient`` /
``his_count_by_patient`` 与 ``merged_event`` per-patient 行数对比，思路一致，
只是把 concept 换成 patient + source 维度。
"""
from __future__ import annotations

from icu_polypharmacy_timeline.log import get_logger
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional

from icu_polypharmacy_timeline.db import (
    STATE_CONFIRMED,
    STATE_MERGED,
    STATE_PENDING_CONFIRM,
    STATE_WRITE_FAILED,
)


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# validation_status 字面量
VALIDATION_OK = "ok"
VALIDATION_ROW_COUNT_MISMATCH = "row_count_mismatch"
VALIDATION_MISSING_FIELD = "missing_field"
VALIDATION_STATE_INCONSISTENT = "state_inconsistent"
VALIDATION_INVALID = "invalid"  # 多重失败兜底

# merged_event.state 合法集合（COLLECTED 是 raw_event 默认态，
# 不应出现在 merged_event 内）
_VALID_MERGED_STATES: frozenset[str] = frozenset(
    {
        STATE_MERGED,
        STATE_PENDING_CONFIRM,
        STATE_CONFIRMED,
        STATE_WRITE_FAILED,
    }
)

# 必填字段（缺一即报 missing_field）
REQUIRED_MERGED_FIELDS: tuple[str, ...] = (
    "patient_id",
    "order_id",
    "drug_code_atc",
    "dose_value",
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class PatientCountMismatch:
    """单个 patient 的行数比对结果。"""

    patient_id: str
    merged_count: int
    hl7_count: int
    his_count: int

    @property
    def expected_count(self) -> int:
        return self.hl7_count + self.his_count

    @property
    def is_mismatch(self) -> bool:
        return self.merged_count != self.expected_count


@dataclass
class RowReason:
    """单行的失败原因（可多重）。"""

    missing_fields: List[str] = field(default_factory=list)
    invalid_state: bool = False
    row_count_mismatch: bool = False

    @property
    def is_invalid(self) -> bool:
        return bool(self.missing_fields) or self.invalid_state or self.row_count_mismatch


@dataclass
class ValidationReport:
    """三类校验的结构化汇总。"""

    total_rows: int = 0
    per_row_reasons: Dict[int, RowReason] = field(default_factory=dict)
    per_patient_mismatches: List[PatientCountMismatch] = field(default_factory=list)

    # ---- 派生统计 ----

    @property
    def ok_count(self) -> int:
        return sum(1 for r in self.per_row_reasons.values() if not r.is_invalid)

    @property
    def invalid_count(self) -> int:
        return sum(1 for r in self.per_row_reasons.values() if r.is_invalid)

    @property
    def missing_field_count(self) -> int:
        return sum(1 for r in self.per_row_reasons.values() if r.missing_fields)

    @property
    def state_inconsistent_count(self) -> int:
        return sum(1 for r in self.per_row_reasons.values() if r.invalid_state)

    @property
    def row_count_mismatch_count(self) -> int:
        return sum(1 for r in self.per_row_reasons.values() if r.row_count_mismatch)

    @property
    def invalid_merged_ids(self) -> List[int]:
        return [mid for mid, r in self.per_row_reasons.items() if r.is_invalid]

    @property
    def is_all_ok(self) -> bool:
        return self.invalid_count == 0 and not self.per_patient_mismatches


# ---------------------------------------------------------------------------
# 核心 API：validate_merged_vs_union
# ---------------------------------------------------------------------------


def validate_merged_vs_union(
    db_conn: sqlite3.Connection,
    hl7_count_by_patient: Mapping[str, int],
    his_count_by_patient: Mapping[str, int],
) -> ValidationReport:
    """三类校验：行数比对 + 字段非空 + 状态机一致性。

    参数
    ----
    db_conn : sqlite3.Connection
        已打开的 SQLite 连接（建议带 ``row_factory=sqlite3.Row``）。
    hl7_count_by_patient : Mapping[str, int]
        每个 patient 在 ``raw_event`` 内 ``source_type='HL7'`` 的行数；
        由 caller 按自家数据口径汇总后传入。
    his_count_by_patient : Mapping[str, int]
        每个 patient 在 ``raw_event`` 内 ``source_type='HIS'`` 的行数。

    返回
    ----
    ``ValidationReport``，结构化列出每类失败计数、per-patient 行数差异与
    每行失败原因。本函数**不**写库；由 ``mark_validation_status`` 落列。

    口径
    ----

    - ``merged_count[patient]`` vs ``hl7_count[patient] + his_count[patient]``
      不等 → 记一条 ``PatientCountMismatch``，且**该 patient 的所有行**打
      ``row_count_mismatch`` 原因；
    - 字段非空仅看 ``REQUIRED_MERGED_FIELDS``（patient_id / order_id /
      drug_code_atc / dose_value），其他列允许 NULL；
    - 状态机一致性看 ``state ∈ _VALID_MERGED_STATES``（排除 COLLECTED）。

    边界
    ----

    - 当 ``merged_event`` 表为空时返回 ``total_rows=0, is_all_ok=True``；
    - 当 patient 在 raw 侧有数据但 merged 侧缺失时，``merged_count=0`` 仍会
      触发 ``PatientCountMismatch``——可据此发现采集→合并之间的丢失。
    """
    rows = db_conn.execute(
        """
        SELECT id, patient_id, order_id, drug_code_atc, dose_value, state
        FROM merged_event
        """
    ).fetchall()

    report = ValidationReport(total_rows=len(rows))

    # ---- 1) per patient 行数比对 ----
    actual_count_by_patient: Dict[str, int] = {}
    for r in rows:
        pid = str(r["patient_id"] or "")
        if not pid:
            continue
        actual_count_by_patient[pid] = actual_count_by_patient.get(pid, 0) + 1

    all_patients = sorted(
        set(actual_count_by_patient)
        | set(hl7_count_by_patient)
        | set(his_count_by_patient)
    )
    for pid in all_patients:
        merged_n = actual_count_by_patient.get(pid, 0)
        hl7_n = int(hl7_count_by_patient.get(pid, 0))
        his_n = int(his_count_by_patient.get(pid, 0))
        if merged_n != hl7_n + his_n:
            report.per_patient_mismatches.append(
                PatientCountMismatch(
                    patient_id=pid,
                    merged_count=merged_n,
                    hl7_count=hl7_n,
                    his_count=his_n,
                )
            )

    mismatch_patients = {m.patient_id for m in report.per_patient_mismatches}

    # ---- 2) & 3) per row 字段非空 + 状态机一致性 ----
    for r in rows:
        mid = int(r["id"])
        reason = RowReason()

        missing = [f for f in REQUIRED_MERGED_FIELDS if r[f] is None]
        if missing:
            reason.missing_fields = missing

        state = str(r["state"] or "")
        if state not in _VALID_MERGED_STATES:
            reason.invalid_state = True

        pid = str(r["patient_id"] or "")
        if pid in mismatch_patients:
            reason.row_count_mismatch = True

        report.per_row_reasons[mid] = reason

    return report


# ---------------------------------------------------------------------------
# 核心 API：mark_validation_status
# ---------------------------------------------------------------------------


def _reason_to_status(reason: RowReason) -> str:
    """把 RowReason 折叠成 ``validation_status`` 列的字面量。"""
    if not reason.is_invalid:
        return VALIDATION_OK
    codes: List[str] = []
    if reason.missing_fields:
        codes.append(VALIDATION_MISSING_FIELD)
    if reason.invalid_state:
        codes.append(VALIDATION_STATE_INCONSISTENT)
    if reason.row_count_mismatch:
        codes.append(VALIDATION_ROW_COUNT_MISMATCH)
    if len(codes) == 1:
        return codes[0]
    return VALIDATION_INVALID


def mark_validation_status(
    db_conn: sqlite3.Connection,
    report: ValidationReport,
) -> int:
    """把 ``ValidationReport`` 写回 ``merged_event.validation_status``。

    口径
    ----

    - 通过行：``validation_status = 'ok'``；
    - 单类失败：``'missing_field'`` / ``'state_inconsistent'`` / ``'row_count_mismatch'``；
    - 多类失败：``'invalid'``（兜底，便于人工定位"多种问题叠加"）。

    返回
    ----
    实际 UPDATE 到的行数。
    """
    updated = 0
    for mid, reason in report.per_row_reasons.items():
        status = _reason_to_status(reason)
        db_conn.execute(
            "UPDATE merged_event SET validation_status = ? WHERE id = ?",
            (status, mid),
        )
        updated += 1
    db_conn.commit()
    return updated


# ---------------------------------------------------------------------------
# __all__
# ---------------------------------------------------------------------------


__all__ = [
    "VALIDATION_OK",
    "VALIDATION_ROW_COUNT_MISMATCH",
    "VALIDATION_MISSING_FIELD",
    "VALIDATION_STATE_INCONSISTENT",
    "VALIDATION_INVALID",
    "REQUIRED_MERGED_FIELDS",
    "PatientCountMismatch",
    "RowReason",
    "ValidationReport",
    "validate_merged_vs_union",
    "mark_validation_status",
]
