"""一次性种子脚本：往临时 SQLite 写入 ICU 多药 24h 演示数据。

仅用于 T37 采集真实运行截图；不会写进项目源码库。
生成的样例：

  患者 PT-ICU-DEMO（首屏：左侧列表唯一项）
  - 时间窗：过去 24h 内的 5 条 merged_event，覆盖 3 种药物
  - Norepinephrine 剂量 4 mg → 5.5 mg（+37.5% 触发 ≥30% 警示色）
  - Dopamine 维持剂量
  - Midazolam 微调
  - 1 条已 CONFIRMED、1 条已 WRITE_FAILED（演示右栏按钮按下后状态变化）
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 让脚本在项目根运行时不需安装包：把 src/ 加到 sys.path
_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# 写到项目根 data/ 下的稳定路径（capture_screenshots.py 会读这个）
DB_PATH = _ROOT / "data" / "_seed_demo.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
os.environ["DB_PATH"] = str(DB_PATH)
os.environ["BIND_HOST"] = "127.0.0.1"
os.environ["BIND_PORT"] = "8765"

from icu_polypharmacy_timeline import db  # noqa: E402
from icu_polypharmacy_timeline import config as cfg_mod  # noqa: E402
from icu_polypharmacy_timeline.ingest.his_view import rows_to_events  # noqa: E402
from icu_polypharmacy_timeline.merge.align import (  # noqa: E402
    merge_sources,
    persist_merged,
)

PATIENT = "PT-ICU-DEMO"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat()


def main() -> Path:
    cfg_mod.reset_for_tests()
    db._reset_for_tests(str(DB_PATH))
    db.init_db(db_path=str(DB_PATH))

    base = _now() - timedelta(hours=20)

    # 5 条 HIS 视图行（同一 patient_id，覆盖三种药；Norepinephrine 中间 1 条触发剂量突变）
    # 注意：order_id 是 merge 的分区键——同 order_id 内的连续条目会算 dose_delta_pct。
    # 为了让 +37.5% 警示色落到截图上，前 3 条 Norepinephrine 必须共用同一 order_id。
    his_rows = [
        {
            "order_id": "ORD-DEMO-001",  # Norepinephrine 同一 order 下的 3 段剂量调整
            "patient_id": PATIENT,
            "drug_code_atc": "C01CA24",
            "drug_name": "Norepinephrine",
            "dose_value": 4.0,
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": _iso(base),
            "order_end_at": _iso(base + timedelta(hours=20)),
            "order_status": "active",
        },
        {
            "order_id": "ORD-DEMO-001",  # 同 order 内的剂量上调 → +37.5% 触发警示色
            "patient_id": PATIENT,
            "drug_code_atc": "C01CA24",
            "drug_name": "Norepinephrine",
            "dose_value": 5.5,  # +37.5% 触发警示色
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": _iso(base + timedelta(hours=2)),
            "order_end_at": _iso(base + timedelta(hours=20)),
            "order_status": "active",
        },
        {
            "order_id": "ORD-DEMO-002",
            "patient_id": PATIENT,
            "drug_code_atc": "C01CA04",
            "drug_name": "Dopamine",
            "dose_value": 5.0,
            "dose_unit": "ug/kg/min",
            "route_code": "IV",
            "order_start_at": _iso(base + timedelta(hours=1)),
            "order_end_at": _iso(base + timedelta(hours=12)),
            "order_status": "active",
        },
        {
            "order_id": "ORD-DEMO-003",
            "patient_id": PATIENT,
            "drug_code_atc": "N05CD08",
            "drug_name": "Midazolam",
            "dose_value": 2.0,
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": _iso(base + timedelta(hours=3)),
            "order_end_at": _iso(base + timedelta(hours=10)),
            "order_status": "active",
        },
        {
            "order_id": "ORD-DEMO-001",  # 第 3 次剂量微调 +1.8%（5.5→5.6）→ 不触发警示
            "patient_id": PATIENT,
            "drug_code_atc": "C01CA24",
            "drug_name": "Norepinephrine",
            "dose_value": 5.6,
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": _iso(base + timedelta(hours=18)),
            "order_end_at": _iso(base + timedelta(hours=24)),
            "order_status": "active",
        },
    ]

    his_events: list[dict] = []
    for row in his_rows:
        evs = rows_to_events([row])
        his_events.extend(evs)
        for ev in evs:
            db.insert_raw_event(**ev)

    # HL7 同步事件：1 条 Midazolam 5mg（与 HIS 同 patient/order 形成时间窗对照）
    hl7_msg = (
        "MSH|^~\\&|PHARM|HOSP|RCV|HOSP|"
        + _now().strftime("%Y%m%d%H%M%S")
        + "||RAS^O17|HL7DEMO|P|2.5\r"
        + "PID|1||" + PATIENT + "^^^HOSP^MR||测试^A^B\r"
        + "ORC|NW|ORD-DEMO-006|||||1^once\r"
        + "RXE|N05CD08^Midazolam^ATC|5|mg\r"
        + "RXR|IV^Intravenous^HL70162\r"
        + "RXA|0|1|" + _now().strftime("%Y%m%d%H%M%S")
        + "||5|mg|" + _now().strftime("%Y%m%d%H%M%S")
        + "||Midazolam bolus"
    )

    # 不调用 HL7 解析器，构造等价 dict 走 raw_event
    hl7_event = {
        "source_type": "HL7",
        "patient_id": PATIENT,
        "effective_at": _iso(base + timedelta(hours=4)),
        "raw_payload": hl7_msg,
        "message_type": "RAS^O17",
        "control_id": "HL7DEMO",
        "order_id": "ORD-DEMO-006",
        "drug_code_atc": "N05CD08",
        "drug_name": "Midazolam",
        "dose_value": 5.0,
        "dose_unit": "mg",
        "route_code": "IV",
    }
    db.insert_raw_event(**hl7_event)
    hl7_events = [hl7_event]

    # 跑 merge
    merged_df = merge_sources(
        hl7_events, his_events, arrival_at=_iso(_now())
    )
    row_ids = persist_merged(merged_df)

    # 演示态：把最早一条标 CONFIRMED，最后一条标 WRITE_FAILED
    # 现在第 1 条和最后一条都落在 ORD-DEMO-001（Norepinephrine 同 order 的首/末次）
    if row_ids:
        db.mark_confirmed(
            merged_event_id=row_ids[0],
            patient_id=PATIENT,
            order_id="ORD-DEMO-001",
            fhir_resource_id=None,
            http_status_code=200,
            request_body="screenshot seed confirmed",
            idempotency_key="seed-confirm-0",
            actor="icu-px-01",
        )
    if len(row_ids) >= 2:
        db.mark_failed(
            merged_event_id=row_ids[-1],
            patient_id=PATIENT,
            order_id="ORD-DEMO-001",  # 末次 Norepinephrine（5.6mg）已合到 ORD-DEMO-001
            error_code="seed_demo_failed",
            request_payload="screenshot seed failed",
            http_status_code=422,
            error_body="simulated write failure for screenshot",
            idempotency_key="seed-fail-last",
        )

    print(f"seeded db_path={DB_PATH} merged_rows={len(row_ids)}")
    return DB_PATH


if __name__ == "__main__":
    main()
