"""MLLP 连接失败恢复 + 断流重连。

**职责**

1. **bind_with_retry** —— MLLP 服务端启动失败（端口占用 / 权限不足 /
   地址已在使用）时，按 **指数退避** 重试 ``max_retries`` 次（默认 3 次，
   退避时长 1s / 2s / 4s）。最终失败 **不抛出异常** —— 返回 ``None``
   并写结构化日志 ``error_code=MLLP_BIND_FAILED``，让上层 **降级到
   「无 MLLP 入站」模式** 但**服务本身不崩溃**（HIS 视图与 Web UI 仍可用）。

2. **client_disconnect_handler** —— 包裹 MLLP 服务端 per-client 协程，
   捕获 ``ConnectionResetError`` / ``asyncio.IncompleteReadError`` /
   ``OSError`` 等断流异常，**清理 socket 资源不泄漏**。在 FIN 包超时时
   （read 超时）单独记 ``error_code=MLLP_FIN_TIMEOUT``。

3. **structured_log** —— 写 JSON 行结构化日志（含 ``ts`` / ``level`` /
   ``event`` / ``error_code`` / 自定义字段），便于按错误码聚合检索。

**错误码约定**（写日志 + 上层决策）：

- ``MLLP_BIND_FAILED``         bind 全部重试用尽，最终失败
- ``MLLP_BIND_RETRYING``       单次 bind 失败但下次会重试
- ``MLLP_CLIENT_DISCONNECTED`` 客户端断流（ConnectionResetError / IncompleteReadError）
- ``MLLP_FIN_TIMEOUT``         FIN 包超时（readuntil 超时）
- ``MLLP_SOCKET_LEAK_FIXED``   检测到 socket 泄漏并已清理
"""

from __future__ import annotations

import asyncio
import json
from icu_polypharmacy_timeline.log import get_logger
import socket
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Tuple

# 让 MLLP_START / MLLP_END / MLLPFrame / MLLPServer 等可复用
from icu_polypharmacy_timeline.ingest.mllp import MLLP_START


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 错误码常量
# ---------------------------------------------------------------------------

ERROR_MLLP_BIND_FAILED = "MLLP_BIND_FAILED"
ERROR_MLLP_BIND_RETRYING = "MLLP_BIND_RETRYING"
ERROR_MLLP_CLIENT_DISCONNECTED = "MLLP_CLIENT_DISCONNECTED"
ERROR_MLLP_FIN_TIMEOUT = "MLLP_FIN_TIMEOUT"
ERROR_MLLP_SOCKET_LEAK_FIXED = "MLLP_SOCKET_LEAK_FIXED"


# ---------------------------------------------------------------------------
# 结构化日志
# ---------------------------------------------------------------------------


def structured_log(
    event: str,
    *,
    level: str = "info",
    error_code: Optional[str] = None,
    **fields: Any,
) -> Dict[str, Any]:
    """写一行 JSON 结构化日志（含 ts / level / event / error_code / 任意字段）。

    返回写入的 dict 便于测试断言。

    >>> structured_log("test", level="warning", error_code="MLLP_BIND_FAILED", retry_count=3)['error_code']
    'MLLP_BIND_FAILED'
    """
    record: Dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z",
        "level": level,
        "event": event,
    }
    if error_code is not None:
        record["error_code"] = error_code
    for k, v in fields.items():
        # 不允许覆盖三个保留键（ts / level / event）
        if k in ("ts", "level", "event"):
            continue
        record[k] = v

    line = json.dumps(record, ensure_ascii=False, default=str)
    log_fn = getattr(logger, level if level in ("debug", "info", "warning", "error") else "info")
    log_fn(line)
    return record


# ---------------------------------------------------------------------------
# bind 失败恢复（指数退避）
# ---------------------------------------------------------------------------


# 默认退避序列：第 1 次失败后等 1s，再失败等 2s，再失败等 4s
DEFAULT_BACKOFF_SCHEDULE = (1.0, 2.0, 4.0)


@dataclass
class BindResult:
    """bind_with_retry 的结果。

    - ``ok=True`` 时 ``server`` 是已启动的 ``asyncio.base_events.Server``；
    - ``ok=False`` 时 ``error_code=MLLP_BIND_FAILED``，``degraded=True``，
      提示上层进入「无 MLLP 入站」降级模式。
    """

    ok: bool
    server: Optional[Any] = None
    error_code: Optional[str] = None
    retry_count: int = 0
    last_error: Optional[str] = None
    degraded: bool = False


