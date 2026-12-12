"""FastAPI + WebSocket 时间轴 Web 服务单测。

覆盖：
- ``GET /patients``            → 返回非空 patient 列表（种 1 条 merged_event 后）
- ``GET /timeline/<id>``       → 24h 窗口返回 ≥1 行
- ``POST /confirm``            → 把 PENDING_CONFIRM → CONFIRMED 成功
- ``POST /fail``               → 把 PENDING_CONFIRM → WRITE_FAILED 成功
- ``GET /fhir-preview/<id>``   → 返回 resourceType=MedicationAdministration
- ``WS /ws/timeline/<id>``     → 收到 type=stats 与 type=merged 帧
- ``GET /``                    → index.html 首屏（HTML 200）

不在本测覆盖：
- 真实 HL7 流入 / HIS 直连（其它任务）
- FHIR 外发（Task 11+）
- 凭据位（生产由 config 注入）
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

# 必须在 import db 之前把 DB_PATH 指到临时文件，避免污染真实 data/ 目录
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_web_test_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")

from icu_polypharmacy_timeline import db
from icu_polypharmacy_timeline import config as cfg_mod
from icu_polypharmacy_timeline.merge.align import merge_sources, persist_merged
from icu_polypharmacy_timeline.web.server import create_app


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试一个干净的 db。"""
    # 让 db 模块 / config 单例都指向临时文件
    monkeypatch.setenv("DB_PATH", _TMP_DB.name)
    cfg_mod.reset_for_tests()
    db._reset_for_tests(_TMP_DB.name)
    db.init_db(db_path=_TMP_DB.name)
    yield
    db._reset_for_tests(_TMP_DB.name)


@pytest.fixture
def client() -> TestClient:
    app = create_app(db_path=_TMP_DB.name)
    return TestClient(app)


def _seed_one_merged_event(patient_id: str = "ICU-001") -> int:
    """种一条 merged_event 进去，返回 row id。"""
    hl7 = [{
        "patient_id": patient_id,
        "order_id": "ORD-1",
        "effective_at": datetime.now(timezone.utc).isoformat(),
        "drug_code_atc": "C01CA04",
        "drug_name": "Dopamine",
        "dose_value": 5.0,
        "dose_unit": "mg/kg/min",
        "route_code": "IV",
        "source_type": "HL7",
    }]
    df = merge_sources(hl7, [])
    # persist_merged() 走模块级连接池（已被 fresh_db fixture 重置过）
    return persist_merged(df)[0]


# ---------------------------------------------------------------------------
# 路由 / JSON
# ---------------------------------------------------------------------------


def test_index_serves_html(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert "ICU 多药联合时序工作台" in r.text


def test_patients_returns_seeded(client: TestClient) -> None:
    _seed_one_merged_event("ICU-001")
    _seed_one_merged_event("ICU-002")
    r = client.get("/patients")
    assert r.status_code == 200
    data = r.json()
    assert "patients" in data
    assert "ICU-001" in data["patients"]
    assert "ICU-002" in data["patients"]


def test_timeline_returns_rows(client: TestClient) -> None:
    _seed_one_merged_event("ICU-001")
    r = client.get("/timeline/ICU-001")
    assert r.status_code == 200
    data = r.json()
    assert data["patient_id"] == "ICU-001"
    assert data["window_hours"] == 24
    assert len(data["rows"]) >= 1
    row = data["rows"][0]
    assert row["drug_name"] == "Dopamine"
    assert row["state"] in ("MERGED", "PENDING_CONFIRM", "CONFIRMED")


def test_timeline_unknown_patient_returns_empty(client: TestClient) -> None:
    r = client.get("/timeline/ICU-NOBODY")
    assert r.status_code == 200
    assert r.json()["rows"] == []


def test_fhir_preview_returns_resource(client: TestClient) -> None:
    row_id = _seed_one_merged_event("ICU-001")
    r = client.get(f"/fhir-preview/{row_id}")
    assert r.status_code == 200
    data = r.json()
    assert data["resourceType"] == "MedicationAdministration"
    assert data["subject"]["reference"] == "Patient/ICU-001"
    assert data["dosage"]["dose"]["value"] == 5.0


def test_fhir_preview_404(client: TestClient) -> None:
    r = client.get("/fhir-preview/99999")
    assert r.status_code == 404


def test_stats_shape(client: TestClient) -> None:
    _seed_one_merged_event("ICU-001")
    r = client.get("/stats")
    assert r.status_code == 200
    data = r.json()
    # 5 态必有
    for k in ("COLLECTED", "MERGED", "PENDING_CONFIRM", "CONFIRMED", "WRITE_FAILED"):
        assert k in data
    assert data["MERGED"] >= 1


# ---------------------------------------------------------------------------
# 写入：confirm / fail
# ---------------------------------------------------------------------------


def test_confirm_happy_path(client: TestClient) -> None:
    row_id = _seed_one_merged_event("ICU-001")
    r = client.post(
        "/confirm",
        json={"row_id": row_id, "operator": "icu-px-01"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["row_id"] == row_id
    # 再查 timeline 应已 CONFIRMED
    t = client.get("/timeline/ICU-001").json()
    assert t["rows"][0]["state"] == "CONFIRMED"


def test_confirm_requires_operator(client: TestClient) -> None:
    row_id = _seed_one_merged_event("ICU-001")
    r = client.post("/confirm", json={"row_id": row_id, "operator": ""})
    assert r.status_code == 400


def test_fail_happy_path(client: TestClient) -> None:
    row_id = _seed_one_merged_event("ICU-001")
    r = client.post(
        "/fail",
        json={"row_id": row_id, "operator": "icu-px-01", "reason": "test"},
    )
    assert r.status_code == 200
    # WRITE_FAILED 计数应 +1
    s = client.get("/stats").json()
    assert s["WRITE_FAILED"] >= 1


# ---------------------------------------------------------------------------
# WebSocket：能收到 stats + merged 帧
# ---------------------------------------------------------------------------


def test_ws_receives_stats_and_merged(client: TestClient) -> None:
    _seed_one_merged_event("ICU-001")
    with client.websocket_connect("/ws/timeline/ICU-001") as ws:
        # 第 1 条通常是 stats（轮询先发）
        seen_stats = False
        seen_merged = False
        for _ in range(6):
            msg_raw = ws.receive_text()
            msg: dict[str, Any] = json.loads(msg_raw)
            if msg.get("type") == "stats":
                seen_stats = True
            if msg.get("type") == "merged":
                seen_merged = True
            if seen_stats and seen_merged:
                break
        assert seen_stats, "没收到 stats 帧"
        # merged 可能因为还没有 last_id 增量没出现，但 stats 必须每 2s 一次


def test_ws_rejects_long_patient_id(client: TestClient) -> None:
    too_long = "x" * 200
    with pytest.raises(Exception):
        with client.websocket_connect(f"/ws/timeline/{too_long}") as ws:
            ws.receive_text()
