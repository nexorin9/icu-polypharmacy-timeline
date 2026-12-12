"""剂量节律突变检测（连续两次医嘱变化 ≥30% 触发）。

**核心职责**

对 ``merge/align.py`` 已经写好的 ``merged_event`` 表 / DataFrame
（``merge_sources()`` 产物），按 ``(patient_id, drug_code_atc)`` 分区 +
``effective_at`` 升序，对相邻两行算::

    abs(dose_n - dose_{n-1}) / abs(dose_{n-1})

当该比值 **≥ 30%**（默认阈值 ``DOSE_JUMP_THRESHOLD_PCT = 0.30``）时，标记::

    alert        = 1
    alert_reason = "DOSE_JUMP_30PCT"

并通过 ``update_alerts_in_db()`` 回写到 ``merged_event`` 表的
``alert`` / ``alert_reason`` 列（沿用 ``db.upsert_merged_event`` 的
``ON CONFLICT(patient_id, order_id, sequence_no) DO UPDATE`` 幂等语义），
UI 端按设计令牌 ``#E74C3C``（alert）高亮这一行（对应后续 task
"alert 渲染与色板应用"）。

**为什么不复用 ``merge_sources`` 的 ``dose_delta_pct`` 列**

- ``merge_sources`` 按 ``(patient_id, order_id)`` 复合分区计算
  ``dose_delta_pct``；本模块按 ``(patient_id, drug_code_atc)`` 分区——
  同一患者同一药品的多次医嘱修订 / 补开（order_id 不同）也应当纳入
  剂量节律观察，不应被 order_id 边界切断。
- ``merge_sources`` 在 ``order_id`` 缺失时退化为单 ``patient_id`` 分区，
  与本模块"按药品"语义不一致。

因此 ``detect_dose_changes()`` 在 detect 阶段重算一遍相邻差值，不依赖
``dose_delta_pct`` 列；最终仍写到 ``merged_event.alert`` / ``alert_reason``。

**边界**

1. **首行**：分区内第一行无前驱，不触发告警；
2. **prev_dose 缺失或为 0**（HL7/HIS 偶发空字段）→ 跳过告警，避免除零；
3. **dose_delta_pct 为负（剂量下调）**：本模块按"绝对变化幅度"判定，
   7→5 与 5→7 都触发 40% 告警（临床意义：剂量骤降同样需要关注）。
4. **单行 / 空表 DataFrame**：返回 schema 完整空表 / 入参不变，全部
   ``alert=0``，``alert_reason=None``。

**模块依赖**

- 阈值与 reason 字面量由 ``merge/align.py`` 集中导出，本模块
  ``from icu_polypharmacy_timeline.merge.align import DOSE_JUMP_THRESHOLD_PCT,
  DOSE_JUMP_ALERT_REASON`` 复用，避免字面量散落。
- 落库走 ``db.upsert_merged_event``（已含状态机白名单 + audit_log 触发），
  本模块不直接 ``INSERT`` / ``UPDATE``。
"""
from __future__ import annotations

from icu_polypharmacy_timeline.log import get_logger
import sqlite3
from typing import Any, List, Optional

import polars as pl

from icu_polypharmacy_timeline.db import (
    STATE_MERGED,
    upsert_merged_event,
)
from icu_polypharmacy_timeline.merge.align import (
    DOSE_JUMP_ALERT_REASON,
    DOSE_JUMP_THRESHOLD_PCT,
    _to_datetime_series,
)


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 核心 API 1：detect_dose_changes
# ---------------------------------------------------------------------------


