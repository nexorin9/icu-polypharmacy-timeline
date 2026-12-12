"""HIS 视图只读直连测试 —— 用 SQLite 内存库模拟 ``his_view.vital_drug_order``。

本测试**不依赖真实 PostgreSQL**：

- ``_connect_callable`` 返回一个 SQLite 内存库的 ``Connection``；
- ``_fetch_callable`` 用 ``Connection.execute`` 跑 SQL，把 ``sqlite3.Row`` 转
  成 ``dict``（与 psycopg2 ``RealDictCursor`` 输出同构）；
- 表名 ``his_view_vital_drug_order``（用下划线替换点号，因为 SQLite 标识符
  不允许 ``.``）—— 客户端传 ``view_name='his_view_vital_drug_order'``，行为
  与生产一致。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

# 把 src/ 加进 sys.path（与 conftest.py 同套；这里冗余写一遍是为了让该文件
# 在 conftest 未加载时仍能直接 ``python tests/test_his_view.py`` 跑）
_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from icu_polypharmacy_timeline.ingest.his_view import (  # noqa: E402
    DEFAULT_HIS_VIEW,
    ERROR_HIS_VIEW_SCHEMA,
    ERROR_HIS_VIEW_UNAVAILABLE,
    HISViewClient,
    REQUIRED_VIEW_FIELDS,
    rows_to_events,
)


# ---------------------------------------------------------------------------
# 测试替身：用 SQLite 内存库模拟 his_view.vital_drug_order 视图
# ---------------------------------------------------------------------------


VIEW_TABLE_DDL = """
CREATE TABLE his_view_vital_drug_order (
    order_id        TEXT PRIMARY KEY,
    patient_id      TEXT NOT NULL,
    drug_code_atc   TEXT NOT NULL,
    drug_name       TEXT,
    dose_value      REAL,
    dose_unit       TEXT,
    route_code      TEXT,
    order_start_at  TEXT NOT NULL,
    order_end_at    TEXT,
    order_status    TEXT NOT NULL
)
"""


def _seed_rows(conn: sqlite3.Connection, rows: List[Dict[str, Any]]) -> None:
    """把测试数据塞进内存视图。"""
    conn.execute(VIEW_TABLE_DDL)
    cols = (
        "order_id", "patient_id", "drug_code_atc", "drug_name",
        "dose_value", "dose_unit", "route_code",
        "order_start_at", "order_end_at", "order_status",
    )
    conn.executemany(
        f"INSERT INTO his_view_vital_drug_order ({','.join(cols)}) "
        f"VALUES ({','.join('?' for _ in cols)})",
        [tuple(r.get(c) for c in cols) for r in rows],
    )
    conn.commit()


def _make_sqlite_client(
    seed_rows: List[Dict[str, Any]],
    *,
    view_name: str = "his_view_vital_drug_order",
    fail_connect: bool = False,
    fail_fetch: bool = False,
) -> HISViewClient:
    """构造一个用 SQLite 内存库作视图的 ``HISViewClient``。

    ``fail_connect=True`` 时让 connect 抛 ``RuntimeError``，模拟 JDBC 不可用。
    ``fail_fetch=True`` 时让 fetch 抛 ``RuntimeError``，模拟视图已建连但
    ``SELECT`` 失败（如视图被 drop / 权限被回收）。

    ``check_same_thread=False`` 让内存连接在轮询器（``run_in_executor``）的
    工作线程中也能用 —— 模拟生产 psycopg2（线程安全）的语义。
    """
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _seed_rows(conn, seed_rows)

    def _connect():
        if fail_connect:
            raise RuntimeError("simulated JDBC connection failure")
        return conn

    def _fetch(c, sql, params):
        if fail_fetch:
            raise RuntimeError("simulated SELECT failure")
        # view_name 在测试用下划线形式；select * from <view_name>
        cur = c.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    return HISViewClient(
        connect_callable=_connect,
        fetch_callable=_fetch,
        view_name=view_name,
    )


# ---------------------------------------------------------------------------
# 行 → 事件 dict 映射（纯函数）
# ---------------------------------------------------------------------------


class TestRowsToEvents:
    def test_rows_to_events_maps_required_fields(self):
        rows = [{
            "order_id": "O001",
            "patient_id": "P100",
            "drug_code_atc": "C01CA04",
            "drug_name": "Dopamine",
            "dose_value": 5.0,
            "dose_unit": "mcg/kg/min",
            "route_code": "IV",
            "order_start_at": "2026-10-16T08:00:00+00:00",
            "order_end_at": "2026-10-16T20:00:00+00:00",
            "order_status": "ACTIVE",
        }]
        events = rows_to_events(rows)
        assert len(events) == 1
        e = events[0]
        # source_type / message_type 固定
        assert e["source_type"] == "HIS"
        assert e["message_type"] == "vital_drug_order"
        # 主索引
        assert e["order_id"] == "O001"
        assert e["patient_id"] == "P100"
        assert e["control_id"] == "O001"
        # 药品主编码
        assert e["drug_code_atc"] == "C01CA04"
        assert e["drug_name"] == "Dopamine"
        # 剂量三件套
        assert e["dose_value"] == 5.0
        assert e["dose_unit"] == "mcg/kg/min"
        assert e["route_code"] == "IV"
        # 时间字段
        assert e["order_start_at"] == "2026-10-16T08:00:00+00:00"
        assert e["order_end_at"] == "2026-10-16T20:00:00+00:00"
        assert e["effective_at"] == "2026-10-16T08:00:00+00:00"
        # 状态
        assert e["order_status"] == "ACTIVE"
        # raw_payload 是行 JSON
        payload = json.loads(e["raw_payload"])
        assert payload["order_id"] == "O001"

    def test_rows_to_events_handles_string_dose(self):
        # 视图 dose_value 偶发返回字符串（驱动/视图层 DECIMAL→text 转换）
        rows = [{
            "order_id": "O002",
            "patient_id": "P100",
            "drug_code_atc": "N05AX08",
            "dose_value": " 2.5 ",
            "dose_unit": "mg",
            "route_code": "PO",
            "order_start_at": "2026-10-16T09:00:00+00:00",
            "order_end_at": None,
            "order_status": "ACTIVE",
        }]
        events = rows_to_events(rows)
        assert events[0]["dose_value"] == 2.5

    def test_rows_to_events_handles_bad_dose(self):
        rows = [{
            "order_id": "O003",
            "patient_id": "P100",
            "drug_code_atc": "X",
            "dose_value": "not-a-number",
            "dose_unit": "mg",
            "route_code": "PO",
            "order_start_at": "2026-10-16T09:00:00+00:00",
            "order_status": "ACTIVE",
        }]
        events = rows_to_events(rows)
        assert events[0]["dose_value"] is None

    def test_rows_to_events_handles_datetime_object(self):
        # psycopg2 在某些驱动下会返回 datetime；rows_to_events 必须能序列化
        dt = datetime(2026, 10, 16, 8, 0, tzinfo=timezone.utc)
        rows = [{
            "order_id": "O004",
            "patient_id": "P100",
            "drug_code_atc": "C01CA04",
            "dose_value": 3.0,
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": dt,
            "order_status": "ACTIVE",
        }]
        events = rows_to_events(rows)
        assert events[0]["effective_at"] == "2026-10-16T08:00:00+00:00"
        assert events[0]["order_start_at"] == "2026-10-16T08:00:00+00:00"

    def test_rows_to_events_empty_input(self):
        assert rows_to_events([]) == []
        assert rows_to_events(None) == []  # type: ignore[arg-type]

    def test_rows_to_events_skips_non_dict(self):
        # 防御：若 fetch 误返回混杂类型，不应崩
        assert rows_to_events(["oops", 42, None]) == []


# ---------------------------------------------------------------------------
# fetch_active_vital_orders：必填字段测试
# ---------------------------------------------------------------------------


class TestFetchActiveVitalOrders:
    def test_fetch_returns_required_fields(self):
        """拉到的行必须带全 ``REQUIRED_VIEW_FIELDS``，否则 schema 异常。"""
        seed = [{
            "order_id": "O100",
            "patient_id": "P200",
            "drug_code_atc": "J01CR02",
            "drug_name": "Meropenem",
            "dose_value": 1.0,
            "dose_unit": "g",
            "route_code": "IV",
            "order_start_at": "2026-10-16T10:00:00+00:00",
            "order_end_at": "2026-10-16T18:00:00+00:00",
            "order_status": "ACTIVE",
        }, {
            "order_id": "O101",
            "patient_id": "P200",
            "drug_code_atc": "B01AB05",
            "drug_name": "Heparin",
            "dose_value": 500.0,
            "dose_unit": "U/h",
            "route_code": "IV",
            "order_start_at": "2026-10-16T11:00:00+00:00",
            "order_end_at": None,
            "order_status": "ACTIVE",
        }]
        client = _make_sqlite_client(seed)
        client.connect()
        assert client.is_available() is True
        rows = client.fetch_active_vital_orders()
        # 全字段齐备
        for f in REQUIRED_VIEW_FIELDS:
            assert f in rows[0], f"missing field {f}"
        # 两条 ACTIVE 都拉出来
        assert len(rows) == 2
        assert {r["order_id"] for r in rows} == {"O100", "O101"}
        # 心跳已更新
        assert client.last_heartbeat_at is not None
        assert client.degrade_reason is None
        # last_row_count
        assert client.status.last_row_count == 2

    def test_fetch_filters_non_active_status(self):
        """视图侧 ACTIVE 过滤：``order_status != 'ACTIVE'`` 不应被返回。"""
        seed = [{
            "order_id": "O200",
            "patient_id": "P1",
            "drug_code_atc": "X",
            "drug_name": "x",
            "dose_value": 1.0,
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": "2026-10-16T08:00:00+00:00",
            "order_status": "ACTIVE",
        }, {
            "order_id": "O201",
            "patient_id": "P1",
            "drug_code_atc": "Y",
            "drug_name": "y",
            "dose_value": 2.0,
            "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": "2026-10-16T08:00:00+00:00",
            "order_status": "DISCONTINUED",
        }]
        client = _make_sqlite_client(seed)
        client.connect()
        rows = client.fetch_active_vital_orders()
        assert len(rows) == 1
        assert rows[0]["order_id"] == "O200"

    def test_fetch_empty_view_returns_empty_list(self):
        client = _make_sqlite_client([])
        client.connect()
        rows = client.fetch_active_vital_orders()
        assert rows == []
        # 空视图不应被误判为 schema 错误
        assert client.is_available() is True
        assert client.degrade_reason is None


# ---------------------------------------------------------------------------
# 失败降级：连接失败 / 拉取失败都不能崩
# ---------------------------------------------------------------------------


class TestConnectionFailure:
    def test_connection_failure_marks_unavailable_without_crash(self, caplog):
        """connect 失败 → ``is_available=False``、``degrade_reason="HIS_VIEW_UNAVAILABLE"``，
        不抛异常，写结构化日志。"""
        client = _make_sqlite_client([], fail_connect=True)
        with caplog.at_level(logging.ERROR, logger="icu_polypharmacy_timeline.ingest.his_view"):
            # 关键：不应抛异常
            client.connect()
        assert client.is_available() is False
        assert client.degrade_reason == ERROR_HIS_VIEW_UNAVAILABLE
        # 结构化日志
        log_msgs = [r.getMessage() for r in caplog.records]
        assert any("HIS_VIEW_UNAVAILABLE" in m for m in log_msgs), (
            f"expected structured log with error_code=HIS_VIEW_UNAVAILABLE, got: {log_msgs}"
        )

    def test_fetch_failure_marks_unavailable(self, caplog):
        """connect 时 SELECT 1 成功，但 ``fetch_active_vital_orders`` 失败 → 同样降级。

        用一个状态开关：``fail_fetch_after_select1=True`` 让首次 SELECT 1 通过、
        后续 fetch 抛异常。这样模拟「视图被 drop / 权限被回收」等场景。
        """
        # 状态化 fetch_callable：仅第一次 SELECT 1 放行；之后任何 SQL 都抛
        fail_state = {"v": True}
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(VIEW_TABLE_DDL)
        conn.execute("""
            INSERT INTO his_view_vital_drug_order
            (order_id, patient_id, drug_code_atc, drug_name, dose_value,
             dose_unit, route_code, order_start_at, order_end_at, order_status)
            VALUES ('O1', 'P1', 'X', 'x', 1.0, 'mg', 'IV',
                    '2026-10-16T08:00:00+00:00', NULL, 'ACTIVE')
        """)
        conn.commit()

        def _connect():
            return conn

        def _fetch(c, sql, params):
            if fail_state["v"] and "SELECT 1" not in sql.upper():
                raise RuntimeError("simulated mid-run SELECT failure")
            cur = c.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

        client = HISViewClient(
            connect_callable=_connect,
            fetch_callable=_fetch,
            view_name="his_view_vital_drug_order",
        )
        client.connect()
        # connect 时 SELECT 1 应放行 → available=True
        assert client.is_available() is True
        with caplog.at_level(logging.ERROR, logger="icu_polypharmacy_timeline.ingest.his_view"):
            rows = client.fetch_active_vital_orders()
        assert rows == []
        assert client.is_available() is False
        assert client.degrade_reason == ERROR_HIS_VIEW_UNAVAILABLE

    def test_schema_missing_fields_marks_schema_error(self, caplog):
        """视图结构缺字段 → 降级为 ``HIS_VIEW_SCHEMA``，不抛异常。"""
        # 注入一行缺 drug_code_atc 的视图
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE his_view_vital_drug_order (
                order_id TEXT, patient_id TEXT,
                dose_value REAL, dose_unit TEXT, route_code TEXT,
                order_start_at TEXT, order_end_at TEXT, order_status TEXT
            )
        """)
        conn.execute("""
            INSERT INTO his_view_vital_drug_order
            (order_id, patient_id, dose_value, dose_unit, route_code,
             order_start_at, order_end_at, order_status)
            VALUES ('O1', 'P1', 1.0, 'mg', 'IV',
                    '2026-10-16T08:00:00+00:00', NULL, 'ACTIVE')
        """)
        conn.commit()

        def _connect():
            return conn

        def _fetch(c, sql, params):
            cur = c.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

        client = HISViewClient(
            connect_callable=_connect,
            fetch_callable=_fetch,
            view_name="his_view_vital_drug_order",
        )
        client.connect()
        with caplog.at_level(logging.ERROR, logger="icu_polypharmacy_timeline.ingest.his_view"):
            rows = client.fetch_active_vital_orders()
        assert rows == []
        assert client.is_available() is False
        assert client.degrade_reason == ERROR_HIS_VIEW_SCHEMA
        log_msgs = [r.getMessage() for r in caplog.records]
        assert any("HIS_VIEW_SCHEMA" in m for m in log_msgs)


