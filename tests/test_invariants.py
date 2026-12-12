"""``tests/test_invariants.py`` —— 关键不变量聚合测试入口（Task 13）。

本文件是 Task 13 的 **聚合不变量** 测试，把分散在
``test_idempotency.py`` / ``test_state_machine.py`` /
``test_change_detect.py`` 中的核心不变量集中到一处，作为后续改动的
回归锚点。

三条不变量
==========

1. **幂等键唯一性**：相同 ``(order_id, effective_at, dose_value)`` 多次
   ``compute_idempotency_key`` 必须返回相同 32 字符十六进制串；不同
   ``dose_value`` 必须返回不同 key。
2. **5 态状态机非法转换拒绝**：所有不在 ``ALLOWED_TRANSITIONS`` 中的
   ``(from, to)`` 对必须抛 ``InvalidTransition``，且 **不**触发
   ``audit_hook``。
3. **突变检测阈值边界**：同 ``(patient, drug)`` 连续两次给药剂量相对
   变化，``<30%`` 不触发告警，``≥30%`` 触发告警 ——
   参数化 ``29.9%`` / ``30.0%`` / ``30.1%`` 三档边界。

为什么单独再开一个文件
======================

- 这三条不变量任意一条被破坏都会让产品出现「跑通但改变不了真实业务
  状态」或「状态错乱」的问题，比单一模块 bug 更难定位。
- 跑全量测试时常先看本文件作为「主路径第一道闸」。

依赖
====

- ``icu_polypharmacy_timeline.draft.idempotency`` —— 已有
- ``icu_polypharmacy_timeline.state`` —— 已有
- ``icu_polypharmacy_timeline.merge.change_detect`` —— 已有
- 测试隔离通过 ``conftest.py`` 注入的 ``sys.path`` 完成。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

import polars as pl
import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.normpath(os.path.join(_HERE, "..", "src"))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from icu_polypharmacy_timeline.draft.idempotency import (  # noqa: E402
    IDEMPOTENCY_KEY_LENGTH,
    compute_idempotency_key,
)
from icu_polypharmacy_timeline.merge.align import (  # noqa: E402
    DOSE_JUMP_THRESHOLD_PCT,
    merge_sources,
)
from icu_polypharmacy_timeline.merge.change_detect import (  # noqa: E402
    DOSE_JUMP_ALERT_REASON,
    detect_dose_changes,
)
from icu_polypharmacy_timeline.state import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    InvalidTransition,
    State,
    can_transition,
    transition,
)


# ---------------------------------------------------------------------------
# 测试装置：RecordingAuditHook（与 test_state_machine.py 同款）
# ---------------------------------------------------------------------------


class RecordingAuditHook:
    """把每次 hook 调用追加到 ``self.records``。"""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def __call__(
        self,
        *,
        actor: str,
        entity_type: str,
        entity_id: int,
        from_state: State,
        to_state: State,
        order_id: Optional[str] = None,
        payload_sha256: Optional[str] = None,
        note: Optional[str] = None,
    ) -> None:
        self.records.append(
            {
                "actor": actor,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "from_state": from_state,
                "to_state": to_state,
                "order_id": order_id,
                "payload_sha256": payload_sha256,
                "note": note,
            }
        )


@pytest.fixture
def hook() -> RecordingAuditHook:
    return RecordingAuditHook()


# ---------------------------------------------------------------------------
# 不变量 1 —— 幂等键唯一性
# ---------------------------------------------------------------------------


def test_idempotency_uniqueness() -> None:
    """三段断言：

    1. **相同入参 → 完全相同 key**：多次调用 ``compute_idempotency_key``
       返回的 32 字符十六进制串**逐字符相等**；
    2. **不同 dose → 不同 key**：5.0 vs 5.0001 视为不同资源 → 允许再 POST；
    3. **格式严苛**：长度恰好 32、字符集仅 ``[0-9a-f]``。

    这是 FHIR POST 幂等去重（``ON CONFLICT(idempotency_key) DO NOTHING``）
    的数学基础；key 漂移会让同一给药事件被错误地重复 POST。
    """
    base_args = {
        "order_id": "ORD-INV-1",
        "effective_at": "2026-10-16T11:00:00+08:00",
    }

    # (a) 同入参 → 同 key
    k1 = compute_idempotency_key(dose_value=5.0, **base_args)
    k2 = compute_idempotency_key(dose_value=5.0, **base_args)
    k3 = compute_idempotency_key(dose_value=5.0, **base_args)
    assert k1 == k2 == k3, "相同入参多次计算应得到完全相同的 key"

    # (b) 剂量微变（5.0 → 5.0001，约 0.002% 跳变）→ 不同 key
    k_micro = compute_idempotency_key(dose_value=5.0001, **base_args)
    assert k1 != k_micro, "剂量改变后 key 必须不同（剂量调整 → 视为新资源）"

    # (c) 有效时间微变 → 不同 key
    k_t = compute_idempotency_key(
        dose_value=5.0,
        order_id=base_args["order_id"],
        effective_at="2026-10-16T11:00:01+08:00",  # +1s
    )
    assert k1 != k_t, "effective_at 改变后 key 必须不同"

    # (d) 格式：32 字符十六进制
    assert len(k1) == IDEMPOTENCY_KEY_LENGTH == 32
    assert all(c in "0123456789abcdef" for c in k1), (
        f"key 字符集越界：{k1}"
    )


# ---------------------------------------------------------------------------
# 不变量 2 —— 5 态状态机非法转换拒绝
# ---------------------------------------------------------------------------


def test_state_machine_rejects_illegal_transitions(hook: RecordingAuditHook) -> None:
    """穷举所有 ``(from, to)`` 对：

    - 合法对 → ``transition`` 返回 ``to`` 且 hook 收到 1 条记录；
    - 非法对 → ``transition`` 抛 ``InvalidTransition`` 且 **hook 不增加**。

    「非法不静默改 audit_log」是临床业务安全网：若非法转换被默默接受，
    后续 ERROR 报告 / 等保审计会出现状态错位。
    """
    all_states = list(State)
    legal_seen: list[tuple[State, State]] = []
    illegal_seen: list[tuple[State, State]] = []

    for src in all_states:
        for dst in all_states:
            # 自环既非合法也非「非法」：单独验证其「直接返回 current、不调 hook」
            if src is dst:
                out = transition(
                    src, src,
                    actor="invariants", entity_type="merged_event", entity_id=1,
                    audit_hook=hook,
                )
                assert out is src
                continue

            is_legal = src in ALLOWED_TRANSITIONS and dst in ALLOWED_TRANSITIONS[src]

            if is_legal:
                out = transition(
                    src, dst,
                    actor="invariants", entity_type="merged_event", entity_id=1,
                    audit_hook=hook,
                )
                assert out is dst
                assert can_transition(src, dst) is True
                legal_seen.append((src, dst))
            else:
                with pytest.raises(InvalidTransition) as exc_info:
                    transition(
                        src, dst,
                        actor="invariants", entity_type="merged_event", entity_id=1,
                        audit_hook=hook,
                    )
                assert exc_info.value.current is src
                assert exc_info.value.target is dst
                assert can_transition(src, dst) is False
                illegal_seen.append((src, dst))

    # hook 收到的记录数 == 合法对数（非法转换未触发 hook）
    assert len(hook.records) == len(legal_seen), (
        f"hook 记录数 {len(hook.records)} ≠ 合法对数 {len(legal_seen)}，"
        f"说明非法转换误触发了 audit（不变量破坏）"
    )

    # 至少存在 1 对合法 + 1 对非法（证明测试本身有效）
    assert legal_seen, "应至少存在 1 对合法迁移"
    assert illegal_seen, "应至少存在 1 对非法迁移"


# ---------------------------------------------------------------------------
# 不变量 3 —— 突变检测阈值边界（参数化 29.9 / 30.0 / 30.1）
# ---------------------------------------------------------------------------


PATIENT = "P-INV-002"
ORDER = "ORD-INV-DOP"
ATC = "C01CA04"
DRUG = "Dopamine"
T0 = datetime(2026, 10, 16, 12, 0, 0, tzinfo=timezone.utc)


def _make_two_event_polars(prev_dose: float, curr_dose: float) -> pl.DataFrame:
    """构造一个最小 2 行多源 DataFrame：

    - 行 1（HL7，prev）：dose_value=prev_dose；
    - 行 2（HIS，curr）：dose_value=curr_dose，时间晚 1 分钟。
    """
    hl7 = [
        {
            "source_type": "HL7",
            "message_type": "RAS^O17",
            "control_id": "HL7-INV-1",
            "patient_id": PATIENT,
            "order_id": ORDER,
            "drug_code_atc": ATC,
            "drug_name": DRUG,
            "dose_value": prev_dose,
            "dose_unit": "ug/kg/min",
            "route_code": "IV",
            "effective_at": T0.isoformat(),
            "raw_payload": '{"msh":{"control_id":"HL7-INV-1"}}',
            "parsing_failed": False,
            "parsing_error": None,
        }
    ]
    his = [
        {
            "source_type": "HIS",
            "message_type": "vital_drug_order",
            "control_id": "HIS-INV-1",
            "patient_id": PATIENT,
            "order_id": ORDER,
            "drug_code_atc": ATC,
            "drug_name": DRUG,
            "dose_value": curr_dose,
            "dose_unit": "ug/kg/min",
            "route_code": "IV",
            "effective_at": (T0 + timedelta(minutes=1)).isoformat(),
            "order_start_at": (T0 + timedelta(minutes=1)).isoformat(),
            "order_end_at": (T0 + timedelta(hours=1)).isoformat(),
            "order_status": "active",
            "raw_payload": '{"order_id":"ORD-INV-DOP","seq":1}',
            "parsing_failed": False,
            "parsing_error": None,
        }
    ]
    return merge_sources(hl7, his)


@pytest.mark.parametrize(
    "prev,curr,should_alert",
    [
        # 边界以下 0.1pp → 不触发
        pytest.param(10.0, 10.0 * 1.299, False, id="below_threshold_29.9pct"),
        # 边界 +0.0pp → 触发（≥ 阈值）
        pytest.param(10.0, 10.0 * 1.300, True, id="at_threshold_30.0pct"),
        # 边界 +0.1pp → 触发
        pytest.param(10.0, 10.0 * 1.301, True, id="above_threshold_30.1pct"),
    ],
)
def test_change_detect_threshold_boundary(
    prev: float, curr: float, should_alert: bool
) -> None:
    """同一 ``(patient, drug)`` 两次给药，相对变化 < 30% 不告警、≥ 30% 告警。

    阈值常量 ``DOSE_JUMP_THRESHOLD_PCT == 0.30``（``merge/align.py``）；
    告警字面量 ``DOSE_JUMP_ALERT_REASON == "DOSE_JUMP_30PCT"``。

    边界点（30.0%）由 **测试本身** 守住，不依赖具体数值巧合：
    任意把阈值从 0.30 改成 0.299 或 0.301 都会让本测试的某一行失败。
    """
    df = _make_two_event_polars(prev_dose=prev, curr_dose=curr)
    assert df.height == 2

    detected = detect_dose_changes(df)
    assert detected.height == 2

    alerts = detected.get_column("alert").to_list()
    reasons = detected.get_column("alert_reason").to_list()

    # 首行：prev_dose=null → 必然 alert=0 / reason=None
    assert alerts[0] == 0
    assert reasons[0] is None

    # 第二行：按参数化期望
    if should_alert:
        assert alerts[1] == 1, (
            f"prev={prev} curr={curr} ({(curr - prev) / prev * 100:.2f}%) "
            f"应触发告警，实际 alert={alerts[1]}"
        )
        assert reasons[1] == DOSE_JUMP_ALERT_REASON
    else:
        assert alerts[1] == 0, (
            f"prev={prev} curr={curr} ({(curr - prev) / prev * 100:.2f}%) "
            f"应**不**触发告警，实际 alert={alerts[1]}"
        )
        assert reasons[1] is None

    # 阈值常量守恒：若有人把 DOSE_JUMP_THRESHOLD_PCT 改成 0.299 或 0.31，
    # 参数化矩阵的「at_threshold」一行会立刻失败。
    assert DOSE_JUMP_THRESHOLD_PCT == 0.30