def detect_dose_changes(
    merged_df: pl.DataFrame,
    threshold_pct: float = DOSE_JUMP_THRESHOLD_PCT,
) -> pl.DataFrame:
    """对 merged_df 按 (patient_id, drug_code_atc) 分区 + effective_at 升序算
    剂量突变（默认 ≥30%），输出新增 ``alert`` (Int8) 与 ``alert_reason``
    (Utf8) 列；其余列原样保留。

    参数
    ----
    merged_df : polars.DataFrame
        ``merge_sources()`` / ``persist_merged()`` 后的 DataFrame；
        必含列：``patient_id`` / ``drug_code_atc`` / ``dose_value`` /
        ``effective_at``；其余列（``order_id`` / ``sequence_no`` /
        ``source_type`` / ``arrival_at`` / ``drug_name`` / ``dose_unit`` /
        ``route_code`` / ``prev_effective_at`` / ``prev_dose_value`` /
        ``time_delta_min`` / ``dose_delta_pct`` / ``validation_status``）
        原样透传，便于 ``update_alerts_in_db()`` 整行回写。
    threshold_pct : float
        突变阈值（默认 0.30）；若传入负数取绝对值（容错）。

    返回
    ----
    ``polars.DataFrame``，schema 与入参一致，``alert`` / ``alert_reason``
    两列被覆写为 detect 结果（首行 / prev_dose 缺失时 ``alert=0`` /
    ``alert_reason=None``）。
    """
    # ---- 1) 空表 / 缺必填列 → 返回 schema 完整空表 ----
    if merged_df is None or merged_df.is_empty():
        return _empty_alert_frame()

    required = ("patient_id", "drug_code_atc", "dose_value", "effective_at")
    missing = [c for c in required if c not in merged_df.columns]
    if missing:
        logger.warning("detect_dose_changes: missing required columns %s", missing)
        return _empty_alert_frame()

    # 容错：负阈值 → 取绝对值
    if threshold_pct < 0:
        logger.warning(
            "detect_dose_changes: negative threshold_pct=%s, using abs value",
            threshold_pct,
        )
        threshold_pct = abs(threshold_pct)

    df = merged_df

    # ---- 2) 内部 datetimelike 列（polars 窗口排序需要） ----
    df = df.with_columns(
        _to_datetime_series(pl.col("effective_at").cast(pl.Utf8)).alias(
            "_effective_at_dt"
        )
    )
    df = df.with_columns(
        pl.when(pl.col("_effective_at_dt").is_null())
        .then(1)
        .otherwise(0)
        .alias("_null_ts")
    )

    # ---- 3) 复合分区键：patient_id + drug_code_atc ----
    # drug_code_atc 可能为 null（HL7 偶发），用 "" 兜底；分区仍按药品分隔
    df = df.with_columns(
        (
            pl.col("patient_id").cast(pl.Utf8).fill_null("")
            + "|"
            + pl.col("drug_code_atc").cast(pl.Utf8).fill_null("")
        ).alias("_detect_partition")
    )

    # ---- 4) 按分区 + 时间升序排 ----
    df = df.sort(
        ["_detect_partition", "_null_ts", "_effective_at_dt"],
        nulls_last=True,
    )

    # ---- 5) LAG：按分区取上一行 dose_value ----
    df = df.with_columns(
        pl.col("dose_value")
        .shift(1)
        .over("_detect_partition", order_by="_effective_at_dt")
        .alias("_prev_dose")
    )

    # ---- 6) 算 abs(dose - prev) / abs(prev)；prev 缺失或 0 → null（不告警） ----
    df = df.with_columns(
        pl.when(
            pl.col("_prev_dose").is_not_null()
            & (pl.col("_prev_dose") != 0)
            & pl.col("dose_value").is_not_null()
        )
        .then(
            (pl.col("dose_value") - pl.col("_prev_dose")).abs()
            / pl.col("_prev_dose").abs()
        )
        .otherwise(None)
        .alias("_abs_delta_pct")
    )

    # ---- 7) 标记 alert（首行 _abs_delta_pct 为 null → 0 / None） ----
    df = df.with_columns(
        pl.when(
            pl.col("_abs_delta_pct").is_not_null()
            & (pl.col("_abs_delta_pct") >= threshold_pct)
        )
        .then(pl.lit(1, dtype=pl.Int8))
        .otherwise(pl.lit(0, dtype=pl.Int8))
        .alias("alert"),
        pl.when(
            pl.col("_abs_delta_pct").is_not_null()
            & (pl.col("_abs_delta_pct") >= threshold_pct)
        )
        .then(pl.lit(DOSE_JUMP_ALERT_REASON, dtype=pl.Utf8))
        .otherwise(pl.lit(None, dtype=pl.Utf8))
        .alias("alert_reason"),
    )

    # ---- 8) 清理内部列 ----
    drop_cols = [
        c
        for c in (
            "_effective_at_dt",
            "_null_ts",
            "_detect_partition",
            "_prev_dose",
            "_abs_delta_pct",
        )
        if c in df.columns
    ]
    if drop_cols:
        df = df.drop(drop_cols)

    return df


