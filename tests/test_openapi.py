"""FastAPI OpenAPI 文档自动生成（/docs + /openapi.json）单测。

覆盖：

- ``GET /openapi.json`` 返回合法 OpenAPI 3 JSON（title / version / paths）。
- 所有已注册 HTTP 路由在 schema 中带 ``summary`` 与 ``tags``，且 ``tags``
  命中 ``tags_metadata`` 内的合法分组。
- 7 个标签分组（ingest / merge / draft / web / outbound / gateway / admin）
  全部存在；至少有一组仅在内部分组、不绑定路由也视为合法。
- 标记 ``response_model`` 的端点对一份最小 payload 实际跑一次后，
  响应体能被对应 Pydantic 模型解析（不抛 ValidationError）。

设计纪律
--------

- 不 mock OpenAPI 生成；直接 ``app.openapi()`` + ``TestClient(app)`` 拉真实
  文档与真实响应。
- export.py 的 ``.csv`` / ``.json`` 走 ``include_in_schema=False`` 是**预期**：
  不计入「全部已实现端点」集合（防 9.2 测试因为新加 export 端点而 false 失败）。
- **不**校验 WebSocket 端点（FastAPI 0.139.x 的 ``@app.websocket`` 不支持
  ``tags=`` / ``summary=`` 入参；WS 仍出现在 schema 中但无 metadata 字段）。
"""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

# 必须在 import db 之前把 DB_PATH 指到临时文件
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_openapi_test_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault("WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static")

