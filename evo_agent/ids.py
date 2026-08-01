"""ID 与追踪：trace_id / session_id / task_id 生成。

@author: ncj
@date: 2026/08/01
@description: 全链路通过 trace_id、session_id、task_id 关联；本模块提供稳定的
    短 ID 生成（uuid 前缀），保证重启后可按落盘 ID 查询。
"""

from __future__ import annotations

import uuid


def new_id(prefix: str) -> str:
    """生成带前缀的短 ID，如 trace-a1b2c3d4。"""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def new_trace_id() -> str:
    """生成 trace id（一次 CLI 调用 / 一次 A2A 请求一条链路）。"""
    return new_id("trace")


def new_session_id() -> str:
    """生成 session id（一次 Agent 会话）。"""
    return new_id("session")


def new_task_id() -> str:
    """生成 task id（一个任务）。"""
    return new_id("task")
