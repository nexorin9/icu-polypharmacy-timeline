"""db.py 测试：schema 创建 / 5 个核心 CRUD / 24h 时序查询 / 审计日志。

只测 ``icu_polypharmacy_timeline.db`` 公开 API；每个 case 跑完即关闭连接池
并删除临时文件，避免污染 round 目录。
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from icu_polypharmacy_timeline import db as db_mod
from icu_polypharmacy_timeline.db import (
    SCHEMA_SQL,
    STATE_COLLECTED,
    STATE_CONFIRMED,
    STATE_MERGED,
    STATE_WRITE_FAILED,
    VALID_STATES,
    _reset_for_tests,
    init_db,
    insert_raw_event,
    upsert_merged_event,
    mark_confirmed,
    mark_failed,
    write_audit_log,
    get_merged_timeline,
    get_state_stats,
)


# ---------------------------------------------------------------------------
# 测试隔离 —— 每个 case 跑独立临时 DB，结束后清空
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path, monkeypatch) -> str:
    """为每个 case 提供独立 DB_PATH，不污染 round 根目录的 data/。"""
    p = tmp_path / "icu_test.db"
    # 重置模块内单例
    db_mod._pool = None
    init_db(str(p))
    yield str(p)
    # 清理
    if db_mod._pool is not None:
        db_mod._pool.close_all()
        db_mod._pool = None
    try:
        p.unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# 1) schema 创建 —— 必须落 4 张主表 + audit_log + 触发器
# ---------------------------------------------------------------------------


def test_schema_creates_4_tables(tmp_db_path):
    conn = sqlite3.connect(tmp_db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()

    expected = {
        "raw_event",
        "merged_event",
        "confirmed_event",
        "failed_event",
        "audit_log",
    }
    assert expected.issubset(names), f"missing tables: {expected - names}"


def test_schema_creates_audit_no_update_trigger(tmp_db_path):
    conn = sqlite3.connect(tmp_db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()

    assert "trg_audit_no_update" in names
    assert "trg_audit_no_delete" in names


def test_schema_creates_indexes(tmp_db_path):
    conn = sqlite3.connect(tmp_db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
        ).fetchall()
        names = {r[0] for r in rows}
    finally:
        conn.close()

    # 至少要覆盖 4 张主表的关键索引
    must_have = {
        "idx_raw_patient",
        "idx_raw_state",
        "idx_merged_patient_effective",
        "idx_merged_order_sequence",
        "idx_confirmed_patient",
        "idx_failed_patient",
        "idx_audit_order",
    }
    missing = must_have - names
    assert not missing, f"missing indexes: {missing}"


# ---------------------------------------------------------------------------
# 2) 5 个核心 CRUD —— insert_raw / upsert_merged / mark_confirmed / mark_failed / write_audit_log
# ---------------------------------------------------------------------------


def test_insert_raw_event_and_query(tmp_db_path):
    rid = insert_raw_event(
        source_type="HL7",
        patient_id="P001",
        effective_at="2026-10-16T08:00:00+00:00",
        raw_payload=json.dumps({"control_id": "CNTL-1", "msh": "..."}),
        message_type="RAS^O17",
        control_id="CNTL-1",
        order_id="ORD-1",
        drug_code_atc="C01CA04",
        drug_name="Dopamine",
        dose_value=5.0,
        dose_unit="ug/kg/min",
        route_code="IV",
    )
    assert rid > 0, "raw_event.id 应被赋值"

    conn = sqlite3.connect(tmp_db_path)
    try:
        row = conn.execute(
            "SELECT source_type, patient_id, order_id, drug_code_atc, dose_value, state "
            "FROM raw_event WHERE id = ?",
            (rid,),
        ).fetchone()
    finally:
        conn.close()

    assert row[0] == "HL7"
    assert row[1] == "P001"
    assert row[2] == "ORD-1"
    assert row[3] == "C01CA04"
    assert row[4] == 5.0
    assert row[5] == STATE_COLLECTED


def test_upsert_merged_event_dedupes_on_conflict(tmp_db_path):
    """同 (patient_id, order_id, sequence_no) 第二次写应覆盖而非报错。"""
    common = dict(
        patient_id="P002",
        order_id="ORD-2",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T09:00:00+00:00",
        effective_at="2026-10-16T09:00:00+00:00",
        drug_code_atc="C01CA04",
        drug_name="Dopamine",
        dose_value=5.0,
        dose_unit="ug/kg/min",
        route_code="IV",
    )
    first = upsert_merged_event(**common)
    second = upsert_merged_event(**{**common, "dose_value": 6.5, "alert": True, "alert_reason": "DOSE_JUMP_30PCT"})

    conn = sqlite3.connect(tmp_db_path)
    try:
        rows = conn.execute(
            "SELECT id, dose_value, alert, alert_reason FROM merged_event "
            "WHERE patient_id = ? AND order_id = ?",
            ("P002", "ORD-2"),
        ).fetchall()
    finally:
        conn.close()

    assert first == second, "UNIQUE 冲突后应返回同一行 id（upsert）"
    assert len(rows) == 1
    assert rows[0][1] == 6.5, "dose_value 应被覆盖"
    assert rows[0][2] == 1, "alert 应被覆盖"
    assert rows[0][3] == "DOSE_JUMP_30PCT"


def test_mark_confirmed_writes_audit_and_advances_state(tmp_db_path):
    # 前置：写一条 merged_event
    mid = upsert_merged_event(
        patient_id="P003",
        order_id="ORD-3",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T10:00:00+00:00",
        effective_at="2026-10-16T10:00:00+00:00",
        dose_value=3.0,
        dose_unit="ug/kg/min",
    )
    cid = mark_confirmed(
        merged_event_id=mid,
        patient_id="P003",
        order_id="ORD-3",
        fhir_resource_id="MA-abc",
        http_status_code=201,
        request_body='{"resourceType":"MedicationAdministration","id":"MA-abc"}',
        idempotency_key="a" * 32,
        actor="pharmacist",
    )
    assert cid > 0

    conn = sqlite3.connect(tmp_db_path)
    try:
        c_row = conn.execute(
            "SELECT http_status_code, idempotency_key, actor, state "
            "FROM confirmed_event WHERE id = ?", (cid,)
        ).fetchone()
        m_state = conn.execute(
            "SELECT state FROM merged_event WHERE id = ?", (mid,)
        ).fetchone()
        a_rows = conn.execute(
            "SELECT actor, from_state, to_state, entity_type, entity_id "
            "FROM audit_log WHERE entity_id = ?", (mid,)
        ).fetchall()
    finally:
        conn.close()

    assert c_row[0] == 201
    assert c_row[1] == "a" * 32
    assert c_row[2] == "pharmacist"
    assert c_row[3] == STATE_CONFIRMED

    assert m_state[0] == STATE_CONFIRMED, "merged_event.state 应被推进"

    # audit_log 至少一条 MERGED -> CONFIRMED
    assert len(a_rows) >= 1
    last = a_rows[-1]
    assert last[0] == "pharmacist"
    assert last[1] == STATE_MERGED
    assert last[2] == STATE_CONFIRMED
    assert last[3] == "merged_event"
    assert last[4] == mid


def test_mark_failed_preserves_payload_and_status(tmp_db_path):
    mid = upsert_merged_event(
        patient_id="P004",
        order_id="ORD-4",
        sequence_no=1,
        source_type="HIS",
        arrival_at="2026-10-16T11:00:00+00:00",
        effective_at="2026-10-16T11:00:00+00:00",
        dose_value=4.0,
    )
    fid = mark_failed(
        merged_event_id=mid,
        patient_id="P004",
        order_id="ORD-4",
        error_code="FHIR_5XX",
        http_status_code=503,
        error_body="Service Unavailable",
        request_payload='{"resourceType":"MedicationAdministration"}',
        retry_count=1,
    )
    assert fid > 0

    conn = sqlite3.connect(tmp_db_path)
    try:
        f_row = conn.execute(
            "SELECT error_code, http_status_code, error_body, retry_count, state "
            "FROM failed_event WHERE id = ?", (fid,)
        ).fetchone()
        m_state = conn.execute(
            "SELECT state FROM merged_event WHERE id = ?", (mid,)
        ).fetchone()
    finally:
        conn.close()

    assert f_row[0] == "FHIR_5XX"
    assert f_row[1] == 503
    assert f_row[2] == "Service Unavailable"
    assert f_row[3] == 1
    assert f_row[4] == STATE_WRITE_FAILED
    assert m_state[0] == STATE_WRITE_FAILED, "merged_event.state 应被推进到 WRITE_FAILED"


def test_audit_log_is_append_only(tmp_db_path):
    # 写入若干条
    write_audit_log(
        actor="mllp",
        entity_type="raw_event",
        entity_id=1,
        from_state="COLLECTED",
        to_state="MERGED",
    )
    write_audit_log(
        actor="align",
        entity_type="merged_event",
        entity_id=2,
        from_state="MERGED",
        to_state="PENDING_CONFIRM",
    )

    conn = sqlite3.connect(tmp_db_path)
    try:
        # 1) UPDATE 应被触发器拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE audit_log SET note = 'tampered' WHERE id = 1"
            )
        # 2) DELETE 应被触发器拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM audit_log WHERE id = 1")
        # 3) 行数 = 2（INSERT 仍合法）
        n = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    finally:
        conn.close()

    assert n == 2


# ---------------------------------------------------------------------------
# 3) 查询 —— get_merged_timeline / get_state_stats
# ---------------------------------------------------------------------------


def test_get_merged_timeline_24h_window(tmp_db_path):
    # 写 3 条：1 条 7 天前（应被排除），2 条 1h 内
    old = "2026-10-10T08:00:00+00:00"  # 远早于 now (7 天前)
    new_a = "2026-10-16T14:00:00+00:00"
    new_b = "2026-10-16T15:30:00+00:00"

    # 25h 前的数据：直接 INSERT bypass 24h 过滤后由函数过滤
    conn = sqlite3.connect(tmp_db_path)
    try:
        conn.execute(
            """
            INSERT INTO merged_event (
                patient_id, order_id, sequence_no, source_type, arrival_at, effective_at,
                drug_code_atc, drug_name, dose_value, dose_unit, route_code,
                prev_effective_at, prev_dose_value, time_delta_min, dose_delta_pct,
                alert, alert_reason, validation_status, merged_at, state
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "P005", "ORD-old", 1, "HL7",
                "2026-10-10T08:00:01+00:00", old,
                "C01CA04", "Dopamine", 5.0, "ug/kg/min", "IV",
                None, None, None, None,
                0, None, None, "2026-10-10T08:00:02+00:00", "MERGED",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    upsert_merged_event(
        patient_id="P005",
        order_id="ORD-new-a",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T14:00:01+00:00",
        effective_at=new_a,
        drug_code_atc="C01CA04",
        dose_value=5.0,
        dose_unit="ug/kg/min",
    )
    upsert_merged_event(
        patient_id="P005",
        order_id="ORD-new-b",
        sequence_no=1,
        source_type="HIS",
        arrival_at="2026-10-16T15:30:01+00:00",
        effective_at=new_b,
        drug_code_atc="C01CA04",
        dose_value=8.0,
        dose_unit="ug/kg/min",
        alert=True,
        alert_reason="DOSE_JUMP_60PCT",
    )

    rows = get_merged_timeline("P005", hours=24)
    assert len(rows) == 2, f"应只返回 24h 内的 2 条，得到 {len(rows)}"
    assert rows[0]["order_id"] == "ORD-new-a"
    assert rows[1]["order_id"] == "ORD-new-b"
    assert rows[1]["alert"] == 1
    assert rows[1]["alert_reason"] == "DOSE_JUMP_60PCT"


def test_get_state_stats_5_states(tmp_db_path):
    # 至少在每张表落一行，验证 5 态都能统计
    rid = insert_raw_event(
        source_type="HL7",
        patient_id="P006",
        effective_at="2026-10-16T16:00:00+00:00",
        raw_payload="{}",
    )
    mid = upsert_merged_event(
        patient_id="P006",
        order_id="ORD-6",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T16:00:01+00:00",
        effective_at="2026-10-16T16:00:00+00:00",
    )
    mark_confirmed(
        merged_event_id=mid,
        patient_id="P006",
        order_id="ORD-6",
        fhir_resource_id="MA-1",
        http_status_code=201,
        request_body="{}",
        idempotency_key="b" * 32,
    )
    upsert_merged_event(
        patient_id="P006",
        order_id="ORD-6-fail",
        sequence_no=1,
        source_type="HIS",
        arrival_at="2026-10-16T16:30:00+00:00",
        effective_at="2026-10-16T16:30:00+00:00",
    )
    mid_fail = upsert_merged_event(
        patient_id="P006",
        order_id="ORD-6-fail",
        sequence_no=2,
        source_type="HL7",
        arrival_at="2026-10-16T16:35:00+00:00",
        effective_at="2026-10-16T16:35:00+00:00",
    )
    mark_failed(
        merged_event_id=mid_fail,
        patient_id="P006",
        order_id="ORD-6-fail",
        error_code="FHIR_5XX",
        http_status_code=503,
        request_payload="{}",
    )

    stats = get_state_stats()
    # COLLECTED/MERGED/CONFIRMED/WRITE_FAILED 都应 ≥ 1
    assert stats.get(STATE_CONFIRMED, 0) >= 1
    assert stats.get(STATE_WRITE_FAILED, 0) >= 1
    # 5 个状态键都在返回里
    for s in VALID_STATES:
        assert s in stats, f"缺少状态统计键: {s}"


# ---------------------------------------------------------------------------
# 4) 触发器 / 边界
# ---------------------------------------------------------------------------


def test_trigger_blocks_invalid_state_on_raw(tmp_db_path):
    """raw_event.state 不在 5 态白名单时，CHECK 约束应拒绝。"""
    conn = sqlite3.connect(tmp_db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO raw_event (
                    source_type, patient_id, effective_at, raw_payload, state
                ) VALUES (?,?,?,?,?)
                """,
                ("HL7", "P007", "2026-10-16T17:00:00+00:00", "{}", "INVALID_STATE"),
            )
    finally:
        conn.close()


def test_invalid_state_value_raises_in_app(tmp_db_path):
    """应用层 _validate_state 应在调用前抛 InvalidStateValue。"""
    from icu_polypharmacy_timeline.db import InvalidStateValue

    with pytest.raises(InvalidStateValue):
        insert_raw_event(
            source_type="HL7",
            patient_id="P008",
            effective_at="2026-10-16T17:30:00+00:00",
            raw_payload="{}",
            state="BOGUS",
        )


def test_no_hardcoded_credentials_in_db_py():
    """源码内不得出现 password= / api_key= 等明文凭据（除 env 引用外）。"""
    import inspect

    src = inspect.getsourcefile(db_mod)
    assert src is not None
    text = Path(src).read_text(encoding="utf-8")
    suspicious = []
    for token in ("password=", "api_key=", "secret="):
        for line in text.splitlines():
            stripped = line.strip()
            if token in stripped and "os.getenv" in line:
                continue
            if token in stripped:
                # 跳过纯 schema SQL 字符串（hash 函数名 / 列名）误中
                if "sqlite" in stripped.lower():
                    continue
                suspicious.append(stripped)
    assert suspicious == [], f"可能的明文凭据: {suspicious}"


def test_module_exports_align_with_spec():
    """公开 API 必须覆盖 5 个核心 CRUD + 1 个 UI 查询 + 2 个 schema helper。"""
    names = set(db_mod.__all__)
    must_have = {
        "init_db",
        "set_db_path",
        "db_connection",
        "insert_raw_event",
        "upsert_merged_event",
        "mark_confirmed",
        "mark_failed",
        "write_audit_log",
        "get_merged_timeline",
        "get_state_stats",
    }
    missing = must_have - names
    assert not missing, f"db.py 公开 API 缺失: {missing}"
