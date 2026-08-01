"""事件类型定义。

@author: ncj
@date: 2026/08/01
@description: 与需求文档一致的事件集合：
    model.requested / model.delta / model.completed
    tool.requested / tool.approved / tool.denied / tool.completed / tool.failed
    task.started / task.input_required / task.completed / task.failed / task.cancelled
    补充：tool.progress（MCP 进度通知透传）、resource.updated（资源变更）、
    task.progress（整体进度摘要）。
"""

from __future__ import annotations

# 模型事件
MODEL_REQUESTED = "model.requested"
MODEL_DELTA = "model.delta"
MODEL_COMPLETED = "model.completed"

# 工具事件
TOOL_REQUESTED = "tool.requested"
TOOL_APPROVED = "tool.approved"
TOOL_DENIED = "tool.denied"
TOOL_COMPLETED = "tool.completed"
TOOL_FAILED = "tool.failed"
TOOL_PROGRESS = "tool.progress"

# 任务事件
TASK_STARTED = "task.started"
TASK_INPUT_REQUIRED = "task.input_required"
TASK_COMPLETED = "task.completed"
TASK_FAILED = "task.failed"
TASK_CANCELLED = "task.cancelled"

# 资源/其他
RESOURCE_UPDATED = "resource.updated"
TOOLS_CHANGED = "tools.list_changed"
