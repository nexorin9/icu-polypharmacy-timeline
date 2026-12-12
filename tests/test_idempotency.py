"""``draft/idempotency.py`` 测试：幂等键 SHA-256 前 32 字符十六进制。"""
from __future__ import annotations

import math
import random
from collections import Counter

from icu_polypharmacy_timeline.draft.idempotency import (
    IDEMPOTENCY_KEY_LENGTH,
    compute_idempotency_key,
)


# ---------------------------------------------------------------------------
# 测试 1：相同入参 → 相同 key
# ---------------------------------------------------------------------------


def test_same_inputs_same_key() -> None:
    """完全相同的 ``(order_id, effective_at, dose_value)`` 必须算出相同 key。"""
    a = compute_idempotency_key(
        order_id="ORD-987654",
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=5.0,
    )
    b = compute_idempotency_key(
        order_id="ORD-987654",
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=5.0,
    )
    assert a == b
    assert a != ""


# ---------------------------------------------------------------------------
# 测试 2：剂量不同 → key 不同
# ---------------------------------------------------------------------------


def test_different_dose_different_key() -> None:
    """``dose_value`` 变化必须产生不同 key（剂量调整 → 视为新资源 → 允许再 POST）。"""
    base = compute_idempotency_key(
        order_id="ORD-987654",
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=5.0,
    )
    bumped = compute_idempotency_key(
        order_id="ORD-987654",
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=7.0,  # 5 → 7 = 40% 突变
    )
    assert base != bumped
    assert bumped != ""


# ---------------------------------------------------------------------------
# 测试 3：key 必须是 32 字符十六进制
# ---------------------------------------------------------------------------


def test_key_is_32_hex_chars() -> None:
    """key 长度固定 32 字符，仅含 ``[0-9a-f]``。"""
    key = compute_idempotency_key(
        order_id="ORD-987654",
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=5.0,
    )
    assert len(key) == IDEMPOTENCY_KEY_LENGTH == 32
    assert all(c in "0123456789abcdef" for c in key)


# ---------------------------------------------------------------------------
# 补充：order_id 缺失 → 空串
# ---------------------------------------------------------------------------


def test_missing_order_id_returns_empty() -> None:
    """``order_id=None`` 必须返回 ``""``（不抛异常），便于调用方走「跳过 POST」。"""
    key = compute_idempotency_key(
        order_id=None,
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=5.0,
    )
    assert key == ""


# ---------------------------------------------------------------------------
# 补充：dose_value 为 NaN → 空串
# ---------------------------------------------------------------------------


def test_nan_dose_returns_empty() -> None:
    """``dose_value=float('nan')`` 必须返回 ``""``（NaN 哈希不可重现）。"""
    key = compute_idempotency_key(
        order_id="ORD-987654",
        effective_at="2026-10-16T09:31:00+08:00",
        dose_value=float("nan"),
    )
    assert key == ""


# ---------------------------------------------------------------------------
# 补充：边界分隔符（order_id='A|' vs 'A'）
# ---------------------------------------------------------------------------


def test_field_separator_prevents_collision() -> None:
    """``order_id='A|'`` + ``effective_at='B'`` 与 ``order_id='A'`` +
    ``effective_at='B|...'`` 因 ``|`` 分隔符不撞 key。"""
    k1 = compute_idempotency_key(
        order_id="A|",
        effective_at="B",
        dose_value=1.0,
    )
    k2 = compute_idempotency_key(
        order_id="A",
        effective_at="B|0",
        dose_value=1.0,
    )
    assert k1 != k2


# ---------------------------------------------------------------------------
# 压力测试 1：10k 随机组合无碰撞
# ---------------------------------------------------------------------------


def _gen_random_event(rng: random.Random) -> tuple[str, str, float]:
    """生成一个随机的 ``(order_id, effective_at, dose_value)`` 三元组。

    范围参考 ICU 一天给药事件分布：

    - ``order_id``：``ORD-00001``..``ORD-65535``（5 位十进制，覆盖真实医嘱号密度）；
    - ``effective_at``：2026-10-16 当天任意 1 秒（24h × 3600 = 86 400 取样点）；
    - ``dose_value``：0.5..50.0 浮点（mg / mL / U 量级，3 位小数）。

    入参 ``rng`` 用于固定随机种子，便于回归重放。
    """
    order_id = f"ORD-{rng.randint(1, 65_535):05d}"
    seconds = rng.randint(0, 86_400)
    hh, rem = divmod(seconds, 3600)
    mm, ss = divmod(rem, 60)
    effective_at = f"2026-10-16T{hh:02d}:{mm:02d}:{ss:02d}+08:00"
    dose = round(rng.uniform(0.5, 50.0), 3)
    return order_id, effective_at, dose