def _is_transient_bind_error(exc: BaseException) -> bool:
    """判断 bind 异常是否值得重试（端口占用 / 地址已用 / 权限不足等）。"""
    # 端口被占用 / 地址已用：EADDRINUSE (errno 10048 on win, 98 on linux)
    # 权限不足：EACCES (errno 10013 on win, 13 on linux)
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) is not None:
        return exc.errno in (98, 10013, 10048, 13, 48)  # noqa: E501
    if isinstance(exc, OSError):
        # 兜底：所有 OSError 都尝试重试（不区分 errno）
        return True
    return False


async def bind_with_retry(
    host: str,
    port: int,
    *,
    max_retries: int = 3,
    backoff_schedule: Tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE,
    server_factory: Optional[Callable[[], Awaitable[Any]]] = None,
    on_success: Optional[Callable[[Any], Awaitable[None]]] = None,
) -> BindResult:
    """MLLP 服务端 bind 失败时按指数退避重试 ``max_retries`` 次。

    参数
    ----

    - ``host`` / ``port`` —— bind 地址（仅用于日志）
    - ``max_retries`` —— 最大重试次数（不含首次），默认 3
    - ``backoff_schedule`` —— 退避序列；按 ``min(max_retries, len)`` 取前缀
    - ``server_factory`` —— 可选，``async () -> Server``；默认用
      ``asyncio.start_server(lambda r, w: None, host=host, port=port)``
    - ``on_success`` —— 可选，成功 bind 后回调（用于挂 start_serving 等）

    返回
    ----

    - 成功：``BindResult(ok=True, server=<server>, retry_count=k)``
    - 失败：``BindResult(ok=False, error_code=MLLP_BIND_FAILED, degraded=True,
      retry_count=max_retries, last_error=<str(exc)>)``
    """
    if server_factory is None:
        async def _default_factory() -> Any:
            return await asyncio.start_server(
                lambda r, w: None, host=host, port=port
            )
        server_factory = _default_factory

    schedule = backoff_schedule[: max(max_retries, 0)]
    last_exc: Optional[BaseException] = None

    # 第 0 次（首次）
    try:
        server = await server_factory()
        if on_success is not None:
            await on_success(server)
        structured_log(
            "mllp_bind_succeeded",
            host=host,
            port=port,
            retry_count=0,
        )
        return BindResult(ok=True, server=server, retry_count=0)
    except Exception as e:  # noqa: BLE001
        last_exc = e
        if not _is_transient_bind_error(e):
            # 不可重试的异常（如参数错误）—— 直接降级
            structured_log(
                "mllp_bind_failed_non_retryable",
                level="error",
                error_code=ERROR_MLLP_BIND_FAILED,
                host=host,
                port=port,
                retry_count=0,
                last_error=f"{type(e).__name__}: {e}",
            )
            return BindResult(
                ok=False,
                error_code=ERROR_MLLP_BIND_FAILED,
                retry_count=0,
                last_error=f"{type(e).__name__}: {e}",
                degraded=True,
            )

    # 第 1..max_retries 次（重试）
    for attempt in range(1, max_retries + 1):
        delay = schedule[attempt - 1] if attempt - 1 < len(schedule) else schedule[-1] * (2 ** (attempt - len(schedule)))
        structured_log(
            "mllp_bind_retrying",
            level="warning",
            error_code=ERROR_MLLP_BIND_RETRYING,
            host=host,
            port=port,
            retry_count=attempt,
            delay_seconds=delay,
            last_error=f"{type(last_exc).__name__}: {last_exc}" if last_exc else None,
        )
        await asyncio.sleep(delay)
        try:
            server = await server_factory()
            if on_success is not None:
                await on_success(server)
            structured_log(
                "mllp_bind_succeeded_after_retry",
                host=host,
                port=port,
                retry_count=attempt,
            )
            return BindResult(ok=True, server=server, retry_count=attempt)
        except Exception as e:  # noqa: BLE001
            last_exc = e
            if not _is_transient_bind_error(e):
                # 退避中突然出现不可重试异常
                structured_log(
                    "mllp_bind_failed_non_retryable",
                    level="error",
                    error_code=ERROR_MLLP_BIND_FAILED,
                    host=host,
                    port=port,
                    retry_count=attempt,
                    last_error=f"{type(e).__name__}: {e}",
                )
                return BindResult(
                    ok=False,
                    error_code=ERROR_MLLP_BIND_FAILED,
                    retry_count=attempt,
                    last_error=f"{type(e).__name__}: {e}",
                    degraded=True,
                )

    # 用尽
    structured_log(
        "mllp_bind_failed",
        level="error",
        error_code=ERROR_MLLP_BIND_FAILED,
        host=host,
        port=port,
        retry_count=max_retries,
        last_error=f"{type(last_exc).__name__}: {last_exc}" if last_exc else None,
    )
    return BindResult(
        ok=False,
        error_code=ERROR_MLLP_BIND_FAILED,
        retry_count=max_retries,
        last_error=f"{type(last_exc).__name__}: {last_exc}" if last_exc else None,
        degraded=True,
    )


