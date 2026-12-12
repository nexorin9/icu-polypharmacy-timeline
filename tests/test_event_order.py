"""``merge/event_order.py`` 测试：多源到达时间排序 + 落库。

仿 mimic-code 强结构切分思路，覆盖：

- ``test_orders_by_effective_at`` —— 主键 ``(patient_id, order_id, effective_at)``
  升序，跨 HL7/HIS 混排仍按 effective_at 决定先后
- ``test_same_time_orders_by_arrival`` —— 同 effective_at 时按 arrival_at 升序
  决先后（HL7 实时给药先于 HIS 医嘱计划开立）
- ``test_sequence_no_is_per_patient_order_unique`` —— ``sequence_no`` per
  ``(patient_id, order_id)`` 自 1 起单调递增，跨 patient/order 不串扰
- ``test_persist_event_order_writes_db`` —— ``persist_event_order`` 把序列号
  落 ``merged_event``，``state=MERGED``，``audit_log`` 记录
"""
from __future__ import annotations

import sqlite3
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
from icu_polypharmacy_timeline.merge.event_order import (
    SOURCE_HL7,
    SOURCE_HIS,
    order_events,
    persist_event_order,
)


# ---------------------------------------------------------------------------
# 测试隔离：每个 case 独立临时 DB
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path, monkeypatch) -> str:
    p = tmp_path / "event_order_test.db"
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


def _hl7(patient: str, order: str, minutes_offset: int, *, arrival_offset_sec: int = 0) -> dict:
    return {
        "source_type": SOURCE_HL7,
        "patient_id": patient,
        "order_id": order,
        "drug_code_atc": "C01CA04",
        "drug_name": "Dopamine",
        "dose_value": 5.0,
        "dose_unit": "ug/kg/min",
        "route_code": "IV",
        "effective_at": (T0 + timedelta(minutes=minutes_offset)).isoformat(),
        "arrival_at": (T0 + timedelta(minutes=minutes_offset, seconds=arrival_offset_sec)).isoformat(),
    }


def _his(patient: str, order: str, minutes_offset: int, *, arrival_offset_sec: int = 0) -> dict:
    return {
        "source_type": SOURCE_HIS,
        "patient_id": patient,
        "order_id": order,
        "drug_code_atc": "C01CA04",
        "drug_name": "Dopamine",
        "dose_value": 5.0,
        "dose_unit": "ug/kg/min",
        "route_code": "IV",
        "effective_at": (T0 + timedelta(minutes=minutes_offset)).isoformat(),
        "arrival_at": (T0 + timedelta(minutes=minutes_offset, seconds=arrival_offset_sec)).isoformat(),
    }


# ---------------------------------------------------------------------------
# test_orders_by_effective_at
# ---------------------------------------------------------------------------


def test_orders_by_effective_at():
    """主键 (patient_id, order_id, effective_at) 升序：HL7 和 HIS 混排按
    effective_at 决定先后，与 source_type / arrival_at 无关。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 60),   # 9:00
        _hl7(PATIENT_A, ORDER_X, 0),    # 8:00
        _hl7(PATIENT_A, ORDER_X, 30),   # 8:30
    ]
    his = [
        _his(PATIENT_A, ORDER_X, 45),   # 8:45
        _his(PATIENT_A, ORDER_X, 15),   # 8:15
    ]

    df = order_events(hl7, his)
    assert isinstance(df, pl.DataFrame)
    assert df.height == 5

    effs = df.get_column("effective_at").to_list()
    expected_effs = [
        (T0 + timedelta(minutes=0)).isoformat(),
        (T0 + timedelta(minutes=15)).isoformat(),
        (T0 + timedelta(minutes=30)).isoformat(),
        (T0 + timedelta(minutes=45)).isoformat(),
        (T0 + timedelta(minutes=60)).isoformat(),
    ]
    assert effs == expected_effs, f"effective_at 排序错: {effs}"

    # source_type 正确保留
    sources = df.get_column("source_type").to_list()
    assert sources == ["HL7", "HIS", "HL7", "HIS", "HL7"]


# ---------------------------------------------------------------------------
# test_same_time_orders_by_arrival
# ---------------------------------------------------------------------------


def test_same_time_orders_by_arrival():
    """同 effective_at 时按 arrival_at 升序：HL7 早到 1 秒 vs HIS 晚到 1 秒 →
    HL7 排第一。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 0, arrival_offset_sec=0),     # 8:00:00 到达
    ]
    his = [
        _his(PATIENT_A, ORDER_X, 0, arrival_offset_sec=2),     # 8:00:02 到达
    ]

    df = order_events(hl7, his)
    assert df.height == 2
    sources = df.get_column("source_type").to_list()
    assert sources == ["HL7", "HIS"], (
        f"同 effective_at 时 HL7(arrival=0) 应在 HIS(arrival=2) 之前，实际 {sources}"
    )

    # sequence_no 也对
    seqs = df.get_column("sequence_no").to_list()
    assert seqs == [1, 2]