# ---------------------------------------------------------------------------
# 异步轮询：start_his_poller 拉到的行要能变成事件并回调出去
# ---------------------------------------------------------------------------


class TestPoller:
    def test_poller_emits_rows_as_events(self):
        """轮询一次后，``on_rows`` 应收到 ``rows_to_events`` 同结构的 events。

        关键：``stop()`` 会把 ``is_available`` 复位为 ``False``（主动停止
        ≠ 降级，但确实算停止连用），所以这里在 stop 之前抓快照。
        """
        seed = [{
            "order_id": "OP1",
            "patient_id": "PP1",
            "drug_code_atc": "C01CA04",
            "drug_name": "Dopamine",
            "dose_value": 5.0,
            "dose_unit": "mcg/kg/min",
            "route_code": "IV",
            "order_start_at": "2026-10-16T08:00:00+00:00",
            "order_end_at": None,
            "order_status": "ACTIVE",
        }]
        client = _make_sqlite_client(seed)

        captured: List[List[Dict[str, Any]]] = []

        async def on_rows(events):
            captured.append(events)

        # 在 stop 之前的快照
        snap: Dict[str, Any] = {}

        async def driver():
            # 用一个很短的 interval 让轮询跑得很快
            await client.start_his_poller(interval_seconds=0.05, on_rows=on_rows)
            # 等到至少回调一次
            for _ in range(50):
                if captured:
                    break
                await asyncio.sleep(0.05)
            # 在 stop 之前抓快照
            snap["is_available"] = client.is_available()
            snap["last_row_count"] = client.status.last_row_count
            snap["consecutive_failures"] = client.status.consecutive_failures
            await client.stop()

        asyncio.run(driver())
        assert captured, "on_rows should be called at least once"
        events = captured[0]
        assert len(events) == 1
        e = events[0]
        assert e["source_type"] == "HIS"
        assert e["order_id"] == "OP1"
        assert e["drug_code_atc"] == "C01CA04"
        assert e["dose_value"] == 5.0
        # 客户端状态（stop 前快照）：拉过 → 至少拉成功过 → available=True
        assert snap["is_available"] is True, f"snap={snap}"
        assert snap["last_row_count"] == 1, f"snap={snap}"
        assert snap["consecutive_failures"] == 0, f"snap={snap}"

    def test_poller_handles_degradation_without_crash(self):
        """轮询过程中视图突然不可用 → 状态降级、回调收空事件、不抛异常。

        关键：降级在 ``stop()`` **之前**就被记录；``stop()`` 会把
        ``degrade_reason`` 复位为 ``None``（主动停止 ≠ 降级），
        所以这里要捕获 ``stop`` 之前的快照。
        """
        fetch_should_fail = {"v": False}

        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(VIEW_TABLE_DDL)
        conn.execute("""
            INSERT INTO his_view_vital_drug_order
            (order_id, patient_id, drug_code_atc, drug_name, dose_value,
             dose_unit, route_code, order_start_at, order_end_at, order_status)
            VALUES ('OP2', 'PP2', 'X', 'x', 1.0, 'mg', 'IV',
                    '2026-10-16T08:00:00+00:00', NULL, 'ACTIVE')
        """)
        conn.commit()

        def _connect():
            return conn

        def _fetch(c, sql, params):
            if fetch_should_fail["v"]:
                raise RuntimeError("simulated mid-run failure")
            cur = c.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

        client = HISViewClient(
            connect_callable=_connect,
            fetch_callable=_fetch,
            view_name="his_view_vital_drug_order",
        )

        captured: List[List[Dict[str, Any]]] = []

        async def on_rows(events):
            captured.append(events)

        # 在 stop 之前的快照变量（由 driver 内部 closure 写入）
        snap = {}

        async def driver():
            await client.start_his_poller(interval_seconds=0.05, on_rows=on_rows)
            # 第一轮：能拉到
            for _ in range(40):
                if captured:
                    break
                await asyncio.sleep(0.05)
            # 模拟视图突然不可用
            fetch_should_fail["v"] = True
            # 给两轮时间让 fetch 失败
            await asyncio.sleep(0.2)
            # 在 stop 之前抓快照
            snap["is_available"] = client.is_available()
            snap["degrade_reason"] = client.degrade_reason
            snap["consecutive_failures"] = client.status.consecutive_failures
            await client.stop()

        # 关键：不应抛异常
        asyncio.run(driver())
        # 至少有一轮拉到行
        assert any(len(es) == 1 and es[0]["order_id"] == "OP2" for es in captured), (
            f"expected at least one successful poll with order_id=OP2, got: {captured}"
        )
        # 降级状态在 stop 之前已被记录
        assert snap["is_available"] is False, f"snap={snap}"
        assert snap["degrade_reason"] == ERROR_HIS_VIEW_UNAVAILABLE, f"snap={snap}"
        assert snap["consecutive_failures"] >= 1, f"snap={snap}"


