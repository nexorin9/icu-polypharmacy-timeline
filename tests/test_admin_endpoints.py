"""管理员 CLI 端点（GET /admin/stuck + POST /admin/reset/{event_id}）单测。

覆盖：

- ``GET /admin/stuck?threshold_minutes=10`` 只返回 PENDING_CONFIRM 且
  merged_at 早于阈值的行；新近的 PENDING_CONFIRM 与非 PENDING_CONFIRM 状态
  （MERGED / CONFIRMED / WRITE_FAILED）一律不出现。
- ``POST /admin/reset/{event_id}`` 把 PENDING_CONFIRM 改回 MERGED，
  且写一条 ``actor=admin_<operator>`` 且 ``note=admin_reset`` 的 audit_log。
- 无 ``X-Admin-Token`` 头 → 401，body 仅 ``{"error": "unauthorized"}``，
  **不** 携带 patient_id / order_id / drug_name / dose_value。
- 错误 token 同样 401，**不** 泄露任何事件字段。
- 鉴权 helper 单元：空 expected / 空 provided / 大小写敏感。

设计纪律
--------

- 不 mock db；用 ``tmp_path`` + ``db.init_db`` 起一份真 DB。
- 不连生产；所有数据是 5 态白名单 + 自造的 order_id / patient_id。
- 显式 ``monkeypatch.setenv("ADMIN_TOKEN", "...")`` 覆盖默认空 token。
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

# 必须在 import db 之前把 DB_PATH 指到临时文件
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_admin_test_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")

from icu_polypharmacy_timeline import db  # noqa: E402
from icu_polypharmacy_timeline import config as cfg_mod  # noqa: E402
from icu_polypharmacy_timeline.web import admin as admin_mod  # noqa: E402
from icu_polypharmacy_timeline.web.server import create_app  # noqa: E402


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试一份干净的 db + 显式 ADMIN_TOKEN。"""
    monkeypatch.setenv("DB_PATH", _TMP_DB.name)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin-token-abc")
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
# helpers
# ---------------------------------------------------------------------------


def _admin_headers() -> dict[str, str]:
    return {"X-Admin-Token": "test-admin-token-abc"}


def _seed_merged_with_pending_confirm(
    patient_id: str = "ICU-001",
    order_id: str = "ORD-A",
    *,
    merged_at: str | None = None,
    drug_name: str = "fentanyl",
    dose_value: float = 5.0,
    dose_unit: str = "mg",
    state: str = "PENDING_CONFIRM",
) -> int:
    """种一条 merged_event，可指定 merged_at 与 state。返回 id。"""
    if merged_at is None:
        merged_at = datetime.now(timezone.utc).isoformat()
    mid = db.upsert_merged_event(
        patient_id=patient_id,
        order_id=order_id,
        sequence_no=1,
        source_type="HL7",
        arrival_at=merged_at,
        effective_at=merged_at,
        dose_value=dose_value,
        drug_name=drug_name,
    )
    # upsert_merged_event 默认 state=MERGED；强制改成目标 state
    with db.db_connection() as conn:
        conn.execute(
            "UPDATE merged_event SET state = ?, merged_at = ?, "
            "dose_unit = ? WHERE id = ?",
            (state, merged_at, dose_unit, mid),
        )
        conn.commit()
    return mid


def _backdate_merged_at(event_id: int, minutes_ago: int) -> str:
    """把 merged_event.merged_at 改到 N 分钟前；返回新 ISO 8601。"""
    backdated = (
        datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    ).isoformat()
    with db.db_connection() as conn:
        conn.execute(
            "UPDATE merged_event SET merged_at = ? WHERE id = ?",
            (backdated, event_id),
        )
        conn.commit()
    return backdated


# ---------------------------------------------------------------------------
# /admin/stuck —— 阈值过滤
# ---------------------------------------------------------------------------


