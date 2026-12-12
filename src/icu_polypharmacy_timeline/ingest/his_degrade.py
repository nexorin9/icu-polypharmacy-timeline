"""HIS 视图缺失 / JDBC 不可用降级（不静默改数据 + 灰条提示）。

**职责**

1. **connect 失败分类** —— ``try_connect_with_classification`` 用 ``psycopg2.connect``
   试连并执行 ``SELECT 1``；失败时按异常类型打 ``degrade_reason``：

   - ``OperationalError``（连接被拒 / 主机不可达 / 端口不通）→ ``JDBC_UNREACHABLE``
   - ``InterfaceError``（驱动层）→ ``JDBC_UNREACHABLE``
   - ``ProgrammingError``（视图不存在 / 语法错）→ ``VIEW_MISSING``
   - ``psycopg2.OperationalError`` 的 pgcode 23505（unique violation）等业务错误
     仍归 ``JDBC_UNREACHABLE``（因为连接可用）
   - 任何未识别异常 → ``JDBC_UNREACHABLE``（兜底，连接本身不可信）

2. **30s 周期重连** —— ``HISDegradeManager.periodic_reconnect(interval_seconds=30)``
   后台任务：恢复后回调 ``on_recovered``，状态自动回正为 ``is_available=True``；
   仍失败时把 ``consecutive_failures`` 加一并继续轮询。**不抛异常**、**不静默改数据**。

3. **WebSocket 降级广播** —— ``push_unavailable_to_websocket(ws, reason)``
   给前端 WebSocket 推一条 ``{"type": "his_degraded", "reason": ..., "gray_bar": "#9E9E9E"}``
   事件；浏览器收到即在时间轴顶部显示「HIS 视图不可用」灰条。

4. **不静默改数据** —— 任何连接 / 视图缺失场景，**不写任何业务表**；
   只更新 ``HISDegradeStatus`` 内存对象 + 写结构化日志（``error_code`` + ``reason``）。
   业务主路径（HL7 入站 / 已落库事件）不受影响。

**错误码**（与 ``his_view.py`` 错开，便于按降级原因路由 UI 提示）：

- ``JDBC_UNREACHABLE``  —— 网络/连接层异常（PG 不可达 / 端口被拒 / 凭据错）
- ``VIEW_MISSING``      —— 视图不存在 / 视图结构不匹配
"""

from __future__ import annotations

import asyncio
import json
from icu_polypharmacy_timeline.log import get_logger
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from icu_polypharmacy_timeline.ingest.his_view import (
    ERROR_HIS_VIEW_UNAVAILABLE,
    HISViewClient,
    HISViewStatus,
)

# 条件依赖：psycopg2 在 dev 环境可能没装；测试用 SQLite 替身，故做软导入。
try:  # pragma: no cover - 仅在生产构造路径触发
    import psycopg2  # type: ignore
    import psycopg2.errors  # type: ignore
    _HAS_PSYCOPG2 = True
except ImportError:  # pragma: no cover - dev 替身
    psycopg2 = None  # type: ignore
    _HAS_PSYCOPG2 = False


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 模块常量
# ---------------------------------------------------------------------------

# 降级原因（与 his_view.py 的 degrade_reason 错开，便于 UI / 告警分别路由）
REASON_JDBC_UNREACHABLE = "JDBC_UNREACHABLE"
REASON_VIEW_MISSING = "VIEW_MISSING"
REASON_AUTH_FAILED = "AUTH_FAILED"
REASON_UNKNOWN = "JDBC_UNREACHABLE"  # 兜底别名

# 错误码（结构化日志统一写入；上层灰条状态直接读）
ERROR_JDBC_UNREACHABLE = "JDBC_UNREACHABLE"
ERROR_VIEW_MISSING = "VIEW_MISSING"
ERROR_HIS_RECOVERED = "HIS_RECOVERED"

# 灰条颜色（CSS hint；UI 模板可写死或读此常量）
GRAY_BAR_COLOR = "#9E9E9E"

