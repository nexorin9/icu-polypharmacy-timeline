"""audit_log 查询 API + 5 态状态统计端点。

路由
----

- ``GET /audit``        —— 查询审计日志（``order_id`` / ``from_state`` /
  ``to_state`` / ``since`` / ``limit`` 五个可选过滤参数）；
  返回字段与 ``audit_log`` 表一一对应（``id`` / ``actor`` / ``entity_type`` /
  ``entity_id`` / ``order_id`` / ``from_state`` / ``to_state`` /
  ``payload_sha256`` / ``note`` / ``at``）。
- ``GET /stats``        —— 5 态计数（``COLLECTED`` / ``MERGED`` /
  ``PENDING_CONFIRM`` / ``CONFIRMED`` / ``WRITE_FAILED``），便于信息科周报
  与上级对账；结果同时落 ``merged_at`` 时间戳（UTC ISO 8601），便于回归比对。

设计纪律
--------

- **不直连 SQL**：5 态计数复用 ``db.get_state_stats``（与 ``/stats`` 旧端点
  口径一致）；``query_audit`` 走 ``db_connection()``，所有过滤条件以参数化
  SQL 拼接（防注入）。
- **Pydantic 校验**：所有 query 参数与响应体由 Pydantic 显式定义；非法
  ``from_state`` / ``to_state`` 值 422 拒绝，便于上游权限系统识别。
- **append-only**：本模块只读 ``audit_log``，不写、不删；查询本身不进
  ``audit_log``（避免审计自身递归）。
- **凭据零硬编码**：DB 路径从 ``get_config().web.db_path`` 读，可被
  ``create_app(db_path=...)`` 在测试时覆盖。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from ..db import (
    STATE_COLLECTED,
    STATE_CONFIRMED,
    STATE_MERGED,
    STATE_PENDING_CONFIRM,
    STATE_WRITE_FAILED,
    VALID_STATES,
    db_connection,
    get_state_stats as _db_get_state_stats,
)

# 复用与 export.py 一致的 router 模式（便于未来挂更多只读端点）
router = APIRouter()


# ---------------------------------------------------------------------------
# Pydantic 模型
# ---------------------------------------------------------------------------


class AuditLogRow(BaseModel):
    """audit_log 单行响应模型。"""

    id: int
    actor: str
    entity_type: str
    entity_id: int
    order_id: Optional[str] = None
    from_state: str
    to_state: str
    payload_sha256: Optional[str] = None
    note: Optional[str] = None
    at: str

    @field_validator("from_state", "to_state")
    @classmethod
    def _state_in_whitelist(cls, v: str) -> str:
        if v not in VALID_STATES:
            raise ValueError(
                f"state {v!r} 不在 5 态白名单 {sorted(VALID_STATES)}"
            )
        return v


class AuditLogQueryResponse(BaseModel):
    """``GET /audit`` 响应体（rows + 过滤回显 + 截断标记）。"""

    rows: list[AuditLogRow]
    filters: dict[str, Any] = Field(default_factory=dict)
    count: int
    truncated: bool
    queried_at: str


class StateStatsResponse(BaseModel):
    """``GET /stats`` 响应体（5 态计数 + 截断时间戳）。"""

    COLLECTED: int = 0
    MERGED: int = 0
    PENDING_CONFIRM: int = 0
    CONFIRMED: int = 0
    WRITE_FAILED: int = 0
    queried_at: str


# ---------------------------------------------------------------------------
# 纯函数：query_audit（可被测试 / CLI / 其它内部模块直接调用）
# ---------------------------------------------------------------------------

# 默认返回上限 —— 与 ``merged_event`` 24h 单患者行数同量级；UI 调大需显式传 limit
_DEFAULT_AUDIT_LIMIT = 500
_HARD_AUDIT_LIMIT = 5000


def query_audit(
    *,
    order_id: Optional[str] = None,
    from_state: Optional[str] = None,
    to_state: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = _DEFAULT_AUDIT_LIMIT,
    db_path: Optional[str] = None,
) -> tuple[list[dict[str, Any]], bool]:
    """按过滤条件查 audit_log。

    Parameters
    ----------
    order_id       可选，按 ``order_id`` 精确匹配
    from_state     可选，from_state 精确匹配；必须是 5 态之一
    to_state       可选，to_state 精确匹配；必须是 5 态之一
    since          可选，ISO 8601 字符串，仅返回 ``at >= since`` 的行
    limit          返回行数上限；<= ``_HARD_AUDIT_LIMIT``（5000）
    db_path        可选，测试用；生产由 ``db_connection()`` pool 决定

    Returns
    -------
    (rows, truncated)
        rows      — list[dict]，每行字段顺序与 AuditLogRow 一致
        truncated — bool，若实际行数 == limit 表明可能被截断
    """
    if limit <= 0 or limit > _HARD_AUDIT_LIMIT:
        raise ValueError(
            f"limit 必须在 (0, {_HARD_AUDIT_LIMIT}] 内，得到 {limit}"
        )
    for name, value in (("from_state", from_state), ("to_state", to_state)):
        if value is not None and value not in VALID_STATES:
            raise ValueError(
                f"{name}={value!r} 不在 5 态白名单 {sorted(VALID_STATES)}"
            )

    where_clauses: list[str] = []
    params: list[Any] = []
    if order_id is not None:
        where_clauses.append("order_id = ?")
        params.append(order_id)
    if from_state is not None:
        where_clauses.append("from_state = ?")
        params.append(from_state)
    if to_state is not None:
        where_clauses.append("to_state = ?")
        params.append(to_state)
    if since is not None:
        where_clauses.append("at >= ?")
        params.append(since)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    sql = (
        "SELECT id, actor, entity_type, entity_id, order_id, "
        "from_state, to_state, payload_sha256, note, at "
        f"FROM audit_log {where_sql} "
        "ORDER BY at DESC, id DESC LIMIT ?"
    )
    # 多取 1 行用于 truncated 判定
    params_with_limit = (*params, limit + 1)

    def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(sql, params_with_limit).fetchall()
        return [dict(r) for r in rows]

    if db_path is not None:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            fetched = _query(conn)
        finally:
            conn.close()
    else:
        with db_connection() as conn:
            fetched = _query(conn)

    truncated = len(fetched) > limit
    if truncated:
        fetched = fetched[:limit]
    return fetched, truncated


def get_state_stats(db_path: Optional[str] = None) -> dict[str, int]:
    """5 态计数 wrapper —— 直接转发 ``db.get_state_stats``，保证与 ``/stats``
    旧端点 / ``ws_timeline`` 心跳口径一致；key 缺失补 0。
    """
    raw = _db_get_state_stats(db_path=db_path)
    return {
        STATE_COLLECTED: int(raw.get(STATE_COLLECTED, 0)),
        STATE_MERGED: int(raw.get(STATE_MERGED, 0)),
        STATE_PENDING_CONFIRM: int(raw.get(STATE_PENDING_CONFIRM, 0)),
        STATE_CONFIRMED: int(raw.get(STATE_CONFIRMED, 0)),
        STATE_WRITE_FAILED: int(raw.get(STATE_WRITE_FAILED, 0)),
    }


# ---------------------------------------------------------------------------
# FastAPI 路由
# ---------------------------------------------------------------------------


@router.get(
    "/audit",
    response_model=AuditLogQueryResponse,
    summary="按 order_id / 状态迁移 / 时间窗查询审计日志",
    tags=["web"],
)
def get_audit(
    order_id: Optional[str] = Query(
        default=None, max_length=128, description="按医嘱 ID 精确过滤"
    ),
    from_state: Optional[str] = Query(
        default=None, description="from_state 过滤（5 态白名单）"
    ),
    to_state: Optional[str] = Query(
        default=None, description="to_state 过滤（5 态白名单）"
    ),
    since: Optional[str] = Query(
        default=None,
        description="仅返回 at >= since 的行（ISO 8601 UTC，例如 2026-10-16T00:00:00+00:00）",
    ),
    limit: int = Query(
        default=_DEFAULT_AUDIT_LIMIT,
        ge=1,
        le=_HARD_AUDIT_LIMIT,
        description=f"返回行数上限（默认 {_DEFAULT_AUDIT_LIMIT}，硬上限 {_HARD_AUDIT_LIMIT}）",
    ),
) -> AuditLogQueryResponse:
    """查询审计日志；过滤条件任意组合。"""
    # from_state / to_state 走 Pydantic field_validator，路径上提前校验
    for name, value in (("from_state", from_state), ("to_state", to_state)):
        if value is not None and value not in VALID_STATES:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{name}={value!r} 不在 5 态白名单 "
                    f"{sorted(VALID_STATES)}"
                ),
            )
    try:
        rows, truncated = query_audit(
            order_id=order_id,
            from_state=from_state,
            to_state=to_state,
            since=since,
            limit=limit,
        )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"db_error: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    filters = {
        "order_id": order_id,
        "from_state": from_state,
        "to_state": to_state,
        "since": since,
        "limit": limit,
    }
    return AuditLogQueryResponse(
        rows=[AuditLogRow(**r) for r in rows],
        filters=filters,
        count=len(rows),
        truncated=truncated,
        queried_at=datetime.now(timezone.utc).isoformat(),
    )


@router.get(
    "/stats",
    response_model=StateStatsResponse,
    summary="5 态计数（信息科周报 / 上级对账）",
    tags=["web"],
)
def get_stats() -> StateStatsResponse:
    """5 态计数（信息科周报 / 上级对账）。"""
    try:
        stats = get_state_stats()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"db_error: {exc}") from exc
    return StateStatsResponse(
        **stats,
        queried_at=datetime.now(timezone.utc).isoformat(),
    )


__all__ = [
    "router",
    "query_audit",
    "get_state_stats",
    "AuditLogRow",
    "AuditLogQueryResponse",
    "StateStatsResponse",
]


# ---------------------------------------------------------------------------
# self-check（``python -m icu_polypharmacy_timeline.web.audit_api``）
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - dev only
    import json as _json
    import sys
    import tempfile
    from pathlib import Path as _P

    # 临时 DB 自检：建表 → 写两条 → query_audit → get_state_stats
    from ..db import (
        init_db,
        insert_raw_event,
        upsert_merged_event,
        mark_confirmed,
        write_audit_log,
    )

    with tempfile.TemporaryDirectory() as td:
        dbp = str(_P(td) / "audit_selfcheck.db")
        init_db(dbp)
        rid = insert_raw_event(
            source_type="HL7",
            patient_id="P1",
            effective_at="2026-10-16T08:00:00+00:00",
            raw_payload='{"x":1}',
            order_id="ORD-S1",
        )
        mid = upsert_merged_event(
            patient_id="P1",
            order_id="ORD-S1",
            sequence_no=1,
            source_type="HL7",
            arrival_at="2026-10-16T08:00:00+00:00",
            effective_at="2026-10-16T08:00:00+00:00",
            dose_value=5.0,
        )
        mark_confirmed(
            merged_event_id=mid,
            patient_id="P1",
            order_id="ORD-S1",
            fhir_resource_id="MA-x",
            http_status_code=201,
            request_body='{"x":1}',
            idempotency_key="k" * 32,
        )
        write_audit_log(
            actor="admin",
            entity_type="merged_event",
            entity_id=mid,
            from_state="MERGED",
            to_state="PENDING_CONFIRM",
            order_id="ORD-S1",
            note="manual",
        )
        rows, truncated = query_audit(order_id="ORD-S1", db_path=dbp)
        print("rows=", len(rows), "truncated=", truncated)
        print(_json.dumps([r for r in rows], ensure_ascii=False, indent=2, default=str))
        print("stats=", get_state_stats(db_path=dbp))
        sys.exit(0)
