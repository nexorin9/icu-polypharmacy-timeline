"""多源 UNION 汇聚 + LEAD/LAG 窗口配对（仿 mimic-code ``vasoactive_agent.sql``）。

**核心思路**（对应 ``github_ref/mimic-code/mimic-iv/concepts/medication/vasoactive_agent.sql``）

仿 MIMIC-IV 项目的多药压活性药物时序聚合 SQL：

1. ``tm`` CTE —— ``SELECT stay_id, starttime AS vasotime FROM <每种药表>
   UNION DISTINCT ...``，把多源给药时间点合并成一张去重表。本模块对应
   ``merge_sources()`` 内：把 HL7 事件（``ParsedHL7Message.to_event_dict()``）
   与 HIS 视图行（``rows_to_events()`` 映射结果）拼成 polars DataFrame，再按
   ``(patient_id, order_id, effective_at, source_type)`` 联合去重（UNION DISTINCT
   语义：完全相同行只留一份；同 ``(patient_id, order_id, effective_at)`` 但
   ``source_type`` 不同——HL7 实时给药与 HIS 医嘱计划开立——视为独立事件，
   按时间排序的窗口里出现相邻）。

2. ``tm_lag`` CTE —— ``LEAD(vasotime) OVER (PARTITION BY stay_id ORDER BY vasotime)``
   构造下一时间点，从而形成 ``(starttime, endtime)`` 配对窗口。本模块对应
   ``merge_sources()`` 内 polars ``shift(-1)`` 算子（按 ``(patient_id, order_id)``
   分区按 ``effective_at`` 升序），产出 ``prev_effective_at``（LAG 语义，
   本模块选 LAG 而非 LEAD——ICU 给药监护关注"上一次执行距现在多久 / 剂量变化
   多少"——而 MIMIC 原 SQL 关心"该给药持续到何时"，本项目对应视图不同），
   并由相邻两行算 ``time_delta_min`` 与 ``dose_delta_pct``。

3. 后续左连接 + ``WHERE endtime IS NOT NULL`` 在原 SQL 里用于"移除每段最后一
   个无配对的虚窗"；本模块无需此过滤——窗口配对在源头对每行明确写出
   ``prev_*`` 列，未配对的行（首行）的 ``prev_*`` 为 ``None``，不污染下游
   突变检测（dose_delta_pct 为 NULL 时跳过比较即可）。

**保留原始 mimic-code 思路的要点**：

- **多源汇聚 → 单一时间线**：HL7（实时给药/执行回报）与 HIS（医嘱计划）
  同台配对，不分两张表；这是 mimic-code 7 个药表 UNION DISTINCT 同构推广。
- **窗口配对显式构造**：相邻两事件之间显式产出 ``prev_effective_at``、
  ``prev_dose_value``、``time_delta_min``、``dose_delta_pct``，不依赖下游
  重新计算。
- **分区键保持一阶可比较**：``(patient_id, order_id)`` 复合分区——
  HL7 路径可能缺 ``order_id``（个别 RAS^O17 字段缺失），缺失的
  ``order_id`` 用空串 + ``patient_id`` 单分区兜底，避免全部混作同一分区。

**与原 SQL 差异说明**（Step 2 不重复的调整）：

- 用 polars 算子（``with_columns`` + ``shift``）而非 BigQuery ``OVER``，
  避免 LAG/LEAD 方向反复纠结（ICU 视角 LAG 即可满足"上一次执行距今多久"）。
- 增量 4 列同时产出，便于下游 change_detect 一步读取而非再算。
- ``state`` 字段写入 ``MERGED``（与 ``db.upsert_merged_event`` 5 态白名单
  对齐），落库时通过触发器二次校验。
"""
from __future__ import annotations

from icu_polypharmacy_timeline.log import get_logger
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

import polars as pl

from icu_polypharmacy_timeline.db import (
    STATE_MERGED,
    upsert_merged_event,
    write_audit_log,
)


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 突变检测阈值（与 merge/change_detect 共享；本模块仅标出"hook 点"，
# 真正的 alert/alert_reason 写入由 change_detect 任务完成）
DOSE_JUMP_THRESHOLD_PCT: float = 0.30

# 突变告警 reason 字面量（与 change_detect 一致）
DOSE_JUMP_ALERT_REASON: str = "DOSE_JUMP_30PCT"

# merge_sources 输入事件必填字段（HL7 + HIS 同 schema 共享子集）
REQUIRED_ALIGN_FIELDS: tuple[str, ...] = (
    "patient_id",
    "order_id",
    "effective_at",
    "source_type",
    "dose_value",
)

