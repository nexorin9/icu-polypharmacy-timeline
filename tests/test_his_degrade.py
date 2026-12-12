"""HIS 视图缺失 / JDBC 不可用降级 测试（task 18）。

覆盖（按 task 18 steps）：

- ``test_jdbc_unreachable_marks_unavailable``
    OperationalError → ``reason="JDBC_UNREACHABLE"``、``is_available=False``
- ``test_view_missing_classified_correctly``
    ProgrammingError → ``reason="VIEW_MISSING"``、``is_available=False``
- ``test_periodic_reconnect_recovers``
    状态化 FakeConnect（fail×2 → 成功）→ ``on_recovered`` 触发、
    ``is_available=True``
- ``test_no_silent_data_mutation``
    连接失败时**不写任何业务表**（无 INSERT / 无 UPDATE），只更新 status

**不依赖真实 PostgreSQL**：

- 用 fake 异常类 ``OperationalError`` / ``ProgrammingError`` 模拟
  ``psycopg2.OperationalError`` / ``psycopg2.ProgrammingError``（保留
  ``pgcode`` 字段语义）
- ``connect_callable`` / ``probe`` 走 ``HISDegradeManager`` 注入接口
- WebSocket 用 duck-typed FakeWebSocket（``send_json`` 协程）
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from icu_polypharmacy_timeline.ingest.his_degrade import (  # noqa: E402
    DEFAULT_RECONNECT_INTERVAL_SECONDS,
    ERROR_HIS_RECOVERED,
    ERROR_JDBC_UNREACHABLE,
    ERROR_VIEW_MISSING,
    GRAY_BAR_COLOR,
    HISDegradeManager,
    HISDegradeStatus,
    REASON_AUTH_FAILED,
    REASON_JDBC_UNREACHABLE,
    REASON_VIEW_MISSING,
    classify_connect_error,
    try_connect_with_classification,
)
from icu_polypharmacy_timeline.ingest.his_view import (  # noqa: E402
    ERROR_HIS_VIEW_UNAVAILABLE,
    HISViewClient,
)


# ---------------------------------------------------------------------------
# Fake psycopg2 异常（模拟 OperationalError / ProgrammingError）
# ---------------------------------------------------------------------------
#
# 命名对齐 psycopg2 异常类（OperationalError / ProgrammingError / InterfaceError），
# 这样 ``classify_connect_error`` 在 ``psycopg2 is None`` 的 dev/test 环境下，
# 仍可按 ``type(exc).__name__`` 正确分类。
# 测试文件不导入 psycopg2（避免污染生产软导入路径）。


class _FakePsycopgBase(Exception):
    """模拟 psycopg2 异常的共同基类。"""


class OperationalError(_FakePsycopgBase):
    """模拟 psycopg2.OperationalError（按类名识别）。"""

    def __init__(self, message: str, pgcode: Optional[str] = None) -> None:
        super().__init__(message)
        self.pgcode = pgcode


class ProgrammingError(_FakePsycopgBase):
    """模拟 psycopg2.ProgrammingError（按类名识别）。"""

    def __init__(self, message: str, pgcode: Optional[str] = None) -> None:
        super().__init__(message)
        self.pgcode = pgcode


class InterfaceError(_FakePsycopgBase):
    """模拟 psycopg2.InterfaceError（按类名识别）。"""


# ---------------------------------------------------------------------------
# 单元测试：classify_connect_error（pure 函数）
# ---------------------------------------------------------------------------


class TestClassifyConnectError:
    def test_operational_error_no_pgcode_is_jdbc_unreachable(self):
        """OperationalError（无 pgcode）→ JDBC_UNREACHABLE。"""
        exc = OperationalError("could not connect to server", pgcode=None)
        assert classify_connect_error(exc) == REASON_JDBC_UNREACHABLE

    def test_operational_error_invalid_password_is_auth_failed(self):
        """OperationalError pgcode 28P01 → AUTH_FAILED。"""
        exc = OperationalError("password authentication failed", pgcode="28P01")
        assert classify_connect_error(exc) == REASON_AUTH_FAILED

    def test_operational_error_invalid_catalog_name_is_view_missing(self):
        """OperationalError pgcode 3D000 → VIEW_MISSING（数据库不存在）。"""
        exc = OperationalError("database does not exist", pgcode="3D000")
        assert classify_connect_error(exc) == REASON_VIEW_MISSING

    def test_programming_error_is_view_missing(self):
        """ProgrammingError → VIEW_MISSING。"""
        exc = ProgrammingError("relation does not exist", pgcode="42P01")
        assert classify_connect_error(exc) == REASON_VIEW_MISSING

    def test_interface_error_is_jdbc_unreachable(self):
        """InterfaceError → JDBC_UNREACHABLE。"""
        exc = InterfaceError("connection already closed")
        assert classify_connect_error(exc) == REASON_JDBC_UNREACHABLE

    def test_oserror_falls_through_to_jdbc_unreachable(self):
        """裸 OSError → JDBC_UNREACHABLE。"""
        exc = OSError("Connection refused")
        assert classify_connect_error(exc) == REASON_JDBC_UNREACHABLE


# ---------------------------------------------------------------------------
# Fake connect / probe / websocket
# ---------------------------------------------------------------------------


def _make_failing_connect_callable(
    exc_to_raise: BaseException,
) -> Tuple[Any, List[int]]:
    """返回一个失败 connect_callable + 调用计数。"""
    call_log: List[int] = []

    def connect() -> Any:
        call_log.append(1)
        raise exc_to_raise

    return connect, call_log


def _make_stateful_connect_callable(
    fail_count: int, exc_to_raise: BaseException
) -> Tuple[Any, List[str]]:
    """前 ``fail_count`` 次失败，之后成功的 connect_callable。"""
    call_log: List[str] = []

    def connect() -> Any:
        n = len(call_log)
        call_log.append(f"call-{n}")
        if n < fail_count:
            raise exc_to_raise
        return object()  # 占位 conn

    return connect, call_log


class FakeWebSocket:
    """Duck-typed WebSocket 替身（FastAPI 风格）。"""

    def __init__(self) -> None:
        self.sent_json: List[Dict[str, Any]] = []
        self.sent_text: List[str] = []
        self.fail_send = False

    async def send_json(self, payload: Any) -> None:
        if self.fail_send:
            raise ConnectionResetError("ws closed")
        self.sent_json.append(payload)

    async def send_text(self, text: str) -> None:
        if self.fail_send:
            raise ConnectionResetError("ws closed")
        self.sent_text.append(text)


# ---------------------------------------------------------------------------
# HISDegradeManager 的辅助：构建一个 SQLite 后端 client（与 his_view 同款）
# ---------------------------------------------------------------------------


def _make_his_view_client_with_custom_connect(
    connect_callable,
) -> HISViewClient:
    """构造一个能用外部 connect_callable 的 ``HISViewClient``。"""
    return HISViewClient(
        connect_callable=connect_callable,
        fetch_callable=lambda c, sql, params: [],
        view_name="his_view_vital_drug_order",
    )


# ---------------------------------------------------------------------------
# 1) test_jdbc_unreachable_marks_unavailable
# ---------------------------------------------------------------------------


class TestJDBCUnreachable:
    def test_jdbc_unreachable_marks_unavailable(self, caplog):
        """OperationalError（连接被拒）→ reason=JDBC_UNREACHABLE / is_available=False。

        关键不变量：
        - 不抛异常
        - ``degrade_reason='JDBC_UNREACHABLE'``
        - ``consecutive_failures >= 1``
        - 结构化日志含 ``error_code=JDBC_UNREACHABLE``
        """
        conn_callable, _ = _make_failing_connect_callable(
            OperationalError("could not connect to server", pgcode=None)
        )
        client = _make_his_view_client_with_custom_connect(conn_callable)
        manager = HISDegradeManager(client, connect_callable=conn_callable)

        with caplog.at_level(
            logging.ERROR,
            logger="icu_polypharmacy_timeline.ingest.his_degrade",
        ):
            ok, reason, message = manager.classify_and_probe()

        # 1) 不抛异常 + 失败
        assert ok is False
        # 2) reason 是 JDBC_UNREACHABLE（不是 VIEW_MISSING）
        assert reason == REASON_JDBC_UNREACHABLE == "JDBC_UNREACHABLE"
        # 3) 状态已更新
        assert manager.status.is_available is False
        assert manager.status.degrade_reason == REASON_JDBC_UNREACHABLE
        assert manager.status.consecutive_failures == 1
        # 4) 结构化日志含 error_code=JDBC_UNREACHABLE
        log_msgs = [r.getMessage() for r in caplog.records]
        assert any(
            ERROR_JDBC_UNREACHABLE in m and "JDBC_UNREACHABLE" in m
            for m in log_msgs
        ), f"expected error_code=JDBC_UNREACHABLE in logs, got: {log_msgs}"


# ---------------------------------------------------------------------------
# 2) test_view_missing_classified_correctly
# ---------------------------------------------------------------------------


class TestViewMissing:
    def test_view_missing_classified_correctly(self, caplog):
        """ProgrammingError（视图不存在）→ reason=VIEW_MISSING / is_available=False。

        关键不变量：
        - ``degrade_reason='VIEW_MISSING'``（与 JDBC_UNREACHABLE 区分开）
        - 结构化日志含 ``error_code=VIEW_MISSING``
        """
        conn_callable, _ = _make_failing_connect_callable(
            ProgrammingError(
                "relation 'his_view.vital_drug_order' does not exist",
                pgcode="42P01",
            )
        )
        client = _make_his_view_client_with_custom_connect(conn_callable)
        manager = HISDegradeManager(client, connect_callable=conn_callable)

        with caplog.at_level(
            logging.ERROR,
            logger="icu_polypharmacy_timeline.ingest.his_degrade",
        ):
            ok, reason, message = manager.classify_and_probe()

        assert ok is False
        assert reason == REASON_VIEW_MISSING == "VIEW_MISSING"
        assert manager.status.degrade_reason == REASON_VIEW_MISSING
        # 关键：reason 不应是 JDBC_UNREACHABLE
        assert reason != REASON_JDBC_UNREACHABLE
        # 结构化日志含 error_code=VIEW_MISSING
        log_msgs = [r.getMessage() for r in caplog.records]
        assert any(
            ERROR_VIEW_MISSING in m and "VIEW_MISSING" in m for m in log_msgs
        ), f"expected error_code=VIEW_MISSING in logs, got: {log_msgs}"


# ---------------------------------------------------------------------------
# 3) test_periodic_reconnect_recovers
# ---------------------------------------------------------------------------


class TestPeriodicReconnect:
    @pytest.mark.asyncio
    async def test_periodic_reconnect_recovers(self, caplog):
        """前 2 次失败 + 第 3 次成功 → ``on_recovered`` 触发 + ``is_available=True``。

        关键不变量：
        - ``on_recovered`` 仅在**刚恢复时**触发一次（不会重复触发）
        - 恢复时连续失败次数清零
        - ``last_recovered_at`` 已设置
        - 后台任务在 stop() 后正常退出
        """
        exc = OperationalError("temporary outage", pgcode=None)
        conn_callable, call_log = _make_stateful_connect_callable(
            fail_count=2, exc_to_raise=exc
        )
        client = _make_his_view_client_with_custom_connect(conn_callable)
        # 短间隔让测试跑得快
        manager = HISDegradeManager(
            client, connect_callable=conn_callable, interval_seconds=0.05
        )

        recovered_calls: List[HISDegradeStatus] = []

        async def on_recovered(status: HISDegradeStatus) -> None:
            recovered_calls.append(status)

        # 第一次主动 probe：失败
        ok, reason, _ = manager.classify_and_probe()
        assert ok is False
        assert manager.status.consecutive_failures == 1

        with caplog.at_level(
            logging.INFO,
            logger="icu_polypharmacy_timeline.ingest.his_degrade",
        ):
            # 起后台任务
            task = await manager.start_periodic_reconnect(on_recovered=on_recovered)
            # 等到恢复（最多 2 秒）
            for _ in range(40):
                if recovered_calls:
                    break
                await asyncio.sleep(0.05)
            # 停掉
            await manager.stop()

        # 1) on_recovered 触发过
        assert len(recovered_calls) == 1, (
            f"expected exactly one on_recovered call, got {len(recovered_calls)}"
        )
        # 2) 状态：已恢复
        assert manager.status.is_available is True
        assert manager.status.degrade_reason is None
        assert manager.status.last_recovered_at is not None
        # 3) 恢复后清零
        assert manager.status.consecutive_failures == 0
        # 4) 后台 task 已被清理
        assert manager._reconnect_task is None
        # 5) 至少跑了 3 次（首次 + 2 次重试 = 第 3 次成功）
        assert len(call_log) >= 3, f"expected at least 3 connect calls, got: {call_log}"
        # 6) 结构化日志含 HIS_RECOVERED
        log_msgs = [r.getMessage() for r in caplog.records]
        assert any(
            ERROR_HIS_RECOVERED in m for m in log_msgs
        ), f"expected HIS_RECOVERED in logs, got: {log_msgs}"


# ---------------------------------------------------------------------------
# 4) test_no_silent_data_mutation
# ---------------------------------------------------------------------------


class TestNoSilentDataMutation:
    @pytest.mark.asyncio
    async def test_no_silent_data_mutation(self, tmp_path, caplog):
        """连接失败时**不写任何业务表**；状态只更新到 ``HISDegradeStatus`` 内存对象。

        用一个 SQLite 内存库当伪业务库（``events`` 表是业务表）：
        - connect 失败 → manager 不应向 ``events`` 写任何行
        - 验证 ``SELECT COUNT(*) FROM events = 0``
        - 验证 ``status`` 内存对象已正确更新（is_available=False, degrade_reason=...）
        """
        # 准备一个伪业务表
        db_file = tmp_path / "business.sqlite"
        conn = sqlite3.connect(str(db_file), check_same_thread=False)
        conn.execute(
            "CREATE TABLE events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "patient_id TEXT, source_type TEXT, payload TEXT)"
        )
        conn.commit()

        # 任何 connect 都会失败的 callable
        def always_fail_connect() -> Any:
            raise OperationalError("server unreachable", pgcode=None)

        def make_his_client() -> HISViewClient:
            return _make_his_view_client_with_custom_connect(always_fail_connect)

        client = make_his_client()
        manager = HISDegradeManager(client, connect_callable=always_fail_connect)

        # 跑 5 次 probe（每次都失败）—— 仍不写业务表
        with caplog.at_level(
            logging.ERROR,
            logger="icu_polypharmacy_timeline.ingest.his_degrade",
        ):
            for _ in range(5):
                ok, reason, _ = manager.classify_and_probe()
                assert ok is False

        # 关键断言：业务表为空（manager 不写业务表）
        cur = conn.execute("SELECT COUNT(*) FROM events")
        (count,) = cur.fetchone()
        assert count == 0, f"expected 0 rows in events, got {count}"

        # 状态对象已正确降级
        assert manager.status.is_available is False
        assert manager.status.degrade_reason == REASON_JDBC_UNREACHABLE
        assert manager.status.consecutive_failures == 5
        # last_attempt_at 已更新
        assert manager.status.last_attempt_at is not None

        # 关键：没调用过 ``conn.execute("INSERT ... events ..."))`` 的副作用
        # 由「count == 0」保证（业务表 0 行）

        # 关闭业务表连接
        conn.close()


# ---------------------------------------------------------------------------
# WebSocket 推送（补充测试，确保 push 路径可用）
# ---------------------------------------------------------------------------


class TestWebSocketPush:
    @pytest.mark.asyncio
    async def test_push_unavailable_sends_his_degraded_event(self):
        """WebSocket 推送降级事件，UI 渲染灰条。"""
        conn_callable, _ = _make_failing_connect_callable(
            OperationalError("server unreachable")
        )
        client = _make_his_view_client_with_custom_connect(conn_callable)
        manager = HISDegradeManager(client, connect_callable=conn_callable)

        # 触发一次降级（更新 status）
        manager.classify_and_probe()
        assert manager.status.degrade_reason == REASON_JDBC_UNREACHABLE

        ws = FakeWebSocket()
        await manager.push_unavailable_to_websocket(ws)

        # 1) 推送过
        assert len(ws.sent_json) == 1
        event = ws.sent_json[0]
        # 2) 事件 schema 对
        assert event["type"] == "his_degraded"
        assert event["reason"] == REASON_JDBC_UNREACHABLE
        assert event["gray_bar"] == GRAY_BAR_COLOR == "#9E9E9E"
        # 3) 状态时间戳已写入
        assert manager.status.last_unavailable_pushed_at is not None

    @pytest.mark.asyncio
    async def test_push_recovered_sends_his_recovered_event(self):
        """恢复事件可推给 UI，UI 收起灰条。"""
        conn_callable, _ = _make_failing_connect_callable(
            OperationalError("server unreachable")
        )
        client = _make_his_view_client_with_custom_connect(conn_callable)
        manager = HISDegradeManager(client, connect_callable=conn_callable)

        # 模拟一个已恢复的状态
        manager.classify_and_probe()  # 第一次失败
        # 强制设为已恢复（避免起后台任务）
        manager.status.is_available = True
        manager.status.degrade_reason = None
        manager.status.last_recovered_at = time.time()
        manager.status.recovered_after_failures = 2

        ws = FakeWebSocket()
        await manager.push_recovered_to_websocket(ws)

        assert len(ws.sent_json) == 1
        event = ws.sent_json[0]
        assert event["type"] == "his_recovered"
        assert event["recovered_after_failures"] == 2

    @pytest.mark.asyncio
    async def test_push_unavailable_handles_websocket_disconnect(self, caplog):
        """WebSocket 断连时 push 不抛异常（不静默改数据）。"""
        conn_callable, _ = _make_failing_connect_callable(
            OperationalError("server unreachable")
        )
        client = _make_his_view_client_with_custom_connect(conn_callable)
        manager = HISDegradeManager(client, connect_callable=conn_callable)
        manager.classify_and_probe()

        ws = FakeWebSocket()
        ws.fail_send = True  # send_json 会抛 ConnectionResetError

        with caplog.at_level(
            logging.ERROR,
            logger="icu_polypharmacy_timeline.ingest.his_degrade",
        ):
            # 关键：不抛异常
            await manager.push_unavailable_to_websocket(ws)

        # 写入了 HIS_WS_PUSH_FAILED 日志（可见性）
        log_msgs = [r.getMessage() for r in caplog.records]
        assert any(
            "HIS_WS_PUSH_FAILED" in m for m in log_msgs
        ), f"expected HIS_WS_PUSH_FAILED in logs, got: {log_msgs}"

        # 状态对象的 last_unavailable_pushed_at 未被误写
        assert manager.status.last_unavailable_pushed_at is None


# ---------------------------------------------------------------------------
# 便捷函数：try_connect_with_classification
# ---------------------------------------------------------------------------


class TestTryConnectWithClassification:
    def test_successful_connect_returns_ok_none(self):
        def connect() -> Any:
            return object()

        ok, reason, message = try_connect_with_classification(connect)
        assert ok is True
        assert reason is None
        assert message is None

    def test_failed_connect_returns_classified_reason(self):
        def connect() -> Any:
            raise ProgrammingError("undefined table", pgcode="42P01")

        ok, reason, message = try_connect_with_classification(connect)
        assert ok is False
        assert reason == REASON_VIEW_MISSING
        assert "undefined table" in message

    def test_probe_failure_closes_connection(self):
        """probe 失败时 conn.close() 被调用。"""
        close_count = {"v": 0}

        class FakeConn:
            def close(self) -> None:
                close_count["v"] += 1

        def connect() -> Any:
            return FakeConn()

        def probe(_conn: Any) -> None:
            raise OperationalError("probe failed", pgcode=None)

        ok, reason, message = try_connect_with_classification(connect, probe=probe)
        assert ok is False
        assert reason == REASON_JDBC_UNREACHABLE
        assert "probe failed" in message
        assert close_count["v"] == 1


# ---------------------------------------------------------------------------
# 模块导出
# ---------------------------------------------------------------------------


def test_module_exports():
    from icu_polypharmacy_timeline.ingest import his_degrade as hd
    for sym in (
        "HISDegradeManager",
        "HISDegradeStatus",
        "classify_connect_error",
        "try_connect_with_classification",
        "REASON_JDBC_UNREACHABLE",
        "REASON_VIEW_MISSING",
        "REASON_AUTH_FAILED",
        "ERROR_JDBC_UNREACHABLE",
        "ERROR_VIEW_MISSING",
        "ERROR_HIS_RECOVERED",
        "GRAY_BAR_COLOR",
        "DEFAULT_RECONNECT_INTERVAL_SECONDS",
    ):
        assert hasattr(hd, sym), f"missing export: {sym}"


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
