"""配置文件热重载（不重启进程）。

设计目标
--------

1. 监听 ``.env`` 文件 mtime 变化（默认 5s 轮询），变化时调 ``reload_from_env()``
   重读全部环境变量并替换 ``Config`` 单例。
2. 同步支持 ``SIGHUP``（Unix）/ ``CTRL_BREAK_EVENT``（Windows）触发即时重载，
   运维友好 —— 修改配置后 ``kill -HUP <pid>`` 即可生效。
3. 重载失败保留旧值 + 显式告警日志，**不静默崩溃**。
4. 成功重载后广播 ``CONFIG_RELOADED`` WebSocket 事件给所有活跃连接，
   前端据此弹"配置已更新"提示。
5. 线程安全的幂等启动 / 停止：``start_watch()`` 重复调用返回旧线程；``stop_watch()``
   幂等；``reload_config()`` 可被信号 handler、轮询线程、测试同时调，自身用
   ``threading.Lock`` 串行化。

设计取舍
--------

- mtime 轮询用 ``threading.Thread``（daemon 线程，进程退出自动停止）。不引入
  ``watchdog`` / ``inotify``，降低部署依赖。
- WebSocket 广播走 ``asyncio.run_coroutine_threadsafe``，由调用方在
  FastAPI ``lifespan`` 启动时调 ``register_event_loop(loop)`` 把主循环登记进来；
  未登记时只记录 INFO 日志、不抛错，便于单元测试与脱离 Web 场景使用。
- Windows 平台无法使用 ``signal.SIGHUP``，改用 ``ctypes.windll.kernel32.SetConsoleCtrlHandler``
  注册 ``CTRL_BREAK_EVENT`` handler；handler 中调 ``reload_config()``。
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from icu_polypharmacy_timeline.config import get_config, reload_from_env
from icu_polypharmacy_timeline.log import get_logger

logger = get_logger("icu.config_watcher")

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_ENV_PATH = ".env"  # 工作目录下默认 .env
DEFAULT_POLL_INTERVAL_SEC = 5.0

# 用于补齐 7 必填字段（避免日志走 _missing_field_* 哨兵）
_ORDER_ID_SENTINEL = "_missing_field_order_id"


def _extra(state: str, latency_ms: int = 0) -> dict:
    """统一构造 JSON 日志 extra 字段，补齐 7 必填字段。"""
    return {
        "message_type": "CONFIG_RELOAD",
        "order_id": _ORDER_ID_SENTINEL,
        "state": state,
        "latency_ms": latency_ms,
    }


# ---------------------------------------------------------------------------
# 模块级状态
# ---------------------------------------------------------------------------

_watch_thread: Optional[threading.Thread] = None
_watch_stop_event: Optional[threading.Event] = None
_watched_path: Optional[Path] = None
_watched_mtime: Optional[float] = None

_event_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_lock = threading.Lock()

_sig_hup_installed: bool = False
_sig_hup_lock = threading.Lock()
_ctrl_break_installed: bool = False
_ctrl_break_lock = threading.Lock()

_reload_lock = threading.Lock()  # 串行化 reload_config 调用


# ---------------------------------------------------------------------------
# Event loop 注册（供 broadcast 使用）
# ---------------------------------------------------------------------------


def register_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    """登记 FastAPI 主事件循环，供后续 ``CONFIG_RELOADED`` 广播使用。

    由 ``web.server`` 的 ``lifespan`` 启动时调用一次。重复调用会用最新 loop 替换。
    """
    global _event_loop
    with _loop_lock:
        _event_loop = loop
    logger.info("config watcher: event loop registered", extra=_extra("LOOP_REGISTERED"))


def _get_event_loop() -> Optional[asyncio.AbstractEventLoop]:
    with _loop_lock:
        return _event_loop


# ---------------------------------------------------------------------------
# 重载（核心入口）
# ---------------------------------------------------------------------------


def reload_config() -> bool:
    """从环境变量重读配置；成功广播 ``CONFIG_RELOADED``，失败保留旧值。

    返回 ``True`` 表示成功替换单例，``False`` 表示失败且已保留旧值。
    """
    with _reload_lock:
        try:
            new_cfg = reload_from_env()
        except Exception as exc:  # ValueError / TypeError / KeyError 等
            old = get_config()  # 旧值仍存在（reload_from_env 仅在成功后赋值）
            logger.error(
                "config reload failed; keeping old values err=%s old_mllp_port=%s",
                exc, old.mllp.port,
                extra=_extra("FAILED"),
            )
            return False

        logger.info(
            "config reloaded mllp_port=%s his_view=%s fhir_base=%s",
            new_cfg.mllp.port,
            new_cfg.his.view_name,
            new_cfg.fhir.base_url or "<unset>",
            extra=_extra("RELOADED"),
        )
        _broadcast_reloaded()
        return True


def _broadcast_reloaded() -> None:
    """向已登记的事件循环投递 ``CONFIG_RELOADED`` 广播。

    若未登记 event loop（典型场景：单元测试、脱离 Web 模式），仅记录 INFO 日志。
    """
    loop = _get_event_loop()
    payload = {"type": "CONFIG_RELOADED", "ts": time.time()}
    if loop is None or not loop.is_running():
        logger.info(
            "config reloaded but no event loop registered; skipping ws broadcast",
            extra=_extra("NO_LOOP"),
        )
        return
    try:
        # 延迟导入以避免循环依赖（web 包导入 config 不反向）
        from icu_polypharmacy_timeline.web import ws_resilience
    except Exception as exc:  # pragma: no cover - 极端环境
        logger.warning(
            "config broadcast: ws_resilience import failed err=%s",
            exc, extra=_extra("BROADCAST_FAILED"),
        )
        return
    try:
        asyncio.run_coroutine_threadsafe(
            ws_resilience.broadcast_all(payload), loop
        )
    except Exception as exc:
        logger.warning(
            "config broadcast scheduling failed err=%s",
            exc, extra=_extra("BROADCAST_FAILED"),
        )


# ---------------------------------------------------------------------------
# mtime 轮询线程
# ---------------------------------------------------------------------------


def _resolve_watch_path(path: Optional[Path]) -> Path:
    if path is None:
        return Path.cwd() / DEFAULT_ENV_PATH
    return Path(path).expanduser().resolve()


def _safe_mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning(
            "config watch: stat failed path=%s err=%s",
            str(path), exc, extra=_extra("STAT_FAILED"),
        )
        return None


def _apply_env_file(path: Path) -> int:
    """解析 ``.env`` 文件并把 ``KEY=VALUE`` 写回 ``os.environ``。

    行为约定：
    - 行首 ``#`` 或空行 → 忽略。
    - ``export KEY=VALUE`` → 按 ``KEY=VALUE`` 处理。
    - ``KEY=VALUE`` 中 ``VALUE`` 不带引号或带双/单引号均按字面量写回（不做变量插值）。
    - 重复出现的 KEY → 后值覆盖前值（与 ``docker-compose`` / ``python-dotenv(override=True)`` 一致）。
    - **只更新**文件中出现的 KEY；其它既有环境变量保持原样。

    返回本次新设置 / 覆盖的 KEY 数量。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return 0
    except OSError as exc:
        logger.warning(
            "config watch: read env file failed path=%s err=%s",
            str(path), exc, extra=_extra("ENV_FILE_READ_FAILED"),
        )
        return 0

    applied = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        # 去掉成对包裹的引号（"..." / '...'）
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        os.environ[key] = val
        applied += 1
    return applied


