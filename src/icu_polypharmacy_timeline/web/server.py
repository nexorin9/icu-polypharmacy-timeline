"""FastAPI + WebSocket 时间轴 Web 服务。

路由
----

- ``GET  /``                       —— 静态首页（index.html）
- ``GET  /static/*``               —— 静态资源（CSS/JS/字体）
- ``GET  /patients``                —— merged_event 中出现过的 distinct patient_id 列表
- ``GET  /timeline/{patient_id}``   —— 单患者过去 24h merged_event（按 effective_at 升序）
- ``GET  /stats``                   —— 5 态计数（COLLECTED/MERGED/PENDING_CONFIRM/CONFIRMED/WRITE_FAILED）
- ``GET  /fhir-preview/{row_id}``   —— 把 merged_event 渲染为 FHIR R4 MedicationAdministration（仅内存构造，不外发）
- ``POST /confirm``                 —— 把某 row_id 标记为 PENDING_CONFIRM → 推入 confirmed_event（事务由 db 层保证）
- ``POST /fail``                    —— 把某 row_id 标记为 PENDING_CONFIRM → 推入 failed_event
- ``WS   /ws/timeline/{patient_id}``—— 推 merged_event 新增行 + 状态变化（poll-based，2s 节流）

设计纪律
--------

- 不耦合 UI 组件库；HTML + 原生 CSS + 原生 JS。
- 错误一律以 JSON ``{"error": "...", "detail": "..."}`` 返回；前端在 UI 栏位展示「error」态。
- WebSocket 推送前先查 db 真实状态，**不在内存中**伪造事件。
- 凭据全部从 ``get_config()`` 读，禁硬编码。
"""

from __future__ import annotations

