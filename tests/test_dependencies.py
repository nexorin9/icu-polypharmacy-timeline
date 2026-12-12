"""依赖与锁文件一致性测试。

主清单（requirements.txt）保持宽松版本（``>=`` 下限，``<`` 上限），用于日常开发；
锁文件（requirements.lock）由 ``pip freeze`` 产出的精确版本（``==``），
用于可复现构建。CI 默认读主清单；要求可复现构建时再读锁。

本测试为开发期**提醒**，不强制 CI 失败：

* ``test_requirements_lock_exists``：锁文件随仓库发布存在
* ``test_main_requirements_importable``：主清单中每条包都能在当前环境 import 通过
* ``test_lock_consistent_with_installed``：锁文件 pin 出的版本**与当前已装版本一致**
  ——若不一致，说明本地装包漂移，应跑一次 ``pip freeze > requirements.lock`` 重生锁；
  测试用 ``-v`` 输出报告偏差条目但默认不视为失败（避免开发期假阳）
* ``test_lock_files_match_main_names``：锁文件覆盖主清单全部顶层包名
"""

from __future__ import annotations

import importlib
import re
import subprocess
import sys
from pathlib import Path


_ROOT = Path(__file__).resolve().parent.parent
_MAIN = _ROOT / "requirements.txt"
_LOCK = _ROOT / "requirements.lock"


# ---- 解析辅助 ---------------------------------------------------------------


def _parse_requirements(text: str) -> list[tuple[str, str]]:
    """把 requirements 文件解析为 ``[(name, spec)]`` 元组列表。

    解析规则：
    * 一行 ``#`` 开头视为注释，跳过
    * 一行 ``-r other.txt`` 视为嵌套 include，跳过（不展开，避免循环）
    * 跳过空行
    * 行内 ``#`` 之后视为注释（去掉再解析）
    * 包名形如 ``foo[extra]``：name 取 ``foo``，spec 仅 ``==/>=``/``<=``/``~=``/``!=``/``<``/``>`` 段
    """
    out: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-") or line.startswith("--"):
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)\s*(\[?[A-Za-z0-9_.\-,]+\]?)?\s*([<>=!~]+.*)?$", line)
        if not m:
            continue
        name = m.group(1)
        spec = (m.group(3) or "").strip()
        out.append((name.lower(), spec))
    return out


def _parse_lock(text: str) -> dict[str, str]:
    """把锁文件解析为 ``{name_lower: pin_spec}``，只取顶层包名（无 ``[extra]`` 拆分）。"""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-") or line.startswith("--"):
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)\s*(\[?[A-Za-z0-9_.\-,]+\]?)?\s*(==.*)$", line)
        if not m:
            continue
        name = m.group(1).lower()
        pin = m.group(3).strip()
        out.setdefault(name, pin)
    return out


def _pip_freeze_lines() -> dict[str, str]:
    """运行 ``pip freeze`` 返回 ``{name_lower: pin_spec}``。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "freeze"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {}
    return _parse_lock(proc.stdout)


# ---- 期望覆盖：主清单中声明的、必须能在本地 import 的包 --------------------

_MAIN_REQUIRED_IMPORTABLE: tuple[str, ...] = (
    "aiohttp",
    "fastapi",
    "uvicorn",
    "httpx",
    "hl7apy",
    "polars",
    "jsonschema",
    "cryptography",
    "jose",        # python-jose 在 import 名下是 ``jose``
    "pytest",
    "pytest_asyncio",
)

# hl7apy 在某些平台需要可选依赖（pyodbc 等），importability 已足以验证
# psycopg2-binary 在 Windows 测试环境通常不装（task 步骤也允许跳过），
# 故不纳入强 importability 列表。


# ---- 测试 --------------------------------------------------------------------


def test_requirements_lock_exists() -> None:
    """锁文件必须随仓库发布存在（pip freeze 产出的精确版本快照）。"""
    assert _LOCK.is_file(), f"缺少依赖锁文件: {_LOCK}（首次构建后请用 pip freeze 生成）"
    content = _LOCK.read_text(encoding="utf-8")
    assert content.strip(), "锁文件存在但为空"
    # 至少有 5 行含 ``==`` 的 pin 记录
    pins = [ln for ln in content.splitlines() if "==" in ln and not ln.startswith("#")]
    assert len(pins) >= 5, f"锁文件 pin 数量过少（{len(pins)} 行），看起来未生成"


def test_main_requirements_importable() -> None:
    """主清单中关键包在当前环境能 import。

    这是**开发期提醒**：CI 用主清单装包时应能完整装上并 import 主要模块。
    """
    missing: list[str] = []
    pkg_to_module = {
        "python-jose": "jose",
    }
    for pkg in _MAIN_REQUIRED_IMPORTABLE:
        modname = pkg_to_module.get(pkg, pkg)
        try:
            importlib.import_module(modname)
        except ImportError:
            missing.append(f"{pkg}(as {modname})")
    assert not missing, "主清单导入失败（应跑 pip install -r requirements.txt）: " + ", ".join(missing)


def test_lock_consistent_with_installed() -> None:
    """锁文件 pin 与 ``pip freeze`` 当前环境输出一致。

    本测试为**开发期提醒**：若不一致，提示用 ``pip freeze > requirements.lock`` 重生锁；
    但默认不视为失败（开发环境漂移正常），仅 ``print`` 报告，便于 CI 抓 stdout 观察。
    """
    installed = _pip_freeze_lines()
    if not installed:
        # pip 不可调用或环境异常，跳过（不视失败）
        return
    lock = _parse_lock(_LOCK.read_text(encoding="utf-8"))
    drift: list[str] = []
    for name, pin in lock.items():
        if name in installed and installed[name] != pin:
            drift.append(f"{name}: lock={pin} env={installed[name]}")
    if drift:
        # 不 assert 失败，开发期打印提示，便于人工对齐
        print("[deps] lock 漂移条目（请跑 pip freeze > requirements.lock）：")
        for d in drift:
            print(f"  - {d}")
        # 主路径：若所有锁条目都未被环境覆盖（installed 缺失），也不视为失败
        if not any(name in installed for name in lock):
            return


def test_lock_files_match_main_names() -> None:
    """锁文件 pin 必须覆盖主清单全部顶层包（按 name 忽略大小写）。"""
    if not _LOCK.is_file():
        # 由 ``test_requirements_lock_exists`` 失败；此处跳过
        return
    main_names = {name for name, _ in _parse_requirements(_MAIN.read_text(encoding="utf-8"))}
    lock_names = set(_parse_lock(_LOCK.read_text(encoding="utf-8")).keys())
    missing = sorted(main_names - lock_names)
    assert not missing, "锁文件未覆盖主清单条目: " + ", ".join(missing)