def start_watch(
    poll_interval: float = DEFAULT_POLL_INTERVAL_SEC,
    watch_path: Optional[Path] = None,
) -> threading.Thread:
    """启动后台轮询线程；幂等：第二次调用直接返回旧线程。

    参数
    ----
    poll_interval : float
        两次轮询之间的间隔秒数。测试时通常取 ``0.05`` ~ ``0.1``。
    watch_path : Path | None
        要监听的文件路径；为 None 时取 ``Path.cwd() / ".env"``。
    """
    global _watch_thread, _watch_stop_event, _watched_path, _watched_mtime

    if _watch_thread is not None and _watch_thread.is_alive():
        return _watch_thread

    path = _resolve_watch_path(watch_path)
    _watched_path = path
    _watched_mtime = _safe_mtime(path)
    _watch_stop_event = threading.Event()

    def _loop() -> None:
        assert _watch_stop_event is not None
        assert _watched_path is not None
        log_path = _watched_path
        logger.info(
            "config watch started path=%s interval=%.2fs",
            str(log_path), poll_interval,
            extra=_extra("WATCH_STARTED"),
        )
        while not _watch_stop_event.is_set():
            try:
                mtime = _safe_mtime(log_path)
                global _watched_mtime
                if mtime is not None and (
                    _watched_mtime is None or mtime > _watched_mtime
                ):
                    _watched_mtime = mtime
                    logger.info(
                        "config watch: mtime change detected path=%s new_mtime=%.3f",
                        str(log_path), mtime, extra=_extra("MTIME_CHANGED"),
                    )
                    # 先把 .env 文件内容刷到 os.environ，再 reload；这样
                    # reload_from_env() 才能读到新值。
                    applied = _apply_env_file(log_path)
                    logger.info(
                        "config watch: applied env file path=%s keys=%d",
                        str(log_path), applied,
                        extra=_extra("ENV_FILE_APPLIED"),
                    )
                    reload_config()
            except Exception as exc:  # 防御性：单次异常不能杀线程
                logger.warning(
                    "config watch loop iteration failed err=%s",
                    exc, extra=_extra("ITERATION_ERROR"),
                )
            # sleep 可被 stop_event.wait() 提前唤醒（不依赖信号）
            _watch_stop_event.wait(poll_interval)
        logger.info(
            "config watch stopped path=%s",
            str(log_path), extra=_extra("WATCH_STOPPED"),
        )

    t = threading.Thread(target=_loop, name="config-watcher", daemon=True)
    _watch_thread = t
    t.start()
    return t


