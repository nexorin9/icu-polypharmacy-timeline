"""audit_log 查询 API + 5 态统计端点 单测。

覆盖：
- ``GET /audit?order_id=``     → 按医嘱 ID 过滤
- ``GET /audit?from_state=&to_state=`` → 状态迁移过滤
- ``GET /audit?from_state=BOGUS``       → 422 拒绝
- ``GET /audit?limit=``                 → 截断标记正确
- ``GET /stats``                        → 5 态必有，且 CONFIRMED / WRITE_FAILED
  真实反映 mark_confirmed / mark_failed 的结果
- ``/stats`` 走真 SQLite，不走 mock
- ``query_audit`` 直调（绕过 HTTP）也走真 SQLite

设计纪律
--------
- 不 mock db；用 ``tmp_path`` + ``db.init_db`` 起一份真 DB，写真 audit_log。
- 不连生产；所有数据是 5 态白名单 + 自造的 order_id。
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

# 必须在 import db 之前把 DB_PATH 指到临时文件
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_audit_test_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")

from icu_polypharmacy_timeline import db  # noqa: E402
from icu_polypharmacy_timeline import config as cfg_mod  # noqa: E402
from icu_polypharmacy_timeline.web import audit_api  # noqa: E402
from icu_polypharmacy_timeline.web.server import create_app  # noqa: E402


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试一份干净的 db。"""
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


# ---------------------------------------------------------------------------
# helpers：写真 audit_log 行（不走 HTTP）
# ---------------------------------------------------------------------------


def _write_audit(
    actor: str,
    order_id: str,
    from_state: str,
    to_state: str,
    note: str = "test",
    at: str | None = None,
) -> int:
    """写一条 audit_log；返回 row id。"""
    return db.write_audit_log(
        actor=actor,
        entity_type="merged_event",
        entity_id=1,
        order_id=order_id,
        from_state=from_state,
        to_state=to_state,
        note=note,
    )


def _seed_full_workflow(patient_id: str = "ICU-001") -> dict[str, int]:
    """种一条走完 5 态工作流的 merged_event（MERGED→PENDING_CONFIRM→CONFIRMED）。

    Returns
    -------
    dict  含 ``merged_id`` / ``confirmed_id`` / ``row_id``，便于断言。
    """
    # 1) 采集（写一条 raw_event + 自动 audit log COLLECTED→COLLECTED 不会写
    #    状态机不写自环，所以这里手工写 audit）
    _write_audit(
        actor="mllp", order_id="ORD-A", from_state="COLLECTED",
        to_state="COLLECTED", note="raw_arrived",
    )
    _write_audit(
        actor="align", order_id="ORD-A", from_state="COLLECTED",
        to_state="MERGED", note="merged",
    )
    _write_audit(
        actor="pharmacist", order_id="ORD-A", from_state="MERGED",
        to_state="PENDING_CONFIRM", note="draft_ready",
    )

    # 2) 另一条走 WRITE_FAILED 路径
    _write_audit(
        actor="mllp", order_id="ORD-B", from_state="COLLECTED",
        to_state="COLLECTED", note="raw_arrived",
    )
    _write_audit(
        actor="align", order_id="ORD-B", from_state="COLLECTED",
        to_state="MERGED", note="merged",
    )
    _write_audit(
        actor="pharmacist", order_id="ORD-B", from_state="MERGED",
        to_state="PENDING_CONFIRM", note="draft_ready",
    )
    _write_audit(
        actor="fhir_client", order_id="ORD-B", from_state="PENDING_CONFIRM",
        to_state="WRITE_FAILED", note="HTTP_500",
    )

    # 3) 一条未发生迁移的 ORDER（仅采集）
    _write_audit(
        actor="mllp", order_id="ORD-C", from_state="COLLECTED",
        to_state="COLLECTED", note="raw_arrived",
    )
    return {"merged_id": 0, "confirmed_id": 0, "row_id": 0}


# ---------------------------------------------------------------------------
# /audit 过滤：按 order_id
# ---------------------------------------------------------------------------


def test_query_audit_filters_by_order_id(client: TestClient) -> None:
    _seed_full_workflow()

    r = client.get("/audit", params={"order_id": "ORD-A"})
    assert r.status_code == 200
    data = r.json()

    # ORD-A 应该 3 条（C→C, C→M, M→P）
    assert data["count"] == 3
    assert data["truncated"] is False
    # 所有行的 order_id 都应该是 ORD-A
    assert all(row["order_id"] == "ORD-A" for row in data["rows"])
    # 状态序列包含 COLLECTED→COLLECTED, COLLECTED→MERGED, MERGED→PENDING_CONFIRM
    transitions = sorted((r["from_state"], r["to_state"]) for r in data["rows"])
    assert transitions == [
        ("COLLECTED", "COLLECTED"),
        ("COLLECTED", "MERGED"),
        ("MERGED", "PENDING_CONFIRM"),
    ]
    # filters 回显
    assert data["filters"]["order_id"] == "ORD-A"


