"""A2A 协议数据类型（v0.3.0 子集）。

@author: ncj
@date: 2026/08/01
@description: 保留 Message / Part / Artifact 的清晰边界：
    - Part: 文本（text）/ 文件（file）/ 数据（data）/ 函数调用与响应
    - Message: role + parts
    - Task: id / sessionId / status / artifacts / history / metadata
    状态机: submitted -> working <-> input-required -> completed | failed | canceled
    终态不可再变（TaskManager 层强校验）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from evo_agent.runtime.state import (CANCELED, COMPLETED, FAILED, INPUT_REQUIRED,
                                     SUBMITTED, WORKING)

A2A_STATE_MAP = {
    SUBMITTED: SUBMITTED,
    WORKING: WORKING,
    INPUT_REQUIRED: INPUT_REQUIRED,
    COMPLETED: COMPLETED,
    FAILED: FAILED,
    CANCELED: CANCELED,
}

TERMINAL_STATES = {COMPLETED, FAILED, CANCELED}


@dataclass
class Part:
    """A2A Part：内容单元。"""

    kind: str                                  # text | file | data | function-call | function-response
    text: Optional[str] = None
    uri: Optional[str] = None
    mime_type: Optional[str] = None
    data: Optional[Dict[str, Any]] = None
    name: Optional[str] = None                 # function-call / function-response 名称
    arguments: Optional[Dict[str, Any]] = None  # function-call 参数
    output: Optional[str] = None               # function-response 输出
    function_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """序列化。"""
        out: Dict[str, Any] = {"kind": self.kind}
        if self.text is not None:
            out["text"] = self.text
        if self.uri is not None:
            out["uri"] = self.uri
        if self.mime_type is not None:
            out["mimeType"] = self.mime_type
        if self.data is not None:
            out["data"] = self.data
        if self.name is not None:
            out["name"] = self.name
        if self.arguments is not None:
            out["arguments"] = self.arguments
        if self.output is not None:
            out["output"] = self.output
        if self.function_id is not None:
            out["id"] = self.function_id
        return out

    @classmethod
    def text_part(cls, text: str) -> "Part":
        """构造文本 Part。"""
        return cls(kind="text", text=text)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Part":
        """反序列化。"""
        return cls(
            kind=data.get("kind", "text"),
            text=data.get("text"),
            uri=data.get("uri"),
            mime_type=data.get("mimeType"),
            data=data.get("data"),
            name=data.get("name"),
            arguments=data.get("arguments"),
            output=data.get("output"),
            function_id=data.get("id"),
        )


@dataclass
class Message:
    """A2A Message。"""

    role: str                                    # user | agent
    parts: List[Part] = field(default_factory=list)
    message_id: str = ""
    task_id: str = ""
    context_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """序列化。"""
        out: Dict[str, Any] = {"role": self.role, "parts": [p.to_dict() for p in self.parts]}
        if self.message_id:
            out["messageId"] = self.message_id
        if self.task_id:
            out["taskId"] = self.task_id
        if self.context_id:
            out["contextId"] = self.context_id
        if self.metadata:
            out["metadata"] = self.metadata
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Message":
        """反序列化。"""
        return cls(
            role=data.get("role", "user"),
            parts=[Part.from_dict(p) for p in data.get("parts") or []],
            message_id=data.get("messageId", ""),
            task_id=data.get("taskId", ""),
            context_id=data.get("contextId", ""),
            metadata=data.get("metadata") or {},
        )

    @classmethod
    def user_message(cls, text: str, message_id: str = "") -> "Message":
        """构造用户文本消息。"""
        return cls(role="user", parts=[Part.text_part(text)], message_id=message_id)

    @property
    def text(self) -> str:
        """消息文本（拼接 text part）。"""
        return "\n".join(p.text for p in self.parts if p.text)


@dataclass
class TaskStatus:
    """任务状态。"""

    state: str
    message: Optional[Message] = None
    timestamp: float = 0.0
    progress: Optional[Dict[str, Any]] = None   # {current, total, message?}

    def to_dict(self) -> Dict[str, Any]:
        """序列化。"""
        out: Dict[str, Any] = {"state": self.state}
        if self.message is not None:
            out["message"] = self.message.to_dict()
        if self.timestamp:
            out["timestamp"] = self.timestamp
        if self.progress is not None:
            out["progress"] = self.progress
        return out


@dataclass
class Task:
    """A2A Task。"""

    id: str
    status: TaskStatus
    session_id: str = ""
    artifacts: List[Message] = field(default_factory=list)
    history: List[Message] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    kind: str = "task"

    def to_dict(self, history_length: int = 0) -> Dict[str, Any]:
        """序列化（historyLength 控制返回的历史消息条数）。"""
        out: Dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "status": self.status.to_dict(),
        }
        if self.session_id:
            out["sessionId"] = self.session_id
        if self.artifacts:
            out["artifacts"] = [m.to_dict() for m in self.artifacts]
        if self.history:
            history = self.history[-history_length:] if history_length > 0 else self.history
            out["history"] = [m.to_dict() for m in history]
        if self.metadata:
            out["metadata"] = self.metadata
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Task":
        """从 A2A JSON 反序列化 Task。"""
        status_data = data.get("status") or {}
        status_msg = None
        if status_data.get("message"):
            status_msg = Message.from_dict(status_data["message"])
        status = TaskStatus(
            state=status_data.get("state", "submitted"),
            message=status_msg,
            timestamp=status_data.get("timestamp", 0.0),
            progress=status_data.get("progress"),
        )
        return cls(
            id=data.get("id", ""),
            status=status,
            session_id=data.get("sessionId", ""),
            artifacts=[Message.from_dict(m) for m in data.get("artifacts") or []],
            history=[Message.from_dict(m) for m in data.get("history") or []],
            metadata=data.get("metadata") or {},
            kind=data.get("kind", "task"),
        )

    @property
    def state(self) -> str:
        """当前状态。"""
        return self.status.state

    @property
    def is_terminal(self) -> bool:
        """是否终态。"""
        return self.state in TERMINAL_STATES


# ---------- JSON-RPC 封装 ----------
def jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    """构造 JSON-RPC 成功响应。"""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def jsonrpc_error(req_id: Any, code: int, message: str, data: Optional[Any] = None) -> Dict[str, Any]:
    """构造 JSON-RPC 错误响应。"""
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def now_ts() -> float:
    """当前时间戳。"""
    return time.time()