def test_same_time_orders_by_arrival_his_earlier():
    """边界：同 effective_at 时若 HIS 比 HL7 早到（如系统时钟偏移），HIS 在前。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 0, arrival_offset_sec=10),    # 8:00:10 到达
    ]
    his = [
        _his(PATIENT_A, ORDER_X, 0, arrival_offset_sec=5),     # 8:00:05 到达
    ]

    df = order_events(hl7, his)
    sources = df.get_column("source_type").to_list()
    assert sources == ["HIS", "HL7"], (
        f"arrival_at 小的应在前面，实际 {sources}"
    )


# ---------------------------------------------------------------------------
# test_sequence_no_is_per_patient_order_unique
# ---------------------------------------------------------------------------


def test_sequence_no_is_per_patient_order_unique():
    """``sequence_no`` per ``(patient_id, order_id)`` 自 1 起单调递增，跨
    patient/order 不串扰。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 0),
        _hl7(PATIENT_A, ORDER_X, 30),
        _hl7(PATIENT_A, ORDER_X, 60),
        _hl7(PATIENT_B, ORDER_X, 15),    # 跨 patient — sequence_no 重新从 1 起
        _hl7(PATIENT_B, ORDER_X, 45),
        _hl7(PATIENT_A, ORDER_Y, 10),    # 跨 order — sequence_no 重新从 1 起
        _hl7(PATIENT_A, ORDER_Y, 50),
    ]
    his: List[dict] = []

    df = order_events(hl7, his)
    assert df.height == 7

    # 按 (patient, order) 分组检查 sequence_no 是否 1..N
    grp = df.group_by(["patient_id", "order_id"]).agg(
        pl.col("sequence_no").alias("seqs")
    )
    grp_map = {
        (r["patient_id"], r["order_id"]): sorted(r["seqs"]) for r in grp.iter_rows(named=True)
    }
    assert grp_map[(PATIENT_A, ORDER_X)] == [1, 2, 3]
    assert grp_map[(PATIENT_B, ORDER_X)] == [1, 2]
    assert grp_map[(PATIENT_A, ORDER_Y)] == [1, 2]

    # 排序主键也对：patient A order X 三行按 effective_at 升序
    a_x = df.filter(
        (pl.col("patient_id") == PATIENT_A) & (pl.col("order_id") == ORDER_X)
    )
    effs_a_x = a_x.get_column("effective_at").to_list()
    assert effs_a_x == sorted(effs_a_x)

    # 整体 schema 检查
    expected_cols = {"patient_id", "order_id", "effective_at", "arrival_at", "source_type", "sequence_no"}
    assert set(df.columns) == expected_cols, f"schema 错: {df.columns}"


def test_sequence_no_empty_order_id_isolated_per_patient():
    """``order_id`` 为空串时退化为按 patient 单分区——避免全部空 order_id 混一区。"""
    hl7 = [
        {**_hl7(PATIENT_A, "", 0), "order_id": ""},
        {**_hl7(PATIENT_A, "", 30), "order_id": ""},
    ]
    df = order_events(hl7, [])
    assert df.height == 2
    seqs = df.get_column("sequence_no").to_list()
    assert seqs == [1, 2], f"空 order_id 应仍 per patient 自 1 起, got {seqs}"


# ---------------------------------------------------------------------------
# test_persist_event_order_writes_db
# ---------------------------------------------------------------------------


