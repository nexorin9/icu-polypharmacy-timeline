"""统一 JSON 日志的格式契约测试。

Task 30 验收点：
1. ``JsonFormatter`` 输出包含 7 个强制字段
   （timestamp / level / module / message_type / order_id / state / latency_ms）。
2. 缺字段时显式补成 ``_missing_field_<name>``，而非静默。
3. 输出是合法 JSON。
4. ``timestamp`` 是 ISO 8601 UTC（带 ``Z`` 后缀）。
"""

from __future__ import annotations

import io
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

# 把 src/ 加到 import path（与项目其它测试一致）
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_ROOT / "src"))

import pytest  # noqa: E402

from icu_polypharmacy_timeline.log import (  # noqa: E402
    REQUIRED_FIELDS,
    JsonFormatter,
    MissingFieldMarker,
    configure_root,
    get_logger,
    is_required_field,
    reset_for_test,
)

REQUIRED_7 = (
    "timestamp",
    "level",
    "module",
    "message_type",
    "order_id",
    "state",
    "latency_ms",
)
ISO8601_Z = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"
)


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def captured_stream() -> io.StringIO:
    """每个用例独立的 capture 流；并清空 logger 缓存。"""
    reset_for_test()
    buf = io.StringIO()
    # 把 root 的现有 handler 全部摘掉（兼容其他测试已挂过）
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    configure_root(level=logging.DEBUG, stream=buf)
    return buf


# ---------------------------------------------------------------------------
# 测试 1：7 个强制字段全部输出
# ---------------------------------------------------------------------------


def test_log_emits_all_7_required_fields(captured_stream) -> None:
    log = get_logger("icu.test.fields")
    log.info(
        "all seven fields present",
        extra={
            "message_type": "MERGE",
            "order_id": "<EXAMPLE_ORDER_ID>",
            "state": "MERGED",
            "latency_ms": 12,
        },
    )
    # 显式 flush（root logger propagate=False 但 handler 立即写）
    for h in logging.getLogger().handlers:
        h.flush()
    raw = captured_stream.getvalue().strip()
    assert raw, "expected at least one log line"
    payload = json.loads(raw.splitlines()[-1])

    for field_name in REQUIRED_7:
        assert field_name in payload, f"missing required field: {field_name}"
    assert payload["level"] == "INFO"
    assert payload["module"] == "icu.test.fields"
    assert payload["message_type"] == "MERGE"
    assert payload["order_id"] == "<EXAMPLE_ORDER_ID>"
    assert payload["state"] == "MERGED"
    assert payload["latency_ms"] == 12


# ---------------------------------------------------------------------------
# 测试 2：缺字段时输出 _missing_field_<name>
# ---------------------------------------------------------------------------


def test_missing_field_logged_as_missing(captured_stream) -> None:
    log = get_logger("icu.test.missing")
    # 故意只传 1 个字段：其它 4 个全部缺失
    log.info("only message_type is set", extra={"message_type": "INGEST"})

    for h in logging.getLogger().handlers:
        h.flush()
    raw = captured_stream.getvalue().strip()
    assert raw
    payload = json.loads(raw.splitlines()[-1])

    # 已显式提供的字段
    assert payload["message_type"] == "INGEST"
    # 缺失的字段：JSON 反序列化会丢失 str 子类，所以只能断字符串值
    for missing in ("order_id", "state", "latency_ms"):
        assert payload[missing] == f"_missing_field_{missing}", (
            f"expected _missing_field_{missing}, got {payload[missing]!r}"
        )
    # 哨兵 str 本身是 str 子类（业务层在写出前可 isinstance 检测）
    assert isinstance(MissingFieldMarker("order_id"), str)
    assert MissingFieldMarker("order_id").field_name == "order_id"


# ---------------------------------------------------------------------------
# 测试 3：每一行都是合法 JSON
# ---------------------------------------------------------------------------


def test_json_parseable(captured_stream) -> None:
    log = get_logger("icu.test.parse")
    # 多次写入，混合格式
    log.debug("debug line", extra={"message_type": "D", "order_id": "A",
                                    "state": "S", "latency_ms": 1})
    log.info("info line", extra={"message_type": "I", "order_id": "B",
                                   "state": "S", "latency_ms": 2})
    log.warning("warn line", extra={"message_type": "W", "order_id": "C",
                                      "state": "S", "latency_ms": 3})
    log.error("err line", extra={"message_type": "E", "order_id": "D",
                                    "state": "S", "latency_ms": 4})

    for h in logging.getLogger().handlers:
        h.flush()

    lines = [ln for ln in captured_stream.getvalue().splitlines() if ln.strip()]
    assert len(lines) >= 4, f"expected >=4 log lines, got {len(lines)}"
    for ln in lines:
        # 每行都能被 json.loads 解析（不允许尾随多余非 JSON 字符）
        obj = json.loads(ln)
        assert isinstance(obj, dict)


# ---------------------------------------------------------------------------
# 测试 4：timestamp 是 ISO 8601 UTC（带 Z 后缀）
# ---------------------------------------------------------------------------


def test_timestamp_is_iso8601_utc(captured_stream) -> None:
    before = datetime.utcnow()
    log = get_logger("icu.test.ts")
    log.info("ts check", extra={"message_type": "T", "order_id": "Z",
                                 "state": "S", "latency_ms": 0})
    after = datetime.utcnow()
    for h in logging.getLogger().handlers:
        h.flush()

    payload = json.loads(captured_stream.getvalue().strip().splitlines()[-1])
    ts = payload["timestamp"]
    assert isinstance(ts, str)
    assert ISO8601_Z.match(ts), f"timestamp {ts!r} does not match ISO 8601 UTC"

    # 解析后时间应处于 before/after 之间（容许毫秒级抖动）
    parsed = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ")
    delta_before = abs((parsed - before).total_seconds())
    delta_after = abs((parsed - after).total_seconds())
    assert min(delta_before, delta_after) < 1.0, (
        f"timestamp {ts!r} not within 1s of test wall clock"
    )


# ---------------------------------------------------------------------------
# 额外契约：REQUIRED_FIELDS 完整性 / 同名单例 / JsonFormatter 入口
# ---------------------------------------------------------------------------


def test_required_fields_match_documented_seven() -> None:
    """REQUIRED_FIELDS 必须恰好含 7 个字段，否则 schema 与文档不一致。"""
    assert len(REQUIRED_FIELDS) == 7
    assert set(REQUIRED_FIELDS) == set(REQUIRED_7)
    for f in REQUIRED_7:
        assert is_required_field(f)


def test_get_logger_is_singleton() -> None:
    """同名 logger 多次获取必须返回同一实例。"""
    reset_for_test()
    a = get_logger("icu.test.singleton")
    b = get_logger("icu.test.singleton")
    assert a is b


def test_json_formatter_direct_format_includes_missing_sentinels() -> None:
    """直接对 LogRecord 调 format()，验证缺失字段回填 _missing_field。"""
    fmt = JsonFormatter()
    record = logging.LogRecord(
        name="icu.test.direct",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="direct format",
        args=(),
        exc_info=None,
    )
    # 不设置任何 extra
    line = fmt.format(record)
    payload = json.loads(line)
    for f in REQUIRED_7:
        if f in {"timestamp", "level", "module"}:
            continue
        assert payload[f] == f"_missing_field_{f}", (
            f"direct format did not emit _missing_field for {f}: {payload[f]!r}"
        )