# 默认重连间隔
DEFAULT_RECONNECT_INTERVAL_SECONDS = 30.0


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class HISDegradeStatus:
    """HIS 降级状态快照（Web 灰条直接读）。"""

    is_available: bool = False
    degrade_reason: Optional[str] = None
    last_error_message: Optional[str] = None
    last_attempt_at: Optional[float] = None            # epoch seconds
    last_recovered_at: Optional[float] = None
    consecutive_failures: int = 0
    recovered_after_failures: int = 0                  # 单次降级期内累计失败次数
    last_unavailable_pushed_at: Optional[float] = None  # 上次推 ws 的时间

    def as_dict(self) -> Dict[str, Any]:
        return {
            "is_available": self.is_available,
            "degrade_reason": self.degrade_reason,
            "last_error_message": self.last_error_message,
            "last_attempt_at": self.last_attempt_at,
            "last_recovered_at": self.last_recovered_at,
            "consecutive_failures": self.consecutive_failures,
            "recovered_after_failures": self.recovered_after_failures,
            "last_unavailable_pushed_at": self.last_unavailable_pushed_at,
        }


# ---------------------------------------------------------------------------
# 异常分类（pure 函数 —— 可单测）
# ---------------------------------------------------------------------------


# 常见 OperationalError 触发的场景：
#   - 主机不可达 / 端口被拒 / 防火墙挡住 → pgcode 为空
#   - 凭据错 → pgcode "28P01"  (invalid_password)
#   - 数据库不存在 → pgcode "3D000" (invalid_catalog_name)
# 视图不存在 / 视图结构错 → ProgrammingError（pgcode "42P01" undefined_table）
#
# 分类策略（双轨）：
# 1. 若 ``psycopg2`` 已装：用 ``isinstance`` 精准分类
# 2. 否则（或 isinstance 不匹配时）：按 ``type(exc).__name__`` 匹配
#    这样测试中的 fake 异常（``FakeOperationalError`` 改名为 ``OperationalError``）
#    也能正确分类，而生产环境又保留 isinstance 的精确性。
def classify_connect_error(exc: BaseException) -> str:
    """把 ``psycopg2`` connect 异常映射成降级原因。

    返回值是 ``REASON_*`` 常量之一。
    """
    cls_name = type(exc).__name__

    # 1) 真实 psycopg2 环境：isinstance 优先
    if psycopg2 is not None:
        if isinstance(exc, getattr(psycopg2, "ProgrammingError", Exception)):
            return REASON_VIEW_MISSING
        if isinstance(exc, getattr(psycopg2, "OperationalError", Exception)):
            pgcode = getattr(exc, "pgcode", None)
            if pgcode == "28P01":  # invalid_password
                return REASON_AUTH_FAILED
            if pgcode == "3D000":  # invalid_catalog_name
                return REASON_VIEW_MISSING
            return REASON_JDBC_UNREACHABLE
        if isinstance(exc, getattr(psycopg2, "InterfaceError", Exception)):
            return REASON_JDBC_UNREACHABLE

    # 2) 类名兜底（dev 替身 / fake 异常也能识别）
    if cls_name == "ProgrammingError":
        return REASON_VIEW_MISSING
    if cls_name == "OperationalError":
        pgcode = getattr(exc, "pgcode", None)
        if pgcode == "28P01":
            return REASON_AUTH_FAILED
        if pgcode == "3D000":
            return REASON_VIEW_MISSING
        return REASON_JDBC_UNREACHABLE
    if cls_name == "InterfaceError":
        return REASON_JDBC_UNREACHABLE

    # 3) socket / OS 层兜底
    if isinstance(exc, (ConnectionError, socket.error, OSError)):
        return REASON_JDBC_UNREACHABLE
    return REASON_JDBC_UNREACHABLE


# ---------------------------------------------------------------------------
# 便捷：try_connect_with_classification
# ---------------------------------------------------------------------------


