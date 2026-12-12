"""多源到达时间排序（仿 mimic-code 强结构切分思路）。

**核心职责**

在 HL7 解析输出与 HIS 视图行归一化后（两者 schema 已对齐为 ``source_type``/
``patient_id``/``order_id``/``effective_at`` 等公共子集），按以下规则对多源
事件做**显式结构化切分**——这是 ``merge/align.py`` 的窄版前序：

1. 主键 ``(patient_id, order_id, effective_at)`` 升序排序；
2. 同 ``effective_at`` 时按 ``arrival_at``（多源到达时间）升序——保证 HL7 实时
   给药先于 HIS 医嘱计划（同分钟窗口内也能区分先后）；
3. 排序后按 ``(patient_id, order_id)`` 复合分区给每行打 ``sequence_no``，自 1
   起单调递增；
4. ``source_type``（``'HL7'`` 或 ``'HIS'``）保留作为下游 UNION DISTINCT 与
   LEAD/LAG 窗口的分组依据；
5. 排序结果落 ``merged_event``（``state=MERGED``），由 ``merge/align.py`` 在
   同一行上再算 ``prev_*``/``time_delta_min``/``dose_delta_pct`` 列。

**仿 section_parser 的"强结构切分"**：section_parser 对 MIMIC 报告按 anchor
点切分 header/section/footer 三段（本项目对应 HL7 segment），本模块的"切分"
体现在：把多源到达时间排成**可重放、可对照的稳定顺序**，下游窗口配对算子
（``merge/align.py``）可以**对每行回溯**"上一行是哪一条、几点到的、来源
HL7 还是 HIS"——任何重排都不破坏序列号连续性。

**与 ``merge/align.py`` 的边界**

- 本模块只做"排序 + 排序号 + 落库"，不计算 ``prev_*``/``time_delta_min``/
  ``dose_delta_pct``，那是 ``align`` 的职责；
- 本模块不调用 ``db.upsert_merged_event`` 的全部列（仅 7 列核心：``patient_id``/
  ``order_id``/``sequence_no``/``source_type``/``arrival_at``/``effective_at``/
  ``state``），完整 17 列由 ``align.persist_merged`` 落库时一次性写入（带
  ``ON CONFLICT(patient_id, order_id, sequence_no) DO UPDATE``，因此本模块
  先写入的 sequence_no 在 align 后续落库时会被同号覆盖为更完整列）——这是
  工程上"先建次序、再补齐窗口"的两段式工作流。

**多源到达时间排序的临床语义**：ICU 给药监护关注"上次执行距现在多久 / 剂量
变化多少"——``arrival_at`` 记录的是**事件被本系统收到**的时间（不是业务
时间），用于在同分钟多源到达时确定先后。``effective_at`` 是业务时间（HL7
的给药实际执行时间、HIS 的医嘱计划开立时间），是窗口配对主键。

**为什么不直接调 ``merge_sources``**：``merge_sources`` 一次性把 UNION DISTINCT
+ LEAD/LAG + 落库全做了，单测里看不出"排序"这一阶段的失败；本模块独立可
测，专门覆盖**排序**这一段的边界（同 effective_at 的 arrival 次序、sequence_no
唯一性、跨 patient 不串扰）。
"""
from __future__ import annotations

from icu_polypharmacy_timeline.log import get_logger
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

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


# 多源事件 source_type 字面量（与 align.py 保持一致）
SOURCE_HL7: str = "HL7"
SOURCE_HIS: str = "HIS"
ALLOWED_SOURCE_TYPES: frozenset[str] = frozenset({SOURCE_HL7, SOURCE_HIS})


