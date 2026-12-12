"""5 态状态机：应用层迁移合法性守卫。

设计原则
--------
1. **5 态枚举** ``COLLECTED → MERGED → PENDING_CONFIRM → CONFIRMED`` 与异常
   分支 ``WRITE_FAILED`` 集中定义。**SQLite 触发器**（见 ``db.py``）只保证
   ``state`` 字段值在白名单内，**本模块**保证 **应用层** 迁移合法（不是所有
   白名单内状态对都可以互转）。

2. **审计钩子**：每次 ``transition()`` 成功会调用 ``audit_hook``（默认
   ``write_audit_log``），从而把每一次状态推进写进 ``audit_log``（append-only，
   触发器禁 UPDATE/DELETE）。审计钩子可注入，便于在测试中替换为记录器或 no-op。

3. **终态不可再迁移** ``is_terminal(state)`` 用于 UI 上锁定「已确认」/「回写失败」
   等已落库事实；**但 ``WRITE_FAILED`` 仍允许 ``→ MERGED`` 的**重试路径。

4. **可达性** ``reachable_from(state)`` 返回从给定态出发的所有可达态集合（BFS），
   便于规约校验 / 状态机一致性自检。

5. **凭据零硬编码**：本模块不读任何环境变量，不连任何外部系统。
"""

from __future__ import annotations

import threading
from enum import IntEnum
from typing import Callable, Iterable, Optional, Protocol


# ---------------------------------------------------------------------------
# 5 态枚举（与 db.py 中 5 态字符串白名单保持一一对应）
# ---------------------------------------------------------------------------


class State(IntEnum):
    """ICU 多药联合时序 5 态状态机。"""

    COLLECTED = 1          # 采集：HL7 MLLP 入站 / HIS 视图轮询两源
    MERGED = 2             # 合并：多源 UNION + LEAD/LAG 窗口配对
    PENDING_CONFIRM = 3    # 待确认：FHIR 草稿已生成，待药师在 UI 复核
    CONFIRMED = 4          # 已确认：FHIR POST 2xx，fhir_resource_id 已回写
    WRITE_FAILED = 5       # 回写失败：FHIR POST 非 2xx，原始 payload 已落 failed_event


# 字符串名：与 db.py 触发器 / CHECK 约束保持一致
STATE_NAMES: dict[State, str] = {
    State.COLLECTED: "COLLECTED",
    State.MERGED: "MERGED",
    State.PENDING_CONFIRM: "PENDING_CONFIRM",
    State.CONFIRMED: "CONFIRMED",
    State.WRITE_FAILED: "WRITE_FAILED",
}

# 字符串名 → State 反查（兼容 db.py 写回的字符串）
NAME_TO_STATE: dict[str, State] = {v: k for k, v in STATE_NAMES.items()}


# ---------------------------------------------------------------------------
# 合法迁移表
# ---------------------------------------------------------------------------
# 工作流：
#   COLLECTED          → MERGED                       (align task 写入 merged_event)
#   MERGED             → PENDING_CONFIRM              (草稿生成，UI 推送)
#   MERGED             → COLLECTED                    (发现新增原始事件，重跑合并)
#   PENDING_CONFIRM     → CONFIRMED                    (FHIR POST 2xx)
#   PENDING_CONFIRM     → WRITE_FAILED                 (FHIR POST 非 2xx)
#   PENDING_CONFIRM     → MERGED                       (药师驳回，回到合并层)
#   WRITE_FAILED        → MERGED                       (修正后重试，重走合并)
#   CONFIRMED           → ∅                            (终态：事实已落库)


ALLOWED_TRANSITIONS: dict[State, frozenset[State]] = {
    State.COLLECTED: frozenset({State.MERGED}),
    State.MERGED: frozenset({State.PENDING_CONFIRM, State.COLLECTED}),
    State.PENDING_CONFIRM: frozenset(
        {State.CONFIRMED, State.WRITE_FAILED, State.MERGED}
    ),
    State.CONFIRMED: frozenset(),  # 终态
    State.WRITE_FAILED: frozenset({State.MERGED}),
}


