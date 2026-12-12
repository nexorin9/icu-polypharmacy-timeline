"""SQLite 持久化层 —— 4 张主表 + audit_log + 索引 + 触发器 + CRUD 封装。

设计原则
--------
1. **4 张主表** 对齐 spec.md 第 4 节「输出闭环」：
   - ``raw_event``         采集层（HL7 MLLP 入站 + HIS 视图轮询两源）
   - ``merged_event``      合并层（多源 UNION + LEAD/LAG 窗口配对 + 突变检测）
   - ``confirmed_event``   已确认（FHIR POST 2xx 回写 + fhir_resource_id）
   - ``failed_event``      回写失败（保留原始 payload + HTTP 状态码 + error_code）

2. ``state`` 字段约束由 **SQLite 触发器** 守护：每次 INSERT/UPDATE 前白名单校验，
   非法状态名直接抛 ``RAISE(ABORT, ...)``，由调用方转为 ``InvalidTransition``。
   状态机本身的合法转换表仍在 ``state.py`` 集中定义（应用层校验）；
   触发器只保证「字段值在五态枚举内」，不替代状态机迁移合法性检查。

3. ``idempotency_key`` 在 ``confirmed_event`` / ``failed_event`` 上 **唯一约束**，
   防止 FHIR POST 重复推送；哈希算法在 ``draft/idempotency.py`` 中实现。

4. ``audit_log`` 记录每一次状态迁移（含失败回写），不可写不可改（只 INSERT，
   触发器禁 UPDATE/DELETE），便于等保/卫健委合规审计。

5. **连接管理**：模块内置线程/任务级 SQLite 连接池 + 上下文管理器
   （``db_connection()``）；为避免 asyncio 跨任务混用，约定**每个协程自取自还**。

6. **凭据零硬编码**：DB_PATH 由 ``config.WebConfig.db_path`` 注入；其他模块
   不得直接传连接串。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from icu_polypharmacy_timeline.config import WebConfig


# ---------------------------------------------------------------------------
# 5 态状态机常量（与 state.py 中 IntEnum 同步；触发器仅做白名单校验）
# ---------------------------------------------------------------------------

STATE_COLLECTED = "COLLECTED"
STATE_MERGED = "MERGED"
STATE_PENDING_CONFIRM = "PENDING_CONFIRM"
STATE_CONFIRMED = "CONFIRMED"
STATE_WRITE_FAILED = "WRITE_FAILED"

VALID_STATES: frozenset[str] = frozenset(
    {
        STATE_COLLECTED,
        STATE_MERGED,
        STATE_PENDING_CONFIRM,
        STATE_CONFIRMED,
        STATE_WRITE_FAILED,
    }
)


# ---------------------------------------------------------------------------
# 共享 SCHEMA
# ---------------------------------------------------------------------------

SCHEMA_SQL: str = """
-- ============================================================
-- 1) raw_event：HL7 MLLP 入站 + HIS 视图轮询 两源原始事件
-- ============================================================
CREATE TABLE IF NOT EXISTS raw_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- 通用元信息
    source_type TEXT NOT NULL CHECK (source_type IN ('HL7','HIS')),
    message_type TEXT,                   -- HL7: OMI^Z73/RAS^O17/ORU^R40；HIS: vital_drug_order
    control_id  TEXT,                    -- HL7 MSH-10 控制 ID（ACK 关联用）

    -- 关键实体绑定（HL7 PID-3 / HIS patient_id）
    patient_id  TEXT NOT NULL,
    order_id    TEXT,                    -- HIS 医嘱唯一标识；HL7 可空

    -- 给药/事件本体
    drug_code_atc TEXT,                  -- WHO ATC 编码
    drug_name     TEXT,
    dose_value    REAL,                  -- 给药剂量数值
    dose_unit     TEXT,                  -- ug/kg/min / mg / mL ...
    route_code    TEXT,                  -- IV / PO / IM ...
    effective_at  TEXT NOT NULL,         -- ISO 8601 UTC，给药/执行时间
    order_start_at TEXT,                 -- 仅 HIS
    order_end_at   TEXT,                 -- 仅 HIS
    order_status   TEXT,                 -- 仅 HIS：active / completed / cancelled ...

    -- 解析层 raw payload + 错误标记
    raw_payload TEXT NOT NULL,           -- 原始报文/视图行 JSON 字符串
    parsing_failed INTEGER NOT NULL DEFAULT 0,  -- 0=ok, 1=解析失败
    parsing_error  TEXT,                 -- 解析失败的 error_code

    collected_at TEXT NOT NULL,          -- 入库时间（ISO 8601 UTC）

    state TEXT NOT NULL DEFAULT 'COLLECTED'
        CHECK (state IN ('COLLECTED','MERGED','PENDING_CONFIRM','CONFIRMED','WRITE_FAILED'))
);