# ---------------------------------------------------------------------------
# 状态属性
# ---------------------------------------------------------------------------


class TestStatusProperties:
    def test_status_isolates_each_client(self):
        """两个 client 的状态互不污染。"""
        a = _make_sqlite_client([])
        b = _make_sqlite_client([], fail_connect=True)
        a.connect()
        b.connect()
        assert a.is_available() is True
        assert b.is_available() is False
        assert a.degrade_reason is None
        assert b.degrade_reason == ERROR_HIS_VIEW_UNAVAILABLE

    def test_status_snapshot_dict(self):
        client = _make_sqlite_client([{
            "order_id": "O1", "patient_id": "P1", "drug_code_atc": "X",
            "drug_name": "x", "dose_value": 1.0, "dose_unit": "mg",
            "route_code": "IV",
            "order_start_at": "2026-10-16T08:00:00+00:00",
            "order_status": "ACTIVE",
        }])
        client.connect()
        client.fetch_active_vital_orders()
        snap = client.status.as_dict()
        for k in (
            "is_available", "last_heartbeat_at", "degrade_reason",
            "last_error_message", "last_polled_at",
            "consecutive_failures", "last_row_count",
        ):
            assert k in snap
        assert snap["is_available"] is True
        assert snap["last_row_count"] == 1
        assert snap["degrade_reason"] is None


# ---------------------------------------------------------------------------
# 模块导出自检
# ---------------------------------------------------------------------------


def test_module_exports():
    from icu_polypharmacy_timeline.ingest import his_view as hv
    for sym in (
        "HISViewClient", "HISViewStatus", "rows_to_events",
        "REQUIRED_VIEW_FIELDS", "DEFAULT_HIS_VIEW",
        "ERROR_HIS_VIEW_UNAVAILABLE", "ERROR_HIS_VIEW_SCHEMA",
    ):
        assert hasattr(hv, sym), f"missing export: {sym}"


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