# 终态集合（独立于 ALLOWED_TRANSITIONS 表达「无任何出向迁移」）
TERMINAL_STATES: frozenset[State] = frozenset(
    {s for s, targets in ALLOWED_TRANSITIONS.items() if not targets}
)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class InvalidTransition(ValueError):
    """非法状态迁移：当前态不在目标态的合法出向集合内。"""

    def __init__(
        self,
        current: State,
        target: State,
        *,
        allowed: Optional[Iterable[State]] = None,
    ) -> None:
        self.current = current
        self.target = target
        self.allowed = frozenset(allowed) if allowed is not None else frozenset()
        cur_name = STATE_NAMES.get(current, str(int(current)))
        tgt_name = STATE_NAMES.get(target, str(int(target)))
        if self.allowed:
            allowed_names = sorted(STATE_NAMES.get(s, str(int(s))) for s in self.allowed)
            msg = (
                f"非法状态迁移 {cur_name} → {tgt_name}；"
                f"合法目标态：{allowed_names}"
            )
        else:
            msg = f"非法状态迁移 {cur_name} → {tgt_name}；{cur_name} 是终态，不可再迁移"
        super().__init__(msg)


# ---------------------------------------------------------------------------
# 审计钩子协议
# ---------------------------------------------------------------------------


class AuditHook(Protocol):
    """审计钩子协议。生产实现把 (actor, entity, from, to, ...) 写进 audit_log。"""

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
    ) -> None: ...


# 默认审计钩子：写入 audit_log（SQLite append-only 表）
# 用 threading.local 缓存「是否已经绑定」，避免循环 import 时重复绑定。
_audit_hook_lock = threading.Lock()
_default_audit_hook: Optional[AuditHook] = None