def test_persist_event_order_writes_db(tmp_db_path: str):
    """``persist_event_order`` 把排序后的事件落 ``merged_event``，state=MERGED，
    ``audit_log`` 记录一条 ``COLLECTED→MERGED``。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 0),
        _hl7(PATIENT_A, ORDER_X, 30),
        _hl7(PATIENT_A, ORDER_X, 60),
    ]
    his = [
        _his(PATIENT_A, ORDER_X, 15),
    ]

    df = order_events(hl7, his)
    assert df.height == 4

    new_ids = persist_event_order(df)
    assert len(new_ids) == 4
    assert all(isinstance(i, int) and i > 0 for i in new_ids)

    # 校验：merged_event 内 4 行 state=MERGED，按 sequence_no 升序
    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT id, patient_id, order_id, sequence_no, source_type,
                   effective_at, state
            FROM merged_event
            WHERE patient_id = ? AND order_id = ?
            ORDER BY sequence_no ASC
            """,
            (PATIENT_A, ORDER_X),
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 4
    for r in rows:
        assert r["state"] == STATE_MERGED
        assert r["patient_id"] == PATIENT_A
        assert r["order_id"] == ORDER_X

    # 顺序：HIS(15min) 在 HL7(30min) 之前 (effective_at 升序)
    seqs = [r["sequence_no"] for r in rows]
    assert seqs == [1, 2, 3, 4]

    sources = [r["source_type"] for r in rows]
    assert sources[0] == "HL7"   # 0 min
    assert sources[1] == "HIS"   # 15 min
    assert sources[2] == "HL7"   # 30 min
    assert sources[3] == "HL7"   # 60 min

    # audit_log：4 条 event_order 写入
    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        n_audit = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log "
            "WHERE actor = 'event_order' AND entity_type = 'merged_event' "
            "AND from_state = 'COLLECTED' AND to_state = 'MERGED'"
        ).fetchone()["n"]
    finally:
        conn.close()
    assert n_audit == 4, f"audit_log rows expected 4, got {n_audit}"


def test_persist_event_order_idempotent(tmp_db_path: str):
    """同一份 ordered_df 落库两次：第二次 ON CONFLICT DO UPDATE 覆盖，行数不变。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 0),
        _hl7(PATIENT_A, ORDER_X, 30),
    ]
    df = order_events(hl7, [])
    persist_event_order(df)
    persist_event_order(df)  # 第二次

    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM merged_event WHERE patient_id = ?",
            (PATIENT_A,),
        ).fetchone()["n"]
    finally:
        conn.close()
    assert n == 2, f"幂等写入失败：rows after 2nd persist = {n}"


# ---------------------------------------------------------------------------
# 边界
# ---------------------------------------------------------------------------


def test_empty_inputs_returns_empty_frame():
    df = order_events([], [])
    assert isinstance(df, pl.DataFrame)
    assert df.is_empty()
    # schema 完整
    expected_cols = {"patient_id", "order_id", "effective_at", "arrival_at", "source_type", "sequence_no"}
    assert set(df.columns) == expected_cols


def test_filters_out_invalid_rows():
    """缺 patient_id / 缺 effective_at / source_type 非法 → 全部丢弃。"""
    hl7 = [
        _hl7(PATIENT_A, ORDER_X, 0),       # 保留
        {"source_type": "HL7", "order_id": "X", "effective_at": "2026-10-16T08:00:00+00:00",
         "arrival_at": "2026-10-16T08:00:00+00:00", "patient_id": ""},  # 缺 patient_id
        {"source_type": "HL7", "order_id": "X", "arrival_at": "2026-10-16T08:00:00+00:00",
         "patient_id": PATIENT_A},  # 缺 effective_at
        {"source_type": "UNKNOWN", "patient_id": PATIENT_A, "order_id": "X",
         "effective_at": "2026-10-16T08:00:00+00:00",
         "arrival_at": "2026-10-16T08:00:00+00:00"},  # source_type 非法
    ]
    df = order_events(hl7, [])
    assert df.height == 1
    assert df.get_column("patient_id").to_list() == [PATIENT_A]
    assert df.get_column("source_type").to_list() == [SOURCE_HL7]