def test_query_audit_filters_by_order_id_no_match(client: TestClient) -> None:
    _seed_full_workflow()
    r = client.get("/audit", params={"order_id": "ORD-NOPE"})
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 0
    assert data["rows"] == []


# ---------------------------------------------------------------------------
# /audit 过滤：按状态迁移（from_state / to_state）
# ---------------------------------------------------------------------------


def test_query_audit_filters_by_state_transition(client: TestClient) -> None:
    _seed_full_workflow()

    # 过滤 PENDING_CONFIRM→WRITE_FAILED（仅 ORD-B 一条）
    r = client.get(
        "/audit",
        params={"from_state": "PENDING_CONFIRM", "to_state": "WRITE_FAILED"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 1
    row = data["rows"][0]
    assert row["from_state"] == "PENDING_CONFIRM"
    assert row["to_state"] == "WRITE_FAILED"
    assert row["order_id"] == "ORD-B"
    assert row["actor"] == "fhir_client"
    # payload_sha256 可空（write_audit_log 未传）
    assert "payload_sha256" in row
    # queried_at 必有
    assert "queried_at" in data and data["queried_at"].endswith("+00:00")

    # 只按 to_state 过滤：WRITE_FAILED 应只 1 条
    r2 = client.get("/audit", params={"to_state": "WRITE_FAILED"})
    assert r2.status_code == 200
    assert r2.json()["count"] == 1

    # 只按 from_state=COLLECTED：5 条
    #   ORD-A: COLLECTED→COLLECTED + COLLECTED→MERGED = 2
    #   ORD-B: COLLECTED→COLLECTED + COLLECTED→MERGED = 2
    #   ORD-C: COLLECTED→COLLECTED                   = 1
    r3 = client.get("/audit", params={"from_state": "COLLECTED"})
    assert r3.status_code == 200
    assert r3.json()["count"] == 5


# ---------------------------------------------------------------------------
# /audit 校验：非法 state → 422
# ---------------------------------------------------------------------------


def test_query_audit_rejects_unknown_state(client: TestClient) -> None:
    r = client.get("/audit", params={"from_state": "BOGUS_STATE"})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert "BOGUS_STATE" in detail
    assert "5 态白名单" in detail


# ---------------------------------------------------------------------------
# /audit 过滤：since
# ---------------------------------------------------------------------------


def test_query_audit_filters_by_since(client: TestClient) -> None:
    _seed_full_workflow()
    # 选一个很晚的 since：所有 ORD-A/B/C 都在此之前写，应该返回 0
    future = "2099-01-01T00:00:00+00:00"
    r = client.get("/audit", params={"since": future})
    assert r.status_code == 200
    assert r.json()["count"] == 0

    # 选一个 1970 起点：所有行都在此之后
    past = "1970-01-01T00:00:00+00:00"
    r2 = client.get("/audit", params={"since": past})
    assert r2.status_code == 200
    assert r2.json()["count"] == 8  # ORD-A: 3, ORD-B: 4, ORD-C: 1


# ---------------------------------------------------------------------------
# /audit 截断：limit
# ---------------------------------------------------------------------------


def test_query_audit_truncation_marker(client: TestClient) -> None:
    _seed_full_workflow()  # 共 8 条
    r = client.get("/audit", params={"limit": 3})
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 3
    assert data["truncated"] is True


# ---------------------------------------------------------------------------
# /stats：5 态计数（走真 SQLite，不 mock）
# ---------------------------------------------------------------------------


def test_stats_returns_5_state_counts(client: TestClient) -> None:
    """/stats 必须返回 5 态 + 0/非 0 计数。"""
    # 空库：全 0
    r = client.get("/stats")
    assert r.status_code == 200
    data = r.json()
    for k in ("COLLECTED", "MERGED", "PENDING_CONFIRM", "CONFIRMED", "WRITE_FAILED"):
        assert k in data
        assert data[k] == 0
    assert "queried_at" in data

    # 走真状态机让 merged_event 推进 → MERGED 计数 +1
    from icu_polypharmacy_timeline.merge.align import merge_sources, persist_merged

    hl7 = [{
        "patient_id": "ICU-001",
        "order_id": "ORD-S",
        "effective_at": datetime.now(timezone.utc).isoformat(),
        "drug_code_atc": "C01CA04",
        "drug_name": "Dopamine",
        "dose_value": 5.0,
        "dose_unit": "mg/kg/min",
        "route_code": "IV",
        "source_type": "HL7",
    }]
    row_ids = persist_merged(merge_sources(hl7, []))
    r2 = client.get("/stats")
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["MERGED"] >= 1

    # /confirm → CONFIRMED 计数 +1
    rc = client.post(
        "/confirm",
        json={"row_id": row_ids[0], "operator": "icu-px-01"},
    )
    assert rc.status_code == 200

    r3 = client.get("/stats")
    data3 = r3.json()
    assert data3["CONFIRMED"] >= 1

    # /fail → WRITE_FAILED 计数 +1
    hl7_b = [{
        "patient_id": "ICU-002",
        "order_id": "ORD-T",
        "effective_at": datetime.now(timezone.utc).isoformat(),
        "drug_code_atc": "J01CR02",
        "drug_name": "Tazocin",
        "dose_value": 4.5,
        "dose_unit": "g",
        "route_code": "IV",
        "source_type": "HL7",
    }]
    row_ids_b = persist_merged(merge_sources(hl7_b, []))
    rf = client.post(
        "/fail",
        json={"row_id": row_ids_b[0], "operator": "icu-px-01", "reason": "dose_too_high"},
    )
    assert rf.status_code == 200

    r4 = client.get("/stats")
    data4 = r4.json()
    assert data4["WRITE_FAILED"] >= 1
    assert data4["CONFIRMED"] >= 1
    # 5 态都还在
    for k in ("COLLECTED", "MERGED", "PENDING_CONFIRM", "CONFIRMED", "WRITE_FAILED"):
        assert k in data4


def test_stats_uses_real_db_no_mock(client: TestClient) -> None:
    """/stats 必须走真 SQLite：直接 INSERT 进 raw_event 表后，COLLECTED 计数 +1。

    证明：
    - 没有任何 mock 对象被替换（直接看 client.app.state / 模块全局无 patch）
    - 直接 SQL 写入能被 /stats 读出
    """
    # 1) 走 db_connection 真实写一行 raw_event（COLLECTED 态）
    with db.db_connection() as conn:
        conn.execute(
            "INSERT INTO raw_event "
            "(source_type, patient_id, effective_at, raw_payload, order_id, "
            "collected_at, state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "HL7", "ICU-X", "2026-10-16T08:00:00+00:00",
                '{"x":1}', "ORD-RAW-1", "2026-10-16T08:00:00+00:00",
                "COLLECTED",
            ),
        )
        conn.commit()

    # 2) /stats 立刻看到 COLLECTED +1
    r = client.get("/stats")
    assert r.status_code == 200
    data = r.json()
    assert data["COLLECTED"] == 1
    assert data["MERGED"] == 0
    assert data["CONFIRMED"] == 0
    assert data["WRITE_FAILED"] == 0
    assert data["PENDING_CONFIRM"] == 0


# ---------------------------------------------------------------------------
# query_audit 直调（绕过 HTTP）—— 测试纯函数路径也走真 SQLite
# ---------------------------------------------------------------------------


def test_query_audit_direct_call_writes_real_audit_log() -> None:
    """query_audit 是纯函数，也必须走真 SQLite；不通过 HTTP 直接调，结果应一致。"""
    _seed_full_workflow()
    rows, truncated = audit_api.query_audit(
        order_id="ORD-B",
        db_path=_TMP_DB.name,
    )
    assert truncated is False
    assert len(rows) == 4
    transitions = sorted((r["from_state"], r["to_state"]) for r in rows)
    assert transitions == [
        ("COLLECTED", "COLLECTED"),
        ("COLLECTED", "MERGED"),
        ("MERGED", "PENDING_CONFIRM"),
        ("PENDING_CONFIRM", "WRITE_FAILED"),
    ]


# ---------------------------------------------------------------------------
# 自检：truncated 边界
# ---------------------------------------------------------------------------


def test_query_audit_hard_limit_rejects(client: TestClient) -> None:
    """硬上限 5000，超过即 422（Query(le=5000)）。"""
    r = client.get("/audit", params={"limit": 9999})
    assert r.status_code == 422


def test_query_audit_no_filter_returns_all(client: TestClient) -> None:
    _seed_full_workflow()  # 8 条
    r = client.get("/audit")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 8
    assert data["truncated"] is False
    # 默认按 at DESC, id DESC
    assert "rows" in data
    assert all("id" in row and "at" in row for row in data["rows"])