def _get_default_audit_hook() -> AuditHook:
    """惰性导入 db.write_audit_log 作为默认钩子（避免循环依赖）。"""
    global _default_audit_hook
    if _default_audit_hook is not None:
        return _default_audit_hook
    with _audit_hook_lock:
        if _default_audit_hook is not None:
            return _default_audit_hook
        from icu_polypharmacy_timeline.db import write_audit_log  # 延迟导入

        def _hook(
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
            write_audit_log(
                actor=actor,
                entity_type=entity_type,
                entity_id=entity_id,
                order_id=order_id,
                from_state=STATE_NAMES[from_state],
                to_state=STATE_NAMES[to_state],
                payload_sha256=payload_sha256,
                note=note,
            )

        _default_audit_hook = _hook
    return _default_audit_hook


# ---------------------------------------------------------------------------
# 公开 API
# ---------------------------------------------------------------------------


def can_transition(from_state: State, to_state: State) -> bool:
    """判断 (from_state → to_state) 是否为合法迁移。"""
    return to_state in ALLOWED_TRANSITIONS.get(from_state, frozenset())


def is_terminal(state: State) -> bool:
    """判断给定态是否为终态（无任何出向迁移）。"""
    return state in TERMINAL_STATES


def reachable_from(state: State, max_depth: int = 16) -> frozenset[State]:
    """返回从 ``state`` 出发经有限步可达的所有态（含 ``state`` 自身）。

    使用 BFS：深度上限 ``max_depth`` 防止错误配置导致的无限循环。
    返回的 frozenset 与 ``ALLOWED_TRANSITIONS`` 的传递闭包一致。
    """
    seen: set[State] = {state}
    frontier: set[State] = {state}
    for _ in range(max_depth):
        next_frontier: set[State] = set()
        for s in frontier:
            for t in ALLOWED_TRANSITIONS.get(s, frozenset()):
                if t not in seen:
                    seen.add(t)
                    next_frontier.add(t)
        if not next_frontier:
            break
        frontier = next_frontier
    return frozenset(seen)


def transition(
    current: State,
    target: State,
    *,
    actor: str,
    entity_type: str,
    entity_id: int,
    order_id: Optional[str] = None,
    payload_sha256: Optional[str] = None,
    note: Optional[str] = None,
    audit_hook: Optional[AuditHook] = None,
) -> State:
    """状态迁移：合法返回新态，非法抛 ``InvalidTransition``。

    成功迁移后调用 ``audit_hook``（默认 ``db.write_audit_log``）写入审计日志；
    审计钩子抛出的异常会**传播**——审计失败应被视为迁移失败，调用方需回滚
    业务状态（典型做法是 **先** 持久化新态 **再** 调 ``transition()``，或
    业务写入与审计写入在同一 ``db_connection()`` 上下文内）。

    参数
    ----
    current         当前态
    target          目标态
    actor           触发迁移的主体（'mllp' / 'his_poller' / 'align' /
                    'pharmacist' / 'admin' / 'system'）
    entity_type     实体类型（'raw_event' / 'merged_event' / 'confirmed_event' /
                    'failed_event'）
    entity_id       实体主键
    order_id        可选：医嘱 ID（便于审计按 order_id 查询）
    payload_sha256  可选：出站 FHIR 资源 SHA-256
    note            可选：备注，如 error_code / retry_attempt
    audit_hook      可选：自定义审计钩子，None 时使用默认 db.write_audit_log
    """
    if not isinstance(current, State):
        raise TypeError(f"current 必须是 State 枚举，得到 {type(current).__name__}")
    if not isinstance(target, State):
        raise TypeError(f"target 必须是 State 枚举，得到 {type(target).__name__}")
    if current == target:
        # 自环不是迁移
        return current
    allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidTransition(current, target, allowed=allowed)

    hook = audit_hook if audit_hook is not None else _get_default_audit_hook()
    hook(
        actor=actor,
        entity_type=entity_type,
        entity_id=entity_id,
        from_state=current,
        to_state=target,
        order_id=order_id,
        payload_sha256=payload_sha256,
        note=note,
    )
    return target


def state_from_name(name: str) -> State:
    """字符串 → State；非法字符串抛 ``ValueError``。"""
    s = NAME_TO_STATE.get(name)
    if s is None:
        raise ValueError(
            f"未知 state 名称 {name!r}；合法：{sorted(STATE_NAMES.values())}"
        )
    return s


__all__ = [
    "State",
    "STATE_NAMES",
    "NAME_TO_STATE",
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATES",
    "InvalidTransition",
    "AuditHook",
    "can_transition",
    "is_terminal",
    "reachable_from",
    "transition",
    "state_from_name",
]


# ---------------------------------------------------------------------------
# self-check
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - self-check
    # 1) 所有合法迁移
    print("合法迁移校验：")
    for src, dsts in ALLOWED_TRANSITIONS.items():
        for dst in dsts:
            assert can_transition(src, dst), f"{src}→{dst} 应合法"
            print(f"  ✓ {STATE_NAMES[src]} → {STATE_NAMES[dst]}")

    # 2) 终态不可再迁
    print("\n终态校验：")
    for s in TERMINAL_STATES:
        assert is_terminal(s)
        assert reachable_from(s) == frozenset({s})
        print(f"  ✓ {STATE_NAMES[s]} 是终态")

    # 3) 可达性
    print("\n可达性：")
    for s in State:
        reach = reachable_from(s)
        print(f"  {STATE_NAMES[s]} → {sorted(STATE_NAMES[r] for r in reach)}")

    # 4) 自检
    assert can_transition(State.MERGED, State.PENDING_CONFIRM)
    assert not can_transition(State.CONFIRMED, State.WRITE_FAILED)
    try:
        transition(State.CONFIRMED, State.WRITE_FAILED,
                   actor="test", entity_type="merged_event", entity_id=1)
    except InvalidTransition as e:
        print(f"\nInvalidTransition 捕获成功：{e}")
    print("\nstate.py self-check 通过")
