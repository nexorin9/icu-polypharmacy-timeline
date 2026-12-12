"""端到端 (E2E) 测试 —— 走完整 HL7/HIS 流入 → 合并 → WebSocket → 浏览器渲染。

**与 test_web_server.py 的区别**

- ``test_web_server.py`` 直接构造 ``merge_sources`` 所需的事件 dict（绕开 HL7 解析与
  ``insert_raw_event`` 写库），只覆盖 Web 路由契约。
- 本测走 **真实完整管线**：

    parse_hl7_message(raw_hl7)   ←  HL7 v2 RAS^O17 报文（与 test_mllp_parser 同源）
        │
        ▼ ParsedHL7Message.to_event_dict()
    db.insert_raw_event(source_type='HL7', ...)
        │
        ▼
    rows_to_events([his_view_row])  ←  HIS 视图脱敏样例行
        │
        ▼
    db.insert_raw_event(source_type='HIS', ...)
        │
        ▼
    merge_sources([hl7], [his]) → polars DataFrame（30% 阈值 + LAG 时间窗）
        │
        ▼
    persist_merged(merged_df)   →  写 merged_event（state=MERGED）
        │
        ▼
    FastAPI TestClient 驱动：
        GET  /timeline/{patient_id}
        GET  /fhir-preview/{row_id}
        WS   /ws/timeline/{patient_id}
        POST /confirm

**端到端断言**

- 同一 (patient_id, order_id) 的 HL7 + HIS 双源 → 2 条 merged_event 行
- FHIR 预览 resourceType=MedicationAdministration + 字段值对齐
- WebSocket 推送 ``type=stats`` 帧（轮询必有）
- ``POST /confirm`` 后 state 由 MERGED → CONFIRMED

**不在本测覆盖**

- 真实 FHIR POST 外发（任务 19+；本测只走内存预览渲染）
- 真实 PG / psycopg2 HIS 直连（任务 9+；本测用 SQLAlchemy/字典 + rows_to_events）
- 模型调用（任务 20+）
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

# 必须在 import db 之前把 DB_PATH 指到临时文件，避免污染真实 data/ 目录
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_e2e_test_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")

from icu_polypharmacy_timeline import db  # noqa: E402
from icu_polypharmacy_timeline import config as cfg_mod  # noqa: E402
from icu_polypharmacy_timeline.ingest.his_view import rows_to_events  # noqa: E402
from icu_polypharmacy_timeline.ingest.mllp import (  # noqa: E402
    ParsedHL7Message,
    parse_hl7_message,
)
from icu_polypharmacy_timeline.merge.align import (  # noqa: E402
    merge_sources,
    persist_merged,
)
from icu_polypharmacy_timeline.web.server import create_app  # noqa: E402


# ---------------------------------------------------------------------------
# 样例：完整 HL7 v2 RAS^O17 报文（与 test_mllp_parser.RAS_O17_SAMPLE 同步）
# ---------------------------------------------------------------------------

HL7_RAS_O17 = (
    "MSH|^~\\&|PHARM|HOSP|RCV|HOSP|20261016093000||RAS^O17|RAS00001|P|2.5\r"
    "PID|1||PT-ICU-001^^^HOSP^MR||测试^A^B\r"
    "ORC|NW|ORDER-ICU-0001|||||1^once\r"
    "RXE|C01G079NORE^Norepinephrine^TST|5.5|mg\r"
    "RXR|IV^Intravenous^HL70162\r"
    "RXA|0|1|20261016093000||5.5|mg|20261016093500||Norepinephrine drip"
)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试一个干净 SQLite（指向临时文件）。"""
    monkeypatch.setenv("DB_PATH", _TMP_DB.name)
    cfg_mod.reset_for_tests()
    db._reset_for_tests(_TMP_DB.name)
    db.init_db(db_path=_TMP_DB.name)
    yield
    db._reset_for_tests(_TMP_DB.name)


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(db_path=_TMP_DB.name))


# ---------------------------------------------------------------------------
# 工具：解析 → 写 raw_event → merge
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ingest_hl7(raw: str) -> ParsedHL7Message:
    """完整 HL7 解析 → 落 raw_event（state=COLLECTED，source_type=HL7）。"""
    parsed = parse_hl7_message(raw)
    assert parsed.parsing_failed is False, (
        f"HL7 解析失败：error_code={parsed.error_code} msg={parsed.error_message}"
    )
    db.insert_raw_event(source_type="HL7", **parsed.to_event_dict())
    return parsed


def _ingest_his_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """HIS 视图行 → rows_to_events → 落 raw_event（state=COLLECTED，source_type=HIS）。"""
    events = rows_to_events([row])
    assert events, "rows_to_events 至少要返回 1 条事件"
    evt = events[0]
    db.insert_raw_event(**evt)
    return evt