def test_stuck_threshold_filters_old_events(client: TestClient) -> None:
    """merged_at 距今 20 分钟的 PENDING_CONFIRM 应被阈值 10 命中；
    merged_at 距今 2 分钟的不应被命中；非 PENDING_CONFIRM 一律不算。"""
    # 1) 老事件：20 分钟前 PENDING_CONFIRM（应被列出）
    old_id = _seed_merged_with_pending_confirm(
        patient_id="ICU-OLD", order_id="ORD-OLD", drug_name="midazolam"
    )
    _backdate_merged_at(old_id, minutes_ago=20)

    # 2) 新事件：2 分钟前 PENDING_CONFIRM（不应被列出）
    new_id = _seed_merged_with_pending_confirm(
        patient_id="ICU-NEW", order_id="ORD-NEW", drug_name="propofol"
    )
    _backdate_merged_at(new_id, minutes_ago=2)

    # 3) 老但非 PENDING_CONFIRM（MERGED；不应被列出）
    merged_old_id = _seed_merged_with_pending_confirm(
        patient_id="ICU-M", order_id="ORD-M", state="MERGED", drug_name="norepinephrine"
    )
    _backdate_merged_at(merged_old_id, minutes_ago=30)

    # 4) 老但已 CONFIRMED（不应被列出）
    confirmed_old_id = _seed_merged_with_pending_confirm(
        patient_id="ICU-C", order_id="ORD-C", state="CONFIRMED", drug_name="vasopressin"
    )
    _backdate_merged_at(confirmed_old_id, minutes_ago=60)

    r = client.get(
        "/admin/stuck",
        params={"threshold_minutes": 10},
        headers=_admin_headers(),
    )
    assert r.status_code == 200, r.text
    data = r.json()

    assert data["count"] == 1, f"应只命中 1 条老 PENDING_CONFIRM，实得 {data['count']}"
    assert data["threshold_minutes"] == 10
    row = data["rows"][0]
    assert row["id"] == old_id
    assert row["patient_id"] == "ICU-OLD"
    assert row["order_id"] == "ORD-OLD"
    assert row["drug_name"] == "midazolam"
    # stuck_minutes 应在阈值附近（>= 阈值 10 一些误差）
    assert row["stuck_minutes"] >= 10.0


def test_stuck_default_threshold_is_ten_minutes(client: TestClient) -> None:
    """不传 threshold_minutes 时默认 10 分钟。"""
    # 5 分钟前 PENDING_CONFIRM
    e1 = _seed_merged_with_pending_confirm(patient_id="P1", order_id="O1")
    _backdate_merged_at(e1, minutes_ago=5)
    # 15 分钟前 PENDING_CONFIRM
    e2 = _seed_merged_with_pending_confirm(patient_id="P2", order_id="O2")
    _backdate_merged_at(e2, minutes_ago=15)

    r = client.get("/admin/stuck", headers=_admin_headers())
    assert r.status_code == 200
    data = r.json()
    assert data["threshold_minutes"] == 10
    assert data["count"] == 1
    assert data["rows"][0]["id"] == e2


# ---------------------------------------------------------------------------
# /admin/reset/{event_id} —— 状态重置 + 双轨 audit
# ---------------------------------------------------------------------------


