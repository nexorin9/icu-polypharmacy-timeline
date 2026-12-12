"""5 态状态机单元测试。

所有测试**不依赖 SQLite**：通过注入 ``audit_hook`` 替换默认的
``db.write_audit_log`` 调用，保证状态机模块可独立验收。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Optional

import pytest

# 把 src/ 加入 sys.path（与 conftest.py 一致；显式冗余以便单跑该文件）
_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.normpath(os.path.join(_HERE, "..", "src"))
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from icu_polypharmacy_timeline.state import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    AuditHook,
    InvalidTransition,
    NAME_TO_STATE,
    STATE_NAMES,
    TERMINAL_STATES,
    State,
    can_transition,
    is_terminal,
    reachable_from,
    state_from_name,
    transition,
)


# ---------------------------------------------------------------------------
# 测试装置：记录型 audit_hook（不写 DB，只收集调用）
# ---------------------------------------------------------------------------


class RecordingAuditHook:
    """把每次 hook 调用追加到 ``self.records``。"""

    def __init__(self, *, raise_on_call: Optional[Exception] = None) -> None:
        self.records: list[dict[str, Any]] = []
        self._raise = raise_on_call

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
        if self._raise is not None:
            raise self._raise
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
# 1) 枚举 / 名称映射
# ---------------------------------------------------------------------------


def test_state_enum_has_5_members() -> None:
    """State IntEnum 恰含 5 态。"""
    assert {s.name for s in State} == {
        "COLLECTED",
        "MERGED",
        "PENDING_CONFIRM",
        "CONFIRMED",
        "WRITE_FAILED",
    }


def test_state_int_values_are_distinct_and_ordered() -> None:
    """枚举值两两不同且按设计顺序 1-5。"""
    values = [int(s) for s in State]
    assert values == [1, 2, 3, 4, 5]
    assert len(set(values)) == 5


def test_state_names_round_trip() -> None:
    """State ↔ 字符串名 双向一致。"""
    for s in State:
        assert STATE_NAMES[s] == s.name
        assert NAME_TO_STATE[s.name] is s


def test_state_from_name_rejects_unknown() -> None:
    """非法字符串抛 ValueError。"""
    with pytest.raises(ValueError):
        state_from_name("UNKNOWN")
    with pytest.raises(ValueError):
        state_from_name("merged")  # 大小写敏感
    with pytest.raises(ValueError):
        state_from_name("")


# ---------------------------------------------------------------------------
# 2) can_transition 谓词
# ---------------------------------------------------------------------------


def test_can_transition_accepts_all_allowed_pairs() -> None:
    """ALLOWED_TRANSITIONS 中每一对 (src, dst) 都应被 can_transition 接受。"""
    for src, dsts in ALLOWED_TRANSITIONS.items():
        for dst in dsts:
            assert can_transition(src, dst), f"{src}→{dst} 应合法"
            assert can_transition(src, dst) is True


def test_can_transition_rejects_cross_product() -> None:
    """不在 ALLOWED_TRANSITIONS 中的对必须被拒绝（穷举检查）。"""
    all_states = set(State)
    for src in all_states:
        allowed = ALLOWED_TRANSITIONS.get(src, frozenset())
        for dst in all_states - allowed - {src}:  # 排除自环 + 合法
            assert not can_transition(src, dst), f"{src}→{dst} 应被拒绝"


def test_can_transition_self_loop_is_false() -> None:
    """自环不在 ALLOWED_TRANSITIONS 中（迁移语义要求 from != to）。"""
    for s in State:
        # 自环既不在 ALLOWED_TRANSITIONS[s] 中
        assert s not in ALLOWED_TRANSITIONS.get(s, frozenset())


# ---------------------------------------------------------------------------
# 3) is_terminal
# ---------------------------------------------------------------------------


def test_is_terminal_matches_allowed_transitions_empty() -> None:
    """终态 = 没有任何出向迁移的状态。"""
    expected = {s for s, dsts in ALLOWED_TRANSITIONS.items() if not dsts}
    assert TERMINAL_STATES == frozenset(expected)
    for s in State:
        assert is_terminal(s) == (s in expected)


def test_confirmed_is_terminal() -> None:
    """已确认 = 事实已落库，不应再迁移。"""
    assert is_terminal(State.CONFIRMED)


def test_write_failed_is_not_terminal() -> None:
    """WRITE_FAILED 不是终态：允许 → MERGED 重试。"""
    assert not is_terminal(State.WRITE_FAILED)
    assert State.MERGED in ALLOWED_TRANSITIONS[State.WRITE_FAILED]


# ---------------------------------------------------------------------------
# 4) 合法 transition() 通过 + 触发 audit_hook
# ---------------------------------------------------------------------------


def test_transition_returns_target_and_calls_hook(hook: RecordingAuditHook) -> None:
    """合法迁移返回新态并调用 audit_hook。"""
    new = transition(
        State.COLLECTED,
        State.MERGED,
        actor="align",
        entity_type="merged_event",
        entity_id=42,
        order_id="ORD-1",
        audit_hook=hook,
    )
    assert new is State.MERGED
    assert len(hook.records) == 1
    rec = hook.records[0]
    assert rec["actor"] == "align"
    assert rec["entity_type"] == "merged_event"
    assert rec["entity_id"] == 42
    assert rec["from_state"] is State.COLLECTED
    assert rec["to_state"] is State.MERGED
    assert rec["order_id"] == "ORD-1"
    assert rec["payload_sha256"] is None
    assert rec["note"] is None


def test_transition_carries_optional_fields(hook: RecordingAuditHook) -> None:
    """payload_sha256 / note 透传。"""
    transition(
        State.PENDING_CONFIRM,
        State.CONFIRMED,
        actor="pharmacist",
        entity_type="confirmed_event",
        entity_id=7,
        order_id="ORD-7",
        payload_sha256="deadbeef" * 8,
        note="fhir_post_2xx",
        audit_hook=hook,
    )
    rec = hook.records[0]
    assert rec["payload_sha256"] == "deadbeef" * 8
    assert rec["note"] == "fhir_post_2xx"


@pytest.mark.parametrize(
    "src,dst,actor",
    [
        (State.COLLECTED, State.MERGED, "align"),
        (State.MERGED, State.PENDING_CONFIRM, "align"),
        (State.MERGED, State.COLLECTED, "align"),  # 反向：重跑合并
        (State.PENDING_CONFIRM, State.CONFIRMED, "pharmacist"),
        (State.PENDING_CONFIRM, State.WRITE_FAILED, "fhir_post"),
        (State.PENDING_CONFIRM, State.MERGED, "pharmacist"),  # 驳回
        (State.WRITE_FAILED, State.MERGED, "fhir_post"),  # 重试
    ],
)
def test_transition_all_allowed_pairs(
    src: State, dst: State, actor: str, hook: RecordingAuditHook
) -> None:
    """穷举所有合法迁移路径，均能通过且 hook 记录正确。"""
    new = transition(
        src, dst,
        actor=actor, entity_type="merged_event", entity_id=1,
        audit_hook=hook,
    )
    assert new is dst
    assert hook.records[-1]["from_state"] is src
    assert hook.records[-1]["to_state"] is dst


# ---------------------------------------------------------------------------
# 5) 非法 transition() 抛 InvalidTransition + 不调用 hook
# ---------------------------------------------------------------------------


def test_transition_illegal_pair_raises(hook: RecordingAuditHook) -> None:
    """跨过 ALLOWED_TRANSITIONS 的迁移抛 InvalidTransition。"""
    with pytest.raises(InvalidTransition) as exc_info:
        transition(
            State.COLLECTED, State.CONFIRMED,
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
    assert exc_info.value.current is State.COLLECTED
    assert exc_info.value.target is State.CONFIRMED
    # 非法迁移不应触发审计
    assert hook.records == []


def test_transition_terminal_raises_with_helpful_msg(
    hook: RecordingAuditHook,
) -> None:
    """终态作为 source 时抛 InvalidTransition，错误信息提示「终态」。"""
    with pytest.raises(InvalidTransition) as exc_info:
        transition(
            State.CONFIRMED, State.WRITE_FAILED,
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
    msg = str(exc_info.value)
    assert "CONFIRMED" in msg
    assert "WRITE_FAILED" in msg
    assert "终态" in msg  # 终态提示


def test_transition_terminal_rejects_all_targets(hook: RecordingAuditHook) -> None:
    """CONFIRMED 不可向任何其他态迁移（终态）。"""
    for tgt in State:
        if tgt is State.CONFIRMED:
            continue
        with pytest.raises(InvalidTransition):
            transition(
                State.CONFIRMED, tgt,
                actor="x", entity_type="merged_event", entity_id=1,
                audit_hook=hook,
            )


def test_transition_invalid_message_lists_allowed(
    hook: RecordingAuditHook,
) -> None:
    """非终态非法迁移时，错误信息应列出合法目标态。"""
    with pytest.raises(InvalidTransition) as exc_info:
        transition(
            State.MERGED, State.CONFIRMED,  # MERGED 不可直达 CONFIRMED
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
    msg = str(exc_info.value)
    # MERGED 合法目标只有 PENDING_CONFIRM 与 COLLECTED
    assert "PENDING_CONFIRM" in msg
    assert "COLLECTED" in msg


def test_transition_self_loop_returns_same_without_hook(
    hook: RecordingAuditHook,
) -> None:
    """自环（from == to）不是迁移：直接返回 current，不调用 hook。"""
    for s in State:
        out = transition(
            s, s,
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
        assert out is s
    # 全部自环均不应触发 hook
    assert hook.records == []


# ---------------------------------------------------------------------------
# 6) 类型校验
# ---------------------------------------------------------------------------


def test_transition_rejects_non_state_current(hook: RecordingAuditHook) -> None:
    """current 非 State 枚举 → TypeError。"""
    with pytest.raises(TypeError):
        transition(
            "COLLECTED", State.MERGED,  # type: ignore[arg-type]
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )


def test_transition_rejects_non_state_target(hook: RecordingAuditHook) -> None:
    """target 非 State 枚举 → TypeError。"""
    with pytest.raises(TypeError):
        transition(
            State.COLLECTED, "MERGED",  # type: ignore[arg-type]
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )


# ---------------------------------------------------------------------------
# 7) audit_hook 异常向上传播（迁移事实不静默丢失）
# ---------------------------------------------------------------------------


def test_audit_hook_exception_propagates() -> None:
    """审计失败时异常必须抛出，调用方需回滚业务状态。"""
    boom = RecordingAuditHook(raise_on_call=RuntimeError("audit db down"))
    with pytest.raises(RuntimeError, match="audit db down"):
        transition(
            State.COLLECTED, State.MERGED,
            actor="align", entity_type="merged_event", entity_id=1,
            audit_hook=boom,
        )


# ---------------------------------------------------------------------------
# 8) reachable_from 与 ALLOWED_TRANSITIONS 一致
# ---------------------------------------------------------------------------


def test_reachable_from_includes_self() -> None:
    """可达性必含自身。"""
    for s in State:
        assert s in reachable_from(s)


def test_reachable_from_terminal_is_self_only() -> None:
    """终态的可达集只有自己。"""
    for s in TERMINAL_STATES:
        assert reachable_from(s) == frozenset({s})


def test_reachable_from_collected_covers_whole_graph() -> None:
    """COLLECTED 出发可经 MERGED → PENDING_CONFIRM → CONFIRMED/WRITE_FAILED → MERGED
    覆盖全部 5 态。"""
    reach = reachable_from(State.COLLECTED)
    assert reach == frozenset(State)


def test_reachable_from_merged_excludes_self_loop_only() -> None:
    """MERGED 出发：可达集 = {MERGED, PENDING_CONFIRM, COLLECTED, CONFIRMED, WRITE_FAILED}。"""
    reach = reachable_from(State.MERGED)
    assert reach == frozenset(State)


def test_reachable_from_pending_confirm_reaches_all() -> None:
    """PENDING_CONFIRM 可经 CONFIRMED / WRITE_FAILED → MERGED 覆盖全图。"""
    reach = reachable_from(State.PENDING_CONFIRM)
    assert reach == frozenset(State)


def test_reachable_from_write_failed_covers_all() -> None:
    """WRITE_FAILED → MERGED → PENDING_CONFIRM → ... 覆盖全图。"""
    reach = reachable_from(State.WRITE_FAILED)
    assert reach == frozenset(State)


def test_reachable_from_matches_manual_traversal() -> None:
    """reachable_from 的 BFS 结果与手工按 ALLOWED_TRANSITIONS 遍历一致。"""
    def manual(s: State) -> frozenset[State]:
        seen = {s}
        stack = [s]
        while stack:
            cur = stack.pop()
            for nxt in ALLOWED_TRANSITIONS.get(cur, frozenset()):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return frozenset(seen)

    for s in State:
        assert reachable_from(s) == manual(s), f"reachable_from({s}) 不一致"


# ---------------------------------------------------------------------------
# 9) 默认 audit_hook 绑定（仅在注入为 None 时惰性绑定 db.write_audit_log）
# ---------------------------------------------------------------------------


def test_default_audit_hook_is_lazy_bound() -> None:
    """调用 transition(audit_hook=None) 不应抛 ImportError；底层是惰性绑定的 db 钩子。"""
    # 不需要真正写库：用一个不存在的 entity_id 时仍会调 write_audit_log（无副作用）。
    # 改用更轻的检查：直接调 transition，验证 _default_audit_hook 不为 None。
    from icu_polypharmacy_timeline import state as sm

    sm._default_audit_hook = None  # 重置
    hook = sm._get_default_audit_hook()
    assert hook is not None
    # 二次调用返回同一个对象（缓存）
    assert sm._get_default_audit_hook() is hook
    # 签名兼容：调用时只检查 callable
    assert callable(hook)


# ---------------------------------------------------------------------------
# 10) 25 个 (from, to) 状态对参数化深测
# ---------------------------------------------------------------------------
#
# 把 5 态笛卡尔积 5×5 = 25 个 (from, to) 全部参数化：
# - 合法对（ALLOWED_TRANSITIONS 中存在）→ transition() 必须成功并触发 audit_hook
# - 非法对（不在表中）→ 必须抛 InvalidTransition，且不触发 audit_hook
# - 自环（from == to）→ 视为非迁移：直接返回 current、不触发 audit_hook
#
# 双重保证：既验证 can_transition 与 transition 行为一致，
# 又验证 transition 在所有 25 个组合上的契约（成功路径走 hook、失败路径抛异常）。

_ALL_STATE_PAIRS = [
    (src, dst)
    for src in State
    for dst in State
]


@pytest.mark.parametrize("src,dst", _ALL_STATE_PAIRS)
def test_all_state_pairs_parameterized(
    src: State, dst: State, hook: RecordingAuditHook
) -> None:
    """25 个 (from, to) 状态对：合法走 hook、非法抛 InvalidTransition、自环短路。

    用 ``pytest.raises(None)`` 上下文管理器实现「成功或失败」二选一断言。
    """
    expected_legal = can_transition(src, dst)
    is_self_loop = src is dst
    initial_hook_len = len(hook.records)

    if is_self_loop:
        # 自环：transition() 应直接返回 current，不抛、不写 hook
        out = transition(
            src, dst,
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
        assert out is src
        assert len(hook.records) == initial_hook_len, (
            f"自环 {src}→{dst} 不应触发 audit_hook"
        )
        return

    if expected_legal:
        # 合法：成功返回 dst，并写一条 hook
        out = transition(
            src, dst,
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
        assert out is dst
        assert len(hook.records) == initial_hook_len + 1
        rec = hook.records[-1]
        assert rec["from_state"] is src
        assert rec["to_state"] is dst
    else:
        # 非法：抛 InvalidTransition、不写 hook
        with pytest.raises(InvalidTransition) as exc_info:
            transition(
                src, dst,
                actor="x", entity_type="merged_event", entity_id=1,
                audit_hook=hook,
            )
        assert exc_info.value.current is src
        assert exc_info.value.target is dst
        assert len(hook.records) == initial_hook_len, (
            f"非法迁移 {src}→{dst} 不应触发 audit_hook"
        )


# ---------------------------------------------------------------------------
# 11) 终态（含 WRITE_FAILED 的「非终态但唯一重试」语义）不可再迁移深测
# ---------------------------------------------------------------------------
#
# 真正的终态：CONFIRMED（落库事实，禁止任何重写）。
# 准终态：WRITE_FAILED（无正常出向，仅允许 → MERGED 重走合并）。
# 本测试同时覆盖这两类，并断言「非合法出向」一律抛 InvalidTransition 且不写 hook。


@pytest.mark.parametrize("src", [State.CONFIRMED, State.WRITE_FAILED])
def test_terminal_states_cannot_transition(
    src: State, hook: RecordingAuditHook
) -> None:
    """CONFIRMED 是真终态（任何出向抛 InvalidTransition）；
    WRITE_FAILED 仅允许 → MERGED 重试，其他出向全部抛 InvalidTransition。"""
    legal_targets = ALLOWED_TRANSITIONS[src]
    for tgt in State:
        if tgt is src:
            continue  # 自环走 test_all_state_pairs_parameterized
        initial_len = len(hook.records)
        if tgt in legal_targets:
            # 合法出向：例如 WRITE_FAILED → MERGED
            out = transition(
                src, tgt,
                actor="x", entity_type="failed_event" if src is State.WRITE_FAILED else "confirmed_event",
                entity_id=1,
                audit_hook=hook,
            )
            assert out is tgt
            assert len(hook.records) == initial_len + 1
        else:
            # 任何非合法出向：抛 InvalidTransition、不写 hook
            with pytest.raises(InvalidTransition) as exc_info:
                transition(
                    src, tgt,
                    actor="x", entity_type="failed_event" if src is State.WRITE_FAILED else "confirmed_event",
                    entity_id=1,
                    audit_hook=hook,
                )
            assert exc_info.value.current is src
            assert exc_info.value.target is tgt
            assert len(hook.records) == initial_len, (
                f"{src}→{tgt}（非法）不应触发 audit_hook"
            )


def test_confirmed_is_pure_terminal_no_legal_exit() -> None:
    """CONFIRMED 的合法出向集合必为空（真终态）。"""
    assert ALLOWED_TRANSITIONS[State.CONFIRMED] == frozenset()
    assert is_terminal(State.CONFIRMED)
    # 可达集只有自身
    assert reachable_from(State.CONFIRMED) == frozenset({State.CONFIRMED})


def test_write_failed_only_retries_to_merged() -> None:
    """WRITE_FAILED 唯一出向 = MERGED（重走合并层）。"""
    assert ALLOWED_TRANSITIONS[State.WRITE_FAILED] == frozenset({State.MERGED})
    # 不是终态
    assert not is_terminal(State.WRITE_FAILED)
    # 终态集合不含 WRITE_FAILED
    assert State.WRITE_FAILED not in TERMINAL_STATES


# ---------------------------------------------------------------------------
# 12) PENDING_CONFIRM 出向限定
# ---------------------------------------------------------------------------
#
# PENDING_CONFIRM 是 UI 推送草稿后的「待人工 / 待系统回执」中转态：
# - CONFIRMED：FHIR POST 2xx，事实落库
# - WRITE_FAILED：FHIR POST 非 2xx，原始 payload 落 failed_event
# - MERGED：药师驳回，回到合并层
# - COLLECTED：不允许（必须先回到合并层再重跑 align）


def test_pending_confirm_only_exits_to_confirmed_or_write_failed(
    hook: RecordingAuditHook,
) -> None:
    """PENDING_CONFIRM 的合法出向 = {CONFIRMED, WRITE_FAILED, MERGED}；
    其他状态（含 COLLECTED）一律抛 InvalidTransition。"""
    legal_targets = ALLOWED_TRANSITIONS[State.PENDING_CONFIRM]
    # 锁死设计意图：避免无意中扩展出向（如误把 PENDING_CONFIRM → COLLECTED 加进去）
    assert legal_targets == frozenset(
        {State.CONFIRMED, State.WRITE_FAILED, State.MERGED}
    )

    for tgt in State:
        if tgt is State.PENDING_CONFIRM:
            continue
        initial_len = len(hook.records)
        if tgt in legal_targets:
            out = transition(
                State.PENDING_CONFIRM, tgt,
                actor="pharmacist", entity_type="merged_event", entity_id=1,
                audit_hook=hook,
            )
            assert out is tgt
            assert len(hook.records) == initial_len + 1
        else:
            with pytest.raises(InvalidTransition) as exc_info:
                transition(
                    State.PENDING_CONFIRM, tgt,
                    actor="pharmacist", entity_type="merged_event", entity_id=1,
                    audit_hook=hook,
                )
            assert exc_info.value.current is State.PENDING_CONFIRM
            assert exc_info.value.target is tgt
            assert len(hook.records) == initial_len, (
                f"PENDING_CONFIRM→{tgt}（非法）不应触发 audit_hook"
            )


def test_pending_confirm_cannot_skip_to_collected() -> None:
    """PENDING_CONFIRM → COLLECTED 是经典越权路径（不经过合并层直接重新采集）；
    设计上必须禁止。"""
    with pytest.raises(InvalidTransition) as exc_info:
        transition(
            State.PENDING_CONFIRM, State.COLLECTED,
            actor="pharmacist", entity_type="merged_event", entity_id=1,
            audit_hook=hook() if False else hook,  # 走 fixture
        )
    msg = str(exc_info.value)
    assert "PENDING_CONFIRM" in msg
    assert "COLLECTED" in msg
    # 错误信息应列出合法目标，便于排查
    assert "CONFIRMED" in msg
    assert "WRITE_FAILED" in msg
    assert "MERGED" in msg


# ---------------------------------------------------------------------------
# 13) 终态错误信息一致性（深测：所有非法迁移的提示语都不泄漏终态隐私）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "src,tgt",
    [
        (State.CONFIRMED, State.MERGED),
        (State.CONFIRMED, State.COLLECTED),
        (State.CONFIRMED, State.PENDING_CONFIRM),
        (State.CONFIRMED, State.WRITE_FAILED),
    ],
)
def test_confirmed_error_message_says_terminal(
    src: State, tgt: State
) -> None:
    """CONFIRMED → 任何状态的错误信息都应明示「终态」语义。"""
    with pytest.raises(InvalidTransition) as exc_info:
        transition(
            src, tgt,
            actor="x", entity_type="merged_event", entity_id=1,
        )
    msg = str(exc_info.value)
    assert "CONFIRMED" in msg
    assert STATE_NAMES[tgt] in msg
    assert "终态" in msg  # 终态提示
    # 终态情况下，allowed 应为空
    assert exc_info.value.allowed == frozenset()


# ---------------------------------------------------------------------------
# 14) ALLOWED_TRANSITIONS 自检（防 ALLOWED 改动打破既有不变式）
# ---------------------------------------------------------------------------


def test_allowed_transitions_invariants() -> None:
    """锁定 ALLOWED_TRANSITIONS 的结构性不变式。"""
    # 1) 5 态键全覆盖
    assert set(ALLOWED_TRANSITIONS.keys()) == set(State)
    # 2) 值都是 frozenset
    for src, dsts in ALLOWED_TRANSITIONS.items():
        assert isinstance(dsts, frozenset)
    # 3) 任何 dst 都属于 State
    for src, dsts in ALLOWED_TRANSITIONS.items():
        for dst in dsts:
            assert isinstance(dst, State)
    # 4) 终态集合与 ALLOWED_TRANSITIONS 中空集一一对应
    expected_terminal = frozenset(
        s for s, dsts in ALLOWED_TRANSITIONS.items() if not dsts
    )
    assert TERMINAL_STATES == expected_terminal
    # 5) 至少一个非终态必须能到达任一终态（保证图连通）
    for terminal in TERMINAL_STATES:
        reachable = False
        for src in State:
            if src is terminal:
                continue
            if terminal in reachable_from(src):
                reachable = True
                break
        assert reachable, f"没有任何状态能到达终态 {terminal}"


# ---------------------------------------------------------------------------
# 15) can_transition 与 transition 行为完全一致
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("src,dst", _ALL_STATE_PAIRS)
def test_can_transition_matches_transition_observable(
    src: State, dst: State, hook: RecordingAuditHook
) -> None:
    """can_transition 谓词与 transition 实际行为**逐对**一致。
    防止出现「can_transition 允许但 transition 抛」或反向的不一致。"""
    if src is dst:
        # 自环：can_transition 返回 False，但 transition 不抛（直接返回 current）
        assert not can_transition(src, dst)
        return

    expected = can_transition(src, dst)
    initial_len = len(hook.records)
    if expected:
        out = transition(
            src, dst,
            actor="x", entity_type="merged_event", entity_id=1,
            audit_hook=hook,
        )
        assert out is dst
        assert len(hook.records) == initial_len + 1
    else:
        with pytest.raises(InvalidTransition):
            transition(
                src, dst,
                actor="x", entity_type="merged_event", entity_id=1,
                audit_hook=hook,
            )
        assert len(hook.records) == initial_len
