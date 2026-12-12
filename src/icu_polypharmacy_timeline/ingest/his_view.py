"""HIS 视图只读直连 + 心跳 + 失败降级。

**核心职责**

1. **JDBC 直连只读** —— 用 ``psycopg2.connect`` 凭 ``HISConfig.readonly_user``
   拉取视图 ``his_view.vital_drug_order``。凭据全部从 ``config.HISConfig``
   读取（环境变量注入），源码绝不硬编码。
2. **心跳 + 失败降级** —— ``connect()`` 成功后立即 ``SELECT 1`` 校验；
   后续 ``fetch_active_vital_orders()`` 失败时把 ``is_available`` 置 ``False``、
   ``degrade_reason`` 记为 ``"HIS_VIEW_UNAVAILABLE"``，并写结构化日志
   ``error_code=HIS_VIEW_UNAVAILABLE``，**不抛异常**、**不静默改数据**，
   上层 Web 灰条状态直接读这些字段。
3. **轮询与事件发射** —— ``start_his_poller(interval_seconds, on_rows)`` 用
   asyncio 后台任务定时拉一次视图；拉到行后调 ``rows_to_events`` 映射成
   与 ``ParsedHL7Message.to_event_dict()`` 同构的事件 dict，再 ``on_rows``
   异步回调出去（通常是 ``db.insert_raw_event`` + WebSocket 广播）。
4. **可注入连接** —— 构造期接收 ``connect_callable``，便于在
   ``tests/test_his_view.py`` 用 SQLite 内存库模拟 ``his_view.vital_drug_order``
   视图（无真实 PG 也能跑端到端）。

**视图必填字段**（与 db.insert_raw_event 入参对齐）：

- ``order_id`` / ``patient_id`` —— 同一患者同一医嘱的合并键
- ``drug_code_atc`` / ``drug_name`` —— 药品主编码
- ``dose_value`` / ``dose_unit`` / ``route_code`` —— 剂量三件套
- ``order_start_at`` / ``order_end_at`` / ``order_status`` —— 医嘱生命周期
- ``effective_at`` 用 ``order_start_at`` 兜底（HL7 路径有效时间也是
  ``order_start`` 的同一语义）
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from icu_polypharmacy_timeline.config import HISConfig
from icu_polypharmacy_timeline.log import get_logger

# 条件依赖：psycopg2 在 dev 环境可能没装；测试用 SQLite 替身，故做软导入。
try:  # pragma: no cover - 仅在生产构造路径触发
    import psycopg2  # type: ignore
    import psycopg2.extras  # type: ignore
    _HAS_PSYCOPG2 = True
except ImportError:  # pragma: no cover - dev 替身
    psycopg2 = None  # type: ignore
    _HAS_PSYCOPG2 = False


# ---------------------------------------------------------------------------
# 模块常量
# ---------------------------------------------------------------------------

logger = get_logger(__name__)

# 视图名（生产默认）；测试可覆盖
DEFAULT_HIS_VIEW = "his_view.vital_drug_order"

# 视图必填字段（缺一即视作视图结构异常 → 记 error_code=HIS_VIEW_SCHEMA）
REQUIRED_VIEW_FIELDS: tuple[str, ...] = (
    "order_id",
    "patient_id",
    "drug_code_atc",
    "dose_value",
    "dose_unit",
    "route_code",
    "order_start_at",
    "order_end_at",
    "order_status",
)

# 错误码（结构化日志统一写入；上层灰条状态直接读 degrade_reason）
ERROR_HIS_VIEW_UNAVAILABLE = "HIS_VIEW_UNAVAILABLE"
ERROR_HIS_VIEW_SCHEMA = "HIS_VIEW_SCHEMA"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class HISViewStatus:
    """HIS 视图连接状态快照（便于上层 Web / 灰条直接读）。"""

    is_available: bool = False
    last_heartbeat_at: Optional[float] = None       # epoch seconds
    degrade_reason: Optional[str] = None           # "HIS_VIEW_UNAVAILABLE" | "HIS_VIEW_SCHEMA" | None
    last_error_message: Optional[str] = None
    last_polled_at: Optional[float] = None
    consecutive_failures: int = 0
    last_row_count: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "is_available": self.is_available,
            "last_heartbeat_at": self.last_heartbeat_at,
            "degrade_reason": self.degrade_reason,
            "last_error_message": self.last_error_message,
            "last_polled_at": self.last_polled_at,
            "consecutive_failures": self.consecutive_failures,
            "last_row_count": self.last_row_count,
        }


# on_rows 异步回调签名：每轮拉到的事件 dict 列表
OnRowsType = Callable[[List[Dict[str, Any]]], Awaitable[None]]


# ---------------------------------------------------------------------------
# 行 → 事件 dict 映射（与 HL7 ParsedHL7Message.to_event_dict() 同构）
# ---------------------------------------------------------------------------


def _coerce_dose(value: Any) -> Optional[float]:
    """HIS 视图 dose_value 可能是字符串 / Decimal，统一转 float；失败 → None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return None
    # Decimal / numpy 标量等
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _coerce_iso(value: Any) -> Optional[str]:
    """HIS 视图时间字段若为 datetime → 统一 ISO 8601 UTC；字符串原样保留。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        # 已有时区则保留；无时区按 UTC 兜底
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        s = value.strip()
        return s or None
    return str(value)


def rows_to_events(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """HIS 视图行 → 统一事件 dict（与 ``ParsedHL7Message.to_event_dict()`` 对齐）。

    返回的事件 dict 字段名一一对齐 ``db.insert_raw_event`` 的 kwargs，便于上游
    ``merge/align.py`` 拿 HL7 + HIS 两源同 schema 配对。

    每条事件固定带 ``source_type="HIS"``，便于状态机 / UI 区分路径。
    """
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        # raw_payload：行 JSON 序列化（脱敏 —— 不带姓名/身份证等 PHI；视图本身
        # 只暴露主索引 + 剂量，结构化存储便于审计回查）
        try:
            raw = json.dumps(row, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            raw = str(row)
        # effective_at 用 order_start_at 兜底（HL7 路径也是同一语义）
        effective_at = _coerce_iso(row.get("effective_at")) or _coerce_iso(
            row.get("order_start_at")
        )
        order_start_at = _coerce_iso(row.get("order_start_at"))
        order_end_at = _coerce_iso(row.get("order_end_at"))
        evt = {
            "source_type": "HIS",
            "message_type": "vital_drug_order",
            "control_id": str(row.get("order_id") or "").strip() or None,
            "patient_id": str(row.get("patient_id") or "").strip() or None,
            "order_id": str(row.get("order_id") or "").strip() or None,
            "drug_code_atc": row.get("drug_code_atc"),
            "drug_name": row.get("drug_name"),
            "dose_value": _coerce_dose(row.get("dose_value")),
            "dose_unit": row.get("dose_unit"),
            "route_code": row.get("route_code"),
            "effective_at": effective_at,
            "order_start_at": order_start_at,
            "order_end_at": order_end_at,
            "order_status": row.get("order_status"),
            "raw_payload": raw,
            "parsing_failed": False,
            "parsing_error": None,
        }
        out.append(evt)
    return out


def _validate_view_rows(rows: List[Dict[str, Any]]) -> List[str]:
    """校验视图行字段；返回缺失字段列表（空 = 全部齐备）。"""
    if not rows:
        return []
    sample = rows[0]
    return [f for f in REQUIRED_VIEW_FIELDS if f not in sample]


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


ConnectCallable = Callable[[], Any]
FetchCallable = Callable[[Any, str, tuple], List[Dict[str, Any]]]


class HISViewClient:
    """HIS 视图只读直连客户端。

    用法（生产）::

        client = HISViewClient.from_config(get_config().his)
        client.connect()
        rows = client.fetch_active_vital_orders()
        await client.start_his_poller(interval_seconds=5, on_rows=on_rows_cb)
        ...
        await client.stop()

    用法（测试 / 替身）::

        # 用 sqlite3 内存库模拟视图
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE his_view_vital_drug_order ( ... )")
        def _connect(): return conn
        def _fetch(conn, sql, params):
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
        client = HISViewClient(connect_callable=_connect,
                                fetch_callable=_fetch,
                                view_name="his_view_vital_drug_order")
    """

    def __init__(
        self,
        connect_callable: ConnectCallable,
        *,
        view_name: str = DEFAULT_HIS_VIEW,
        fetch_callable: Optional[FetchCallable] = None,
    ) -> None:
        self._connect = connect_callable
        self._view_name = view_name
        # 默认 fetch：psycopg2 RealDictCursor 风格；测试可注入
        self._fetch: FetchCallable = fetch_callable or _default_psycopg2_fetch

        # 状态
        self._conn: Any = None
        self._status = HISViewStatus()
        self._lock = asyncio.Lock()

        # 轮询任务
        self._poller_task: Optional[asyncio.Task[None]] = None
        self._stop_event: Optional[asyncio.Event] = None

    # ------------------------------------------------------------------ 工厂

    @classmethod
    def from_config(cls, cfg: HISConfig) -> "HISViewClient":
        """从 ``HISConfig`` 构造生产客户端（凭据全部从 env 注入）。"""
        if not _HAS_PSYCOPG2:
            raise RuntimeError(
                "psycopg2 未安装；生产 HIS 直连需要 psycopg2-binary。dev "
                "请显式构造 HISViewClient(connect_callable=...) 用 SQLite 替身。"
            )
        db_url = cfg.db_url
        user = cfg.readonly_user
        pwd = cfg.readonly_pass

        def _connect():
            return psycopg2.connect(  # type: ignore[misc]
                dsn=db_url, user=user, password=pwd
            )

        return cls(connect_callable=_connect, view_name=cfg.view_name)

    # ------------------------------------------------------------------ 状态

    def is_available(self) -> bool:
        return self._status.is_available

    @property
    def last_heartbeat_at(self) -> Optional[float]:
        return self._status.last_heartbeat_at

    @property
    def degrade_reason(self) -> Optional[str]:
        return self._status.degrade_reason

    @property
    def status(self) -> HISViewStatus:
        return self._status

    # ------------------------------------------------------------------ 连接

    def connect(self) -> None:
        """建连 + ``SELECT 1`` 心跳。失败不抛异常，只把状态降级。

        失败时 ``is_available=False``、``degrade_reason="HIS_VIEW_UNAVAILABLE"``，
        并写结构化日志 ``error_code=HIS_VIEW_UNAVAILABLE``。
        """
        try:
            self._conn = self._connect()
        except Exception as e:  # noqa: BLE001
            self._mark_unavailable(
                reason=ERROR_HIS_VIEW_UNAVAILABLE,
                message=f"{type(e).__name__}: {e}",
            )
            return
        # 立即 SELECT 1 校验
        try:
            self._fetch(self._conn, "SELECT 1", ())
        except Exception as e:  # noqa: BLE001
            self._mark_unavailable(
                reason=ERROR_HIS_VIEW_UNAVAILABLE,
                message=f"SELECT 1 failed: {type(e).__name__}: {e}",
            )
            self._safe_close()
            return
        # 成功
        self._status.is_available = True
        self._status.degrade_reason = None
        self._status.last_error_message = None
        self._status.last_heartbeat_at = time.time()
        self._status.consecutive_failures = 0
        logger.info(
            "HIS view connected: view=%s, last_heartbeat_at=%.3f",
            self._view_name, self._status.last_heartbeat_at,
        )

    def _mark_unavailable(self, *, reason: str, message: str) -> None:
        self._status.is_available = False
        self._status.degrade_reason = reason
        self._status.last_error_message = message
        self._status.consecutive_failures += 1
        logger.error(
            "HIS view degraded: error_code=%s, view=%s, reason=%s",
            reason, self._view_name, message,
        )

    def _safe_close(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn = None

    # ------------------------------------------------------------------ 拉取

    def fetch_active_vital_orders(self) -> List[Dict[str, Any]]:
        """从视图拉当前 active 医嘱（``order_status='ACTIVE'``）。

        返回行 dict 列表（与 sqlite3.Row / RealDictRow 同构）。失败时返回
        空列表并把状态降级（与 ``connect()`` 同语义）。**不抛异常**。
        """
        if self._conn is None or not self._status.is_available:
            # 未连通时再尝试一次心跳（轻连接恢复）
            self.connect()
            if not self._status.is_available:
                return []
        sql = (
            f"SELECT * FROM {self._view_name} "
            f"WHERE order_status = 'ACTIVE'"
        )
        try:
            rows = self._fetch(self._conn, sql, ())
        except Exception as e:  # noqa: BLE001
            self._mark_unavailable(
                reason=ERROR_HIS_VIEW_UNAVAILABLE,
                message=f"fetch failed: {type(e).__name__}: {e}",
            )
            self._safe_close()
            return []
        # 视图结构校验
        missing = _validate_view_rows(rows)
        if missing:
            self._mark_unavailable(
                reason=ERROR_HIS_VIEW_SCHEMA,
                message=f"missing required fields: {missing}",
            )
            return []
        # 成功
        self._status.last_polled_at = time.time()
        self._status.last_heartbeat_at = self._status.last_polled_at
        self._status.last_row_count = len(rows)
        self._status.consecutive_failures = 0
        return rows

    # ------------------------------------------------------------------ 轮询

    async def start_his_poller(
        self,
        interval_seconds: float,
        on_rows: OnRowsType,
    ) -> asyncio.Task[None]:
        """起后台轮询任务：每 ``interval_seconds`` 拉一次 → ``on_rows`` 异步回调。

        返回 asyncio.Task（``stop()`` 时 await 它收尾）。

        **不抛异常**：任何拉取失败仅记降级 + 跳过本轮，下次间隔继续。
        """
        if self._poller_task is not None and not self._poller_task.done():
            return self._poller_task
        self._stop_event = asyncio.Event()

        async def _loop() -> None:
            assert self._stop_event is not None
            # 首次启动若未连通，先 connect 一次
            if not self._status.is_available:
                # run_in_executor 避免阻塞事件循环
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.connect)
            while not self._stop_event.is_set():
                # 拉取（在线程池跑阻塞 SQL）
                loop = asyncio.get_running_loop()
                try:
                    rows = await loop.run_in_executor(
                        None, self.fetch_active_vital_orders
                    )
                except Exception as e:  # noqa: BLE001
                    logger.error(
                        "HIS poller fetch crashed unexpectedly: %s", e
                    )
                    rows = []
                # 转事件
                events = rows_to_events(rows)
                if events:
                    try:
                        await on_rows(events)
                    except Exception as e:  # noqa: BLE001
                        logger.error(
                            "HIS poller on_rows callback raised: %s", e
                        )
                # 等待下一次（被 stop 可立即跳出）
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=interval_seconds
                    )
                except asyncio.TimeoutError:
                    continue
                else:
                    return

        self._poller_task = asyncio.create_task(
            _loop(), name="his-view-poller"
        )
        logger.info(
            "HIS poller started: view=%s, interval=%.2fs",
            self._view_name, interval_seconds,
        )
        return self._poller_task

    async def stop(self) -> None:
        """停轮询任务 + 关闭连接。"""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._poller_task is not None:
            try:
                await asyncio.wait_for(self._poller_task, timeout=5.0)
            except asyncio.TimeoutError:
                self._poller_task.cancel()
                try:
                    await self._poller_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            self._poller_task = None
        self._stop_event = None
        self._safe_close()
        self._status.is_available = False
        self._status.degrade_reason = None  # 主动停止不算降级
        logger.info("HIS poller stopped: view=%s", self._view_name)


# ---------------------------------------------------------------------------
# 默认 fetch 实现（psycopg2 + RealDictCursor）
# ---------------------------------------------------------------------------


def _default_psycopg2_fetch(conn: Any, sql: str, params: tuple) -> List[Dict[str, Any]]:
    """psycopg2 默认 fetch：RealDictCursor。"""
    if psycopg2 is None:  # pragma: no cover - dev 替身
        raise RuntimeError("psycopg2 未安装")
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# 进程级便捷入口（start_his_poller / stop_his_poller）
# ---------------------------------------------------------------------------

_GLOBAL_CLIENT: Optional[HISViewClient] = None


async def start_his_poller(
    cfg: HISConfig,
    interval_seconds: float,
    on_rows: OnRowsType,
) -> HISViewClient:
    """启动全局 HIS 视图轮询（仅持一份实例）。"""
    global _GLOBAL_CLIENT
    if _GLOBAL_CLIENT is not None:
        await _GLOBAL_CLIENT.stop()
    _GLOBAL_CLIENT = HISViewClient.from_config(cfg)
    await _GLOBAL_CLIENT.start_his_poller(
        interval_seconds=interval_seconds, on_rows=on_rows
    )
    return _GLOBAL_CLIENT


async def stop_his_poller() -> None:
    """停止全局 HIS 视图轮询。"""
    global _GLOBAL_CLIENT
    if _GLOBAL_CLIENT is not None:
        await _GLOBAL_CLIENT.stop()
        _GLOBAL_CLIENT = None


__all__ = [
    "HISViewClient",
    "HISViewStatus",
    "rows_to_events",
    "start_his_poller",
    "stop_his_poller",
    "REQUIRED_VIEW_FIELDS",
    "ERROR_HIS_VIEW_UNAVAILABLE",
    "ERROR_HIS_VIEW_SCHEMA",
    "DEFAULT_HIS_VIEW",
]