def stop_watch() -> None:
    """停止后台轮询线程。幂等。"""
    global _watch_thread
    if _watch_stop_event is not None:
        _watch_stop_event.set()
    if _watch_thread is not None:
        _watch_thread.join(timeout=2.0)
    _watch_thread = None


# ---------------------------------------------------------------------------
# SIGHUP（Unix）/ CTRL_BREAK_EVENT（Windows）
# ---------------------------------------------------------------------------


def install_sighup_handler() -> bool:
    """注册 ``SIGHUP`` handler（Unix only）。重复调用幂等。

    返回 ``True`` 表示安装成功，``False`` 表示当前平台不支持或安装失败。
    """
    global _sig_hup_installed
    with _sig_hup_lock:
        if _sig_hup_installed:
            return True
        if sys.platform == "win32":
            logger.info(
                "SIGHUP not supported on win32; skipping install",
                extra=_extra("SIGNAL_UNSUPPORTED"),
            )
            return False
        if not hasattr(signal, "SIGHUP"):
            return False
        try:
            def _handler(signum, frame):  # pragma: no cover - 信号路径
                logger.info(
                    "SIGHUP received; reloading config",
                    extra=_extra("SIGHUP"),
                )
                reload_config()

            signal.signal(signal.SIGHUP, _handler)
            _sig_hup_installed = True
            logger.info(
                "SIGHUP handler installed",
                extra=_extra("SIGNAL_INSTALLED"),
            )
            return True
        except (AttributeError, ValueError, OSError) as exc:
            # ValueError: "signal only works in main thread of the main interpreter"
            logger.warning(
                "SIGHUP install failed err=%s",
                exc, extra=_extra("SIGNAL_FAILED"),
            )
            return False


def install_windows_ctrl_break() -> bool:
    """注册 ``CTRL_BREAK_EVENT`` handler（Windows only）。重复调用幂等。"""
    global _ctrl_break_installed
    with _ctrl_break_lock:
        if _ctrl_break_installed:
            return True
        if sys.platform != "win32":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            CTRL_BREAK_EVENT = 1

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
            def _handler(ctrl_type):  # pragma: no cover - 信号路径
                if ctrl_type == CTRL_BREAK_EVENT:
                    logger.info(
                        "CTRL_BREAK_EVENT received; reloading config",
                        extra=_extra("CTRL_BREAK"),
                    )
                    reload_config()
                    return True
                return False

            ok = ctypes.windll.kernel32.SetConsoleCtrlHandler(_handler, True)
            if ok:
                _ctrl_break_installed = True
                logger.info(
                    "CTRL_BREAK_EVENT handler installed",
                    extra=_extra("SIGNAL_INSTALLED"),
                )
            else:
                logger.warning(
                    "SetConsoleCtrlHandler returned False",
                    extra=_extra("SIGNAL_FAILED"),
                )
            return bool(ok)
        except Exception as exc:
            logger.warning(
                "CTRL_BREAK install failed err=%s",
                exc, extra=_extra("SIGNAL_FAILED"),
            )
            return False


# ---------------------------------------------------------------------------
# 测试钩子
# ---------------------------------------------------------------------------


def _reset_for_tests() -> None:
    """重置模块状态（线程、循环、信号）。仅测试。"""
    global _watch_thread, _watch_stop_event, _watched_path, _watched_mtime
    global _sig_hup_installed, _ctrl_break_installed
    stop_watch()
    _watch_stop_event = None
    _watched_path = None
    _watched_mtime = None
    with _loop_lock:
        globals()["_event_loop"] = None
    # 卸载 SIGHUP handler 恢复默认（SIGHUP 卸载后会终止进程；测试用 SIG_IGN 更安全）
    if _sig_hup_installed:
        try:
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, signal.SIG_IGN)
        except (AttributeError, ValueError, OSError):
            pass
        _sig_hup_installed = False


__all__ = [
    "DEFAULT_ENV_PATH",
    "DEFAULT_POLL_INTERVAL_SEC",
    "register_event_loop",
    "reload_config",
    "start_watch",
    "stop_watch",
    "install_sighup_handler",
    "install_windows_ctrl_break",
    "_reset_for_tests",
]


# ---------------------------------------------------------------------------
# self-check（python -m icu_polypharmacy_timeline.config_watcher）
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - self-check
    print("config_watcher self-check:")
    print(f"  platform        = {sys.platform}")
    print(f"  default .env    = {Path.cwd() / DEFAULT_ENV_PATH}")
    print(f"  poll interval   = {DEFAULT_POLL_INTERVAL_SEC}s")
    print(f"  SIGHUP avail    = {install_sighup_handler()}")
    print(f"  CtrlBreak avail = {install_windows_ctrl_break()}")
    print(f"  reload ok       = {reload_config()}")
