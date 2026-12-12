"""``merge/change_detect.py`` 测试：剂量节律突变（≥30%）检测 + 落库回写。

覆盖：

- ``test_30pct_change_triggers_alert`` —— 5 HL7 + 5 HIS 同 (patient, order)，
  doses=[5,5,7,7,9]；按 (patient, drug) 分区后，
  idx=4（HL7 9:00 7.0，相对 idx=3 HIS 8:31 5.0）= 40% 突变 → alert=1；
  idx=8（HL7 10:00 9.0 相对 idx=7 HIS 9:31 7.0）= 2/7 ≈ 28.6% < 30% → alert=0
- ``test_below_threshold_no_alert`` —— doses=[5,5,5.5,5.5,6] 全程 <30% → alert 全 0
- ``test_first_event_no_alert`` —— 分区首行（无 prev_dose）→ alert=0、alert_reason=None
- ``test_alerts_persist_to_db`` —— 5+5 → detect → update_alerts_in_db → DB 中
  sequence_no=5（5→7 跳变）的 row.alert=1、alert_reason='DOSE_JUMP_30PCT'
- ``test_threshold_boundary[29.9/30.0/30.1]`` —— 阈值边界三档参数化：
  prev=10.0、current ∈ {12.99, 13.0, 13.01}；用 Decimal 文档化预期百分比，
  验证 29.9%（不触发）、30.0%（边界触发）、30.1%（触发）的精确行为
- ``test_first_event_never_alerts`` —— 单条事件永远 alert=0（无前驱对比）
- ``test_no_cross_patient_contamination`` —— patient_A 5→7=40% 触发、patient_B
  5→5.1=2% 不触发；验证 (patient_id, drug_code_atc) 分区无串扰
- ``test_zero_dose_division_safe`` —— prev_dose=0 时跳过告警（不除零）

数据约定与 ``test_align.py`` 对齐：同一 patient/order、HIS 计划 +1 分钟、
DOSES=[5,5,7,7,9] 第三次上调 5→7 = 40% 突变。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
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
    DOSE_JUMP_THRESHOLD_PCT,
    merge_sources,
    persist_merged,
)
from icu_polypharmacy_timeline.merge.change_detect import (
    DOSE_JUMP_ALERT_REASON,
    detect_dose_changes,
    update_alerts_in_db,
)


# ---------------------------------------------------------------------------
# 测试隔离：每个 case 独立临时 DB（与 test_align.py 同一套约定）
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path, monkeypatch) -> str:
    p = tmp_path / "change_detect_test.db"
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
# 样例数据（与 test_align.py 一致）
# ---------------------------------------------------------------------------


PATIENT = "P-ICU-001"
ORDER = "ORD-DOP-7"
ATC = "C01CA04"
DRUG = "Dopamine"

T0 = datetime(2026, 10, 16, 8, 0, 0, tzinfo=timezone.utc)
DOSES = [5.0, 5.0, 7.0, 7.0, 9.0]


def _make_hl7_events() -> List[dict]:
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
                "drug_code_atc": ATC,
                "drug_name": DRUG,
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
                "drug_code_atc": ATC,
                "drug_name": DRUG,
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


def _make_merged_df(doses: List[float]) -> pl.DataFrame:
    """构造一个与 ``merge_sources()`` schema 一致的最小 DataFrame（5 HL7 + 5 HIS，
    相邻 effective_at 错开 1 分钟，order/dose_unit 字段齐全）。"""
    hl7 = _make_hl7_events()
    his = _make_his_rows()
    if doses != DOSES:
        # 替换 dose_value（仅用于 below_threshold_no_alert）
        for src in (hl7, his):
            for i, d in enumerate(doses):
                src[i]["dose_value"] = d
    return merge_sources(hl7, his)


# ---------------------------------------------------------------------------
# test_30pct_change_triggers_alert
# ---------------------------------------------------------------------------


def test_30pct_change_triggers_alert():
    """5→7（40%）突变触发 alert；7→9（≈28.6%）不触发。

    真实行序（HL7 比 HIS 早 1 分钟 → HL7 排前）：

    - idx 0: HL7[0] 8:00 5.0
    - idx 1: HIS[0] 8:01 5.0
    - idx 2: HL7[1] 8:30 5.0
    - idx 3: HIS[1] 8:31 5.0
    - idx 4: HL7[2] 9:00 7.0  ← 5→7 = 40%（≥30% 触发）
    - idx 5: HIS[2] 9:01 7.0
    - idx 6: HL7[3] 9:30 7.0
    - idx 7: HIS[3] 9:31 7.0
    - idx 8: HL7[4] 10:00 9.0  ← 7→9 = 2/7 ≈ 28.57%（<30% 不触发）
    - idx 9: HIS[4] 10:01 9.0
    """
    df = _make_merged_df(DOSES)
    assert df.height == 10

    detected = detect_dose_changes(df)
    assert isinstance(detected, pl.DataFrame)
    assert detected.height == 10

    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()

    # 首行（idx 0）→ alert=0 / reason=None
    assert alerts[0] == 0
    assert reasons[0] is None

    # idx 4 (5→7 = 40%) → alert=1 / reason=DOSE_JUMP_ALERT_REASON
    assert alerts[4] == 1, (
        f"expected idx=4 alert=1 (5→7 = 40%), got {alerts[4]} (reasons={reasons[4]!r})"
    )
    assert reasons[4] == DOSE_JUMP_ALERT_REASON

    # idx 8 (7→9 ≈ 28.6%) → alert=0
    assert alerts[8] == 0, (
        f"expected idx=8 alert=0 (7→9 ≈ 28.6% < 30%), got {alerts[8]}"
    )
    assert reasons[8] is None

    # 其它无变化行 alert=0
    for i in (1, 2, 3, 5, 6, 7, 9):
        assert alerts[i] == 0, f"row {i} should be alert=0, got {alerts[i]}"
        assert reasons[i] is None

    # 总 alert 数 = 1（仅 5→7 一处跳变触发）
    assert sum(alerts) == 1


# ---------------------------------------------------------------------------
# test_below_threshold_no_alert
# ---------------------------------------------------------------------------


def test_below_threshold_no_alert():
    """所有相邻变化 <30% → 整表 alert=0、alert_reason=None。"""
    mild_doses = [5.0, 5.0, 5.5, 5.5, 6.0]
    # 最大跳变 5→5.5 = 10%，5.5→6 ≈ 9.1%，全程低于 30%
    df = _make_merged_df(mild_doses)
    assert df.height == 10

    detected = detect_dose_changes(df)
    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()

    assert all(a == 0 for a in alerts), f"expected all alerts=0, got {alerts}"
    assert all(r is None for r in reasons), (
        f"expected all reasons=None, got {reasons}"
    )


# ---------------------------------------------------------------------------
# test_first_event_no_alert
# ---------------------------------------------------------------------------


def test_first_event_no_alert():
    """分区内第一行（无 prev_dose）→ alert=0、alert_reason=None。

    这里构造一个仅 1 行的分组（单药品/单患者单次给药），全表只有 1 行，
    prev_dose=null → 不告警；同时也验证整张表行为一致。
    """
    single_hl7 = _make_hl7_events()[:1]  # 只取第一条
    single_his = _make_his_rows()[:1]
    df = merge_sources(single_hl7, single_his)
    assert df.height == 2  # HL7 + HIS 两条不重复

    detected = detect_dose_changes(df)
    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()

    # 两行都是各自分区的"首行"（prev_dose=null）→ alert=0
    assert all(a == 0 for a in alerts), f"first-event rows should not alert: {alerts}"
    assert all(r is None for r in reasons), f"first-event reasons should be None: {reasons}"


# ---------------------------------------------------------------------------
# test_alerts_persist_to_db
# ---------------------------------------------------------------------------


def test_alerts_persist_to_db(tmp_db_path: str):
    """detect → update_alerts_in_db → DB 中 sequence_no=5（5→7 跳变所在行）
    alert=1、alert_reason=DOSE_JUMP_ALERT_REASON。

    5 HL7 + 5 HIS 落库后 sequence_no 1..10 单调递增；其中 sequence_no=5 是
    HL7[2] 9:00 7.0（按 merge_sources 排序的 idx=4），相对 idx=3 HIS 8:31 5.0
    跳变 40% → 该行 alert=1。
    """
    df = _make_merged_df(DOSES)
    assert df.height == 10

    # 先把合并结果落库（state=MERGED，alert 默认 0）
    new_ids = persist_merged(df)
    assert len(new_ids) == 10

    # detect 产出 alert=1 的行
    detected = detect_dose_changes(df)
    assert detected.get_column("alert").to_list()[4] == 1  # 5→7 跳变

    updated = update_alerts_in_db(detected)
    assert len(updated) == 1, f"expected 1 row updated, got {len(updated)}"
    assert all(isinstance(i, int) and i > 0 for i in updated)

    # 直接读 DB 验证
    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        # sequence_no=5（5→7 跳变所在行）→ alert=1
        row = conn.execute(
            "SELECT id, sequence_no, dose_value, alert, alert_reason, state "
            "FROM merged_event WHERE patient_id = ? AND order_id = ? "
            "AND sequence_no = 5",
            (PATIENT, ORDER),
        ).fetchone()
        assert row is not None, "expected sequence_no=5 row in merged_event"
        assert row["alert"] == 1
        assert row["alert_reason"] == DOSE_JUMP_ALERT_REASON
        assert row["state"] == STATE_MERGED
        assert abs(row["dose_value"] - 7.0) < 1e-9

        # sequence_no=9（7→9 28.6% 跳变行）→ alert=0 / alert_reason=None
        row9 = conn.execute(
            "SELECT alert, alert_reason FROM merged_event "
            "WHERE patient_id = ? AND order_id = ? AND sequence_no = 9",
            (PATIENT, ORDER),
        ).fetchone()
        assert row9 is not None
        assert row9["alert"] == 0
        assert row9["alert_reason"] is None

        # sequence_no=1（首行，无前驱）→ alert=0
        row1 = conn.execute(
            "SELECT alert, alert_reason FROM merged_event "
            "WHERE patient_id = ? AND order_id = ? AND sequence_no = 1",
            (PATIENT, ORDER),
        ).fetchone()
        assert row1 is not None
        assert row1["alert"] == 0
        assert row1["alert_reason"] is None

        # 总 alert=1 行数 = 1
        n_alert = conn.execute(
            "SELECT COUNT(*) AS n FROM merged_event WHERE alert = 1 "
            "AND patient_id = ? AND order_id = ?",
            (PATIENT, ORDER),
        ).fetchone()["n"]
        assert n_alert == 1, f"expected exactly 1 alert=1 row, got {n_alert}"

        # 幂等：再调一次 update_alerts_in_db，不应新增/改变行数
    finally:
        conn.close()

    updated_2 = update_alerts_in_db(detected)
    assert len(updated_2) == 1, "幂等二次调用应回写 1 行（同 UNIQUE key ON CONFLICT）"

    conn = sqlite3.connect(tmp_db_path)
    conn.row_factory = sqlite3.Row
    try:
        n_after = conn.execute(
            "SELECT COUNT(*) AS n FROM merged_event "
            "WHERE patient_id = ? AND order_id = ?",
            (PATIENT, ORDER),
        ).fetchone()["n"]
    finally:
        conn.close()
    assert n_after == 10, f"幂等写入失败：rows after 2nd update = {n_after}"


# ---------------------------------------------------------------------------
# 边界单测：阈值 30% 参数化（29.9 / 30.0 / 30.1）
# ---------------------------------------------------------------------------


def _minimal_two_row_df(
    prev_dose: float,
    current_dose: float,
    *,
    patient_id: str = "P-ICU-001",
    drug_code: str = "C01CA04",
    order_id: str = "ORD-DOP-7",
) -> pl.DataFrame:
    """构造 2 行最小 DataFrame（同一 patient/drug/order，相邻 effective_at 错开 30 分钟）。

    不依赖 merge_sources —— 让我们能精确控制 dose_value 浮点位，
    用于 29.9 / 30.0 / 30.1 三档边界单测与零除单测。
    """
    t0 = datetime(2026, 10, 16, 8, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=30)
    return pl.DataFrame(
        {
            "patient_id": [patient_id, patient_id],
            "order_id": [order_id, order_id],
            "sequence_no": [1, 2],
            "source_type": ["HL7", "HL7"],
            "arrival_at": [t0.isoformat(), t1.isoformat()],
            "effective_at": [t0.isoformat(), t1.isoformat()],
            "drug_code_atc": [drug_code, drug_code],
            "drug_name": ["Dopamine", "Dopamine"],
            "dose_value": [float(prev_dose), float(current_dose)],
            "dose_unit": ["ug/kg/min", "ug/kg/min"],
            "route_code": ["IV", "IV"],
            "prev_effective_at": [None, t0.isoformat()],
            "prev_dose_value": [None, float(prev_dose)],
            "time_delta_min": [None, 30.0],
            "dose_delta_pct": [
                None,
                (float(current_dose) - float(prev_dose)) / float(prev_dose)
                if prev_dose not in (0, 0.0)
                else None,
            ],
            "alert": [0, 0],
            "alert_reason": [None, None],
            "validation_status": ["ok", "ok"],
        }
    )


@pytest.mark.parametrize(
    "prev_dose, current_dose, expected_alert, expected_pct_label",
    [
        # 29.9%：12.99 - 10.0 = 2.9899...，/10 = 0.2989... < 0.30 → 不触发
        pytest.param(10.0, 12.99, 0, Decimal("29.9"), id="threshold_29_9_pct_no_alert"),
        # 30.0%：13.0 - 10.0 = 3.0，/10 = 0.30 == 0.30 → 边界触发（≥ 30%）
        pytest.param(10.0, 13.0, 1, Decimal("30.0"), id="threshold_30_0_pct_boundary_alert"),
        # 30.1%：13.01 - 10.0 = 3.0099...，/10 = 0.3009... > 0.30 → 触发
        pytest.param(10.0, 13.01, 1, Decimal("30.1"), id="threshold_30_1_pct_alert"),
    ],
)
def test_threshold_boundary(
    prev_dose: float,
    current_dose: float,
    expected_alert: int,
    expected_pct_label: Decimal,
):
    """参数化 29.9% / 30.0% / 30.1% 三档边界：

    - 29.9%（不触发）：浮点结果 0.2989...，严格 < 0.30 → alert=0
    - 30.0%（边界触发）：浮点结果恰好 0.30，≥ 0.30 边界 → alert=1
    - 30.1%（触发）：浮点结果 0.3009...，> 0.30 → alert=1

    ``expected_pct_label`` 用 ``Decimal`` 文档化边界百分比语义，
    避免与浮点结果直接比较时再次引入误差。
    """
    df = _minimal_two_row_df(prev_dose, current_dose)
    assert df.height == 2

    detected = detect_dose_changes(df)
    assert detected.height == 2

    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()

    # 首行（无前驱）→ alert=0 / reason=None
    assert alerts[0] == 0
    assert reasons[0] is None

    # 第二行按边界档位
    assert alerts[1] == expected_alert, (
        f"prev={prev_dose} current={current_dose} "
        f"(expected ~{expected_pct_label}% change) "
        f"-> expected alert={expected_alert}, got {alerts[1]} "
        f"(reasons={reasons[1]!r})"
    )
    if expected_alert == 1:
        assert reasons[1] == DOSE_JUMP_ALERT_REASON
    else:
        assert reasons[1] is None

    # 守恒：DOSE_JUMP_THRESHOLD_PCT 必须仍是 0.30（防以后改阈值而忘改测试）
    assert DOSE_JUMP_THRESHOLD_PCT == 0.30


# ---------------------------------------------------------------------------
# 边界单测：单条事件永远 alert=False
# ---------------------------------------------------------------------------


def test_first_event_never_alerts():
    """单条事件（无前驱 dose）→ alert=0、alert_reason=None。

    即便 dose_value 任意大（例如 1000.0），只要分区只有 1 行，
    就没有 prev_dose 可对比，不触发告警。
    """
    single = pl.DataFrame(
        {
            "patient_id": ["P-ICU-001"],
            "order_id": ["ORD-1"],
            "sequence_no": [1],
            "source_type": ["HL7"],
            "arrival_at": [datetime(2026, 10, 16, 8, 0, tzinfo=timezone.utc).isoformat()],
            "effective_at": [datetime(2026, 10, 16, 8, 0, tzinfo=timezone.utc).isoformat()],
            "drug_code_atc": ["C01CA04"],
            "drug_name": ["Dopamine"],
            "dose_value": [1000.0],  # 任意大值
            "dose_unit": ["ug/kg/min"],
            "route_code": ["IV"],
            "prev_effective_at": [None],
            "prev_dose_value": [None],
            "time_delta_min": [None],
            "dose_delta_pct": [None],
            "alert": [0],
            "alert_reason": [None],
            "validation_status": ["ok"],
        }
    )
    assert single.height == 1

    detected = detect_dose_changes(single)
    assert detected.height == 1
    assert detected.get_column("alert").to_list()[0] == 0
    assert detected.get_column("alert_reason").to_list()[0] is None


# ---------------------------------------------------------------------------
# 边界单测：跨 patient 不串扰
# ---------------------------------------------------------------------------


def test_no_cross_patient_contamination():
    """patient_A 的 5→7=40% 突变不影响 patient_B 的 5→5.1=2% 平稳判断。

    分区键 (patient_id, drug_code_atc) 严格按患者隔离；若 detect 仅按 drug_code
    或 order_id 分区，patient_A 的 40% 跳变会污染 patient_B → 误告警。
    """
    t0 = datetime(2026, 10, 16, 8, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=30)
    t2 = t0 + timedelta(minutes=60)

    df = pl.DataFrame(
        {
            "patient_id": ["P-A", "P-A", "P-B", "P-B"],
            "order_id": ["ORD-A", "ORD-A", "ORD-B", "ORD-B"],
            "sequence_no": [1, 2, 1, 2],
            "source_type": ["HL7", "HL7", "HL7", "HL7"],
            "arrival_at": [
                t0.isoformat(),
                t1.isoformat(),
                t0.isoformat(),
                t2.isoformat(),
            ],
            "effective_at": [
                t0.isoformat(),
                t1.isoformat(),
                t0.isoformat(),
                t2.isoformat(),
            ],
            "drug_code_atc": ["C01CA04", "C01CA04", "C01CA04", "C01CA04"],
            "drug_name": ["Dopamine", "Dopamine", "Dopamine", "Dopamine"],
            "dose_value": [5.0, 7.0, 5.0, 5.1],
            "dose_unit": ["ug/kg/min"] * 4,
            "route_code": ["IV"] * 4,
            "prev_effective_at": [None, t0.isoformat(), None, t0.isoformat()],
            "prev_dose_value": [None, 5.0, None, 5.0],
            "time_delta_min": [None, 30.0, None, 60.0],
            "dose_delta_pct": [None, 0.4, None, 0.02],
            "alert": [0, 0, 0, 0],
            "alert_reason": [None, None, None, None],
            "validation_status": ["ok"] * 4,
        }
    )
    assert df.height == 4

    detected = detect_dose_changes(df)
    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()
    patients = detected.get_column("patient_id").to_list()

    # patient_A 5→7 = 40% → alert=1
    p_a_indices = [i for i, p in enumerate(patients) if p == "P-A"]
    assert p_a_indices == [0, 1]
    assert alerts[0] == 0  # 首行
    assert alerts[1] == 1, (
        f"patient_A 5→7=40% 应当触发告警；当前 alerts={alerts}"
    )
    assert reasons[1] == DOSE_JUMP_ALERT_REASON

    # patient_B 5→5.1 = 2% < 30% → alert=0（不受 patient_A 突变污染）
    p_b_indices = [i for i, p in enumerate(patients) if p == "P-B"]
    assert p_b_indices == [2, 3]
    assert alerts[2] == 0  # 首行
    assert alerts[3] == 0, (
        f"patient_B 5→5.1=2% 不应触发；当前 alerts={alerts}（疑似跨 patient 串扰）"
    )
    assert reasons[3] is None


# ---------------------------------------------------------------------------
# 边界单测：prev_dose=0 不除零
# ---------------------------------------------------------------------------


def test_zero_dose_division_safe():
    """前次 dose=0 时不除零，跳过告警。

    HL7/HIS 偶发空字段或"剂量重置为 0"会引发 prev_dose=0；直接 abs(dose-prev)/abs(prev)
    会抛 ZeroDivisionError。change_detect 内部用 polars 表达式 ``_prev_dose != 0``
    兜底：prev=0 → _abs_delta_pct=null → alert=0。验证该行为不引入崩溃与误告警。
    """
    df = _minimal_two_row_df(0.0, 5.0)
    assert df.height == 2

    # 不应抛 ZeroDivisionError
    detected = detect_dose_changes(df)
    assert detected.height == 2

    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()

    # 第一行（prev=0 → 跳过）
    assert alerts[0] == 0
    assert reasons[0] is None
    # 第二行：当前 prev_dose=0，按边界规则应跳过
    assert alerts[1] == 0, (
        f"prev_dose=0 时应跳过告警；当前 alert={alerts[1]}"
    )
    assert reasons[1] is None

    # 反向：prev=5.0、current=0.0（剂量从 5 降到 0）也不应除零崩溃
    # 5→0 = 100% 变化 ≥ 30% 阈值，因此 alert=1 是合理临床反应（剂量骤停）。
    # 本测试只断言不抛 ZeroDivisionError，不否定该 alert 行为。
    df2 = _minimal_two_row_df(5.0, 0.0)
    detected2 = detect_dose_changes(df2)  # 不应抛 ZeroDivisionError
    assert detected2.height == 2
    alerts2 = detected2.get_column("alert").to_list()
    reasons2 = detected2.get_column("alert_reason").to_list()
    # 首行无前驱必为 0
    assert alerts2[0] == 0
    assert reasons2[0] is None
    # 第二行：5→0 = 100% 触发（合理）；断言理由是 DOSE_JUMP_ALERT_REASON
    assert alerts2[1] == 1
    assert reasons2[1] == DOSE_JUMP_ALERT_REASON

