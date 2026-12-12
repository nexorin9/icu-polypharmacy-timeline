"""幂等键 —— ``MedicationAdministration.identifier`` 的 SHA-256 哈希。

**核心职责**

把 ``(order_id, effective_at, dose_value)`` 三元组映射成一段稳定的、足够短
（32 字符）的十六进制串，作为 FHIR
``MedicationAdministration.identifier[0].value`` 字段值（spec.md 第 2.3 节
「去重」）。服务端据此拒绝重复 POST；本端数据库 ``confirmed_event.idempotency_key``
字段亦用同一字符串作唯一约束，避免双写。

**为什么不复用 ``merge/align.py`` 的窗口逻辑**

``merge/align`` 关心的是「相邻两事件之间的 dose_delta_pct / time_delta_min」，
输出的是 1 个事件对应 1 个时间窗口；本模块关心的是「**这次要 FHIR POST 的资源
是不是上次已经推过的**」，判定口径是 1 个资源对应 1 个去重键——两者关心粒度
不同，强行复用会让「窗口内重发检测」和「资源级去重检测」耦合。

**哈希口径**

- 算法：SHA-256（``hashlib.sha256``）；
- 输入拼接顺序：``f"{order_id}|{effective_at}|{dose_value}"``（用 ``|`` 拼接
  避免边界模糊，例如 ``order_id="A"`` + ``effective_at="B"`` 与
  ``order_id="A|"`` + ``effective_at="B"`` 在无分隔符时会撞 key）；
- 输出长度：``IDEMPOTENCY_KEY_LENGTH = 32``（即 128 bit）——对 ICU 一天几千
  条给药事件的体量，**生日碰撞概率 < 1e-18**（2^128 ≈ 3.4e38），远低于
  「同一 order_id 同一 effective_at 出现两次」的人工操作错误率，可放心使用。

**边界**

1. ``order_id`` / ``effective_at`` / ``dose_value`` 任一为 ``None`` → 返回
   ``""``，由调用方决定是否跳过 POST（与 ``confirmed_event.idempotency_key``
   的非空约束保持一致；空串入库会触发唯一约束违反，便于事故定位）；
2. ``dose_value`` 为 ``float("nan")`` → 返回 ``""``（同上，避免哈希结果不可重现）；
3. ``effective_at`` 为非字符串（如 ``datetime``）→ 强制 ``str(...)`` 序列化；
   接受 ISO 8601 串或 ``datetime`` 对象，不校验格式（容错：上游负责规范）。
"""
from __future__ import annotations

import hashlib
from icu_polypharmacy_timeline.log import get_logger
import math
from typing import Union


logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------


# 哈希输出截断长度（spec.md 第 2.3 节固定 32 字符）
IDEMPOTENCY_KEY_LENGTH: int = 32

# 输入拼接分隔符
_FIELD_SEPARATOR: str = "|"


# ---------------------------------------------------------------------------
# 核心 API
# ---------------------------------------------------------------------------


def compute_idempotency_key(
    order_id: Union[str, None],
    effective_at: Union[str, None],
    dose_value: Union[float, int, None],
) -> str:
    """算 ``(order_id, effective_at, dose_value)`` 的幂等键。

    参数
    ----
    order_id : str | None
        HIS 医嘱号；HL7 路径可能为空串（兼容）。
    effective_at : str | None
        给药有效时间；ISO 8601 字符串，或 ``datetime``（自动 ``str()``）。
    dose_value : float | int | None
        剂量数值；None 或 NaN → 返回 ``""``。

    返回
    ----
    32 字符十六进制串（SHA-256 前 32 字符）；入参异常时返回 ``""``。
    """
    if order_id is None or effective_at is None or dose_value is None:
        return ""

    # NaN 容错：float("nan") != float("nan")，哈希值会因 NaN 位模式而抖动
    if isinstance(dose_value, float) and math.isnan(dose_value):
        return ""

    # 强制 str 序列化（datetime / pandas Timestamp 等）
    eff_str = effective_at if isinstance(effective_at, str) else str(effective_at)
    dose_str = (
        dose_value if isinstance(dose_value, str) else _format_dose(dose_value)
    )
    payload = f"{order_id}{_FIELD_SEPARATOR}{eff_str}{_FIELD_SEPARATOR}{dose_str}"

    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return digest[:IDEMPOTENCY_KEY_LENGTH]


def _format_dose(value: Union[float, int]) -> str:
    """``dose_value`` 序列化为稳定字符串。

    之所以手工格式化而不是直接 ``str(value)``：避免
    ``str(0.1 + 0.2) == "0.30000000000000004"`` 这类浮点尾数抖动导致
    「同一逻辑剂量 0.3 在不同来源算成不同哈希」。本函数用定点表示：

    - 整型 → ``str(int)``；
    - 浮点 → ``f"{value:.6f}"``（6 位小数覆盖 ICU 常用 mg / mL / U 量级），
      末尾 ``0`` 与 ``.`` 去掉，保留可重现的短串。
    """
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        s = f"{value:.6f}".rstrip("0").rstrip(".")
        return s if s else "0"
    return str(value)


__all__ = [
    "compute_idempotency_key",
    "IDEMPOTENCY_KEY_LENGTH",
]