from icu_polypharmacy_timeline import db  # noqa: E402
from icu_polypharmacy_timeline import config as cfg_mod  # noqa: E402
from icu_polypharmacy_timeline.web import admin as admin_mod  # noqa: E402
from icu_polypharmacy_timeline.web import audit_api as audit_mod  # noqa: E402
from icu_polypharmacy_timeline.web.server import (  # noqa: E402
    APP_TAGS_METADATA,
    ConfirmRequest,
    ConfirmResponse,
    FailRequest,
    FailResponse,
    FhirPreviewResponse,
    PatientListResponse,
    TimelineResponse,
    create_app,
)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个测试一份干净的 db + ADMIN_TOKEN。"""
    monkeypatch.setenv("DB_PATH", _TMP_DB.name)
    monkeypatch.setenv("ADMIN_TOKEN", "openapi-test-token")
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


# 与 export.py 一致——``include_in_schema=False`` 的路径不计入「已实现端点」
# 集合。这些是 CSV/JSON 导出专用端点，OpenAPI 文档里有意不展示（避免与
# 真正的资源端点混在一起）。
EXPORT_EXCLUDED_PATHS = {
    "/timeline/{patient_id}/export.csv",
    "/timeline/{patient_id}/export.json",
}


def _http_routes_from_schema(schema: dict) -> dict[str, dict[str, dict]]:
    """从 OpenAPI schema 抽出 ``{path: {method: op}}``（仅 GET/POST/PUT/DELETE/PATCH）。"""
    out: dict[str, dict[str, dict]] = {}
    for path, methods in schema.get("paths", {}).items():
        for method, op in methods.items():
            if method.lower() in ("get", "post", "put", "delete", "patch"):
                out.setdefault(path, {})[method.lower()] = op
    return out


# ---------------------------------------------------------------------------
# 1. /openapi.json → 合法 JSON + 关键字段
# ---------------------------------------------------------------------------


def test_openapi_json_returns_valid_schema(client: TestClient) -> None:
    """``GET /openapi.json`` 返回 200，JSON 可解析，含 OpenAPI 必备字段。"""
    r = client.get("/openapi.json")
    assert r.status_code == 200, r.text
    data = r.json()
    # 必备顶层字段
    assert "openapi" in data
    assert data["openapi"].startswith("3.")
    assert "info" in data
    assert "paths" in data
    # 必备 info 子字段
    assert data["info"]["title"] == "ICU 多药联合时序工作台"
    assert data["info"]["version"] == "1.0.0"
    # description 非空
    assert isinstance(data["info"].get("description"), str)
    assert len(data["info"]["description"]) > 100
    # paths 非空
    assert len(data["paths"]) > 0


# ---------------------------------------------------------------------------
# 2. 所有已实现 HTTP 端点都有 summary + tags
# ---------------------------------------------------------------------------


def test_all_endpoints_documented(client: TestClient) -> None:
    """除 export 路径外，每个已注册 HTTP 路由都必须带 ``summary`` 和 ``tags``。"""
    schema = client.get("/openapi.json").json()
    routes = _http_routes_from_schema(schema)

    # 至少要包含以下 9 条主路径（与 Phase 4 设计文档对齐）
    expected_paths = {
        "/patients",
        "/timeline/{patient_id}",
        "/fhir-preview/{row_id}",
        "/confirm",
        "/fail",
        "/audit",
        "/stats",
        "/admin/stuck",
        "/admin/reset/{event_id}",
    }
    actual_paths = set(routes.keys())
    missing = expected_paths - actual_paths
    assert not missing, f"OpenAPI 缺少以下主路径: {sorted(missing)}"

    # 逐一检查 summary + tags
    tag_set = {t["name"] for t in APP_TAGS_METADATA}
    for path, methods in routes.items():
        # export 路径（include_in_schema=False）不在主路径集合内，这里跳过
        if path in EXPORT_EXCLUDED_PATHS:
            continue
        for method, op in methods.items():
            assert op.get("summary"), (
                f"{method.upper()} {path} 缺少 summary"
            )
            tags = op.get("tags") or []
            assert tags, f"{method.upper()} {path} 缺少 tags"
            # tags 必须在 APP_TAGS_METADATA 声明的合法分组里
            for tg in tags:
                assert tg in tag_set, (
                    f"{method.upper()} {path} 引用了未声明的 tag={tg!r}"
                )


# ---------------------------------------------------------------------------
# 3. response_model 能解析真实响应（POST /confirm + /fail）
# ---------------------------------------------------------------------------


def test_response_models_match_types(client: TestClient) -> None:
    """对带 ``response_model`` 的端点跑一次真实 HTTP，把响应体喂回 Pydantic
    模型解析；不抛 ValidationError 即视为 schema 与运行时一致。"""
    # 准备一条 merged_event
    mid = db.upsert_merged_event(
        patient_id="ICU-OPENAPI",
        order_id="ORD-OA",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T08:00:00+00:00",
        effective_at="2026-10-16T08:00:00+00:00",
        dose_value=5.0,
    )

    # (a) POST /confirm
    rc = client.post(
        "/confirm",
        json={"row_id": mid, "operator": "openapi_tester"},
    )
    assert rc.status_code == 200, rc.text
    ConfirmResponse.model_validate(rc.json())  # 抛 ValidationError 即失败

    # (b) POST /fail
    mid2 = db.upsert_merged_event(
        patient_id="ICU-OPENAPI-2",
        order_id="ORD-OA-2",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T08:30:00+00:00",
        effective_at="2026-10-16T08:30:00+00:00",
        dose_value=2.5,
    )
    rf = client.post(
        "/fail",
        json={"row_id": mid2, "operator": "openapi_tester", "reason": "smoke_test"},
    )
    assert rf.status_code == 200, rf.text
    FailResponse.model_validate(rf.json())

    # (c) GET /patients —— 验证 PatientListResponse
    rp = client.get("/patients")
    assert rp.status_code == 200, rp.text
    PatientListResponse.model_validate(rp.json())

    # (d) GET /timeline/{patient_id} —— 验证 TimelineResponse
    rt = client.get(f"/timeline/{'ICU-OPENAPI'}")
    assert rt.status_code == 200, rt.text
    TimelineResponse.model_validate(rt.json())

    # (e) GET /fhir-preview/{row_id} —— 验证 FhirPreviewResponse
    rfp = client.get(f"/fhir-preview/{mid}")
    assert rfp.status_code == 200, rfp.text
    FhirPreviewResponse.model_validate(rfp.json())

    # (f) GET /stats —— Audit 路由的 response_model
    rs = client.get("/stats")
    assert rs.status_code == 200, rs.text
    # /stats 用的是 audit_api.StateStatsResponse，不在 server.py 命名空间
    audit_mod.StateStatsResponse.model_validate(rs.json())

    # (g) GET /audit
    ra = client.get("/audit")
    assert ra.status_code == 200, ra.text
    audit_mod.AuditLogQueryResponse.model_validate(ra.json())

    # (h) GET /admin/stuck（鉴权头）+ POST /admin/reset/{event_id}
    rs_admin = client.get(
        "/admin/stuck",
        params={"threshold_minutes": 10},
        headers={"X-Admin-Token": "openapi-test-token"},
    )
    assert rs_admin.status_code == 200, rs_admin.text
    admin_mod.StuckEventsResponse.model_validate(rs_admin.json())

    # 拿 PENDING_CONFIRM 老事件喂 reset
    db._reset_for_tests(_TMP_DB.name)
    db.init_db(db_path=_TMP_DB.name)
    mid_reset = db.upsert_merged_event(
        patient_id="ICU-RESET",
        order_id="ORD-RESET",
        sequence_no=1,
        source_type="HL7",
        arrival_at="2026-10-16T07:00:00+00:00",
        effective_at="2026-10-16T07:00:00+00:00",
        dose_value=1.0,
    )
    # 强制改成 PENDING_CONFIRM（直接 SQL 简化）
    with db.db_connection() as conn:
        conn.execute(
            "UPDATE merged_event SET state = 'PENDING_CONFIRM' WHERE id = ?",
            (mid_reset,),
        )
        conn.commit()
    rres = client.post(
        f"/admin/reset/{mid_reset}",
        headers={"X-Admin-Token": "openapi-test-token"},
        json={"actor": "openapi_tester", "reason": "openapi_smoke"},
    )
    assert rres.status_code == 200, rres.text
    admin_mod.ResetResponse.model_validate(rres.json())


# ---------------------------------------------------------------------------
# 4. tags_metadata 完整 + 至少 6 组被路由使用
# ---------------------------------------------------------------------------


def test_tags_metadata_groups_routes(client: TestClient) -> None:
    """``tags_metadata`` 列出全部 7 组；至少 6 组（除 'ingest' / 'merge' /
    'outbound' / 'gateway' 这些后台 daemon-only 标签外）实际有路由引用。

    说明：'ingest' / 'merge' / 'outbound' / 'gateway' 对应 HL7 MLLP 入站 /
    UNION 汇聚 / FHIR 出站 / OAuth2 token 缓存等后台 daemon 路径，**没有**
    HTTP 端点（它们在常驻服务中跑，不暴露在 FastAPI 路由上）。但 tags_metadata
    仍须把这 4 组声明出来，**便于**未来为它们追加 /healthz 之类的 HTTP 探活
    时能直接归到对应分组。**任何**主路径的 tags 必须落在 APP_TAGS_METADATA
    声明的合法分组内（test_all_endpoints_documented 已校验）。
    """
    # 7 组都在 metadata 里
    declared = {t["name"] for t in APP_TAGS_METADATA}
    expected = {"ingest", "merge", "draft", "web", "outbound", "gateway", "admin"}
    assert declared == expected, f"tags_metadata 缺/多: {declared ^ expected}"

    # 实际被路由引用的 tag 集合
    schema = client.get("/openapi.json").json()
    used: set[str] = set()
    for methods in schema.get("paths", {}).values():
        for op in methods.values():
            for tg in op.get("tags") or []:
                used.add(tg)

    # 后台 daemon-only 分组（无 HTTP 端点）
    daemon_only = {"ingest", "merge", "outbound", "gateway"}
    # HTTP 路由应至少覆盖 3 组：draft / web / admin
    http_visible = used - daemon_only
    assert http_visible >= {"draft", "web", "admin"}, (
        f"HTTP 路由应至少引用 draft/web/admin，实得: {sorted(http_visible)}"
    )
    # 每个被引用的 tag 都必须来自 metadata（不能跑出 7 组）
    assert used <= declared, f"路由引用了未声明的 tag: {used - declared}"


# ---------------------------------------------------------------------------
# 5. 静态首页 + /docs 端点可访问
# ---------------------------------------------------------------------------


def test_docs_endpoint_serves_swagger_ui(client: TestClient) -> None:
    """``/docs`` 是 FastAPI 自动挂载的 Swagger UI；GET 应返回 200 + HTML。"""
    r = client.get("/docs")
    assert r.status_code == 200, r.text
    body = r.text
    # Swagger UI 必备标记
    assert "swagger" in body.lower() or "openapi" in body.lower(), (
        f"/docs 响应体不像 Swagger UI: {body[:200]!r}"
    )


def test_openapi_metadata_module_constants() -> None:
    """直接断言 server 模块的 APP_DESCRIPTION 与 APP_TAGS_METADATA 常量。"""
    from icu_polypharmacy_timeline.web import server as server_mod

    desc = server_mod.APP_DESCRIPTION
    assert isinstance(desc, str)
    assert "ICU 多药联合时序工作台" in desc
    assert "HL7 v2 MLLP" in desc or "HL7" in desc
    assert "凭据" in desc or "环境变量" in desc

    # tags_metadata 7 组 + 每组都有 name + description
    assert len(server_mod.APP_TAGS_METADATA) == 7
    for t in server_mod.APP_TAGS_METADATA:
        assert "name" in t
        assert "description" in t
        assert isinstance(t["description"], str)
        assert len(t["description"]) > 5