# connect_callable 签名：`() -> connection` （失败抛异常）
ConnectCallable = Callable[[], Any]
# 探测调用：`(conn) -> None`（如 SELECT 1；失败抛异常）
ProbeCallable = Callable[[Any], None]


def try_connect_with_classification(
    connect_callable: ConnectCallable,
    probe: Optional[ProbeCallable] = None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """试连 + 心跳，按异常类型打 ``degrade_reason``。

    参数
    ----
    - ``connect_callable`` —— ``() -> conn``，连接失败抛异常
    - ``probe`` —— 可选 ``(conn) -> None``，建连后再跑一次心跳（如 ``SELECT 1``）；
      失败时把状态标 ``JDBC_UNREACHABLE``（连接建了但用不了）

    返回
    ----
    - ``(ok, reason, error_message)``
      - ``ok=True`` → ``reason=None``、``error_message=None``
      - ``ok=False`` → ``reason`` ∈ ``{JDBC_UNREACHABLE, VIEW_MISSING, AUTH_FAILED}``
        + ``error_message`` 含 ``"Type: message"``
    """
    try:
        conn = connect_callable()
    except Exception as e:  # noqa: BLE001
        reason = classify_connect_error(e)
        return (False, reason, f"{type(e).__name__}: {e}")
    # 探测（如 SELECT 1）
    if probe is not None:
        try:
            probe(conn)
        except Exception as e:  # noqa: BLE001
            try:
                close = getattr(conn, "close", None)
                if callable(close):
                    close()
            except Exception:  # noqa: BLE001
                pass
            reason = classify_connect_error(e)
            return (False, reason, f"probe failed: {type(e).__name__}: {e}")
    # 成功
    return (True, None, None)


# ---------------------------------------------------------------------------
# 降级管理器（封装 HISViewClient，叠加周期重连 + WS 推送）
# ---------------------------------------------------------------------------


WebSocketLike = Any  # duck-typed：必须有 send_json / send_text 之一
OnRecoveredType = Callable[[HISDegradeStatus], Awaitable[None]]


class HISDegradeManager:
    """HIS 视图降级管理器。

    持有 ``HISViewClient``（实际 connect / fetch）；叠加：

    1. **失败分类** —— ``try_connect_with_classification`` 区分
       ``JDBC_UNREACHABLE`` / ``VIEW_MISSING`` / ``AUTH_FAILED``。
    2. **30s 周期重连** —— ``start_periodic_reconnect`` 后台任务：
       每 ``interval_seconds`` 调一次 ``try_connect_with_classification``；
       恢复后回调 ``on_recovered``、``is_available=True``，推送一次
       ``his_recovered`` WebSocket 事件。
    3. **WebSocket 降级广播** —— ``push_unavailable_to_websocket(ws, reason)``
       发 ``{"type": "his_degraded", ...}``，浏览器渲染灰条。
    4. **不静默改数据** —— 任何场景都不写业务表；只更新 ``status`` + 日志。
    """

    def __init__(
        self,
        client: HISViewClient,
        *,
        connect_callable: Optional[ConnectCallable] = None,
        probe: Optional[ProbeCallable] = None,
        interval_seconds: float = DEFAULT_RECONNECT_INTERVAL_SECONDS,
    ) -> None:
        self._client = client
        # connect_callable：若未传，从 client._connect 取
        self._connect_callable: ConnectCallable = (
            connect_callable if connect_callable is not None else client._connect
        )
        self._probe = probe  # 默认无；显式可注入
        self._interval_seconds = float(interval_seconds)

        # 状态
        self.status = HISDegradeStatus()

        # 周期重连 task
        self._reconnect_task: Optional[asyncio.Task[None]] = None
        self._stop_event: Optional[asyncio.Event] = None

    # ------------------------------------------------------------------ 分类 + 探测

    def classify_and_probe(self) -> Tuple[bool, Optional[str], Optional[str]]:
        """试连一次：成功 → 标 ``is_available=True``；失败 → 写 ``degrade_reason``。

        返回 ``(ok, reason, error_message)`` 同 ``try_connect_with_classification``。
        副作用：

        - ``self.status.is_available`` / ``degrade_reason`` 同步更新
        - 写结构化日志（含 ``error_code``）
        - **不写任何业务表**（关键不变量）
        """
        ok, reason, message = try_connect_with_classification(
            self._connect_callable, probe=self._probe
        )
        self.status.last_attempt_at = time.time()
        if ok:
            # 恢复
            was_unavailable = not self.status.is_available
            self.status.is_available = True
            self.status.degrade_reason = None
            self.status.last_error_message = None
            self.status.consecutive_failures = 0
            if was_unavailable:
                self.status.last_recovered_at = self.status.last_attempt_at
                logger.info(
                    "HIS recovered: error_code=%s, last_attempt_at=%.3f",
                    ERROR_HIS_RECOVERED,
                    self.status.last_attempt_at,
                )
        else:
            # 降级
            was_available = self.status.is_available
            self.status.is_available = False
            self.status.degrade_reason = reason or REASON_JDBC_UNREACHABLE
            self.status.last_error_message = message
            self.status.consecutive_failures += 1
            # 写结构化日志（error_code 必填）
            error_code = (
                ERROR_VIEW_MISSING
                if reason == REASON_VIEW_MISSING
                else ERROR_JDBC_UNREACHABLE
            )
            logger.error(
                "HIS degraded: error_code=%s, reason=%s, message=%s, "
                "consecutive_failures=%d, was_available=%s",
                error_code, reason, message,
                self.status.consecutive_failures, was_available,
            )
        return (ok, reason, message)

    # ------------------------------------------------------------------ WebSocket 推送

    async def push_unavailable_to_websocket(
        self,
        websocket: WebSocketLike,
        reason: Optional[str] = None,
    ) -> None:
        """向浏览器 WebSocket 推一条降级事件，UI 渲染灰条。

        事件 schema::

            {
              "type": "his_degraded",
              "reason": "JDBC_UNREACHABLE" | "VIEW_MISSING" | "AUTH_FAILED",
              "gray_bar": "#9E9E9E",
              "last_attempt_at": 1700000000.0,
              "consecutive_failures": 3
            }

        WebSocket 推送失败（连接已断）→ 写结构化日志，**不抛异常**（不静默改数据）。
        """
        payload = {
            "type": "his_degraded",
            "reason": reason or self.status.degrade_reason or REASON_JDBC_UNREACHABLE,
            "gray_bar": GRAY_BAR_COLOR,
            "last_attempt_at": self.status.last_attempt_at,
            "consecutive_failures": self.status.consecutive_failures,
            "last_error_message": self.status.last_error_message,
        }
        try:
            send = getattr(websocket, "send_json", None)
            if callable(send):
                # FastAPI WebSocket: send_json 是 sync 协程
                result = send(payload)
                if asyncio.iscoroutine(result):
                    await result
            else:
                send_text = getattr(websocket, "send_text", None)
                if callable(send_text):
                    result = send_text(json.dumps(payload, ensure_ascii=False))
                    if asyncio.iscoroutine(result):
                        await result
                else:
                    raise RuntimeError(
                        "websocket has no send_json/send_text method"
                    )
            self.status.last_unavailable_pushed_at = time.time()
        except Exception as e:  # noqa: BLE001
            logger.error(
                "HIS degraded push failed: error_code=%s, reason=%s, detail=%s",
                "HIS_WS_PUSH_FAILED",
                reason or self.status.degrade_reason,
                f"{type(e).__name__}: {e}",
            )

    async def push_recovered_to_websocket(
        self, websocket: WebSocketLike
    ) -> None:
        """向浏览器 WebSocket 推一条恢复事件，UI 收起灰条。"""
        payload = {
            "type": "his_recovered",
            "last_recovered_at": self.status.last_recovered_at,
            "recovered_after_failures": self.status.recovered_after_failures,
        }
        try:
            send = getattr(websocket, "send_json", None)
            if callable(send):
                result = send(payload)
                if asyncio.iscoroutine(result):
                    await result
            else:
                send_text = getattr(websocket, "send_text", None)
                if callable(send_text):
                    result = send_text(json.dumps(payload, ensure_ascii=False))
                    if asyncio.iscoroutine(result):
                        await result
        except Exception as e:  # noqa: BLE001
            logger.error(
                "HIS recovered push failed: error_code=%s, detail=%s",
                "HIS_WS_PUSH_FAILED",
                f"{type(e).__name__}: {e}",
            )

    # ------------------------------------------------------------------ 周期重连

    async def start_periodic_reconnect(
        self,
        on_recovered: Optional[OnRecoveredType] = None,
    ) -> asyncio.Task[None]:
        """起 30s 周期重连后台任务。

        - 每次跑 ``classify_and_probe``：成功 → 触发 ``on_recovered`` + 推 ws
        - 失败 → 累计 ``consecutive_failures``，下个 interval 再来
        - **不抛异常**（用 ``except Exception`` 兜底）
        - 停用 ``stop()`` / ``stop_event``：下次 wait_for 立即跳出
        """
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return self._reconnect_task
        self._stop_event = asyncio.Event()

        async def _loop() -> None:
            assert self._stop_event is not None
            while not self._stop_event.is_set():
                # 1) 试连
                try:
                    ok, reason, message = self.classify_and_probe()
                except Exception as e:  # noqa: BLE001
                    logger.error(
                        "HIS periodic reconnect crashed: %s", e
                    )
                    ok, reason, message = False, REASON_JDBC_UNREACHABLE, str(e)
                # 2) 若刚恢复，触发 on_recovered + 推 ws
                if ok and self.status.last_recovered_at is not None:
                    self.status.recovered_after_failures = (
                        self.status.consecutive_failures
                    )
                    self.status.consecutive_failures = 0
                    if on_recovered is not None:
                        try:
                            await on_recovered(self.status)
                        except Exception as e:  # noqa: BLE001
                            logger.error(
                                "HIS on_recovered callback raised: %s", e
                            )
                # 3) 等待下一次（被 stop 可立即跳出）
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._interval_seconds,
                    )
                except asyncio.TimeoutError:
                    continue
                else:
                    return

        self._reconnect_task = asyncio.create_task(
            _loop(), name="his-degrade-reconnect"
        )
        logger.info(
            "HIS periodic reconnect started: interval=%.2fs",
            self._interval_seconds,
        )
        return self._reconnect_task

    async def stop(self) -> None:
        """停周期重连 task。"""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._reconnect_task is not None:
            try:
                await asyncio.wait_for(self._reconnect_task, timeout=5.0)
            except asyncio.TimeoutError:
                self._reconnect_task.cancel()
                try:
                    await self._reconnect_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            self._reconnect_task = None
        self._stop_event = None
        logger.info("HIS periodic reconnect stopped")

    # ------------------------------------------------------------------ 便捷工厂

    @classmethod
    def from_his_client(
        cls,
        client: HISViewClient,
        *,
        interval_seconds: float = DEFAULT_RECONNECT_INTERVAL_SECONDS,
        probe: Optional[ProbeCallable] = None,
    ) -> "HISDegradeManager":
        """从现有 ``HISViewClient`` 包装出 ``HISDegradeManager``。"""
        return cls(
            client=client,
            interval_seconds=interval_seconds,
            probe=probe,
        )


__all__ = [
    "HISDegradeManager",
    "HISDegradeStatus",
    "classify_connect_error",
    "try_connect_with_classification",
    "push_unavailable_to_websocket",
    "REASON_JDBC_UNREACHABLE",
    "REASON_VIEW_MISSING",
    "REASON_AUTH_FAILED",
    "ERROR_JDBC_UNREACHABLE",
    "ERROR_VIEW_MISSING",
    "ERROR_HIS_RECOVERED",
    "GRAY_BAR_COLOR",
    "DEFAULT_RECONNECT_INTERVAL_SECONDS",
]