def test_10k_random_combos_unique() -> None:
    """10k 随机组合必须产生 10k 唯一 key。

    哈希空间 2^128 ≈ 3.4e38；10k 样本下生日碰撞概率 ≈ 1e-30，
    在 ICU 一日 1 万条给药事件体量下应 100% 唯一。
    """
    rng = random.Random(0x1C0DE7A)  # 固定 seed，可重放
    keys: set[str] = set()
    combos: set[tuple[str, str, float]] = set()
    for _ in range(10_000):
        order_id, effective_at, dose = _gen_random_event(rng)
        # 自身组合唯一（测试夹具层保证，不是被测对象）
        combo = (order_id, effective_at, dose)
        assert combo not in combos, "测试夹具中三元组自身重复（与被测代码无关）"
        combos.add(combo)

        key = compute_idempotency_key(order_id, effective_at, dose)
        assert key != "", "随机生成的有效三元组不应返回空串"
        keys.add(key)

    assert len(keys) == 10_000, f"哈希碰撞：unique={len(keys)}，期望 10_000"


# ---------------------------------------------------------------------------
# 压力测试 2：哈希前缀分布近似均匀（卡方检验，df=255，p > 0.05）
# ---------------------------------------------------------------------------


def _chi2_survival(chi2: float, df: int) -> float:
    """卡方分布上尾 P(Chi2(df) ≥ x)，即 1 - CDF。

    使用 Numerical Recipes（Press et al.）的「正则化不完全 Gamma」算法：

    - ``_gser(a, x)``：级数展开，适用于 ``x < a + 1``；
    - ``_gcf(a, x)``：连分式展开，适用于 ``x ≥ a + 1``。

    不依赖 scipy / numpy；只用标准库 ``math.lgamma``。本测试运行环境
    Python 3.10 无 ``math.gammainc``（3.12 才引入），故自带实现。
    """
    if chi2 <= 0:
        return 1.0

    a = df / 2.0
    x = chi2 / 2.0

    if x < a + 1.0:
        # 级数展开版 P(a, x)，P = 1 - Q
        ap = a
        series = 1.0 / a
        delta = series
        for _ in range(300):
            ap += 1.0
            delta *= x / ap
            series += delta
            if abs(delta) < abs(series) * 1e-15:
                break
        p = series * math.exp(-x + a * math.log(x) - math.lgamma(a))
        return 1.0 - p
    else:
        # 连分式版 Q(a, x)（Modified Lentz）
        f = 1e-30
        c = 1e-30
        d = 1.0 / x
        h = d
        b = x + 1.0 - a
        for i in range(1, 300):
            an = -i * (i - a)
            b += 2.0
            d = an * d + b
            if abs(d) < 1e-30:
                d = 1e-30
            c = b + an / c
            if abs(c) < 1e-30:
                c = 1e-30
            d = 1.0 / d
            delta = d * c
            h *= delta
            if abs(delta - 1.0) < 1e-15:
                break
        return math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def test_hash_prefix_distribution_chi_square() -> None:
    """10k 样本的哈希前 2 字符（256 bins，期望 ~39/bin）分布近似均匀。

    完整 32 字符 hex 哈希前 8 字符覆盖 16^8 ≈ 4.3e9 空间，10k 样本
    在该空间下几乎所有桶为空，卡方检验要求每桶期望 ≥ 5 才统计有效，
    故用前 2 字符（16^2 = 256 bins，期望 ≈ 39/bin）做粗粒度均匀性检验。

    假设 H0 = 均匀分布；alpha = 0.05；df = 255。
    p-value 通过标准库 ``math.gammainc`` 计算上尾（不依赖 scipy）。
    """
    rng = random.Random(0xC0FFEE5)
    prefixes: list[str] = []
    for _ in range(10_000):
        order_id, effective_at, dose = _gen_random_event(rng)
        key = compute_idempotency_key(order_id, effective_at, dose)
        prefixes.append(key[:2])

    counter = Counter(prefixes)
    n_bins = 256
    expected = 10_000 / n_bins
    observed = list(counter.values())
    chi2 = sum((o - expected) ** 2 / expected for o in observed)
    df = n_bins - 1

    # 卡方上尾 P(Chi2(df) >= chi2)，用 _chi2_survival 自实现（不用 scipy）
    p_value = _chi2_survival(chi2, df)

    assert p_value > 0.05, (
        f"哈希前缀分布偏离均匀："
        f"chi2={chi2:.2f}, df={df}, p={p_value:.4f}, "
        f"max_obs={max(observed)}, min_obs={min(observed)}, expected={expected:.1f}"
    )


# ---------------------------------------------------------------------------
# 压力测试 3：同一组合 1000 次结果完全一致（确定性纯函数）
# ---------------------------------------------------------------------------


def test_determinism_1000_iterations() -> None:
    """同一 (order_id, effective_at, dose_value) 重复 1000 次结果完全一致。

    证明 ``compute_idempotency_key`` 是确定性纯函数：没有随机源、
    没有全局状态、没有时间依赖，1000 次连续调用与首次 byte-for-byte 相等。
    """
    combo = ("ORD-00042", "2026-10-16T08:30:00+08:00", 5.0)
    first = compute_idempotency_key(*combo)
    assert first != ""

    for i in range(1_000):
        result = compute_idempotency_key(*combo)
        assert result == first, f"第 {i} 次结果 {result!r} ≠ 首次 {first!r}"