def _empty_alert_frame() -> pl.DataFrame:
    """返回与 ``detect_dose_changes`` 输出一致的空表 schema。"""
    return pl.DataFrame(
        schema={
            "patient_id": pl.Utf8,
            "order_id": pl.Utf8,
            "sequence_no": pl.Int64,
            "source_type": pl.Utf8,
            "arrival_at": pl.Utf8,
            "effective_at": pl.Utf8,
            "drug_code_atc": pl.Utf8,
            "drug_name": pl.Utf8,
            "dose_value": pl.Float64,
            "dose_unit": pl.Utf8,
            "route_code": pl.Utf8,
            "prev_effective_at": pl.Utf8,
            "prev_dose_value": pl.Float64,
            "time_delta_min": pl.Float64,
            "dose_delta_pct": pl.Float64,
            "alert": pl.Int8,
            "alert_reason": pl.Utf8,
            "validation_status": pl.Utf8,
        }
    )


# ---------------------------------------------------------------------------
# 核心 API 2：update_alerts_in_db
# ---------------------------------------------------------------------------


def update_alerts_in_db(
    alerts_df: pl.DataFrame,
    db_conn: Optional[sqlite3.Connection] = None,
    *,
    actor: str = "change_detect",
) -> List[int]:
    """把 ``detect_dose_changes()`` 输出中 ``alert=1`` 的行回写到 ``merged_event``。

    参数
    ----
    alerts_df : polars.DataFrame
        ``detect_dose_changes()`` 输出（schema 与 PERSIST_COLUMNS 对齐）。
    db_conn : sqlite3.Connection | None
        可选：显式传入连接；缺省走 ``db.upsert_merged_event`` 模块级连接池。
        （当前实现统一走连接池，``db_conn`` 参数保留以对齐 ``persist_merged``
        签名，便于未来批量化扩展。）
    actor : str
        审计日志 actor（默认 ``change_detect``）。

    返回
    ----
    list of int —— 每条回写后 ``merged_event.id``（rowid）。

    口径
    ----

    1. 沿用 ``db.upsert_merged_event`` 的 ``ON CONFLICT(patient_id, order_id,
       sequence_no) DO UPDATE`` 幂等语义：同一行重复调用只更新 ``alert`` /
       ``alert_reason`` 列。
    2. 只回写 ``alert=1`` 的行，``alert=0`` 行直接跳过（避免无意义 IO；
       若入参未 detect 过则整表无 alert，跳过即可）。
    3. 必填键缺失（``patient_id`` / ``sequence_no``）→ 跳过该行（记录 warn，
       不抛异常）；这是防御性检查，正常 ``merge_sources`` 路径不会触发。
    4. NaN / null 数值统一 ``None`` 传入 SQLite。
    """
    if alerts_df is None or alerts_df.is_empty():
        return []

    if "alert" not in alerts_df.columns:
        return []

    alert_rows_df = alerts_df.filter(pl.col("alert") == 1)
    if alert_rows_df.is_empty():
        return []

    updated_ids: List[int] = []

    for row in alert_rows_df.iter_rows(named=True):
        # 必填键缺失 → 跳过
        if not row.get("patient_id") or row.get("sequence_no") is None:
            logger.warning(
                "update_alerts_in_db: skip row missing patient_id/sequence_no: %s",
                {k: row.get(k) for k in ("patient_id", "order_id", "sequence_no")},
            )
            continue

        def _clean(v: Any) -> Any:
            if v is None:
                return None
            if isinstance(v, float) and v != v:  # NaN
                return None
            return v

        new_id = upsert_merged_event(
            patient_id=str(row.get("patient_id") or ""),
            order_id=str(row.get("order_id") or ""),
            sequence_no=int(row.get("sequence_no") or 0),
            source_type=str(row.get("source_type") or ""),
            arrival_at=str(row.get("arrival_at") or ""),
            effective_at=str(row.get("effective_at") or ""),
            drug_code_atc=_clean(row.get("drug_code_atc")),
            drug_name=_clean(row.get("drug_name")),
            dose_value=_clean(row.get("dose_value")),
            dose_unit=_clean(row.get("dose_unit")),
            route_code=_clean(row.get("route_code")),
            prev_effective_at=_clean(row.get("prev_effective_at")),
            prev_dose_value=_clean(row.get("prev_dose_value")),
            time_delta_min=_clean(row.get("time_delta_min")),
            dose_delta_pct=_clean(row.get("dose_delta_pct")),
            alert=bool(int(row.get("alert") or 0)),
            alert_reason=_clean(row.get("alert_reason")),
            validation_status=_clean(row.get("validation_status")) or "ok",
            state=STATE_MERGED,
        )
        updated_ids.append(new_id)

    logger.info(
        "update_alerts_in_db: refreshed %d merged_event row(s) (actor=%s)",
        len(updated_ids),
        actor,
    )
    return updated_ids


__all__ = [
    "detect_dose_changes",
    "update_alerts_in_db",
]
