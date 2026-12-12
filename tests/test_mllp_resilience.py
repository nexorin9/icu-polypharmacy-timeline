"""MLLP 连接失败恢复 + 断流重连 测试。

覆盖（按 task 17 steps）：

- ``test_bind_with_retry_succeeds_after_2_failures``
    首次 2 次 bind 失败 → 第 3 次成功，retry_count=2
- ``test_bind_gives_up_after_3_failures``
    3 次全失败 → 返回 BindResult(ok=False, error_code=MLLP_BIND_FAILED)
- ``test_client_disconnect_does_not_leak_socket``
    client_disconnect_handler 捕获 ConnectionResetError，writer 被关闭
- ``test_log_emits_error_code``
    structured_log('mllp_bind_failed', ...) 写入的 record 含 error_code
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import sys
from pathlib import Path
from typing import List

import pytest

# 让 src/ 可导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from icu_polypharmacy_timeline.ingest.mllp_resilience import (  # noqa: E402
    BindResult,
    DEFAULT_BACKOFF_SCHEDULE,
    DisconnectResult,
    ERROR_MLLP_BIND_FAILED,
    ERROR_MLLP_CLIENT_DISCONNECTED,
    ERROR_MLLP_FIN_TIMEOUT,
    bind_with_retry,
    client_disconnect_handler,
    structured_log,
)


# ---------------------------------------------------------------------------
# 工具：把 logger 输出捕获到 list，便于断言
# ---------------------------------------------------------------------------


class _CapturingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(self.format(record))
        except Exception:
            pass


@pytest.fixture
def captured_logs():
    """捕获 mllp_resilience logger 的输出。"""
    target_logger = logging.getLogger("icu_polypharmacy_timeline.ingest.mllp_resilience")
    handler = _CapturingHandler()
    handler.setLevel(logging.DEBUG)
    target_logger.addHandler(handler)
    target_logger.setLevel(logging.DEBUG)
    try:
        yield handler.records
    finally:
        target_logger.removeHandler(handler)


# ---------------------------------------------------------------------------
# 1) test_bind_with_retry_succeeds_after_2_failures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_with_retry_succeeds_after_2_failures(captured_logs, monkeypatch) -> None:
    """前 2 次 bind 抛 OSError(EADDRINUSE)，第 3 次成功。"""
    # 用极小退避避免 CI 慢
    fast_schedule = (0.01, 0.02, 0.04)

    call_log: List[int] = []

    class FakeServer:
        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    async def fake_factory() -> FakeServer:
        call_log.append(len(call_log) + 1)
        if len(call_log) < 3:
            # 模拟端口被占用
            err = OSError("Address already in use")
            err.errno = 98
            raise err
        return FakeServer()

    # 真实 bind 不会真发生 —— 上面 factory 已替
    result = await bind_with_retry(
        host="127.0.0.1",
        port=2575,
        max_retries=3,
        backoff_schedule=fast_schedule,
        server_factory=fake_factory,
    )

    assert isinstance(result, BindResult)
    assert result.ok is True
    assert result.retry_count == 2  # 第 3 次成功 = 已重试 2 次
    assert result.server is not None
    assert len(call_log) == 3

    # 至少出现一次 retrying 日志
    retrying_lines = [r for r in captured_logs if '"mllp_bind_retrying"' in r]
    assert len(retrying_lines) >= 1, captured_logs
    # 第 3 次成功有 succeeded_after_retry 日志
    success_lines = [r for r in captured_logs if '"mllp_bind_succeeded_after_retry"' in r]
    assert len(success_lines) == 1, captured_logs


# ---------------------------------------------------------------------------
# 2) test_bind_gives_up_after_3_failures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_gives_up_after_3_failures(captured_logs) -> None:
    """3 次全失败 → 返回 ok=False / error_code=MLLP_BIND_FAILED / degraded=True。"""
    fast_schedule = (0.01, 0.02, 0.04)

    async def always_failing_factory():
        err = OSError("Address already in use")
        err.errno = 98
        raise err

    result = await bind_with_retry(
        host="127.0.0.1",
        port=2575,
        max_retries=3,
        backoff_schedule=fast_schedule,
        server_factory=always_failing_factory,
    )

    assert result.ok is False
    assert result.error_code == ERROR_MLLP_BIND_FAILED == "MLLP_BIND_FAILED"
    assert result.retry_count == 3
    assert result.degraded is True
    assert result.server is None
    assert result.last_error is not None
    assert "OSError" in result.last_error

    # 结构化日志里出现 mllp_bind_failed 且 error_code=MLLP_BIND_FAILED
    failed_lines = [r for r in captured_logs if '"event": "mllp_bind_failed"' in r]
    assert len(failed_lines) == 1
    rec = json.loads(failed_lines[0])
    assert rec["error_code"] == "MLLP_BIND_FAILED"
    assert rec["retry_count"] == 3

    # retrying 日志应出现 3 次
    retrying_lines = [r for r in captured_logs if '"event": "mllp_bind_retrying"' in r]
    assert len(retrying_lines) == 3, [r for r in captured_logs if "bind" in r]


# ---------------------------------------------------------------------------
# 3) test_client_disconnect_does_not_leak_socket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_disconnect_does_not_leak_socket(captured_logs) -> None:
    """client_disconnect_handler 捕获 ConnectionResetError 且 writer 被关闭。

    用 FakeReader / FakeWriter 模拟服务端 socket：
    - FakeReader.readuntil() 抛 ConnectionResetError
    - FakeWriter 记录 close / wait_closed 调用次数
    """
    close_count = 0
    wait_closed_count = 0
    is_closing_flag = [False]

    class FakeWriter:
        def is_closing(self) -> bool:
            return is_closing_flag[0]

        def close(self) -> None:
            nonlocal close_count
            close_count += 1
            is_closing_flag[0] = True

        async def wait_closed(self) -> None:
            nonlocal wait_closed_count
            wait_closed_count += 1

    class FakeReader:
        async def readuntil(self, sep):
            raise ConnectionResetError("Connection reset by peer")

    async def coro(r, w):
        await r.readuntil(b"\x0b")

    result = await client_disconnect_handler(
        FakeReader(), FakeWriter(), coro, fin_timeout_seconds=0.5
    )

    assert isinstance(result, DisconnectResult)
    assert result.error_code == ERROR_MLLP_CLIENT_DISCONNECTED == "MLLP_CLIENT_DISCONNECTED"
    assert result.socket_closed is True
    # writer 已被 close + wait_closed 各一次（资源不泄漏）
    assert close_count == 1
    assert wait_closed_count == 1

    # 结构化日志至少有一条 MLLP_CLIENT_DISCONNECTED
    disconnect_lines = [
        r for r in captured_logs if '"error_code": "MLLP_CLIENT_DISCONNECTED"' in r
    ]
    assert len(disconnect_lines) >= 1, captured_logs


@pytest.mark.asyncio
async def test_client_disconnect_handles_fin_timeout(captured_logs) -> None:
    """FIN 包超时：readuntil 挂死 → 走 MLLP_FIN_TIMEOUT 路径。"""
    close_count = 0
    is_closing_flag = [False]

    class FakeWriter:
        def is_closing(self) -> bool:
            return is_closing_flag[0]

        def close(self) -> None:
            nonlocal close_count
            close_count += 1
            is_closing_flag[0] = True

        async def wait_closed(self) -> None:
            pass

    class HangingReader:
        async def readuntil(self, sep):
            # 永远挂死
            await asyncio.sleep(60)

    async def coro(r, w):
        await r.readuntil(b"\x0b")

    result = await client_disconnect_handler(
        HangingReader(), FakeWriter(), coro, fin_timeout_seconds=0.1
    )

    assert result.error_code == ERROR_MLLP_FIN_TIMEOUT == "MLLP_FIN_TIMEOUT"
    assert result.socket_closed is True
    assert close_count == 1

    fin_lines = [r for r in captured_logs if '"error_code": "MLLP_FIN_TIMEOUT"' in r]
    assert len(fin_lines) >= 1, captured_logs


@pytest.mark.asyncio
async def test_client_disconnect_handles_normal_completion() -> None:
    """per_client_coro 正常返回 → error_code=None / socket_closed=True。"""
    close_count = 0
    is_closing_flag = [False]

    class FakeWriter:
        def is_closing(self) -> bool:
            return is_closing_flag[0]

        def close(self) -> None:
            nonlocal close_count
            close_count += 1
            is_closing_flag[0] = True

        async def wait_closed(self) -> None:
            pass

    class FakeReader:
        async def readuntil(self, sep):
            return b""

    async def normal_coro(r, w):
        return None

    result = await client_disconnect_handler(
        FakeReader(), FakeWriter(), normal_coro, fin_timeout_seconds=0.5
    )
    assert result.error_code is None
    assert result.handler_completed is True
    assert result.socket_closed is True
    assert close_count == 1


# ---------------------------------------------------------------------------
# 4) test_log_emits_error_code
# ---------------------------------------------------------------------------


def test_log_emits_error_code(captured_logs) -> None:
    """structured_log('mllp_bind_failed', ...) 写入 record 含 error_code 字段。"""
    record = structured_log(
        "mllp_bind_failed",
        level="error",
        error_code=ERROR_MLLP_BIND_FAILED,
        retry_count=3,
        last_error="OSError: EADDRINUSE",
    )

    # 1) 返回值含 error_code
    assert record["error_code"] == "MLLP_BIND_FAILED"
    assert record["event"] == "mllp_bind_failed"
    assert record["level"] == "error"
    assert record["retry_count"] == 3
    assert "OSError" in record["last_error"]
    # 2) 实际写入日志的 JSON 行也含 error_code
    matched = [r for r in captured_logs if '"mllp_bind_failed"' in r]
    assert len(matched) == 1
    parsed = json.loads(matched[0])
    assert parsed["error_code"] == "MLLP_BIND_FAILED"
    assert parsed["retry_count"] == 3


# ---------------------------------------------------------------------------
# 5) test_default_backoff_schedule
# ---------------------------------------------------------------------------


def test_default_backoff_schedule() -> None:
    """默认退避序列为 (1.0, 2.0, 4.0)，符合指数退避约定。"""
    assert DEFAULT_BACKOFF_SCHEDULE == (1.0, 2.0, 4.0)
    # 验证指数关系
    assert DEFAULT_BACKOFF_SCHEDULE[1] == DEFAULT_BACKOFF_SCHEDULE[0] * 2
    assert DEFAULT_BACKOFF_SCHEDULE[2] == DEFAULT_BACKOFF_SCHEDULE[1] * 2
