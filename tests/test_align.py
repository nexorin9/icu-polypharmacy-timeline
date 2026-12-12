"""``merge/align.py`` 测试：UNION DISTINCT 去重 + LEAD/LAG 窗口配对 + 落库。

仿 mimic-code ``vasoactive_agent.sql`` 的 ``UNION DISTINCT`` + ``LEAD/LAG OVER
PARTITION`` 思路，覆盖：

- ``test_union_dedup`` —— 5 条 HL7 + 5 条 HIS 同 (patient, order) 含完全重复行，
  去重后行数 < 10 且 (patient, order, effective_at, source, dose, unit) 唯一
- ``test_window_pairing_orders_consecutive_events`` —— 5+5 排序后相邻两行
  prev_effective_at / prev_dose_value / time_delta_min / dose_delta_pct 算对
- ``test_persist_merged_writes_db`` —— 5+5 合并后落 merged_event，state=MERGED，
  sequence_no per (patient, order) 单调递增，UNIQUE 不冲突
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import polars as pl
import pytest

from icu_polypharmacy_timeline import db as db_mod
from icu_polypharmacy_timeline.db import (
    STATE_MERGED,
    _reset_for_tests,
    init_db,
)
from icu_polypharmacy_timeline.merge.align import (
    PERSIST_COLUMNS,
    merge_sources,
    persist_merged,
)


# ---------------------------------------------------------------------------
# 测试隔离：每个 case 独立临时 DB
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path, monkeypatch) -> str:
    p = tmp_path / "align_test.db"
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
# 样例数据：5 HL7 + 5 HIS 同 patient/order
# ---------------------------------------------------------------------------


PATIENT = "P-ICU-001"
ORDER = "ORD-DOP-7"

# 基准时间（UTC）—— 从 08:00 起，每 30 分钟一次给药
T0 = datetime(2026, 10, 16, 8, 0, 0, tzinfo=timezone.utc)
DOSES = [5.0, 5.0, 7.0, 7.0, 9.0]  # 第三次开始上调（验证 delta_pct 跳变）


def _make_hl7_events() -> List[dict]:
    """5 条 HL7 实时给药事件，第三次（t=+60min）剂量 5→7。"""
    out = []
    for i, d in enumerate(DOSES):
        t = T0 + timedelta(minutes=30 * i)
        out.append(
            {
                "source_type": "HL7",
                "message_type": "RAS^O17",
                "control_id": f"HL7-{i + 1:03d}",
                "patient_id": PATIENT,
                "order_id": ORDER,
                "drug_code_atc": "C01CA04",
                "drug_name": "Dopamine",
                "dose_value": d,
                "dose_unit": "ug/kg/min",
                "route_code": "IV",
                "effective_at": t.isoformat(),
                "raw_payload": f'{{"msh":{{"control_id":"HL7-{i + 1:03d}"}}}}',
                "parsing_failed": False,
                "parsing_error": None,
            }
        )
    return out


def _make_his_rows() -> List[dict]:
    """5 条 HIS 视图行：与 HL7 同 (patient, order)，有效时间偏移 +1 分钟（医嘱
    计划 vs 实际执行），前 2 条与 HL7 dose 完全相同用于触发 UNION DISTINCT 去重。"""
    out = []
    for i, d in enumerate(DOSES):
        t = T0 + timedelta(minutes=30 * i + 1)
        out.append(
            {
                "source_type": "HIS",
                "message_type": "vital_drug_order",
                "control_id": f"HIS-{i + 1:03d}",
                "patient_id": PATIENT,
                "order_id": ORDER,
                "drug_code_atc": "C01CA04",
                "drug_name": "Dopamine",
                "dose_value": d,
                "dose_unit": "ug/kg/min",
                "route_code": "IV",
                "effective_at": t.isoformat(),
                "order_start_at": t.isoformat(),
                "order_end_at": (t + timedelta(hours=1)).isoformat(),
                "order_status": "active",
                "raw_payload": f'{{"order_id":"{ORDER}","seq":{i + 1}}}',
                "parsing_failed": False,
                "parsing_error": None,
            }
        )
    return out


# ---------------------------------------------------------------------------
# test_union_dedup
# ---------------------------------------------------------------------------


def test_union_dedup():
    """完全相同 (patient, order, effective_at, source, dose, unit) 多源重复
    行 → UNION DISTINCT 后只留一份；不同 effective_at 或 source_type 的行保留。"""
    hl7 = _make_hl7_events()
    his = _make_his_rows()

    # 注入重复：第一条 HL7 重复一次，第一条 HIS 重复一次（与原行同 schema）
    hl7_dup = [dict(hl7[0])] + hl7
    his_dup = [dict(his[0])] + his

    df = merge_sources(hl7_dup, his_dup)
    assert isinstance(df, pl.DataFrame)

    # HL7 6 条去重后 5 条；HIS 6 条去重后 5 条；总 10 条
    # （HL7/HIS 时间相差 1 分钟，不算同一 effective_at）
    assert df.height == 10, f"expected 10 rows after dedup, got {df.height}"

    # 联合唯一：每行的 (patient, order, effective_at, source_type, dose, unit) 唯一
    unique_keys = df.select(
        [
            pl.col("patient_id"),
            pl.col("order_id"),
            pl.col("effective_at"),
            pl.col("source_type"),
            pl.col("dose_value"),
            pl.col("dose_unit"),
        ]
    ).unique()
    assert unique_keys.height == df.height, "UNION DISTINCT 失败：存在重复组合"

    # 两条 source_type 都在
    sources = sorted(df.get_column("source_type").to_list())
    assert sources.count("HL7") == 5
    assert sources.count("HIS") == 5


# ---------------------------------------------------------------------------
# test_window_pairing_orders_consecutive_events
# ---------------------------------------------------------------------------


def test_window_pairing_orders_consecutive_events():
    """相邻两事件按 effective_at 升序窗口配对，prev_* / delta 字段算对。"""
    hl7 = _make_hl7_events()
    his = _make_his_rows()

    df = merge_sources(hl7, his)
    # 5 HL7 + 5 HIS = 10 行（effective_at 错开 1 分钟，不重复）
    assert df.height == 10

    # 按 patient + order + effective_at 升序（与 merge_sources 内排后顺序一致）
    # 验证：每行的 prev_effective_at 等于同一分区内上一行 effective_at
    # 第一行 prev_* 应为 None（窗口首行）
    first = df.row(0, named=True)
    assert first["prev_effective_at"] is None
    assert first["prev_dose_value"] is None
    assert first["time_delta_min"] is None
    assert first["dose_delta_pct"] is None

    # 后续行 prev_effective_at 等于上一行 effective_at
    effs = df.get_column("effective_at").to_list()
    prev_effs = df.get_column("prev_effective_at").to_list()
    for i in range(1, len(effs)):
        assert prev_effs[i] == effs[i - 1], (
            f"row {i}: prev_effective_at={prev_effs[i]!r} != prev eff={effs[i - 1]!r}"
        )

    # 真实行序（HL7 8:00 vs HIS 8:01 → HL7 先到，HL7 排第一）：
    # idx 0: HL7[0] 8:00 5.0
    # idx 1: HIS[0] 8:01 5.0
    # idx 2: HL7[1] 8:30 5.0
    # idx 3: HIS[1] 8:31 5.0
    # idx 4: HL7[2] 9:00 7.0   ← 5→7 跳变 (delta=0.4)
    # idx 5: HIS[2] 9:01 7.0
    # idx 6: HL7[3] 9:30 7.0
    # idx 7: HIS[3] 9:31 7.0
    # idx 8: HL7[4] 10:00 9.0
    # idx 9: HIS[4] 10:01 9.0

    # 同一分区内 dose 不变时 delta_pct = 0（row 1: 5→5）
    second = df.row(1, named=True)
    assert second["dose_delta_pct"] is not None
    assert abs(second["dose_delta_pct"]) < 1e-9

    # row 1：prev = idx 0 (8:00) → 8:01 - 8:00 = 1 min
    delta_min_1 = second["time_delta_min"]
    assert delta_min_1 is not None
    assert abs(delta_min_1 - 1.0) < 1e-6, (
        f"row 1 time_delta_min expected 1.0, got {delta_min_1}"
    )

    # 第五行（idx=4）HL7[2] 9:00 7.0 相对 idx=3 HIS[1] 8:31 5.0 跳变 +0.4
    fifth = df.row(4, named=True)
    assert fifth["dose_delta_pct"] is not None
    assert abs(fifth["dose_delta_pct"] - 0.4) < 1e-9, (
        f"row 4 dose_delta_pct expected 0.4, got {fifth['dose_delta_pct']}"
    )
    # idx=4 effective_at = 9:00, prev_effective_at = 8:31 → 29 min
    assert abs(fifth["time_delta_min"] - 29.0) < 1e-6, (
        f"row 4 time_delta_min expected 29.0, got {fifth['time_delta_min']}"
    )

    # idx=8 HL7[4] 10:00 9.0 相对 idx=7 HIS[3] 9:31 7.0 跳变 2/7 ≈ 0.2857
    ninth = df.row(8, named=True)
    assert ninth["dose_delta_pct"] is not None
    assert abs(ninth["dose_delta_pct"] - (2.0 / 7.0)) < 1e-9

    # sequence_no 1..10 per (patient, order) 单调递增
    seq = df.get_column("sequence_no").to_list()
    assert seq == list(range(1, 11)), f"sequence_no not monotonic: {seq}"

    # alert / alert_reason 默认 0 / None
    assert all(v == 0 for v in df.get_column("alert").to_list())
    assert all(v is None for v in df.get_column("alert_reason").to_list())


# ---------------------------------------------------------------------------
# test_persist_merged_writes_db
# ---------------------------------------------------------------------------


def test_persist_merged_writes_db(tmp_db_path: str):
    """persist_merged 把 10 行合并事件落 merged_event 表，state=MERGED。"""
    hl7 = _make_hl7_events()
    his = _make_his_rows()

    df = merge_sources(hl7, his)
    assert df.height == 10

    new_ids = persist_merged(df)
    assert len(new_ids) == 10
    assert all(isinstance(i, int) and i > 0 for i in new_ids)

    # 校验：merged_event 内 10 行 state=MERGED
    import sqlite3

    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, patient_id, order_id, sequence_no, source_type,
                   effective_at, dose_value, prev_effective_at, prev_dose_value,
                   time_delta_min, dose_delta_pct, alert, state
            FROM merged_event
            WHERE patient_id = ? AND order_id = ?
            ORDER BY sequence_no ASC
            """,
            (PATIENT, ORDER),
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 10
    for r in rows:
        assert r["state"] == STATE_MERGED
        assert r["patient_id"] == PATIENT
        assert r["order_id"] == ORDER

    # audit_log 应至少 10 条（actor='align'，from=COLLECTED，to=MERGED）
    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        n_audit = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log "
            "WHERE actor = 'align' AND entity_type = 'merged_event' "
            "AND from_state = 'COLLECTED' AND to_state = 'MERGED'"
        ).fetchone()["n"]
    finally:
        conn.close()
    assert n_audit == 10, f"audit_log rows expected 10, got {n_audit}"

    # 幂等：再次 persist 不产生新行（ON CONFLICT DO UPDATE 覆盖）
    new_ids_2 = persist_merged(df)
    assert len(new_ids_2) == 10
    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        n_after = conn.execute(
            "SELECT COUNT(*) AS n FROM merged_event WHERE patient_id = ? AND order_id = ?",
            (PATIENT, ORDER),
        ).fetchone()["n"]
    finally:
        conn.close()
    assert n_after == 10, f"幂等写入失败：rows after 2nd persist = {n_after}"


# ---------------------------------------------------------------------------
# 边界：空入参
# ---------------------------------------------------------------------------


def test_empty_inputs_returns_empty_frame():
    df = merge_sources([], [])
    assert isinstance(df, pl.DataFrame)
    assert df.is_empty()
    # schema 与 PERSIST_COLUMNS 对齐
    for c in PERSIST_COLUMNS:
        assert c in df.columns, f"empty frame missing column: {c}"