# ---------------------------------------------------------------------------
# 客户端断流处理
# ---------------------------------------------------------------------------


@dataclass
class DisconnectResult:
    """client_disconnect_handler 的结果。"""

    handler_completed: bool
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    socket_closed: bool = False


async def client_disconnect_handler(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    per_client_coro: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
    *,
    fin_timeout_seconds: float = 30.0,
) -> DisconnectResult:
    """包裹 MLLP per-client 协程，捕获断流异常并清理 socket 资源。

    三类断流场景：

    1. **客户端断流**（``ConnectionResetError`` / ``IncompleteReadError``
       / ``OSError``）→ ``error_code=MLLP_CLIENT_DISCONNECTED``
    2. **FIN 包超时**（``asyncio.TimeoutError``，readuntil 超时）→
       ``error_code=MLLP_FIN_TIMEOUT``
    3. **业务协程正常返回** → ``error_code=None``

    ``writer`` 始终被 ``close()`` + ``wait_closed()``，即使协程抛异常。
    """
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    handler_completed = False

    # 包一层超时：MLLP 客户端若 30s 内未送出 MLLP_START 视为 FIN 异常
    try:
        await asyncio.wait_for(
            per_client_coro(reader, writer),
            timeout=fin_timeout_seconds,
        )
        handler_completed = True
    except asyncio.TimeoutError as e:
        error_code = ERROR_MLLP_FIN_TIMEOUT
        error_message = f"per-client coro timeout after {fin_timeout_seconds}s: {type(e).__name__}"
        structured_log(
            "mllp_fin_timeout",
            level="warning",
            error_code=error_code,
            fin_timeout_seconds=fin_timeout_seconds,
        )
    except (ConnectionResetError, asyncio.IncompleteReadError) as e:
        error_code = ERROR_MLLP_CLIENT_DISCONNECTED
        error_message = f"{type(e).__name__}: {e}"
        structured_log(
            "mllp_client_disconnected",
            level="info",
            error_code=error_code,
            detail=error_message,
        )
    except OSError as e:
        # 端口被远程重置（ConnectionResetError 在 Windows 上有时表现为 OSError）
        error_code = ERROR_MLLP_CLIENT_DISCONNECTED
        error_message = f"{type(e).__name__}: {e}"
        structured_log(
            "mllp_client_disconnected",
            level="info",
            error_code=error_code,
            detail=error_message,
        )
    except Exception as e:  # noqa: BLE001
        # 业务协程自身抛错 —— 不当作断流；仍清理 socket
        error_code = "MLLP_HANDLER_EXCEPTION"
        error_message = f"{type(e).__name__}: {e}"
        structured_log(
            "mllp_handler_exception",
            level="error",
            error_code=error_code,
            detail=error_message,
        )
    finally:
        # 始终清理 socket，避免泄漏
        if not writer.is_closing():
            try:
                writer.close()
                # wait_closed() 本身可能抛 ConnectionResetError —— 吞掉
                try:
                    await writer.wait_closed()
                except (ConnectionResetError, OSError):
                    pass
            except (ConnectionResetError, OSError):
                pass

    return DisconnectResult(
        handler_completed=handler_completed,
        error_code=error_code,
        error_message=error_message,
        socket_closed=True,
    )


# ---------------------------------------------------------------------------
# socket 泄漏自检（用于测试 / 健康检查）
# ---------------------------------------------------------------------------


def count_active_sockets() -> int:
    """统计当前进程内活动的 socket 数量（test only）。"""
    try:
        import psutil  # type: ignore
        proc = psutil.Process()
        return len(proc.connections(kind="inet"))
    except ImportError:
        # 无 psutil 时用 socket 全局表粗略估计
        import gc
        count = 0
        for obj in gc.get_objects():
            if isinstance(obj, socket.socket):
                count += 1
        return count
