"""HL7 + HIS 多源合并层（仿 mimic-code ``vasoactive_agent.sql``）。

当前子包职责：

- ``align`` —— ``merge_sources(hl7_events, his_rows)`` 用 polars 在内存做
  ``UNION DISTINCT`` + ``LEAD/LAG`` 窗口配对（``PARTITION BY patient_id, order_id
  ORDER BY effective_at``），算相邻给药时间差与剂量差；
  ``persist_merged(merged_df, db_conn)`` 把结果落 ``merged_event`` 表（state=MERGED）。

- ``change_detect`` —— ``detect_dose_changes(merged_df)`` 在 ``merged_event``
  同一行上按 ``(patient_id, drug_code_atc)`` 重算 LAG 剂量差，``abs(dose_n -
  dose_{n-1}) / abs(dose_{n-1}) >= 0.30`` 时把该行 ``alert=1`` /
  ``alert_reason='DOSE_JUMP_30PCT'``；
  ``update_alerts_in_db(alerts_df)`` 仅回写 ``alert=1`` 的行到 ``merged_event``。
  阈值与 reason 字面量集中定义在 ``align.DOSE_JUMP_THRESHOLD_PCT`` /
  ``align.DOSE_JUMP_ALERT_REASON``，本模块直接复用。

仿 ``vasoactive_agent.sql``（``tm`` CTE 用 ``UNION DISTINCT`` 汇聚多源时间点，
``tm_lag`` CTE 用 ``LEAD(vasotime) OVER (PARTITION BY stay_id ORDER BY vasotime)``
构造相邻窗口）—— 思路保留，但**用 polars 算子实现而非 SQL**，并按本项目
``merged_event`` schema 增加剂量差（``dose_delta_pct``）与突变检测钩子。
"""
from icu_polypharmacy_timeline.merge.align import (
    DOSE_JUMP_ALERT_REASON,
    DOSE_JUMP_THRESHOLD_PCT,
    PERSIST_COLUMNS,
    REQUIRED_ALIGN_FIELDS,
    merge_sources,
    persist_merged,
)
from icu_polypharmacy_timeline.merge.change_detect import (
    detect_dose_changes,
    update_alerts_in_db,
)
from icu_polypharmacy_timeline.merge.event_order import (
    ALLOWED_SOURCE_TYPES,
    REQUIRED_ORDER_FIELDS,
    SOURCE_HIS,
    SOURCE_HL7,
    order_events,
    persist_event_order,
)
from icu_polypharmacy_timeline.merge.validate import (
    REQUIRED_MERGED_FIELDS,
    VALIDATION_INVALID,
    VALIDATION_MISSING_FIELD,
    VALIDATION_OK,
    VALIDATION_ROW_COUNT_MISMATCH,
    VALIDATION_STATE_INCONSISTENT,
    PatientCountMismatch,
    RowReason,
    ValidationReport,
    mark_validation_status,
    validate_merged_vs_union,
)

__all__ = [
    "merge_sources",
    "persist_merged",
    "detect_dose_changes",
    "update_alerts_in_db",
    "order_events",
    "persist_event_order",
    "validate_merged_vs_union",
    "mark_validation_status",
    "ValidationReport",
    "PatientCountMismatch",
    "RowReason",
    "VALIDATION_OK",
    "VALIDATION_ROW_COUNT_MISMATCH",
    "VALIDATION_MISSING_FIELD",
    "VALIDATION_STATE_INCONSISTENT",
    "VALIDATION_INVALID",
    "REQUIRED_ALIGN_FIELDS",
    "REQUIRED_ORDER_FIELDS",
    "REQUIRED_MERGED_FIELDS",
    "DOSE_JUMP_THRESHOLD_PCT",
    "DOSE_JUMP_ALERT_REASON",
    "PERSIST_COLUMNS",
    "SOURCE_HL7",
    "SOURCE_HIS",
    "ALLOWED_SOURCE_TYPES",
]