# event_order 输入事件必填字段（HL7 + HIS 同 schema 共享子集）
REQUIRED_ORDER_FIELDS: tuple[str, ...] = (
    "patient_id",
    "order_id",
    "effective_at",
    "source_type",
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
        return v
    return str(value)


def _coerce_arrival(value: Any, default: str) -> str:
    """arrival_at 必填，缺省取调用方传入的 default（一般是"现在"）。"""
    v = _coerce_iso(value)
    return v if v else default


# ---------------------------------------------------------------------------
# 核心 API：order_events
# ---------------------------------------------------------------------------


def order_events(
    hl7_events: Sequence[Dict[str, Any]],
    his_rows: Sequence[Dict[str, Any]],
    *,
    arrival_at: Optional[str] = None,
) -> pl.DataFrame:
    """HL7 + HIS 多源事件按 (patient_id, order_id, effective_at) 升序排序。

    参数
    ----
    hl7_events : list of dict
        ``ParsedHL7Message.to_event_dict()`` 形态事件。
    his_rows : list of dict
        ``rows_to_events()`` 形态事件，schema 与 ``hl7_events`` 对齐。
    arrival_at : str | None
        本批事件的统一到达时间戳（ISO 8601 UTC）。缺省取"现在"。

    返回
    ----
    ``polars.DataFrame``，列含：

    - ``patient_id`` / ``order_id`` —— 复合分区键
    - ``effective_at`` —— 业务事件时间（主排序键）
    - ``arrival_at`` —— 多源到达时间（次排序键）
    - ``source_type`` —— ``HL7`` / ``HIS``
    - ``sequence_no`` —— per ``(patient_id, order_id)`` 自 1 起单调递增

    排序规则
    --------

    1. 主键：``(patient_id, order_id, effective_at)`` 升序；
    2. 次键：同 ``(patient_id, order_id, effective_at)`` 时按 ``arrival_at`` 升序；
    3. ``sequence_no`` 按 ``(patient_id, order_id)`` 分区自 1 起分配。

    口径
    ----

    - ``order_id`` 为空字符串时，``(patient_id, order_id)`` 退化为单 ``patient_id``
      分区——避免全部空 order_id 混作一个分区。
    - ``effective_at`` 缺失或为 ``None`` 的事件会被丢弃（无主键可挂）。
    - ``patient_id`` 缺失的事件也会被丢弃。
    - ``source_type`` 不在 ``{HL7, HIS}`` 集合内的事件会被丢弃（数据脏行兜底）。
    """
    arrival_ts = arrival_at or datetime.now(timezone.utc).isoformat()

    rows: List[Dict[str, Any]] = []
    for src in (hl7_events, his_rows):
        for evt in src or []:
            if not isinstance(evt, dict):
                continue
            source = str(evt.get("source_type") or "").strip()
            if source not in ALLOWED_SOURCE_TYPES:
                continue
            patient = str(evt.get("patient_id") or "").strip()
            if not patient:
                continue
            eff = _coerce_iso(evt.get("effective_at"))
            if not eff:
                continue
            order = str(evt.get("order_id") or "").strip()
            arr = _coerce_arrival(evt.get("arrival_at"), arrival_ts)
            rows.append(
                {
                    "patient_id": patient,
                    "order_id": order,
                    "effective_at": eff,
                    "arrival_at": arr,
                    "source_type": source,
                }
            )

    if not rows:
        return _empty_ordered_frame()

    df = pl.DataFrame(rows)

    # ---- 1) 主键 (patient_id, order_id, effective_at) 升序 + 次键 arrival_at 升序 ----
    df = df.sort(
        ["patient_id", "order_id", "effective_at", "arrival_at"],
        descending=[False, False, False, False],
        nulls_last=True,
    )

    # ---- 2) (patient_id, order_id) 分区 sequence_no 自 1 起 ----
    # polars cum_count over partition —— window function with row index
    df = df.with_columns(
        pl.col("patient_id")
        .cum_count()
        .over(["patient_id", "order_id"])
        .alias("sequence_no")
    )

    # ---- 3) 校验 sequence_no 唯一性 + per (patient_id, order_id) 自 1 起 ----
    seq = df.get_column("sequence_no").to_list()
    # 同一 (patient_id, order_id) 内 sequence_no 必须 1..N
    # 用 group_by + 检查每组是否 == 1..N
    grp = df.group_by(["patient_id", "order_id"]).agg(
        pl.col("sequence_no").alias("seqs")
    )
    for row in grp.iter_rows(named=True):
        seqs = sorted(row["seqs"])
        expected = list(range(1, len(seqs) + 1))
        if seqs != expected:
            raise AssertionError(
                f"sequence_no 不连续：patient={row['patient_id']!r} "
                f"order={row['order_id']!r} got {seqs}, expected {expected}"
            )

    # ---- 4) 列顺序规整 ----
    return df.select(["patient_id", "order_id", "effective_at", "arrival_at", "source_type", "sequence_no"])


def _empty_ordered_frame() -> pl.DataFrame:
    """空结果 DataFrame（schema 完整）。"""
    return pl.DataFrame(
        schema={
            "patient_id": pl.Utf8,
            "order_id": pl.Utf8,
            "effective_at": pl.Utf8,
            "arrival_at": pl.Utf8,
            "source_type": pl.Utf8,
            "sequence_no": pl.Int64,
        }
    )


# ---------------------------------------------------------------------------
# 核心 API：persist_event_order
# ---------------------------------------------------------------------------


def persist_event_order(ordered_df: pl.DataFrame) -> List[int]:
    """把排序后的事件落 ``merged_event`` 表（state=MERGED）。

    参数
    ----
    ordered_df : pl.DataFrame
        ``order_events()`` 输出，含 ``patient_id``/``order_id``/``sequence_no``/
        ``source_type``/``arrival_at``/``effective_at`` 六列。

    返回
    ----
    list of int：新写入或更新的 ``merged_event.id``，按 ``ordered_df`` 行序。

    口径
    ----

    - 重复 ``(patient_id, order_id, sequence_no)`` → ``upsert_merged_event`` 内
      ``ON CONFLICT(patient_id, order_id, sequence_no) DO UPDATE`` 覆盖；
    - ``state`` 强制为 ``STATE_MERGED``（5 态白名单），触发器二次校验；
    - ``audit_log`` 写一条 ``actor='event_order', from=COLLECTED, to=MERGED``。

    注意
    ----

    ``upsert_merged_event`` / ``write_audit_log`` 内部都走 ``db_connection()`` 池
    ——调用方无需也不应传 ``db_conn``。
    """
    if ordered_df is None or ordered_df.is_empty():
        return []

    required = {"patient_id", "order_id", "effective_at", "arrival_at", "source_type", "sequence_no"}
    missing = required - set(ordered_df.columns)
    if missing:
        raise ValueError(f"ordered_df 缺少必要列: {sorted(missing)}")

    new_ids: List[int] = []
    for row in ordered_df.iter_rows(named=True):
        new_id = upsert_merged_event(
            patient_id=str(row["patient_id"]),
            order_id=str(row["order_id"] or ""),
            sequence_no=int(row["sequence_no"]),
            source_type=str(row["source_type"]),
            arrival_at=str(row["arrival_at"]),
            effective_at=str(row["effective_at"]),
            state=STATE_MERGED,
        )
        new_ids.append(new_id)
        # audit：每行写一条 COLLECTED→MERGED
        try:
            write_audit_log(
                actor="event_order",
                entity_type="merged_event",
                entity_id=new_id,
                from_state="COLLECTED",
                to_state=STATE_MERGED,
                payload_sha256=None,
            )
        except Exception as exc:  # pragma: no cover - audit 失败不回滚
            logger.warning("audit_log 写入失败 (id=%s): %s", new_id, exc)

    return new_ids


# ---------------------------------------------------------------------------
# 兼容旧 merge 模块的 __all__ 导出
# ---------------------------------------------------------------------------


__all__ = [
    "SOURCE_HL7",
    "SOURCE_HIS",
    "ALLOWED_SOURCE_TYPES",
    "REQUIRED_ORDER_FIELDS",
    "order_events",
    "persist_event_order",
]
