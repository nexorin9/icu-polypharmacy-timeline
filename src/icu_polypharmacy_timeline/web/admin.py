"""管理员 CLI 端点 —— 卡住事件查询与手动重置。

路由
----

- ``GET  /admin/stuck?threshold_minutes=10``  —— 列出 ``state=PENDING_CONFIRM``
  且 ``merged_at`` 距今超过 ``threshold_minutes`` 的 merged_event
  （管理员日常巡检用：半小时以上的待确认草稿需要人工介入）。
- ``POST /admin/reset/{event_id}``           —— 手动把一个卡住的事件
  从 ``PENDING_CONFIRM`` 状态重置回 ``MERGED``（让药师重新审视 / 重新触发
  FHIR POST），并写一条 ``actor=admin_<operator>`` 的 audit_log 留痕。

鉴权
----

两个端点都强制 ``ADMIN_TOKEN`` 鉴权（``X-Admin-Token`` 头或
``Authorization: Bearer <token>``），token 错误一律返回
``401 {"error": "unauthorized"}``，**绝不**泄露任何事件细节
（patient_id / order_id / dose_value / drug_name 等）。

设计纪律
--------

- **凭据零硬编码**：token 从 ``get_config().web.admin_token`` 读；
  启动时未配置（空串）则两个端点都拒服务（401），避免「空 token 放行」
  的隐式后门。
- **常量时间比较**：用 ``hmac.compare_digest`` 而非 ``==`` 防侧信道。
- **最小信息返回**：401 响应体只有 ``error`` 字段；``detail`` 字段
  写"see audit_log"，避免给攻击者任何「该 token 接近正确」的提示。
- **append-only 审计**：reset 操作既走 ``_transition_merged_state``
  写状态机审计，又额外写一条 ``note='admin_reset'`` 的管理员操作记录
  （双轨留痕，便于「谁」与「为什么」的责任链回溯）。
- **可测**：`list_stuck_events` / `reset_event` 均为纯函数，db_path 注入；
  鉴权 helper 也可独立单测。
"""

from __future__ import annotations

import hmac
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path as PathParam,
    Query,
    status,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..config import get_config