def _merge_persist(hl7: List[Dict[str, Any]], his: List[Dict[str, Any]]) -> List[int]:
    merged_df = merge_sources(hl7, his, arrival_at=_now_iso())
    return persist_merged(merged_df)


# ---------------------------------------------------------------------------
# 端到端：HL7 单独走完
# ---------------------------------------------------------------------------


def test_hl7_only_full_pipeline_appears_in_timeline(client: TestClient) -> None:
    """HL7 RAS^O17 → raw_event → merge → GET /timeline 出现 1 条 merged_event。"""
    parsed = _ingest_hl7(HL7_RAS_O17)

    # 解析产物 → 入 merge
    hl7_event = parsed.to_event_dict()
    # source_type 由 insert_raw_event 单独传，merge_sources 需要 dict 自带
    hl7_event["source_type"] = "HL7"
    # 写库时 raw_event.effective_at 用「现在」兜底，确保 24h 窗口能命中
    hl7_event["effective_at"] = _now_iso()
    row_ids = _merge_persist([hl7_event], [])
    assert len(row_ids) == 1, "应只生成 1 条 merged_event"

    # GET /timeline
    r = client.get("/timeline/PT-ICU-001")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["patient_id"] == "PT-ICU-001"
    assert data["window_hours"] == 24
    assert len(data["rows"]) == 1
    row = data["rows"][0]
    assert row["drug_name"] == "Norepinephrine drip"
    assert row["drug_code_atc"] == "C01G079NORE"
    assert row["source_type"] == "HL7"
    assert row["state"] in ("MERGED", "PENDING_CONFIRM")


# ---------------------------------------------------------------------------
# 端到端：HIS 视图行单独走完
# ---------------------------------------------------------------------------


def test_his_only_full_pipeline_appears_in_timeline(client: TestClient) -> None:
    """HIS 视图行 → rows_to_events → raw_event → merge → timeline。"""
    now = _now_iso()
    his_row = {
        "order_id": "ORDER-ICU-0099",
        "patient_id": "PT-ICU-002",
        "drug_code_atc": "C01CA04",
        "drug_name": "Dopamine",
        "dose_value": 5.0,
        "dose_unit": "ug/kg/min",
        "route_code": "IV",
        "order_start_at": now,
        "order_end_at": now,
        "order_status": "active",
    }
    evt = _ingest_his_row(his_row)
    evt["effective_at"] = now  # 24h 窗口兜底

    row_ids = _merge_persist([], [evt])
    assert len(row_ids) == 1

    r = client.get("/timeline/PT-ICU-002")
    assert r.status_code == 200
    rows = r.json()["rows"]
    assert len(rows) == 1
    assert rows[0]["drug_name"] == "Dopamine"
    assert rows[0]["source_type"] == "HIS"
    assert rows[0]["drug_code_atc"] == "C01CA04"


# ---------------------------------------------------------------------------
# 端到端：HL7 + HIS 双源同 patient 合并
# ---------------------------------------------------------------------------


def test_hl7_plus_his_unified_timeline(client: TestClient) -> None:
    """同一 (patient, order) 双源 → 2 条 merged_event 行（不同药物）。"""
    parsed = _ingest_hl7(HL7_RAS_O17)
    hl7_event = parsed.to_event_dict()
    hl7_event["source_type"] = "HL7"
    hl7_event["effective_at"] = _now_iso()

    now = _now_iso()
    his_row = {
        "order_id": "ORDER-ICU-0099",
        "patient_id": "PT-ICU-001",  # 与 HL7 同 patient
        "drug_code_atc": "C01CA04",
        "drug_name": "Dopamine",
        "dose_value": 5.0,
        "dose_unit": "ug/kg/min",
        "route_code": "IV",
        "order_start_at": now,
        "order_end_at": now,
        "order_status": "active",
    }
    his_evt = _ingest_his_row(his_row)
    his_evt["effective_at"] = now

    row_ids = _merge_persist([hl7_event], [his_evt])
    assert len(row_ids) == 2, f"应生成 2 条 merged_event，实际 {len(row_ids)}"

    r = client.get("/timeline/PT-ICU-001")
    rows = r.json()["rows"]
    assert len(rows) == 2

    drug_names = {row["drug_name"] for row in rows}
    assert "Norepinephrine drip" in drug_names
    assert "Dopamine" in drug_names

    # source_type 分布：HL7 + HIS
    source_types = sorted({row["source_type"] for row in rows})
    assert source_types == ["HIS", "HL7"]


# ---------------------------------------------------------------------------
# 端到端：FHIR 预览（GET /fhir-preview/{row_id}）字段对齐
# ---------------------------------------------------------------------------


