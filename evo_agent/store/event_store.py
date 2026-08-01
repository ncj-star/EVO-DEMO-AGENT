"""事件存储：JSONL 事件流 + 任务索引，全部落盘、重启可查。

@author: ncj
@date: 2026/08/01
@description:
    - events/<task_id>.jsonl：一次任务的事件流（顺序追加，每条含 seq/ts/ids/type/data）。
    - tasks.json：任务索引（状态、输入哈希、结果摘要、可恢复快照），原子写。
    - 提供按输入哈希查找历史任务的能力，支撑"复用结果 / 重新执行 / 拒绝"的重放策略。
    线程安全（A2A Server 多线程并发写）。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from evo_agent import errors


@dataclass
class TaskRecord:
    """任务索引记录。"""

    task_id: str
    session_id: str
    input_text: str
    input_hash: str
    state: str                 # submitted/working/input-required/completed/failed/canceled
    created_at: float
    updated_at: float
    final_answer: str = ""
    error: Optional[Dict[str, str]] = None   # {layer, code, message}
    artifact_parts: List[Dict[str, Any]] = field(default_factory=list)
    trace_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    # input-required 恢复快照：已发生的对话消息 + 步数，便于断点续跑
    resume_messages: List[Dict[str, Any]] = field(default_factory=list)
    resume_steps: int = 0

    def to_dict(self) -> Dict[str, Any]:
        """序列化。"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskRecord":
        """反序列化。"""
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    @property
    def is_terminal(self) -> bool:
        """是否终态。"""
        return self.state in ("completed", "failed", "canceled")

    def to_event(self) -> Dict[str, Any]:
        """转换为 task 事件的数据载荷。"""
        return {
            "task_id": self.task_id,
            "state": self.state,
            "final_answer": self.final_answer,
            "error": self.error,
        }


def hash_input(text: str, tool_signature: str = "") -> str:
    """输入哈希：内容 + 工具签名，用于重放判定。"""
    raw = f"{text}\n{tool_signature}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class EventStore:
    """事件存储（JSONL + 索引）。

    @description: 事件类型与需求一致：model.requested/model.delta、tool.requested/
        approved/denied/completed/failed、task.completed/failed/cancelled，另含
        task.started/task.input_required/model.completed/tool.progress 等补充类型。
    """

    def __init__(self, event_dir: Path) -> None:
        self.event_dir = Path(event_dir)
        self.event_dir.mkdir(parents=True, exist_ok=True)
        self._tasks_file = self.event_dir.parent / "tasks.json"
        self._lock = threading.RLock()
        self._tasks: Dict[str, TaskRecord] = {}
        self._load_tasks()

    # ---------- 内部 ----------
    def _load_tasks(self) -> None:
        """启动时加载任务索引（重启后仍可查看）。"""
        if not self._tasks_file.exists():
            return
        try:
            with open(self._tasks_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for item in raw:
                rec = TaskRecord.from_dict(item)
                self._tasks[rec.task_id] = rec
        except (ValueError, OSError):
            # 索引损坏时不影响使用，记录日志由调用方处理
            pass

    def _persist_tasks(self) -> None:
        """原子写任务索引。"""
        tmp = self._tasks_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump([r.to_dict() for r in self._tasks.values()], f, ensure_ascii=False, indent=2)
        os.replace(tmp, self._tasks_file)

    # ---------- 事件 ----------
    def append_event(self, task_id: str, session_id: str, trace_id: str,
                     event_type: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """追加一条事件并返回完整事件对象。

        参数:
            task_id: 任务 ID
            session_id: 会话 ID
            trace_id: 链路 ID
            event_type: 事件类型（model.requested 等）
            data: 事件数据（须可 JSON 序列化；敏感参数在调用方脱敏）
        返回:
            完整事件字典
        异常:
            EvoError(internal.unexpected): 写入失败
        """
        with self._lock:
            path = self.event_dir / f"{task_id}.jsonl"
            seq = 1
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        for line in f:
                            if line.strip():
                                seq += 1
                except OSError:
                    seq = 1
            event = {
                "seq": seq,
                "ts": time.time(),
                "task_id": task_id,
                "session_id": session_id,
                "trace_id": trace_id,
                "type": event_type,
                "data": data or {},
            }
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            except OSError as exc:
                raise errors.internal_error(f"事件写入失败: {exc}")
            return event

    def read_events(self, task_id: str) -> List[Dict[str, Any]]:
        """读取任务事件流（时间序）。"""
        path = self.event_dir / f"{task_id}.jsonl"
        events = []
        if not path.exists():
            return events
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        return events

    def list_event_files(self) -> List[Path]:
        """列出全部事件文件。"""
        return sorted(self.event_dir.glob("*.jsonl"))

    # ---------- 任务 ----------
    def save_task(self, record: TaskRecord) -> None:
        """保存/更新任务索引。"""
        with self._lock:
            self._tasks[record.task_id] = record
            self._persist_tasks()

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        """按任务 ID 查询。"""
        with self._lock:
            return self._tasks.get(task_id)

    def list_tasks(self) -> List[TaskRecord]:
        """列出全部任务（创建时间倒序）。"""
        with self._lock:
            return sorted(self._tasks.values(), key=lambda r: r.created_at, reverse=True)

    def find_by_input_hash(self, input_hash: str) -> Optional[TaskRecord]:
        """按输入哈希查找最近一次终态任务。"""
        with self._lock:
            matches = [r for r in self._tasks.values()
                       if r.input_hash == input_hash and r.is_terminal]
        if not matches:
            return None
        return max(matches, key=lambda r: r.updated_at)

    def record_exists(self, task_id: str) -> bool:
        """任务是否已存在。"""
        with self._lock:
            return task_id in self._tasks