import json
from icu_polypharmacy_timeline.log import get_logger
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import (
    Body,
    FastAPI,
    HTTPException,
    Path as PathParam,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..config import get_config
from ..db import (
    db_connection,
    get_merged_timeline,
    get_state_stats,
    list_distinct_patients,
    mark_confirmed,
    mark_failed,
)
from ..merge.align import DOSE_JUMP_THRESHOLD_PCT
from .admin import router as admin_router, register_admin_handlers
from .audit_api import router as audit_router
from .export import router as export_router

logger = get_logger("icu.web")

# ---------------------------------------------------------------------------
# OpenAPI 元数据：app.description / tags_metadata
# ---------------------------------------------------------------------------

APP_DESCRIPTION = """\
ICU 多药联合时序工作台 —— Python 3.11 + aiohttp/FastAPI + WebSocket + SQLite。

**数据流**：HL7 v2 MLLP 入站（OMI^Z73 / RAS^O17 / ORU^R40）→ UNION 汇聚 →
窗口配对 → 5 态状态机（COLLECTED / MERGED / PENDING_CONFIRM / CONFIRMED /
WRITE_FAILED）→ FHIR R4 MedicationAdministration 出站回写。

**目标岗位**：ICU 主治医师（床旁查房）、ICU 临床药师（药学查房）、信息科
接口工程师（HL7 入站健康度）。详见 ``spec.md`` 第 1–6 节。

**凭据零硬编码**：所有 token / 数据库连接串 / FHIR 端点均从环境变量读
（``FHIR_BASE_URL`` / ``FHIR_TOKEN_URL`` / ``FHIR_CLIENT_ID`` /
``FHIR_CLIENT_SECRET`` / ``HIS_DB_URL`` / ``MLLP_BIND_HOST`` /
``MLLP_BIND_PORT`` / ``ADMIN_TOKEN`` 等）；凭据位详见 ``spec.md`` 第 2 节。
"""

# tags_metadata：OpenAPI 文档分组；每个 tag 显式带 description（不写就只剩名字）
APP_TAGS_METADATA = [
    {
        "name": "ingest",
        "description": "HL7 v2 MLLP 入站 + HIS 视图只读采集（后台常驻服务）",
    },
    {
        "name": "merge",
        "description": "多源时序对齐（UNION 汇聚 + LEAD/LAG 窗口配对）",
    },
    {
        "name": "draft",
        "description": "草稿 / FHIR 预览 / 确认与驳回",
    },
    {
        "name": "web",
        "description": "时间轴面板与状态查询（24h 窗口 / 5 态统计 / 审计）",
    },
    {
        "name": "outbound",
        "description": "FHIR R4 MedicationAdministration 出站（OAuth2 client-credentials）",
    },
    {
        "name": "gateway",
        "description": "凭据网关（OAuth2 token 缓存 / 重试）",
    },
    {
        "name": "admin",
        "description": "管理员巡检 / 卡住事件手动重置（ADMIN_TOKEN 鉴权）",
    },
]


# ---------------------------------------------------------------------------
# Pydantic 模型：HTTP 响应 / 请求体（用于 OpenAPI 文档与运行时校验）
# ---------------------------------------------------------------------------


class PatientListResponse(BaseModel):
    """``GET /patients`` 响应体。"""

    patients: list[str] = Field(
        default_factory=list,
        description="merged_event 中出现过的 distinct patient_id",
    )
    queried_at: str = Field(..., description="查询时刻（ISO 8601 UTC）")


class TimelineResponse(BaseModel):
    """``GET /timeline/{patient_id}`` 响应体。"""

    patient_id: str
    window_hours: int = Field(..., description="查询窗口（小时）")
    rows: list[dict[str, Any]] = Field(
        default_factory=list,
        description="merged_event 行（按 effective_at 升序）",
    )
    rendered_at: str = Field(..., description="渲染时刻（ISO 8601 UTC）")


class FhirPreviewResponse(BaseModel):
    """``GET /fhir-preview/{row_id}`` 响应体（FHIR R4 MedicationAdministration 草稿）。"""

    resourceType: str
    id: str
    status: str
    subject: dict[str, Any]
    effectiveDateTime: str
    dosage: dict[str, Any]
    medicationCodeableConcept: dict[str, Any]
    extension: list[dict[str, Any]] = Field(default_factory=list)


class ConfirmRequest(BaseModel):
    """``POST /confirm`` 请求体。"""

    row_id: int = Field(..., ge=1, description="merged_event.id（待确认行）")
    operator: str = Field(
        ..., min_length=1, max_length=64, description="操作者工号（audit 留痕）"
    )
    idempotency_key: Optional[str] = Field(
        default=None,
        max_length=128,
        description="幂等键（缺省用 row_id-operator 拼接）",
    )


class ConfirmResponse(BaseModel):
    """``POST /confirm`` 响应体。"""

    ok: bool
    row_id: int
    idempotency_key: str
    confirmed_event_id: int


class FailRequest(BaseModel):
    """``POST /fail`` 请求体。"""

    row_id: int = Field(..., ge=1, description="merged_event.id（待驳回行）")
    operator: str = Field(..., min_length=1, max_length=64)
    reason: str = Field(
        default="operator_reject",
        max_length=256,
        description="驳回原因（写 failed_event）",
    )


class FailResponse(BaseModel):
    """``POST /fail`` 响应体。"""

    ok: bool
    row_id: int
    reason: str
    failed_event_id: int


# ---------------------------------------------------------------------------
# 工具：FHIR R4 MedicationAdministration 预览（仅内存构造，不外发 POST）
# ---------------------------------------------------------------------------


def _render_fhir_preview(row: dict[str, Any]) -> dict[str, Any]:
    """根据 merged_event 行渲染 FHIR R4 MedicationAdministration 草案。

    **不调用任何外发接口**；仅用于前端「FHIR 预览」面板展示。
    """
    now = datetime.now(timezone.utc).isoformat()
    effective = row.get("effective_at") or now
    return {
        "resourceType": "MedicationAdministration",
        "id": f"merged-{row.get('id', 0)}",
        "status": "in-progress",
        "subject": {
            "reference": f"Patient/{row.get('patient_id', 'unknown')}"
        },
        "effectiveDateTime": effective,
        "dosage": {
            "dose": {
                "value": row.get("dose_value"),
                "unit": row.get("dose_unit", "mg"),
            },
            "route": {
                "coding": [
                    {
                        "system": "http://hl7.org/fhir/ValueSet/route-codes",
                        "code": row.get("route_code", "IV"),
                    }
                ]
            },
        },
        "medicationCodeableConcept": {
            "coding": [
                {
                    "system": "http://www.whocc.no/atc",
                    "code": row.get("drug_code_atc", ""),
                }
            ],
            "text": row.get("drug_name", ""),
        },
        # 额外把 alert 元数据带出来，方便前端 / 审核员一眼看
        "extension": [
            {
                "url": "http://example.org/fhir/StructureDefinition/source-type",
                "valueString": row.get("source_type", ""),
            },
            {
                "url": "http://example.org/fhir/StructureDefinition/alert",
                "valueBoolean": bool(row.get("alert", 0)),
            },
        ],
    }


# ---------------------------------------------------------------------------
# WebSocket：每个 patient_id 一条连接；轮询 DB 增量（不靠内存事件总线）
# ---------------------------------------------------------------------------


async def _ws_timeline_stream(
    ws: WebSocket, patient_id: str, db_path: str
) -> None:
    """每 2s 拉一次 merged_event，比上次 last_id 大就推给前端。

    - 不在内存里攒事件；前端刷新页面时直接 GET 拉全量；
    - 状态变化（PENDING_CONFIRM）也通过 row.state 字段自带，前端按 state 渲染徽标。
    """
    await ws.accept()
    last_id: int = 0
    cfg = get_config().web
    interval = 2.0
    try:
        while True:
            try:
                rows = get_merged_timeline(
                    patient_id, hours=cfg.timeline_window_hours, db_path=db_path
                )
            except sqlite3.Error as exc:
                await ws.send_json(
                    {"type": "error", "detail": f"db_error: {exc}"}
                )
                await asyncio_sleep(interval)
                continue

            new_rows = [r for r in rows if int(r.get("id", 0)) > last_id]
            if new_rows:
                last_id = max(int(r.get("id", 0)) for r in rows)
                await ws.send_json({"type": "merged", "rows": new_rows})

            stats = get_state_stats(db_path=db_path)
            await ws.send_json({"type": "stats", "stats": stats})

            await asyncio_sleep(interval)
    except WebSocketDisconnect:
        logger.info("ws disconnected patient_id=%s", patient_id)
        return
    except Exception as exc:  # pragma: no cover - 兜底
        logger.exception("ws stream error: %s", exc)
        try:
            await ws.send_json({"type": "error", "detail": str(exc)})
        except Exception:
            pass
        return


async def asyncio_sleep(seconds: float) -> None:
    """薄包装，便于测试 mock。"""
    import asyncio

    await asyncio.sleep(seconds)


# ---------------------------------------------------------------------------
# App 工厂
# ---------------------------------------------------------------------------


def _resolve_static_dir() -> Path:
    """把 cfg.static_dir 解析成绝对路径。

    ``server.py`` 位于 ``src/icu_polypharmacy_timeline/web/server.py``，
    需向上 4 级才能回到项目根目录；默认 ``cfg.static_dir`` 是相对项目根的
    ``src/icu_polypharmacy_timeline/web/static``。env 传入绝对路径则优先用。
    """
    cfg = get_config().web
    if cfg.static_dir and os.path.isabs(cfg.static_dir):
        return Path(cfg.static_dir)
    project_root = Path(__file__).resolve().parent.parent.parent.parent
    return project_root / cfg.static_dir


def create_app(*, db_path: Optional[str] = None) -> FastAPI:
    """构造 FastAPI app（供 uvicorn / TestClient 使用）。

    ``db_path`` 仅测试时传入；生产从 ``get_config().web.db_path`` 读。
    """
    cfg = get_config().web
    _db_path = db_path or cfg.db_path

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 启动 hook：DB 已由 init_db() 在主入口处初始化
        logger.info(
            "icu web up; bind=%s:%s db=%s", cfg.bind_host, cfg.bind_port, _db_path
        )
        yield
        logger.info("icu web down")

    app = FastAPI(
        title="ICU 多药联合时序工作台",
        version="1.0.0",
        description=APP_DESCRIPTION,
        openapi_tags=APP_TAGS_METADATA,
        lifespan=lifespan,
    )

    # --- 导出路由（CSV / JSON 24h 时间轴）---
    # 注册到 /timeline/{id}/export.{csv,json}，在 /static 之前挂载
    # 避免 static 误把 .csv 解释成静态文件。
    app.include_router(export_router)

    # --- 审计 / 状态统计路由（/audit, /stats）---
    # 走 Pydantic 校验与 OpenAPI 文档；/stats 复用 db.get_state_stats()，
    # 与 ws_timeline 心跳口径一致。挂在 /timeline/* 之后（路径更具体者优先）。
    app.include_router(audit_router)

    # --- 管理员路由（/admin/stuck, /admin/reset/{event_id}）---
    # ADMIN_TOKEN 鉴权；401 不泄露事件细节
    app.include_router(admin_router)
    # 把 AdminUnauthorized 异常处理器挂到 app 上，把 401 body 统一改写为
    # ``{"error": "unauthorized"}``，**不**暴露路径 / 事件字段
    register_admin_handlers(app)

    # --- 静态资源 ---
    static_dir = _resolve_static_dir()
    if static_dir.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(static_dir)),
            name="static",
        )
    else:
        logger.warning("static dir not found: %s", static_dir)

    @app.get("/", include_in_schema=False)
    async def index() -> Any:
        idx = static_dir / "index.html"
        if not idx.exists():
            raise HTTPException(status_code=404, detail="index.html missing")
        return FileResponse(str(idx))

    # --- JSON API ---

    @app.get(
        "/patients",
        response_class=JSONResponse,
        response_model=PatientListResponse,
        summary="列出所有出现过用药记录的患者",
        tags=["web"],
    )
    async def list_patients() -> dict[str, Any]:
        try:
            return {
                "patients": list_distinct_patients(db_path=_db_path),
                "queried_at": datetime.now(timezone.utc).isoformat(),
            }
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=500, detail=f"db_error: {exc}"
            ) from exc

    @app.get(
        "/timeline/{patient_id}",
        response_class=JSONResponse,
        response_model=TimelineResponse,
        summary="查询单患者过去 24 小时多药时序窗口",
        tags=["web"],
    )
    async def timeline(
        patient_id: str = PathParam(..., min_length=1, max_length=64)
    ) -> dict[str, Any]:
        try:
            rows = get_merged_timeline(
                patient_id, hours=cfg.timeline_window_hours, db_path=_db_path
            )
            return {
                "patient_id": patient_id,
                "window_hours": cfg.timeline_window_hours,
                "rows": rows,
                "rendered_at": datetime.now(timezone.utc).isoformat(),
            }
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=500, detail=f"db_error: {exc}"
            ) from exc

    @app.get(
        "/fhir-preview/{row_id}",
        response_class=JSONResponse,
        response_model=FhirPreviewResponse,
        summary="将 merged_event 渲染为 FHIR R4 MedicationAdministration 草稿",
        tags=["draft"],
    )
    async def fhir_preview(row_id: int) -> dict[str, Any]:
        # 简单实现：只查 merged_event 单行
        sql = "SELECT * FROM merged_event WHERE id = ?"
        with db_connection() as conn:
            row = conn.execute(sql, (row_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="row not found")
        return _render_fhir_preview(dict(row))

    def _lookup_merged_row(row_id: int) -> dict[str, Any]:
        with db_connection() as conn:
            row = conn.execute(
                "SELECT id, patient_id, order_id FROM merged_event WHERE id = ?",
                (row_id,),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="merged_event 不存在")
        return dict(row)

    @app.post(
        "/confirm",
        response_class=JSONResponse,
        response_model=ConfirmResponse,
        summary="把某 row_id 标记为 PENDING_CONFIRM → 推入 confirmed_event",
        tags=["draft"],
    )
    async def confirm(
        payload: ConfirmRequest = Body(...),
    ) -> dict[str, Any]:
        row_id = payload.row_id
        operator = payload.operator
        meta = _lookup_merged_row(row_id)
        idempotency_key = (
            payload.idempotency_key
            if payload.idempotency_key
            else f"confirm-{row_id}-{operator}"
        )
        try:
            new_id = mark_confirmed(
                merged_event_id=row_id,
                patient_id=meta["patient_id"],
                order_id=meta["order_id"],
                fhir_resource_id=None,  # 真实写回由后续 FHIR POST 任务（Task 11）填入
                http_status_code=200,    # 写回标记阶段视为本地 200；FHIR 真实状态走 outbound
                request_body=json.dumps(
                    {"row_id": row_id, "operator": operator},
                    ensure_ascii=False,
                ),
                idempotency_key=idempotency_key,
                actor=operator,
            )
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=500, detail=f"db_error: {exc}"
            ) from exc
        return {
            "ok": True,
            "row_id": row_id,
            "idempotency_key": idempotency_key,
            "confirmed_event_id": new_id,
        }

    @app.post(
        "/fail",
        response_class=JSONResponse,
        response_model=FailResponse,
        summary="把某 row_id 标记为 PENDING_CONFIRM → 推入 failed_event",
        tags=["draft"],
    )
    async def fail(
        payload: FailRequest = Body(...),
    ) -> dict[str, Any]:
        row_id = payload.row_id
        operator = payload.operator
        reason = payload.reason
        meta = _lookup_merged_row(row_id)
        try:
            new_id = mark_failed(
                merged_event_id=row_id,
                patient_id=meta["patient_id"],
                order_id=meta["order_id"],
                error_code=reason,
                request_payload=json.dumps(
                    {"row_id": row_id, "operator": operator, "reason": reason},
                    ensure_ascii=False,
                ),
                http_status_code=422,
                error_body=f"rejected_by_{operator}",
                idempotency_key=f"fail-{row_id}-{operator}",
            )
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=500, detail=f"db_error: {exc}"
            ) from exc
        return {
            "ok": True,
            "row_id": row_id,
            "reason": reason,
            "failed_event_id": new_id,
        }

    @app.websocket("/ws/timeline/{patient_id}")
    async def ws_timeline(
        ws: WebSocket, patient_id: str
    ) -> None:
        if not patient_id or len(patient_id) > 64:
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        await _ws_timeline_stream(ws, patient_id, _db_path)

    @app.exception_handler(Exception)
    async def unhandled(_req: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "detail": str(exc)},
        )

    return app


# 让 `uvicorn icu_polypharmacy_timeline.web.server:app` 也能跑
app = create_app()


__all__ = ["create_app", "app", "_render_fhir_preview"]


# ---------------------------------------------------------------------------
# self-check
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - dev only
    import uvicorn

    cfg = get_config().web
    uvicorn.run(
        "icu_polypharmacy_timeline.web.server:app",
        host=cfg.bind_host,
        port=cfg.bind_port,
        reload=False,
        log_level="info",
    )