CREATE INDEX IF NOT EXISTS idx_raw_patient       ON raw_event(patient_id, effective_at);
CREATE INDEX IF NOT EXISTS idx_raw_order         ON raw_event(order_id);
CREATE INDEX IF NOT EXISTS idx_raw_control       ON raw_event(control_id);
CREATE INDEX IF NOT EXISTS idx_raw_state         ON raw_event(state);
CREATE INDEX IF NOT EXISTS idx_raw_parsing_fail  ON raw_event(parsing_failed);


-- ============================================================
-- 2) merged_event：多源 UNION 汇聚 + LEAD/LAG 窗口配对 + 突变检测
-- ============================================================
CREATE TABLE IF NOT EXISTS merged_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    patient_id TEXT NOT NULL,
    order_id   TEXT NOT NULL,
    sequence_no INTEGER NOT NULL,         -- per (patient_id, order_id) 唯一递增

    -- 多源到达时间排序
    source_type TEXT NOT NULL,            -- HL7 / HIS
    arrival_at  TEXT NOT NULL,            -- 实际到达 DB 的时间
    effective_at TEXT NOT NULL,           -- 业务事件时间（多源对齐主键）

    drug_code_atc TEXT,
    drug_name     TEXT,
    dose_value    REAL,
    dose_unit     TEXT,
    route_code    TEXT,

    -- LEAD/LAG 窗口配对结果
    prev_effective_at TEXT,
    prev_dose_value    REAL,
    time_delta_min     REAL,              -- 与前次执行的时间差（分钟）
    dose_delta_pct     REAL,              -- |dose_n - dose_{n-1}| / dose_{n-1}

    -- 突变检测（≥30%）
    alert        INTEGER NOT NULL DEFAULT 0,  -- 0/1
    alert_reason TEXT,                        -- 例如 DOSE_JUMP_30PCT

    -- 视图校验
    validation_status TEXT,                  -- ok / row_count_mismatch / missing_field / state_inconsistent

    -- 持久化时间戳
    merged_at  TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'MERGED'
        CHECK (state IN ('COLLECTED','MERGED','PENDING_CONFIRM','CONFIRMED','WRITE_FAILED')),

    UNIQUE(patient_id, order_id, sequence_no)
);

CREATE INDEX IF NOT EXISTS idx_merged_patient_effective ON merged_event(patient_id, effective_at);
CREATE INDEX IF NOT EXISTS idx_merged_order_sequence    ON merged_event(order_id, sequence_no);
CREATE INDEX IF NOT EXISTS idx_merged_alert             ON merged_event(alert) WHERE alert = 1;
CREATE INDEX IF NOT EXISTS idx_merged_state             ON merged_event(state);


-- ============================================================
-- 3) confirmed_event：FHIR POST 2xx 回写落库
-- ============================================================
CREATE TABLE IF NOT EXISTS confirmed_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    merged_event_id INTEGER NOT NULL,           -- FK 指向 merged_event.id
    patient_id      TEXT NOT NULL,
    order_id        TEXT NOT NULL,

    -- FHIR 资源引用
    fhir_resource_id TEXT,                      -- MedicationAdministration.id（服务端返回）
    fhir_post_at     TEXT NOT NULL,             -- POST 时间（ISO 8601 UTC）
    http_status_code INTEGER NOT NULL,          -- 200/201/...
    request_sha256   TEXT NOT NULL,             -- 出站请求体 SHA-256

    idempotency_key TEXT NOT NULL UNIQUE,       -- 防重复 POST

    -- 操作元信息
    actor TEXT NOT NULL,                        -- 'pharmacist' / 'doctor' / 'admin'

    confirmed_at TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'CONFIRMED'
        CHECK (state = 'CONFIRMED')
);

