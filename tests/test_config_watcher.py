"""配置文件热重载（config_watcher）契约测试。

Task 31 验收点：
1. ``.env`` 文件 mtime 变化触发后台线程 ``reload_config()`` 调用。
2. 重载失败（如 ``MLLP_BIND_PORT=not-a-port``）时，**保留旧值**，返回 ``False``。
3. SIGHUP 信号（Unix only）触发 ``reload_config()``，handler 可被安装与卸载。
4. 启动 / 停止幂等；``_reset_for_tests()`` 隔离模块级状态。
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

# 把 src/ 加到 import path（与项目其它测试一致）
_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
sys.path.insert(0, str(_ROOT / "src"))

import pytest  # noqa: E402

from icu_polypharmacy_timeline import config as cfg_mod  # noqa: E402
from icu_polypharmacy_timeline import config_watcher as cw  # noqa: E402


# ---------------------------------------------------------------------------
# 共享夹具
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate():
    """每个用例前后：清空 env / 单例 / 线程 / 信号 / 循环。

    与 ``test_config.py`` 一致：把 ``Config()`` 会读的 env 全部抹掉，让
    ``reload_from_env()`` 走到默认值（port=2575 等），不污染其它测试。
    """
    prefixes = (
        "MLLP_", "HIS_", "FHIR_", "OPENAI_",
        "BIND_", "DB_PATH", "ADMIN_", "TIMELINE_", "WEB_",
        "ICU_PT_",
    )
    saved = {k: os.environ.pop(k) for k in list(os.environ) if any(k.startswith(p) for p in prefixes)}
    try:
        cw._reset_for_tests()
        cfg_mod.reset_for_tests()
        yield
    finally:
        for k, v in saved.items():
            os.environ[k] = v
        cw._reset_for_tests()
        cfg_mod.reset_for_tests()


# ---------------------------------------------------------------------------
# 测试 1：.env 变化触发重载
# ---------------------------------------------------------------------------


def test_env_change_triggers_reload(tmp_path: Path) -> None:
    """写入 .env 后，后台线程应在 poll_interval 内调一次 reload。"""
    env_file = tmp_path / ".env"
    env_file.write_text("MLLP_BIND_PORT=2575\n", encoding="utf-8")
    # 给文件一个明确的初始 mtime（避免 _safe_mtime 返回 None 时的边界干扰）
    time.sleep(0.05)

    cw.start_watch(poll_interval=0.05, watch_path=env_file)
    try:
        # 等 1 个 tick 让线程跑过一次 stat
        time.sleep(0.15)
        # spy：替换 cw.reload_config 看是否被调过
        with patch.object(cw, "reload_config", wraps=cw.reload_config) as spy:
            # 改写 .env：新的 mtime
            env_file.write_text("MLLP_BIND_PORT=2599\n", encoding="utf-8")
            # 至少等到 2 个 poll 周期
            deadline = time.time() + 1.0
            while time.time() < deadline and spy.call_count < 1:
                time.sleep(0.05)
        assert spy.call_count >= 1, (
            f"reload_config should be called at least once; got {spy.call_count}"
        )
        # 重载成功后 mllp.port 应变为 2599
        cfg = cfg_mod.get_config()
        assert cfg.mllp.port == 2599
    finally:
        cw.stop_watch()


# ---------------------------------------------------------------------------
# 测试 2：重载失败保留旧值
# ---------------------------------------------------------------------------


def test_reload_failure_keeps_old_values() -> None:
    """把 ``MLLP_BIND_PORT`` 设成非法值，``reload_config()`` 必须返回 False，
    且原 ``Config`` 单例保持不变。
    """
    # 1) 设定一个合法值，让 Config 单例先建立
    os.environ["MLLP_BIND_PORT"] = "1234"
    cfg_mod.reset_for_tests()
    first = cfg_mod.get_config()
    assert first.mllp.port == 1234

    # 2) 把 env 改坏，reload 应失败并回滚
    os.environ["MLLP_BIND_PORT"] = "not-a-port"
    ok = cw.reload_config()
    assert ok is False, f"reload should fail on invalid port; got ok={ok}"

    # 3) 旧值仍在
    second = cfg_mod.get_config()
    assert second is first, "config singleton should not be replaced on failure"
    assert second.mllp.port == 1234, (
        f"old mllp.port should remain 1234, got {second.mllp.port}"
    )


# ---------------------------------------------------------------------------
# 测试 3：SIGHUP 触发重载（Unix only）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="SIGHUP not supported on Windows")
def test_sig_hup_triggers_reload() -> None:
    """在非 Windows 上注册 SIGHUP handler，``os.kill(SIGHUP)`` 后
    ``reload_config()`` 应被调用。
    """
    # 先把可能残留的 SIGHUP handler 清成 SIG_IGN（避免上一测试污染）
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    except (AttributeError, ValueError, OSError):
        pass

    assert cw.install_sighup_handler() is True

    try:
        with patch.object(cw, "reload_config", wraps=cw.reload_config) as spy:
            os.kill(os.getpid(), signal.SIGHUP)
            # 等待 handler 调度
            deadline = time.time() + 1.0
            while time.time() < deadline and spy.call_count < 1:
                time.sleep(0.05)
        assert spy.call_count >= 1, (
            f"SIGHUP should trigger reload_config; got {spy.call_count}"
        )
    finally:
        # 卸载 handler：SIGHUP 默认行为是终止进程，测试隔离用 SIG_IGN
        try:
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        except (AttributeError, ValueError, OSError):
            pass
        # 同步模块级 flag，避免 _reset_for_tests 误以为已安装
        cw._sig_hup_installed = False


# ---------------------------------------------------------------------------
# 测试 4：start_watch 幂等 + stop_watch 幂等
# ---------------------------------------------------------------------------


def test_start_watch_idempotent(tmp_path: Path) -> None:
    """重复 ``start_watch()`` 不应起新线程；``stop_watch()`` 多次调用不报错。"""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    t1 = cw.start_watch(poll_interval=0.1, watch_path=env_file)
    t2 = cw.start_watch(poll_interval=0.1, watch_path=env_file)
    assert t1 is t2, "start_watch should be idempotent"

    cw.stop_watch()
    # 第二次 stop 必须不抛
    cw.stop_watch()
    # 线程已死
    assert not t1.is_alive()


# ---------------------------------------------------------------------------
# 测试 5：register_event_loop + reload 后无 loop 时不抛
# ---------------------------------------------------------------------------


def test_reload_without_event_loop_logs_and_returns_true() -> None:
    """未登记 event loop 时，``reload_config()`` 仍应成功（True），仅 INFO 日志。"""
    os.environ["MLLP_BIND_PORT"] = "4000"
    cfg_mod.reset_for_tests()
    assert cw._get_event_loop() is None

    assert cw.reload_config() is True
    # 单例被替换
    assert cfg_mod.get_config().mllp.port == 4000

    # 登记后无需真的启动 loop（仅检查 _get_event_loop 返回一致）
    class _FakeLoop:
        def is_running(self) -> bool:  # noqa: D401
            return False

    cw.register_event_loop(_FakeLoop())  # type: ignore[arg-type]
    assert cw._get_event_loop() is not None