def test_fhir_preview_renders_merged_event_from_e2e(client: TestClient) -> None:
    parsed = _ingest_hl7(HL7_RAS_O17)
    hl7_event = parsed.to_event_dict()
    hl7_event["source_type"] = "HL7"
    hl7_event["effective_at"] = _now_iso()
    row_ids = _merge_persist([hl7_event], [])
    row_id = row_ids[0]

    r = client.get(f"/fhir-preview/{row_id}")
    assert r.status_code == 200
    data = r.json()
    assert data["resourceType"] == "MedicationAdministration"
    assert data["id"] == f"merged-{row_id}"
    assert data["status"] == "in-progress"
    assert data["subject"]["reference"] == "Patient/PT-ICU-001"
    # 剂量：HL7 RAS^O17 RXA-5/RXA-6 = 5.5 mg
    assert data["dosage"]["dose"]["value"] == 5.5
    assert data["dosage"]["dose"]["unit"] == "mg"
    assert data["dosage"]["route"]["coding"][0]["code"] == "IV"
    assert data["medicationCodeableConcept"]["coding"][0]["code"] == "C01G079NORE"
    assert data["medicationCodeableConcept"]["text"] == "Norepinephrine drip"
    # extension 透传 source_type
    ext = {item["url"].rsplit("/", 1)[-1]: item for item in data["extension"]}
    assert ext["source-type"]["valueString"] == "HL7"
    assert ext["alert"]["valueBoolean"] is False


# ---------------------------------------------------------------------------
# 端到端：WebSocket 推送（轮询 stats + merged 帧）
# ---------------------------------------------------------------------------


def test_websocket_receives_stats_after_e2e_seed(client: TestClient) -> None:
    """完整管线种 1 条 → WebSocket 至少收到一条 stats 帧。"""
    parsed = _ingest_hl7(HL7_RAS_O17)
    hl7_event = parsed.to_event_dict()
    hl7_event["source_type"] = "HL7"
    hl7_event["effective_at"] = _now_iso()
    _merge_persist([hl7_event], [])

    seen_stats = False
    seen_merged = False
    with client.websocket_connect("/ws/timeline/PT-ICU-001") as ws:
        # 最多收 8 帧（2s 间隔 × 4 轮）
        for _ in range(8):
            msg_raw = ws.receive_text()
            msg: Dict[str, Any] = json.loads(msg_raw)
            mtype = msg.get("type")
            if mtype == "stats":
                seen_stats = True
                assert "stats" in msg
                # 5 态必有，且至少 1 条 MERGED
                assert msg["stats"].get("MERGED", 0) >= 1
            elif mtype == "merged":
                seen_merged = True
                # 新增行应为 1 条
                assert len(msg["rows"]) >= 1
            if seen_stats and seen_merged:
                break
    assert seen_stats, "WebSocket 必须收到 type=stats 帧"


# ---------------------------------------------------------------------------
# 端到端：POST /confirm 走完状态机
# ---------------------------------------------------------------------------


def test_confirm_transitions_state_after_e2e_seed(client: TestClient) -> None:
    """完整管线种入 → POST /confirm → 再次 GET /timeline state=CONFIRMED。"""
    parsed = _ingest_hl7(HL7_RAS_O17)
    hl7_event = parsed.to_event_dict()
    hl7_event["source_type"] = "HL7"
    hl7_event["effective_at"] = _now_iso()
    row_ids = _merge_persist([hl7_event], [])
    row_id = row_ids[0]

    r = client.post(
        "/confirm",
        json={"row_id": row_id, "operator": "icu-px-01"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["row_id"] == row_id
    assert body["confirmed_event_id"] > 0

    t = client.get("/timeline/PT-ICU-001").json()
    rows = t["rows"]
    assert len(rows) == 1
    assert rows[0]["state"] == "CONFIRMED"
    assert rows[0]["id"] == row_id

    # /stats 也应反映
    s = client.get("/stats").json()
    assert s["CONFIRMED"] >= 1
    assert s["MERGED"] == 0  # 已从 MERGED 池迁出


# ---------------------------------------------------------------------------
# 端到端：stats / patients 路由
# ---------------------------------------------------------------------------


def test_patients_and_stats_after_e2e_seed(client: TestClient) -> None:
    parsed = _ingest_hl7(HL7_RAS_O17)
    hl7_event = parsed.to_event_dict()
    hl7_event["source_type"] = "HL7"
    hl7_event["effective_at"] = _now_iso()
    _merge_persist([hl7_event], [])

    r = client.get("/patients")
    assert r.status_code == 200
    assert "PT-ICU-001" in r.json()["patients"]

    s = client.get("/stats").json()
    # 5 态必有
    for k in ("COLLECTED", "MERGED", "PENDING_CONFIRM", "CONFIRMED", "WRITE_FAILED"):
        assert k in s
    # 至少 1 条 MERGED（HL7 → merge 后）
    assert s["MERGED"] >= 1
    # raw_event 里至少 1 条 COLLECTED（HL7 写过 raw_event）
    assert s["COLLECTED"] >= 1