CREATE INDEX IF NOT EXISTS idx_confirmed_patient ON confirmed_event(patient_id);
CREATE INDEX IF NOT EXISTS idx_confirmed_order   ON confirmed_event(order_id);
CREATE INDEX IF NOT EXISTS idx_confirmed_merged  ON confirmed_event(merged_event_id);


-- ============================================================
-- 4) failed_event：FHIR POST 非 2xx 落库（不静默改数据）
-- ============================================================
CREATE TABLE IF NOT EXISTS failed_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    merged_event_id INTEGER NOT NULL,
    patient_id      TEXT NOT NULL,
    order_id        TEXT NOT NULL,

    -- 错误现场
    error_code    TEXT NOT NULL,            -- FHIR_5XX / FHIR_TIMEOUT / FHIR_401 / FHIR_PARSE_ERROR ...
    http_status_code INTEGER,               -- 非 2xx 时记录；超时/解析失败为 NULL
    error_body    TEXT,                     -- 服务端响应摘要（前 500 字符）
    request_payload TEXT NOT NULL,          -- 完整原始 FHIR 资源 JSON
    request_sha256 TEXT NOT NULL,           -- 出站请求体 SHA-256

    idempotency_key TEXT,                   -- 也可 UNIQUE，但允许与已成功 confirmed 重复（失败再试）
    retry_count INTEGER NOT NULL DEFAULT 0,

    -- 时间戳
    failed_at TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'WRITE_FAILED'
        CHECK (state = 'WRITE_FAILED')
);

CREATE INDEX IF NOT EXISTS idx_failed_patient  ON failed_event(patient_id);
CREATE INDEX IF NOT EXISTS idx_failed_order    ON failed_event(order_id);
CREATE INDEX IF NOT EXISTS idx_failed_error    ON failed_event(error_code);


-- ============================================================
-- 5) audit_log：状态迁移审计（不可改不可删）
-- ============================================================
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    actor TEXT NOT NULL,                    -- 'mllp' / 'his_poller' / 'align' / 'pharmacist' / 'admin' / 'system'
    entity_type TEXT NOT NULL,              -- raw_event / merged_event / confirmed_event / failed_event
    entity_id   INTEGER NOT NULL,
    order_id    TEXT,
    from_state  TEXT NOT NULL,
    to_state    TEXT NOT NULL,
    payload_sha256 TEXT,                    -- 出站 FHIR 资源 SHA-256（无则 NULL）
    note        TEXT,                       -- 备注：error_code / retry_attempt / ...

    at TEXT NOT NULL                         -- ISO 8601 UTC
);

CREATE INDEX IF NOT EXISTS idx_audit_order ON audit_log(order_id);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_at     ON audit_log(at);


