"""任务状态机定义（与 A2A TaskStatus.state 对齐）。

@author: ncj
@date: 2026/08/01
@description: 状态流转：
    submitted -> working <-> input-required -> completed | failed | canceled
    终态（completed/failed/canceled）不可再变；input-required 可在补充输入后
    回到 working 继续执行。非法流转抛 EvoError(internal)。
"""

from __future__ import annotations

from typing import List

from evo_agent import errors

SUBMITTED = "submitted"
WORKING = "working"
INPUT_REQUIRED = "input-required"
COMPLETED = "completed"
FAILED = "failed"
CANCELED = "canceled"

TERMINAL_STATES = {COMPLETED, FAILED, CANCELED}
ALL_STATES = {SUBMITTED, WORKING, INPUT_REQUIRED, COMPLETED, FAILED, CANCELED}

_ALLOWED_TRANSITIONS = {
    SUBMITTED: {WORKING, FAILED, CANCELED, INPUT_REQUIRED},
    WORKING: {INPUT_REQUIRED, COMPLETED, FAILED, CANCELED},
    INPUT_REQUIRED: {WORKING, FAILED, CANCELED},
    COMPLETED: set(),
    FAILED: set(),
    CANCELED: set(),
}


class TaskStateMachine:
    """任务状态机（带流转校验与历史记录）。"""

    def __init__(self, initial: str = SUBMITTED) -> None:
        self._state = initial if initial in ALL_STATES else SUBMITTED
        self.transitions: List[dict] = []

    @property
    def state(self) -> str:
        """当前状态。"""
        return self._state

    @property
    def is_terminal(self) -> bool:
        """是否终态。"""
        return self._state in TERMINAL_STATES

    def transition(self, target: str, reason: str = "") -> str:
        """尝试流转到目标状态。

        参数:
            target: 目标状态
            reason: 流转原因
        返回:
            新状态
        异常:
            EvoError(internal.unexpected): 非法流转（终态覆盖等）
        """
        if target not in ALL_STATES:
            raise errors.internal_error(f"未知状态: {target}")
        if target == self._state:
            return self._state
        allowed = _ALLOWED_TRANSITIONS.get(self._state, set())
        if target not in allowed:
            raise errors.internal_error(
                f"非法状态流转: {self._state} -> {target}（终态不可覆盖）")
        self._state = target
        self.transitions.append({"state": target, "reason": reason})
        return self._state
