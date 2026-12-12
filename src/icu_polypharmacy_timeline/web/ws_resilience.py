"""WebSocket 断线重连 + 心跳（服务端侧广播与 ping 守护）。

设计目标
--------

- 每条 ``/ws/timeline/{patient_id}`` 接入时，登记到 ``active_ws_clients`` 字典，
  按 patient_id 维集合；
- 服务端后台 ``ping_loop`` 每 30s 向所有活跃连接发 ping 帧；
- 客户端超过 60s 未回 pong 视为断线（防半开连接），由服务端主动 close 并清出集合；
- 新事件触达时（如 5 态统计变化、新 merged_event 入库），调用
  ``broadcast_to_patient(patient_id, event)`` 向该 patient 所有连接广播；
- ``active_ws_clients`` 是模块级单例，测试可调用 ``_reset_for_tests()`` 清空。

为什么放在独立模块
------------------

``server.py`` 已有 poll-based WS stream；本模块提供
**事件驱动的广播 + 健康检查**，二者互补。本模块不取代既有轮询，
而是在不重启进程的前提下提供：
1) 主动 ping 探测（每 30s）；
2) 半开连接清理（60s pong 超时）；
3) 显式 ``broadcast_to_patient`` 入口，方便后续 confirm/fail 写回时即时通知。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import WebSocket

from icu_polypharmacy_timeline.log import get_logger

logger = get_logger("icu.ws_resilience")

# ---------------------------------------------------------------------------
# 常量（可由 cfg 覆盖；本模块保持显式常量便于测试 monkeypatch）
# ---------------------------------------------------------------------------

DEFAULT_PING_INTERVAL_SEC: float = 30.0
DEFAULT_PONG_TIMEOUT_SEC: float = 60.0


@dataclass(eq=False)
class _ConnHealth:
    """单条连接的健康元数据。

    ``eq=False`` 关闭 dataclass 自动生成的 ``__eq__``，使实例保持 id-based
    哈希（id 不同即不同对象），从而能放进 ``set``。
    """

    ws: WebSocket
    patient_id: str
    last_pong_at: float = field(default_factory=time.time)
    last_ping_at: float = field(default_factory=lambda: 0.0)

    def __hash__(self) -> int:  # dataclass(eq=False) 仍要求显式 __hash__
        return id(self)


# ---------------------------------------------------------------------------
# 模块级单例：active_ws_clients[patient_id] -> set[_ConnHealth]
# ---------------------------------------------------------------------------

active_ws_clients: dict[str, set[_ConnHealth]] = {}


def register_connection(ws: WebSocket, patient_id: str) -> _ConnHealth:
    """接入 WS 时登记到 ``active_ws_clients``。返回 ``_ConnHealth`` 句柄。"""
    conn = _ConnHealth(ws=ws, patient_id=patient_id)
    active_ws_clients.setdefault(patient_id, set()).add(conn)
    logger.info("ws registered patient_id=%s total=%d",
                patient_id, len(active_ws_clients[patient_id]))
    return conn


def unregister_connection(conn: _ConnHealth) -> None:
    """从 ``active_ws_clients`` 移除一条连接。幂等。"""
    bucket = active_ws_clients.get(conn.patient_id)
    if not bucket:
        return
    bucket.discard(conn)
    if not bucket:
        active_ws_clients.pop(conn.patient_id, None)
    logger.info("ws unregistered patient_id=%s remaining=%d",
                conn.patient_id, len(bucket) if bucket else 0)


def get_active_count(patient_id: Optional[str] = None) -> int:
    """查询当前活跃连接数（按 patient 维度或全量）。"""
    if patient_id is None:
        return sum(len(s) for s in active_ws_clients.values())
    return len(active_ws_clients.get(patient_id, set()))


async def broadcast_to_patient(patient_id: str, event: dict[str, Any]) -> int:
    """向指定 patient_id 的所有连接广播一条 JSON 事件。

    返回成功投递的连接数（断线或写入失败的不计入）。
    """
    bucket = list(active_ws_clients.get(patient_id, set()))
    if not bucket:
        return 0
    sent = 0
    for conn in bucket:
        try:
            await conn.ws.send_json(event)
            sent += 1
        except Exception as exc:  # 连接已死/半开
            logger.warning(
                "ws broadcast failed patient_id=%s err=%s; dropping",
                conn.patient_id, exc,
            )
            unregister_connection(conn)
            try:
                await conn.ws.close()
            except Exception:
                pass
    return sent


async def broadcast_all(event: dict[str, Any]) -> int:
    """向所有 patient_id 广播。"""
    total = 0
    for pid in list(active_ws_clients.keys()):
        total += await broadcast_to_patient(pid, event)
    return total


# ---------------------------------------------------------------------------
# 心跳：30s 一次 ping + 60s pong 超时清理
# ---------------------------------------------------------------------------


async def _send_ping(conn: _ConnHealth) -> bool:
    """给一条连接发 ping 帧。失败返回 False。"""
    try:
        # FastAPI / Starlette 的 WebSocket 收到 send 字节 ``b""`` 时，
        # 协议层会把它序列化为 ping 帧（WS Ping frame, opcode 0x9）。
        await conn.ws.send_bytes(b"")
        conn.last_ping_at = time.time()
        return True
    except Exception as exc:
        logger.info("ws ping failed patient_id=%s err=%s",
                    conn.patient_id, exc)
        return False


async def ping_loop(
    *,
    interval: float = DEFAULT_PING_INTERVAL_SEC,
    pong_timeout: float = DEFAULT_PONG_TIMEOUT_SEC,
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    """后台心跳：每 ``interval`` 秒 ping 所有连接；超过 ``pong_timeout`` 未 pong 即清理。

    ``stop_event`` 仅测试用：设置后立即退出循环。
    """
    stop_event = stop_event or asyncio.Event()
    while not stop_event.is_set():
        # snapshot 当前所有连接（避免遍历时修改集合）
        all_conns: list[_ConnHealth] = []
        for bucket in list(active_ws_clients.values()):
            all_conns.extend(bucket)

        now = time.time()
        for conn in all_conns:
            idle = now - conn.last_pong_at
            if idle > pong_timeout:
                logger.info(
                    "ws pong-timeout patient_id=%s idle=%.1fs; closing",
                    conn.patient_id, idle,
                )
                unregister_connection(conn)
                try:
                    await conn.ws.close()
                except Exception:
                    pass
                continue
            ok = await _send_ping(conn)
            if not ok:
                unregister_connection(conn)
                try:
                    await conn.ws.close()
                except Exception:
                    pass

        # 等下一轮（sleep 可被 stop 唤醒）
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


# ---------------------------------------------------------------------------
# 客户端的「pong 回包」钩子
# ---------------------------------------------------------------------------


def note_pong(conn: _ConnHealth) -> None:
    """客户端每收到一次 pong 帧（业务层回包或协议层 keep-alive）时调用，更新时间戳。"""
    conn.last_pong_at = time.time()


# ---------------------------------------------------------------------------
# 测试钩子
# ---------------------------------------------------------------------------


def _reset_for_tests() -> None:
    """清空所有连接状态。测试间必须调一次，避免串扰。"""
    active_ws_clients.clear()


__all__ = [
    "DEFAULT_PING_INTERVAL_SEC",
    "DEFAULT_PONG_TIMEOUT_SEC",
    "active_ws_clients",
    "register_connection",
    "unregister_connection",
    "get_active_count",
    "broadcast_to_patient",
    "broadcast_all",
    "ping_loop",
    "note_pong",
    "_reset_for_tests",
]
