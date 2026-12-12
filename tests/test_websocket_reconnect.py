"""WebSocket 断线重连 + 心跳 单测（Task 24）。

覆盖：

- ``test_client_disconnect_triggers_reconnect``
    前端 app.js：onclose → scheduleReconnect；schedule 必须含 1s/2s/4s/8s/30s
    退避；onerror 日志含 reconnect_attempt 字段。
- ``test_server_ping_every_30s``
    服务端 ping_loop：每 30s 向活跃连接 send_bytes(b"") 一次。
- ``test_pong_timeout_cleans_connection``
    服务端：连接 last_pong_at 距今 > 60s 时被清理 + close。
- ``test_broadcast_reaches_active_clients``
    服务端：broadcast_to_patient(patient_id, event) 命中该 patient
    所有连接；非该 patient 的连接不应收到。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest

# 让 src/ 可导入
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src"))

# 测试 DB 与静态目录
_TMP_DB = tempfile.NamedTemporaryFile(
    suffix=".db", delete=False, prefix="icu_ws_recon_"
)
_TMP_DB.close()
os.environ["DB_PATH"] = _TMP_DB.name
os.environ.setdefault(
    "WEB_STATIC_DIR", "src/icu_polypharmacy_timeline/web/static"
)

from icu_polypharmacy_timeline.web import ws_resilience  # noqa: E402
from icu_polypharmacy_timeline.web.ws_resilience import (  # noqa: E402
    DEFAULT_PING_INTERVAL_SEC,
    DEFAULT_PONG_TIMEOUT_SEC,
    _ConnHealth,
    _reset_for_tests,
    active_ws_clients,
    broadcast_to_patient,
    note_pong,
    ping_loop,
    register_connection,
    unregister_connection,
)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_conns() -> None:
    """每个测试前清空单例。"""
    _reset_for_tests()
    yield
    _reset_for_tests()


def _make_mock_ws() -> MagicMock:
    ws = MagicMock()
    ws.send_bytes = AsyncMock()
    ws.send_json = AsyncMock()
    ws.close = AsyncMock()
    return ws


# ---------------------------------------------------------------------------
# 服务端：ping_loop + pong timeout + broadcast
# ---------------------------------------------------------------------------


def _run(coro):  # 短协程 helper
    return asyncio.get_event_loop().run_until_complete(coro) if False else \
        asyncio.new_event_loop().run_until_complete(coro)


def _run_in(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_server_ping_every_30s() -> None:
    """30s ping 间隔：用 stop_event 让 ping_loop 跑 2 轮就退出。"""
    ws1 = _make_mock_ws()
    ws2 = _make_mock_ws()
    c1 = register_connection(ws1, "ICU-001")
    c2 = register_connection(ws2, "ICU-002")

    stop = asyncio.Event()
    # 把「interval」缩到 0.01s，便于测试；pong timeout 也同步缩小
    async def runner() -> None:
        task = asyncio.create_task(
            ping_loop(
                interval=0.01,
                pong_timeout=DEFAULT_PONG_TIMEOUT_SEC,
                stop_event=stop,
            )
        )
        # 让 ping_loop 跑一会儿：3 * 0.01s 足够
        await asyncio.sleep(0.05)
        stop.set()
        await task

    _run_in(runner())

    # 两条连接都应被 ping 过（send_bytes(b"")）
    assert ws1.send_bytes.await_count >= 1, "ws1 应被 ping"
    assert ws2.send_bytes.await_count >= 1, "ws2 应被 ping"
    # 最近一次 ping 的参数一定是 b""（FastAPI 把空字节当 ping 帧）
    last_call_ws1 = ws1.send_bytes.await_args_list[-1]
    assert last_call_ws1.args[0] == b"", "ping 帧应为空字节"
    # last_ping_at 已被更新
    assert c1.last_ping_at > 0
    assert c2.last_ping_at > 0


def test_pong_timeout_cleans_connection() -> None:
    """客户端 60s 未回 pong → 连接被清出 + close。"""
    ws = _make_mock_ws()
    conn = register_connection(ws, "ICU-001")
    # 模拟：刚刚注册完，pumped 一次 pong；然后把 last_pong_at 拨回 70s 前
    conn.last_pong_at = __import__("time").time() - 70

    # 用极短 interval 跑一轮
    stop = asyncio.Event()
    async def runner() -> None:
        task = asyncio.create_task(
            ping_loop(interval=0.01, pong_timeout=60.0, stop_event=stop)
        )
        await asyncio.sleep(0.05)
        stop.set()
        await task

    _run_in(runner())

    # 连接应被清理
    assert "ICU-001" not in active_ws_clients, "超时连接应被清出"
    # close 应被调用
    assert ws.close.await_count >= 1, "超时连接应被 close"


def test_broadcast_reaches_active_clients() -> None:
    """broadcast_to_patient 只向指定 patient_id 的连接广播。"""
    ws_a1 = _make_mock_ws()
    ws_a2 = _make_mock_ws()
    ws_b1 = _make_mock_ws()
    register_connection(ws_a1, "ICU-001")
    register_connection(ws_a2, "ICU-001")
    register_connection(ws_b1, "ICU-002")

    event = {"type": "stats", "stats": {"MERGED": 1}}
    sent = _run_in(broadcast_to_patient("ICU-001", event))

    assert sent == 2, "ICU-001 应有 2 条连接收到"
    # ICU-001 两条都被投递
    assert ws_a1.send_json.await_count == 1
    assert ws_a2.send_json.await_count == 1
    # ICU-002 不应被影响
    assert ws_b1.send_json.await_count == 0


def test_broadcast_skips_dead_connection() -> None:
    """send_json 抛异常的连接应被移除 + 关闭。"""
    ws_dead = _make_mock_ws()
    ws_dead.send_json = AsyncMock(side_effect=RuntimeError("already closed"))
    ws_live = _make_mock_ws()
    register_connection(ws_dead, "ICU-001")
    register_connection(ws_live, "ICU-001")

    sent = _run_in(
        broadcast_to_patient("ICU-001", {"type": "stats", "stats": {}})
    )

    assert sent == 1, "只有活连接计入"
    assert ws_dead.close.await_count >= 1, "死连接应被 close"
    # 死连接已被清出
    assert ws_dead not in active_ws_clients.get("ICU-001", set())


def test_note_pong_updates_timestamp() -> None:
    """note_pong 应把 last_pong_at 推到当下。"""
    ws = _make_mock_ws()
    conn = register_connection(ws, "ICU-001")
    conn.last_pong_at = 0.0
    note_pong(conn)
    assert conn.last_pong_at > 0


# ---------------------------------------------------------------------------
# 客户端：app.js 的退避表 + onclose 重连 + onerror 日志
# （浏览器侧逻辑用静态源码扫描验证，避免拉 jsdom）
# ---------------------------------------------------------------------------


def _read_app_js() -> str:
    p = _PROJECT_ROOT / "src" / "icu_polypharmacy_timeline" / "web" / "static" / "app.js"
    return p.read_text(encoding="utf-8")


def test_client_disconnect_triggers_reconnect() -> None:
    """onclose 调度 scheduleReconnect；schedule 含 1s/2s/4s/8s/最大 30s。

    通过源码扫描验证：
    - 存在 ``ws.onclose`` 回调内调 ``scheduleReconnect(patientId)``；
    - 存在 ``WS_RECONNECT_SCHEDULE`` 常量，且包含 1000/2000/4000/8000/30000ms；
    - onerror 日志含 ``reconnect_attempt`` 字段。
    """
    src = _read_app_js()

    # 1) onclose 内必须调 scheduleReconnect（多行容忍：.*? 跨行匹配）
    assert re.search(
        r"ws\.onclose\s*=\s*\(?ev\)?\s*=>\s*\{.*?scheduleReconnect\(",
        src, re.S,
    ), "onclose 必须调 scheduleReconnect(patientId)"

    # 2) 退避表必须含 1s/2s/4s/8s/30s
    m = re.search(
        r"WS_RECONNECT_SCHEDULE\s*=\s*\[([^\]]+)\]", src
    )
    assert m, "必须定义 WS_RECONNECT_SCHEDULE"
    schedule_str = m.group(1)
    for ms in (1000, 2000, 4000, 8000, 30000):
        assert str(ms) in schedule_str, f"退避表必须含 {ms}ms"

    # 3) scheduleReconnect 函数体里：必须按 schedule 索引 + setTimeout 重连
    m2 = re.search(
        r"function\s+scheduleReconnect\s*\([^)]*\)\s*\{(.*?)\n\}",
        src, re.S,
    )
    assert m2, "必须定义 scheduleReconnect 函数"
    body = m2.group(1)
    assert "setTimeout" in body, "scheduleReconnect 必须用 setTimeout"
    assert "WS_RECONNECT_SCHEDULE" in body, "scheduleReconnect 必须引用退避表"

    # 4) onerror 日志含 reconnect_attempt
    assert "reconnect_attempt" in src, "onerror 日志必须含 reconnect_attempt"