# 落库列（与 merged_event schema 对齐）
PERSIST_COLUMNS: tuple[str, ...] = (
    "patient_id",
    "order_id",
    "sequence_no",
    "source_type",
    "arrival_at",
    "effective_at",
    "drug_code_atc",
    "drug_name",
    "dose_value",
    "dose_unit",
    "route_code",
    "prev_effective_at",
    "prev_dose_value",
    "time_delta_min",
    "dose_delta_pct",
    "alert",
    "alert_reason",
    "validation_status",
)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _coerce_iso(value: Any) -> Optional[str]:
    """HIS/ HL7 raw dict 里 effective_at 可能是 datetime / str，统一归一 ISO 8601 str。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, str):
        v = value.strip()
        if not v:
            return None
        # 已带时区或为 ISO 8601 字面量，原样返回；不强行重新 parse
        return v
    return str(value)


def _to_datetime_series(s: pl.Series) -> pl.Series:
    """字符串 ISO 8601 → ``Datetime`` 序列（polars 自动推断）。失败 → null。"""
    return s.str.strptime(pl.Datetime, format="%+", strict=False)


def _safe_to_float(x: Any) -> Optional[float]:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        try:
            return float(x.strip())
        except (TypeError, ValueError):
            return None
    return None


# ---------------------------------------------------------------------------
# 核心 API
# ---------------------------------------------------------------------------


def merge_sources(
    hl7_events: Sequence[Dict[str, Any]],
    his_rows: Sequence[Dict[str, Any]],
    *,
    arrival_at: Optional[str] = None,
) -> pl.DataFrame:
    """HL7 + HIS 多源 UNION DISTINCT + LEAD/LAG 窗口配对。

    参数
    ----
    hl7_events : list of dict
        ``ParsedHL7Message.to_event_dict()`` 形态事件，每项含 ``patient_id`` /
        ``order_id`` / ``effective_at`` / ``dose_value`` 等字段。
    his_rows : list of dict
        ``rows_to_events()`` 形态事件，schema 与 ``hl7_events`` 对齐。
    arrival_at : str | None
        本批事件的统一到达时间戳（ISO 8601 UTC）。缺省取"现在"。

    返回
    ----
    ``polars.DataFrame``，列含：

    - ``patient_id`` / ``order_id`` —— 复合分区键
    - ``sequence_no`` —— per (patient_id, order_id) 自增（按 effective_at 升序）
    - ``source_type`` —— HL7 / HIS
    - ``arrival_at`` —— 到达 DB 的时间（统一本批值）
    - ``effective_at`` —— 业务事件时间（多源对齐主键）
    - ``drug_code_atc`` / ``drug_name`` / ``dose_value`` / ``dose_unit`` / ``route_code``
    - ``prev_effective_at`` —— LAG 算子：同一 (patient_id, order_id) 上一次 effective_at
    - ``prev_dose_value`` —— LAG 算子：上一次 dose_value
    - ``time_delta_min`` —— (effective_at - prev_effective_at) / 60 秒（分钟）
    - ``dose_delta_pct`` —— (dose - prev_dose) / prev_dose；首行或 prev_dose 缺失为 None
    - ``alert`` / ``alert_reason`` —— 突变钩子列（默认 0 / None，change_detect 任务回填）

    口径
    ----

    1. ``UNION DISTINCT`` 语义：``(patient_id, order_id, effective_at, source_type,
       dose_value, dose_unit)`` 完全相同的行只保留一份（同一 HL7 重发或 HIS 重
       轮询导致的同语义行聚合）。
    2. ``(patient_id, order_id)`` 复合分区 + 按 ``effective_at`` 升序窗口；
       ``order_id`` 为空字符串（HL7 路径偶发）时退化为单 ``patient_id`` 分区，
       避免全 ICU 病区混作一个分区。
    3. 同一 ``(patient_id, order_id, effective_at)`` 但 ``source_type`` 不同
       （HL7 实时给药 + HIS 医嘱计划开立）视为两个独立事件，按各自时间落
       入窗口，剂量差可正可负。
    """
    arrival_ts = arrival_at or datetime.now(timezone.utc).isoformat()

    # ---- 1) HL7 + HIS → 统一事件行 ----
    rows: List[Dict[str, Any]] = []
    for src in (hl7_events, his_rows):
        for evt in src or []:
            if not isinstance(evt, dict):
                continue
            rows.append(
                {
                    "patient_id": str(evt.get("patient_id") or "").strip() or None,
                    "order_id": str(evt.get("order_id") or "").strip() or "",
                    "source_type": str(evt.get("source_type") or "").strip() or None,
                    "effective_at": _coerce_iso(evt.get("effective_at")),
                    "arrival_at": arrival_ts,
                    "drug_code_atc": evt.get("drug_code_atc"),
                    "drug_name": evt.get("drug_name"),
                    "dose_value": _safe_to_float(evt.get("dose_value")),
                    "dose_unit": evt.get("dose_unit"),
                    "route_code": evt.get("route_code"),
                }
            )

    if not rows:
        # 显式返回带全部列的空 DataFrame，schema 完整便于下游 select
        return _empty_aligned_frame()

    # ---- 2) polars DataFrame + UNION DISTINCT 去重 ----
    df = pl.DataFrame(rows, infer_schema_length=len(rows) or 1)

    # 必要列缺失保护（空表/异常输入）
    if "effective_at" not in df.columns or "patient_id" not in df.columns:
        return _empty_aligned_frame()

    # 丢弃 patient_id 缺失的行（无合并键可挂）
    df = df.filter(pl.col("patient_id").is_not_null() & (pl.col("patient_id") != ""))
    if df.is_empty():
        return _empty_aligned_frame()

    # 联合去重：mimic-code UNION DISTINCT 语义。keep='first' 与 BigQuery 默认
    # 行为接近（同 GROUP BY 折叠时取出现首条；多源到达顺序由 rows 列表决定）。
    dedup_cols = [
        "patient_id",
        "order_id",
        "effective_at",
        "source_type",
        "dose_value",
        "dose_unit",
    ]
    # polars 0.20+ 才有 unique(subset=...)，兼容写法：先 sort 再 group_by head
    df = (
        df.sort(["patient_id", "order_id", "effective_at", "source_type"])
        .unique(subset=dedup_cols, keep="first", maintain_order=False)
    )

    # ---- 3) effective_at → Datetime 临时列（窗口排序需要） ----
    df = df.with_columns(
        _to_datetime_series(pl.col("effective_at").cast(pl.Utf8)).alias("_effective_at_dt")
    )
    # 不可解析时间（解析失败为 null）排到分区末尾（NULLS LAST）
    df = df.with_columns(
        pl.when(pl.col("_effective_at_dt").is_null())
        .then(1)
        .otherwise(0)
        .alias("_null_ts")
    )
    df = df.sort(
        ["patient_id", "order_id", "_null_ts", "_effective_at_dt"],
        nulls_last=True,
    )

    # ---- 4) 复合分区键（order_id 缺失时退化单 patient 分区） ----
    df = df.with_columns(
        pl.when((pl.col("order_id").is_null()) | (pl.col("order_id") == ""))
        .then(pl.col("patient_id") + "|")
        .otherwise(pl.col("patient_id") + "|" + pl.col("order_id"))
        .alias("_partition_key")
    )

    # ---- 5) LAG 窗口（仿 tm_lag CTE）：按分区 + 时间升序取上一行 ----
    df = df.with_columns(
        [
            pl.col("effective_at").shift(1).over("_partition_key", order_by="_effective_at_dt").alias(
                "prev_effective_at"
            ),
            pl.col("dose_value").shift(1).over("_partition_key", order_by="_effective_at_dt").alias(
                "prev_dose_value"
            ),
            pl.col("_effective_at_dt")
            .shift(1)
            .over("_partition_key", order_by="_effective_at_dt")
            .alias("_prev_effective_at_dt"),
        ]
    )

    # ---- 6) 算 time_delta_min / dose_delta_pct ----
    df = df.with_columns(
        [
            # 分钟：当前 dt - 上一 dt，秒数 / 60。空 → null
            (
                (pl.col("_effective_at_dt") - pl.col("_prev_effective_at_dt")).dt.total_seconds()
                / 60.0
            ).alias("time_delta_min"),
        ]
    )

    df = df.with_columns(
        [
            pl.when(
                pl.col("prev_dose_value").is_not_null()
                & (pl.col("prev_dose_value") != 0)
                & pl.col("dose_value").is_not_null()
            )
            .then((pl.col("dose_value") - pl.col("prev_dose_value")) / pl.col("prev_dose_value"))
            .otherwise(None)
            .alias("dose_delta_pct"),
        ]
    )

    # ---- 7) sequence_no：per (patient_id, order_id) 自增（与 db UNIQUE 对齐） ----
    # polars 2.0+：用 with_row_index（默认列名 'index'，与 pandas 风格一致）
    df = df.with_row_index(name="_row_idx", offset=0)
    # 同一 (patient_id, order_id) 内按 _row_idx 顺序编号（已是按 effective_at 升序）
    df = df.with_columns(
        pl.col("_row_idx").cum_count().over("_partition_key").alias("sequence_no")
    )

    # ---- 8) alert / alert_reason / validation_status 钩子列（默认值，change_detect 回填） ----
    df = df.with_columns(
        [
            pl.lit(0, dtype=pl.Int8).alias("alert"),
            pl.lit(None, dtype=pl.Utf8).alias("alert_reason"),
            pl.lit("ok", dtype=pl.Utf8).alias("validation_status"),
        ]
    )

    # ---- 9) 列顺序规整（与 db schema 字段对齐） ----
    final_cols = list(PERSIST_COLUMNS)
    for c in final_cols:
        if c not in df.columns:
            df = df.with_columns(pl.lit(None).alias(c))

    df = df.select(final_cols)
    return df


def _empty_aligned_frame() -> pl.DataFrame:
    """返回空表（schema 与 persist_merged 入参一致）。"""
    schema = {c: pl.Utf8 for c in PERSIST_COLUMNS}
    # sequence_no / dose_value / time_delta_min / dose_delta_pct / alert 需数值列
    schema["sequence_no"] = pl.Int64
    schema["dose_value"] = pl.Float64
    schema["prev_dose_value"] = pl.Float64
    schema["time_delta_min"] = pl.Float64
    schema["dose_delta_pct"] = pl.Float64
    schema["alert"] = pl.Int8
    return pl.DataFrame(schema=schema)


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------


def persist_merged(
    merged_df: pl.DataFrame,
    db_conn: Optional[sqlite3.Connection] = None,
    *,
    actor: str = "align",
) -> List[int]:
    """把 ``merge_sources()`` 产物写入 ``merged_event``（state=MERGED）。

    参数
    ----
    merged_df : pl.DataFrame
        ``merge_sources()`` 输出（schema 须与 PERSIST_COLUMNS 对齐）。
    db_conn : sqlite3.Connection | None
        可选：显式传入连接；缺省走 ``db.upsert_merged_event`` 模块级连接池。
    actor : str
        审计日志 actor（默认 'align'，与 state.py actor 命名一致）。

    返回
    ----
    list of int —— 每行写入后返回的 ``merged_event.id``（rowid）。

    口径
    ----

    1. 沿用 ``db.upsert_merged_event`` 的 ``ON CONFLICT(patient_id, order_id,
       sequence_no) DO UPDATE`` 语义：相同 (patient_id, order_id, sequence_no)
       的合并行可幂等重写，不产生重复行。
    2. NaN / null 数值统一 ``None`` 传入 SQLite；polars Float64 NaN 不会进入
       ``upsert_merged_event``（转 Python 之前已 ``fill_null(None)``）。
    3. 每行写完后追加 ``audit_log``（actor='align'，from_state=COLLECTED，
       to_state=MERGED，entity_type=merged_event）。
    """
    if merged_df is None or merged_df.is_empty():
        return []

    ids: List[int] = []

    # polars → list of dict（逐行调 upsert_merged_event；不批量执行以保留触发器
    # 单行校验语义与 audit_log 单条记录）。
    for row in merged_df.iter_rows(named=True):
        # 数值 NaN → None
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
        ids.append(new_id)

        # 单条 audit_log：align 模块把 raw → merged 的转换留痕
        try:
            write_audit_log(
                actor=actor,
                entity_type="merged_event",
                entity_id=new_id,
                order_id=str(row.get("order_id") or ""),
                from_state="COLLECTED",
                to_state=STATE_MERGED,
                payload_sha256=None,
                note=f"merge_sources sequence_no={int(row.get('sequence_no') or 0)}",
            )
        except Exception as e:  # pragma: no cover - 审计失败不阻塞主流程
            logger.warning(
                "audit_log write failed for merged_event.id=%s: %s", new_id, e
            )

    return ids


__all__ = [
    "merge_sources",
    "persist_merged",
    "DOSE_JUMP_THRESHOLD_PCT",
    "DOSE_JUMP_ALERT_REASON",
    "REQUIRED_ALIGN_FIELDS",
    "PERSIST_COLUMNS",
]