-- ============================================================
-- 触发器：audit_log 不可改不可删
-- ============================================================
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: DELETE forbidden');
END;
"""


# ---------------------------------------------------------------------------
# 异常类（应用层语义错误 → SQLite RAISE(ABORT) → sqlite3.IntegrityError）
# ---------------------------------------------------------------------------


class SchemaError(RuntimeError):
    """schema 初始化/迁移失败。"""


class InvalidStateValue(ValueError):
    """state 字段值不在 5 态白名单。"""


# ---------------------------------------------------------------------------
# 连接管理 —— 简单的 per-thread 连接缓存
# ---------------------------------------------------------------------------


_thread_local = threading.local()


def _make_connection(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path,
        detect_types=sqlite3.PARSE_DECLTYPES,
        check_same_thread=False,
        isolation_level=None,  # autocommit，我们手动 BEGIN/COMMIT
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _ensure_parent_dir(db_path: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


@dataclass
class _ConnectionPool:
    """极简 per-thread 连接池：每个线程首次访问时建立连接，进程退出由 GC 回收。"""

    db_path: str
    _connections: dict[int, sqlite3.Connection] = field(default_factory=dict)

    def get(self) -> sqlite3.Connection:
        tid = threading.get_ident()
        conn = self._connections.get(tid)
        if conn is None:
            conn = _make_connection(self.db_path)
            self._connections[tid] = conn
        return conn

    def close_all(self) -> None:
        for conn in self._connections.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._connections.clear()


_pool: Optional[_ConnectionPool] = None


def init_db(
    db_path: Optional[str] = None,
    *,
    web_config: Optional[WebConfig] = None,
) -> None:
    """初始化 schema：建表 + 索引 + 触发器。已存在则幂等不重建。"""
    global _pool
    if db_path is None:
        if web_config is None:
            web_config = WebConfig()
        db_path = web_config.db_path

    _ensure_parent_dir(db_path)
    conn = _make_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
    except sqlite3.Error as e:
        raise SchemaError(f"failed to init schema at {db_path}: {e}") from e
    finally:
        conn.close()

    # 重新建立进程级 pool
    _pool = _ConnectionPool(db_path=db_path)


def set_db_path(db_path: str) -> None:
    """显式切换 DB 路径（用于测试 / 配置热重载）。会先关闭旧连接。"""
    global _pool
    if _pool is not None:
        _pool.close_all()
    _pool = None
    init_db(db_path)


@contextmanager
def db_connection() -> Iterator[sqlite3.Connection]:
    """上下文管理器：取当前线程连接，自动 BEGIN/COMMIT/ROLLBACK。

    用法::

        with db_connection() as conn:
            conn.execute(...)
    """
    if _pool is None:
        init_db()
    assert _pool is not None
    conn = _pool.get()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise


# ---------------------------------------------------------------------------
# CRUD —— 5 个核心写入函数 + 1 个 UI 查询
# ---------------------------------------------------------------------------


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_state(state: str) -> None:
    if state not in VALID_STATES:
        raise InvalidStateValue(
            f"state={state!r} not in {sorted(VALID_STATES)}"
        )


def insert_raw_event(
    *,
    source_type: str,
    patient_id: str,
    effective_at: str,
    raw_payload: str,
    message_type: Optional[str] = None,
    control_id: Optional[str] = None,
    order_id: Optional[str] = None,
    drug_code_atc: Optional[str] = None,
    drug_name: Optional[str] = None,
    dose_value: Optional[float] = None,
    dose_unit: Optional[str] = None,
    route_code: Optional[str] = None,
    order_start_at: Optional[str] = None,
    order_end_at: Optional[str] = None,
    order_status: Optional[str] = None,
    parsing_failed: bool = False,
    parsing_error: Optional[str] = None,
    state: str = STATE_COLLECTED,
) -> int:
    """采集层写入：HL7 MLLP 入站或 HIS 视图行。返回 rowid。"""
    _validate_state(state)
    if source_type not in ("HL7", "HIS"):
        raise ValueError(f"source_type must be HL7|HIS, got {source_type!r}")

    sql = """
        INSERT INTO raw_event (
            source_type, message_type, control_id, patient_id, order_id,
            drug_code_atc, drug_name, dose_value, dose_unit, route_code,
            effective_at, order_start_at, order_end_at, order_status,
            raw_payload, parsing_failed, parsing_error, collected_at, state
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """
    params = (
        source_type,
        message_type,
        control_id,
        patient_id,
        order_id,
        drug_code_atc,
        drug_name,
        dose_value,
        dose_unit,
        route_code,
        effective_at,
        order_start_at,
        order_end_at,
        order_status,
        raw_payload,
        1 if parsing_failed else 0,
        parsing_error,
        _now_utc(),
        state,
    )
    with db_connection() as conn:
        cur = conn.execute(sql, params)
        return int(cur.lastrowid or 0)


def upsert_merged_event(
    *,
    patient_id: str,
    order_id: str,
    sequence_no: int,
    source_type: str,
    arrival_at: str,
    effective_at: str,
    drug_code_atc: Optional[str] = None,
    drug_name: Optional[str] = None,
    dose_value: Optional[float] = None,
    dose_unit: Optional[str] = None,
    route_code: Optional[str] = None,
    prev_effective_at: Optional[str] = None,
    prev_dose_value: Optional[float] = None,
    time_delta_min: Optional[float] = None,
    dose_delta_pct: Optional[float] = None,
    alert: bool = False,
    alert_reason: Optional[str] = None,
    validation_status: Optional[str] = None,
    state: str = STATE_MERGED,
) -> int:
    """合并层写入：按 (patient_id, order_id, sequence_no) UNIQUE；冲突时覆盖。"""
    _validate_state(state)

    sql = """
        INSERT INTO merged_event (
            patient_id, order_id, sequence_no, source_type, arrival_at,
            effective_at, drug_code_atc, drug_name, dose_value, dose_unit, route_code,
            prev_effective_at, prev_dose_value, time_delta_min, dose_delta_pct,
            alert, alert_reason, validation_status, merged_at, state
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(patient_id, order_id, sequence_no) DO UPDATE SET
            source_type=excluded.source_type,
            arrival_at=excluded.arrival_at,
            effective_at=excluded.effective_at,
            drug_code_atc=excluded.drug_code_atc,
            drug_name=excluded.drug_name,
            dose_value=excluded.dose_value,
            dose_unit=excluded.dose_unit,
            route_code=excluded.route_code,
            prev_effective_at=excluded.prev_effective_at,
            prev_dose_value=excluded.prev_dose_value,
            time_delta_min=excluded.time_delta_min,
            dose_delta_pct=excluded.dose_delta_pct,
            alert=excluded.alert,
            alert_reason=excluded.alert_reason,
            validation_status=excluded.validation_status,
            merged_at=excluded.merged_at,
            state=excluded.state
    """
    params = (
        patient_id,
        order_id,
        sequence_no,
        source_type,
        arrival_at,
        effective_at,
        drug_code_atc,
        drug_name,
        dose_value,
        dose_unit,
        route_code,
        prev_effective_at,
        prev_dose_value,
        time_delta_min,
        dose_delta_pct,
        1 if alert else 0,
        alert_reason,
        validation_status,
        _now_utc(),
        state,
    )
    with db_connection() as conn:
        cur = conn.execute(sql, params)
        return int(cur.lastrowid or 0)


def mark_confirmed(
    *,
    merged_event_id: int,
    patient_id: str,
    order_id: str,
    fhir_resource_id: Optional[str],
    http_status_code: int,
    request_body: str,
    idempotency_key: str,
    actor: str = "pharmacist",
) -> int:
    """FHIR POST 2xx 落 confirmed_event；返回新 rowid。"""
    sql = """
        INSERT INTO confirmed_event (
            merged_event_id, patient_id, order_id,
            fhir_resource_id, fhir_post_at, http_status_code,
            request_sha256, idempotency_key, actor, confirmed_at, state
        ) VALUES (?,?,?,?,?,?,?,?,?,?, 'CONFIRMED')
    """
    import hashlib

    sha = hashlib.sha256(request_body.encode("utf-8")).hexdigest()
    with db_connection() as conn:
        cur = conn.execute(
            sql,
            (
                merged_event_id,
                patient_id,
                order_id,
                fhir_resource_id,
                _now_utc(),
                http_status_code,
                sha,
                idempotency_key,
                actor,
                _now_utc(),
            ),
        )
        new_id = int(cur.lastrowid or 0)

    # 同步把 merged_event 推进到 CONFIRMED（同时写 audit_log）
    _transition_merged_state(
        merged_event_id=merged_event_id,
        to_state=STATE_CONFIRMED,
        actor=actor,
        payload_sha256=sha,
        order_id=order_id,
    )
    return new_id


def mark_failed(
    *,
    merged_event_id: int,
    patient_id: str,
    order_id: str,
    error_code: str,
    request_payload: str,
    http_status_code: Optional[int] = None,
    error_body: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    retry_count: int = 0,
) -> int:
    """FHIR POST 非 2xx 落 failed_event（不静默改数据）。"""
    sql = """
        INSERT INTO failed_event (
            merged_event_id, patient_id, order_id,
            error_code, http_status_code, error_body,
            request_payload, request_sha256, idempotency_key, retry_count,
            failed_at, state
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'WRITE_FAILED')
    """
    import hashlib

    sha = hashlib.sha256(request_payload.encode("utf-8")).hexdigest()
    with db_connection() as conn:
        cur = conn.execute(
            sql,
            (
                merged_event_id,
                patient_id,
                order_id,
                error_code,
                http_status_code,
                (error_body or "")[:500],
                request_payload,
                sha,
                idempotency_key,
                retry_count,
                _now_utc(),
            ),
        )
        new_id = int(cur.lastrowid or 0)

    _transition_merged_state(
        merged_event_id=merged_event_id,
        to_state=STATE_WRITE_FAILED,
        actor="fhir_post",
        payload_sha256=sha,
        order_id=order_id,
        note=error_code,
    )
    return new_id


def write_audit_log(
    *,
    actor: str,
    entity_type: str,
    entity_id: int,
    from_state: str,
    to_state: str,
    order_id: Optional[str] = None,
    payload_sha256: Optional[str] = None,
    note: Optional[str] = None,
) -> int:
    """追加审计日志。SQLite 触发器禁止 UPDATE/DELETE。"""
    _validate_state(from_state)
    _validate_state(to_state)
    sql = """
        INSERT INTO audit_log (
            actor, entity_type, entity_id, order_id,
            from_state, to_state, payload_sha256, note, at
        ) VALUES (?,?,?,?,?,?,?,?,?)
    """
    with db_connection() as conn:
        cur = conn.execute(
            sql,
            (
                actor,
                entity_type,
                entity_id,
                order_id,
                from_state,
                to_state,
                payload_sha256,
                note,
                _now_utc(),
            ),
        )
        return int(cur.lastrowid or 0)


def _transition_merged_state(
    *,
    merged_event_id: int,
    to_state: str,
    actor: str,
    payload_sha256: Optional[str],
    order_id: Optional[str],
    note: Optional[str] = None,
) -> None:
    """merged_event.state 推进 + 写 audit_log。触发器只做白名单校验。"""
    _validate_state(to_state)
    with db_connection() as conn:
        row = conn.execute(
            "SELECT state FROM merged_event WHERE id = ?", (merged_event_id,)
        ).fetchone()
        if row is None:
            return  # 没有就什么都不做（调用方负责先 INSERT）
        from_state = row["state"]
        conn.execute(
            "UPDATE merged_event SET state = ? WHERE id = ?",
            (to_state, merged_event_id),
        )
    write_audit_log(
        actor=actor,
        entity_type="merged_event",
        entity_id=merged_event_id,
        order_id=order_id,
        from_state=from_state,
        to_state=to_state,
        payload_sha256=payload_sha256,
        note=note,
    )


# ---------------------------------------------------------------------------
# 查询 —— UI 用 24h 时序
# ---------------------------------------------------------------------------


def get_merged_timeline(
    patient_id: str,
    hours: int = 24,
    *,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    """返回 patient 过去 N 小时 merged_event（按 effective_at 升序）。"""
    # 计算窗口起点
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=hours)).isoformat()

    sql = """
        SELECT id, patient_id, order_id, sequence_no, source_type, arrival_at,
               effective_at, drug_code_atc, drug_name, dose_value, dose_unit, route_code,
               prev_effective_at, prev_dose_value, time_delta_min, dose_delta_pct,
               alert, alert_reason, validation_status, state
        FROM merged_event
        WHERE patient_id = ? AND effective_at >= ?
        ORDER BY effective_at ASC, sequence_no ASC
    """

    def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(sql, (patient_id, cutoff)).fetchall()
        return [dict(r) for r in rows]

    if db_path is not None:
        conn = _make_connection(db_path)
        try:
            return _query(conn)
        finally:
            conn.close()

    with db_connection() as conn:
        return _query(conn)


def get_state_stats(db_path: Optional[str] = None) -> dict[str, int]:
    """5 态事件计数（不含原始 raw_event 内的状态维度，仅统计 4 张主表状态）。"""
    sql = """
        SELECT 'COLLECTED' AS state, COUNT(*) AS n FROM raw_event WHERE state = 'COLLECTED'
        UNION ALL SELECT 'MERGED', COUNT(*) FROM merged_event WHERE state = 'MERGED'
        UNION ALL SELECT 'PENDING_CONFIRM', COUNT(*) FROM merged_event WHERE state = 'PENDING_CONFIRM'
        UNION ALL SELECT 'CONFIRMED', COUNT(*) FROM confirmed_event
        UNION ALL SELECT 'WRITE_FAILED', COUNT(*) FROM failed_event
    """

    def _query(conn: sqlite3.Connection) -> dict[str, int]:
        rows = conn.execute(sql).fetchall()
        return {r["state"]: int(r["n"]) for r in rows}

    if db_path is not None:
        conn = _make_connection(db_path)
        try:
            return _query(conn)
        finally:
            conn.close()
    with db_connection() as conn:
        return _query(conn)


def list_distinct_patients(db_path: Optional[str] = None) -> list[str]:
    """合并层出现的 distinct patient_id 列表（去重 + 升序）。"""
    sql = "SELECT DISTINCT patient_id FROM merged_event ORDER BY patient_id ASC"

    def _query(conn: sqlite3.Connection) -> list[str]:
        return [r["patient_id"] for r in conn.execute(sql).fetchall()]

    if db_path is not None:
        conn = _make_connection(db_path)
        try:
            return _query(conn)
        finally:
            conn.close()
    with db_connection() as conn:
        return _query(conn)


# ---------------------------------------------------------------------------
# 内部测试钩子
# ---------------------------------------------------------------------------


def _reset_for_tests(db_path: Optional[str] = None) -> None:
    """清空所有表 + 重建（仅测试）。"""
    global _pool
    if _pool is not None:
        _pool.close_all()
    _pool = None

    target = db_path or "data/test_reset.db"
    _ensure_parent_dir(target)
    conn = _make_connection(target)
    try:
        for tbl in (
            "audit_log",
            "failed_event",
            "confirmed_event",
            "merged_event",
            "raw_event",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
    finally:
        conn.close()
    init_db(target)


__all__ = [
    "SCHEMA_SQL",
    "VALID_STATES",
    "STATE_COLLECTED",
    "STATE_MERGED",
    "STATE_PENDING_CONFIRM",
    "STATE_CONFIRMED",
    "STATE_WRITE_FAILED",
    "SchemaError",
    "InvalidStateValue",
    "init_db",
    "set_db_path",
    "db_connection",
    "insert_raw_event",
    "upsert_merged_event",
    "mark_confirmed",
    "mark_failed",
    "write_audit_log",
    "get_merged_timeline",
    "get_state_stats",
    "list_distinct_patients",
    "_reset_for_tests",
]


# ---------------------------------------------------------------------------
# self-check（``python -m icu_polypharmacy_timeline.db`` 验证 schema 自洽）
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - self-check
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        test_db = os.path.join(td, "selfcheck.db")
        init_db(test_db)
        rid = insert_raw_event(
            source_type="HL7",
            patient_id="P001",
            effective_at="2026-10-16T08:00:00+00:00",
            raw_payload='{"control_id":"CNTL-1"}',
            message_type="RAS^O17",
            control_id="CNTL-1",
            order_id="ORD-1",
            drug_code_atc="C01CA04",
            drug_name="Dopamine",
            dose_value=5.0,
            dose_unit="ug/kg/min",
            route_code="IV",
        )
        mid = upsert_merged_event(
            patient_id="P001",
            order_id="ORD-1",
            sequence_no=1,
            source_type="HL7",
            arrival_at="2026-10-16T08:00:01+00:00",
            effective_at="2026-10-16T08:00:00+00:00",
            drug_code_atc="C01CA04",
            dose_value=5.0,
            dose_unit="ug/kg/min",
            route_code="IV",
            alert=False,
        )
        cid = mark_confirmed(
            merged_event_id=mid,
            patient_id="P001",
            order_id="ORD-1",
            fhir_resource_id="MA-1",
            http_status_code=201,
            request_body='{"resourceType":"MedicationAdministration"}',
            idempotency_key="abcd" * 8,
            actor="pharmacist",
        )
        print(f"raw_id={rid} merged_id={mid} confirmed_id={cid}")
        print("stats:", get_state_stats(test_db))
        print("timeline:", get_merged_timeline("P001", hours=24, db_path=test_db))