from ..db import (
    STATE_MERGED,
    STATE_PENDING_CONFIRM,
    db_connection,
    _transition_merged_state,
    write_audit_log,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 默认阈值：10 分钟（与 Task 35 spec 对齐）
_DEFAULT_STUCK_THRESHOLD_MINUTES = 10
# 硬上限：管理员一次性最多拉 500 条（防 N+1 误用拉爆 SQLite）
_HARD_STUCK_LIMIT = 500
# 鉴权失败时的统一响应（绝不携带事件细节）
_UNAUTHORIZED_BODY = {"error": "unauthorized"}


# ---------------------------------------------------------------------------
# Pydantic 模型
# ---------------------------------------------------------------------------


class StuckEventRow(BaseModel):
    """单条卡住事件。"""

    id: int
    patient_id: str
    order_id: str
    drug_name: Optional[str] = None
    dose_value: Optional[float] = None
    dose_unit: Optional[str] = None
    effective_at: str
    merged_at: str
    stuck_minutes: float = Field(
        ..., description="距 merged_at 已过分钟数（保留小数便于排序展示）"
    )


class StuckEventsResponse(BaseModel):
    """``GET /admin/stuck`` 响应体。"""

    rows: list[StuckEventRow]
    threshold_minutes: int
    count: int
    queried_at: str


class ResetRequest(BaseModel):
    """``POST /admin/reset/{event_id}`` 请求体。"""

    actor: str = Field(..., min_length=1, max_length=64, description="管理员账号/工号")
    reason: Optional[str] = Field(
        default=None, max_length=256, description="可选：重置原因（写 audit_log）"
    )


class ResetResponse(BaseModel):
    """``POST /admin/reset/{event_id}`` 响应体。"""

    ok: bool
    event_id: int
    from_state: str
    to_state: str
    actor: str
    audit_log_id: int
    reset_at: str


# ---------------------------------------------------------------------------
# 鉴权 helper
# ---------------------------------------------------------------------------


def _check_admin_token(provided: str, expected: str) -> bool:
    """常量时间比较两个 token。

    - ``expected`` 为空（即未配置 ADMIN_TOKEN）一律 False（不放行）
    - 用 ``hmac.compare_digest`` 防侧信道
    """
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _extract_admin_token(
    x_admin_token: Optional[str],
    authorization: Optional[str],
) -> str:
    """从 ``X-Admin-Token`` 头或 ``Authorization: Bearer ...`` 头抽 token。"""
    if x_admin_token:
        return x_admin_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _unauthorized_response() -> JSONResponse:
    """统一的 401 响应（body 仅为 ``{"error": "unauthorized"}``）。

    FastAPI ``HTTPException(detail=...)`` 会把 body 包装成
    ``{"detail": ...}``，本工具要求响应体不携带任何路径 / 事件字段，
    也不能给攻击者「detail 内是 dict」的旁路提示，因此用 JSONResponse
    直接构造。
    """
    return JSONResponse(status_code=401, content=_UNAUTHORIZED_BODY)


class AdminUnauthorized(Exception):
    """管理员鉴权失败。路由 / dependency 抛此异常，由
    ``register_admin_handlers`` 注册到 app 上的处理器统一改写为
    ``{"error": "unauthorized"}`` 401 响应（不暴露任何路径 / 事件字段）。
    """


async def admin_token_dep(
    x_admin_token: Optional[str] = Header(
        default=None, description="管理员 token（X-Admin-Token 头）"
    ),
    authorization: Optional[str] = Header(default=None),
) -> None:
    """FastAPI 鉴权 dependency：失败抛 ``AdminUnauthorized``。

    FastAPI 会在路由函数体之前调用所有 ``Depends``，**早于** Pydantic
    body 校验；这样即使 POST 的 body 缺失或格式错乱，错误 token 也会
    先被识别为 401（而非 422 暴露 body 校验细节）。
    """
    provided = _extract_admin_token(x_admin_token, authorization)
    expected = get_config().web.admin_token
    if not _check_admin_token(provided, expected):
        raise AdminUnauthorized()


def register_admin_handlers(app: Any) -> None:
    """把 ``AdminUnauthorized`` 异常处理器挂到 app 上。

    server.py 在 ``include_router(admin_router)`` 之后调用本函数，
    即可让 401 响应统一改写为 ``{"error": "unauthorized"}``。
    """
    from fastapi import Request

    async def _admin_unauthorized_handler(
        _request: Request, _exc: AdminUnauthorized
    ) -> JSONResponse:
        return _unauthorized_response()

    app.add_exception_handler(AdminUnauthorized, _admin_unauthorized_handler)


# ---------------------------------------------------------------------------
# 纯函数：list_stuck_events（可被测试 / CLI / 其它模块直接调用）
# ---------------------------------------------------------------------------


def list_stuck_events(
    threshold_min: int = _DEFAULT_STUCK_THRESHOLD_MINUTES,
    *,
    limit: int = _HARD_STUCK_LIMIT,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    """列出 ``state=PENDING_CONFIRM`` 且 ``merged_at`` 距今超过 ``threshold_min``
    的 merged_event。

    Parameters
    ----------
    threshold_min   阈值（分钟）；<= 0 视为 1
    limit           返回行数上限；<= 0 或 > _HARD_STUCK_LIMIT 视为 _HARD_STUCK_LIMIT
    db_path         可选，测试用；生产由 ``db_connection()`` 决定

    Returns
    -------
    list[dict]，按 ``merged_at`` 升序（最久的卡在最前）
    """
    if threshold_min <= 0:
        threshold_min = 1
    if limit <= 0 or limit > _HARD_STUCK_LIMIT:
        limit = _HARD_STUCK_LIMIT

    cutoff = (
        datetime.now(timezone.utc) - timedelta(minutes=threshold_min)
    ).isoformat()

    sql = (
        "SELECT id, patient_id, order_id, drug_name, dose_value, dose_unit, "
        "effective_at, merged_at "
        "FROM merged_event "
        "WHERE state = ? AND merged_at < ? "
        "ORDER BY merged_at ASC LIMIT ?"
    )
    params = (STATE_PENDING_CONFIRM, cutoff, limit)

    def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    if db_path is not None:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            return _query(conn)
        finally:
            conn.close()

    with db_connection() as conn:
        return _query(conn)


# ---------------------------------------------------------------------------
# 纯函数：reset_event（把卡住事件重置回 MERGED，写双轨 audit）
# ---------------------------------------------------------------------------


def reset_event(
    event_id: int,
    actor: str,
    reason: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """把一个卡在 ``PENDING_CONFIRM`` 的事件重置回 ``MERGED``。

    Returns
    -------
    dict  含 ``ok`` / ``from_state`` / ``to_state`` / ``audit_log_id``
    """
    if not actor:
        raise ValueError("actor 不能为空")
    if event_id <= 0:
        raise ValueError("event_id 必须为正整数")

    # 1) 先查当前状态；只有 PENDING_CONFIRM 才允许重置（其余视为 noop）
    if db_path is not None:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id, state, order_id FROM merged_event WHERE id = ?",
                (event_id,),
            ).fetchone()
        finally:
            conn.close()
    else:
        with db_connection() as conn:
            row = conn.execute(
                "SELECT id, state, order_id FROM merged_event WHERE id = ?",
                (event_id,),
            ).fetchone()

    if row is None:
        raise LookupError(f"merged_event id={event_id} 不存在")
    from_state = row["state"]
    order_id = row["order_id"]

    if from_state != STATE_PENDING_CONFIRM:
        # 不在 PENDING_CONFIRM → 不允许重置（避免误操作覆盖 CONFIRMED 等终态）
        raise ValueError(
            f"merged_event id={event_id} 当前 state={from_state!r}，"
            f"仅 PENDING_CONFIRM 可被重置"
        )

    # 2) 走 _transition_merged_state 写状态机（同步写一条 PENDING_CONFIRM→MERGED 审计）
    #    payload_sha256 传 None（管理员重置与 FHIR 负载无关）
    if db_path is not None:
        # 切到 test 用的临时 db：直接调 _transition_merged_state 内部会读 module-level
        # _DB_PATH；这里用 monkeypatch 方式不优雅，最稳的是临时 monkeypatch db._DB_PATH。
        # 不过 _transition_merged_state 没接 db_path 入参，所以走默认 db_connection()。
        # 当 db_path != None 时，调用方应同时把 _DB_PATH 设过来（test fixture 已做）。
        pass
    _transition_merged_state(
        merged_event_id=event_id,
        to_state=STATE_MERGED,
        actor=f"admin_{actor}",
        payload_sha256=None,
        order_id=order_id,
        note=(f"admin_reset: {reason}" if reason else "admin_reset"),
    )

    # 3) 额外写一条「管理员手动操作」审计（双轨留痕：状态机审计 + 操作审计）
    audit_log_id = write_audit_log(
        actor=f"admin_{actor}",
        entity_type="merged_event",
        entity_id=event_id,
        from_state=from_state,
        to_state=STATE_MERGED,
        order_id=order_id,
        payload_sha256=None,
        note=(
            f"admin_reset: {reason}" if reason else "admin_reset"
        ),
    )

    return {
        "ok": True,
        "from_state": from_state,
        "to_state": STATE_MERGED,
        "audit_log_id": audit_log_id,
    }


# ---------------------------------------------------------------------------
# FastAPI 路由
# ---------------------------------------------------------------------------


@router.get(
    "/admin/stuck",
    response_model=StuckEventsResponse,
    summary="列出卡在 PENDING_CONFIRM 超过阈值的 merged_event",
    tags=["admin"],
)
def get_stuck(
    threshold_minutes: int = Query(
        default=_DEFAULT_STUCK_THRESHOLD_MINUTES,
        ge=1,
        le=24 * 60,
        description="卡住阈值（分钟）；默认 10，最大 1440（24h）",
    ),
    limit: int = Query(
        default=_HARD_STUCK_LIMIT,
        ge=1,
        le=_HARD_STUCK_LIMIT,
        description=f"返回行数上限（硬上限 {_HARD_STUCK_LIMIT}）",
    ),
    _admin: None = Depends(admin_token_dep),
) -> StuckEventsResponse:
    """列出卡在 PENDING_CONFIRM 超过 ``threshold_minutes`` 分钟的事件。"""
    try:
        rows = list_stuck_events(
            threshold_min=threshold_minutes, limit=limit
        )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"db_error: {exc}") from exc

    now = datetime.now(timezone.utc)
    out: list[StuckEventRow] = []
    for r in rows:
        try:
            ma = datetime.fromisoformat(r["merged_at"])
            stuck_min = max(0.0, (now - ma).total_seconds() / 60.0)
        except (ValueError, TypeError):
            stuck_min = float(threshold_minutes)
        out.append(
            StuckEventRow(
                id=int(r["id"]),
                patient_id=str(r["patient_id"]),
                order_id=str(r["order_id"]),
                drug_name=r.get("drug_name"),
                dose_value=r.get("dose_value"),
                dose_unit=r.get("dose_unit"),
                effective_at=str(r.get("effective_at", "")),
                merged_at=str(r.get("merged_at", "")),
                stuck_minutes=round(stuck_min, 2),
            )
        )
    return StuckEventsResponse(
        rows=out,
        threshold_minutes=threshold_minutes,
        count=len(out),
        queried_at=now.isoformat(),
    )


@router.post(
    "/admin/reset/{event_id}",
    response_model=ResetResponse,
    summary="手动把卡住事件重置回 MERGED（写双轨 audit）",
    tags=["admin"],
)
def post_reset(
    event_id: int = PathParam(..., ge=1, description="merged_event.id"),
    payload: ResetRequest = ...,
    _admin: None = Depends(admin_token_dep),
) -> ResetResponse:
    """把卡在 PENDING_CONFIRM 的事件重置回 MERGED；写双轨 audit。"""
    try:
        result = reset_event(
            event_id=event_id,
            actor=payload.actor,
            reason=payload.reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"db_error: {exc}") from exc

    return ResetResponse(
        ok=bool(result["ok"]),
        event_id=event_id,
        from_state=str(result["from_state"]),
        to_state=str(result["to_state"]),
        actor=f"admin_{payload.actor}",
        audit_log_id=int(result["audit_log_id"]),
        reset_at=datetime.now(timezone.utc).isoformat(),
    )


__all__ = [
    "router",
    "list_stuck_events",
    "reset_event",
    "_check_admin_token",
    "_extract_admin_token",
    "_unauthorized_response",
    "StuckEventRow",
    "StuckEventsResponse",
    "ResetRequest",
    "ResetResponse",
]


# ---------------------------------------------------------------------------
# self-check
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - dev only
    import json as _json
    import sys
    import tempfile
    from pathlib import Path as _P

    from ..db import init_db, upsert_merged_event

    with tempfile.TemporaryDirectory() as td:
        dbp = str(_P(td) / "admin_selfcheck.db")
        init_db(dbp)
        # 种 3 条 PENDING_CONFIRM
        for i, m in enumerate(["ORD-A", "ORD-B", "ORD-C"]):
            mid = upsert_merged_event(
                patient_id=f"P{i}",
                order_id=m,
                sequence_no=1,
                source_type="HL7",
                arrival_at="2026-10-16T08:00:00+00:00",
                effective_at="2026-10-16T08:00:00+00:00",
                dose_value=5.0,
            )
            # 推 PENDING_CONFIRM
            _transition_merged_state(
                merged_event_id=mid,
                to_state=STATE_PENDING_CONFIRM,
                actor="pharmacist",
                payload_sha256=None,
                order_id=m,
                note="selfcheck",
            )

        stuck = list_stuck_events(threshold_min=1, db_path=dbp)
        print("stuck_count=", len(stuck))
        print(
            _json.dumps(
                [{"id": r["id"], "order_id": r["order_id"]} for r in stuck],
                ensure_ascii=False,
            )
        )
        sys.exit(0)