def test_reset_writes_audit_log(client: TestClient) -> None:
    """POST /admin/reset/{id} 把 PENDING_CONFIRM 改回 MERGED，且写两条 audit_log：
    - 一条来自 _transition_merged_state（PENDING_CONFIRM→MERGED，actor=admin_xxx）
    - 一条来自 reset_event 显式追加的 admin_reset 留痕
    """
    eid = _seed_merged_with_pending_confirm(patient_id="ICU-R", order_id="ORD-R")
    _backdate_merged_at(eid, minutes_ago=20)  # 让它进入 stuck 列表

    # 调用前确认状态
    with db.db_connection() as conn:
        before = conn.execute(
            "SELECT state FROM merged_event WHERE id = ?", (eid,)
        ).fetchone()
    assert before["state"] == "PENDING_CONFIRM"

    r = client.post(
        f"/admin/reset/{eid}",
        headers=_admin_headers(),
        json={"actor": "ops_zhang", "reason": "stuck_over_15min"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["event_id"] == eid
    assert body["from_state"] == "PENDING_CONFIRM"
    assert body["to_state"] == "MERGED"
    assert body["actor"] == "admin_ops_zhang"
    assert body["audit_log_id"] > 0
    assert body["reset_at"].endswith("+00:00")

    # 1) 状态确实被改为 MERGED
    with db.db_connection() as conn:
        after = conn.execute(
            "SELECT state FROM merged_event WHERE id = ?", (eid,)
        ).fetchone()
    assert after["state"] == "MERGED"

    # 2) audit_log 至少有一条包含 actor=admin_ops_zhang 且 note 含 admin_reset
    with db.db_connection() as conn:
        audit_rows = conn.execute(
            "SELECT actor, from_state, to_state, note FROM audit_log "
            "WHERE entity_id = ? ORDER BY id",
            (eid,),
        ).fetchall()
    assert len(audit_rows) >= 1
    reset_rows = [
        r
        for r in audit_rows
        if r["actor"] == "admin_ops_zhang" and "admin_reset" in (r["note"] or "")
    ]
    assert len(reset_rows) >= 1
    rr = reset_rows[0]
    assert rr["from_state"] == "PENDING_CONFIRM"
    assert rr["to_state"] == "MERGED"
    assert "stuck_over_15min" in rr["note"]


def test_reset_rejects_non_pending_confirm(client: TestClient) -> None:
    """已经 MERGED 的事件不应被 reset（避免误操作覆盖终态）。"""
    eid = _seed_merged_with_pending_confirm(
        patient_id="ICU-X", order_id="ORD-X", state="MERGED"
    )
    r = client.post(
        f"/admin/reset/{eid}",
        headers=_admin_headers(),
        json={"actor": "ops_li"},
    )
    assert r.status_code == 409
    assert "MERGED" in r.text and "PENDING_CONFIRM" in r.text


def test_reset_missing_event_returns_404(client: TestClient) -> None:
    r = client.post(
        "/admin/reset/999999",
        headers=_admin_headers(),
        json={"actor": "ops_wang"},
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# 鉴权：401 + 不泄露事件细节
# ---------------------------------------------------------------------------


def test_missing_token_returns_401(client: TestClient) -> None:
    # 先种一条 PENDING_CONFIRM 老事件
    eid = _seed_merged_with_pending_confirm(patient_id="ICU-SEC", order_id="ORD-SEC")
    _backdate_merged_at(eid, minutes_ago=20)

    r = client.get("/admin/stuck", params={"threshold_minutes": 10})
    assert r.status_code == 401
    body = r.json()
    assert body == {"error": "unauthorized"}
    # 关键：响应体绝不携带任何事件字段
    forbidden_substrings = [
        "ICU-SEC",
        "ORD-SEC",
        "fentanyl",  # 药名
        "stuck_minutes",
    ]
    body_text = r.text
    for s in forbidden_substrings:
        assert s not in body_text, f"401 响应泄露字段 {s!r}: {body_text!r}"


def test_invalid_token_does_not_leak_event_details(client: TestClient) -> None:
    """错误 token 同样 401，body 不含 patient_id / order_id / drug_name / dose_value。"""
    eid = _seed_merged_with_pending_confirm(
        patient_id="ICU-LEAK",
        order_id="ORD-LEAK",
        drug_name="norepinephrine",
        dose_value=12.5,
    )
    _backdate_merged_at(eid, minutes_ago=20)

    r = client.get(
        "/admin/stuck",
        params={"threshold_minutes": 10},
        headers={"X-Admin-Token": "wrong-token"},
    )
    assert r.status_code == 401
    body_text = r.text
    for forbidden in [
        "ICU-LEAK",
        "ORD-LEAK",
        "norepinephrine",
        "12.5",
        "stuck_minutes",
    ]:
        assert forbidden not in body_text, (
            f"401 响应泄露 {forbidden!r}: {body_text!r}"
        )
    # 同样 /admin/reset 路径也不泄露
    r2 = client.post(
        f"/admin/reset/{eid}",
        headers={"X-Admin-Token": "wrong-token"},
        json={"actor": "x"},
    )
    assert r2.status_code == 401
    r2_text = r2.text
    for forbidden in ["ICU-LEAK", "ORD-LEAK", "norepinephrine"]:
        assert forbidden not in r2_text


def test_authorization_bearer_header_also_works(client: TestClient) -> None:
    """Authorization: Bearer <token> 形式也应通过鉴权。"""
    eid = _seed_merged_with_pending_confirm(patient_id="ICU-B", order_id="ORD-B")
    _backdate_merged_at(eid, minutes_ago=20)

    r = client.get(
        "/admin/stuck",
        params={"threshold_minutes": 10},
        headers={"Authorization": "Bearer test-admin-token-abc"},
    )
    assert r.status_code == 200
    assert r.json()["count"] == 1


# ---------------------------------------------------------------------------
# 鉴权 helper 单元
# ---------------------------------------------------------------------------


def test_check_admin_token_constant_time() -> None:
    """空 expected / 空 provided / 不等长 / 不匹配 均返回 False。"""
    assert admin_mod._check_admin_token("a", "") is False
    assert admin_mod._check_admin_token("", "abc") is False
    assert admin_mod._check_admin_token("", "") is False
    assert admin_mod._check_admin_token("abc", "abd") is False
    assert admin_mod._check_admin_token("abc", "abcd") is False  # 长度不同
    # 完全相等
    assert admin_mod._check_admin_token("abc", "abc") is True


def test_extract_admin_token_prefers_x_admin_token() -> None:
    """X-Admin-Token 头优先于 Authorization: Bearer。"""
    assert (
        admin_mod._extract_admin_token("a", "Bearer b") == "a"
    )
    assert admin_mod._extract_admin_token(None, "Bearer b") == "b"
    assert admin_mod._extract_admin_token(None, None) == ""
    # 不区分大小写前缀
    assert admin_mod._extract_admin_token(None, "bearer c") == "c"
    assert admin_mod._extract_admin_token(None, "BEARER d") == "d"
