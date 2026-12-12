"""pytest 全局 conftest —— 把 src/ 加入 sys.path，避免安装包即可测试。"""

from __future__ import annotations

import sys
from pathlib import Path

# 项目根 = 本文件所在目录；src/ 在其下
_ROOT = Path(__file__).resolve().parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
