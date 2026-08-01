# -*- coding: utf-8 -*-
"""事件存储测试：落盘、重启可查、输入哈希重放判定。

@author: ncj
@date: 2026/08/01
@description: 事件 JSONL 持久化 + 任务索引原子写；新实例（模拟重启）可完整
    恢复事件流与任务状态。
"""

import time

from evo_agent.store.event_store import EventStore, TaskRecord, hash_input


class TestEventPersistence:
    def test_should_persist_events_and_reload(self, tmp_path):
        store = EventStore(tmp_path / ".evo-agent" / "events")
        store.append_event("task-1", "session-1", "trace-1", "task.started", {"k": "v"})
        store.append_event("task-1", "session-1", "trace-1", "task.completed", {"final_answer": "hi"})
        # 模拟重启：新实例同一目录
        store2 = EventStore(tmp_path / ".evo-agent" / "events")
        events = store2.read_events("task-1")
        assert len(events) == 2
        assert events[0]["type"] == "task.started"
        assert events[1]["data"]["final_answer"] == "hi"
        assert events[1]["seq"] == 2

    def test_should_save_and_restore_task_record(self, tmp_path):
        store = EventStore(tmp_path / ".evo-agent" / "events")
        record = TaskRecord(
            task_id="task-9", session_id="s1", input_text="count",
            input_hash=hash_input("count"), state="completed",
            created_at=time.time(), updated_at=time.time(),
            final_answer="done", artifact_parts=[{"kind": "text", "text": "done"}],
            trace_id="trace-9",
        )
        store.save_task(record)
        store2 = EventStore(tmp_path / ".evo-agent" / "events")
        restored = store2.get_task("task-9")
        assert restored is not None
        assert restored.state == "completed"
        assert restored.artifact_parts[0]["text"] == "done"

    def test_should_find_by_input_hash(self, tmp_path):
        store = EventStore(tmp_path / ".evo-agent" / "events")
        h = hash_input("same-input")
        store.save_task(TaskRecord(task_id="t1", session_id="s", input_text="same-input",
                                   input_hash=h, state="completed",
                                   created_at=1.0, updated_at=2.0, final_answer="a"))
        store.save_task(TaskRecord(task_id="t2", session_id="s", input_text="same-input",
                                   input_hash=h, state="failed",
                                   created_at=3.0, updated_at=4.0, final_answer="b"))
        found = store.find_by_input_hash(h)
        assert found is not None
        assert found.task_id == "t2"  # 取最近一次终态

    def test_should_mark_terminal_states(self, tmp_path):
        store = EventStore(tmp_path / ".evo-agent" / "events")
        for state, expected in (("completed", True), ("failed", True), ("canceled", True),
                                ("working", False), ("input-required", False)):
            record = TaskRecord(task_id=f"t-{state}", session_id="s", input_text="",
                                input_hash="h", state=state, created_at=0, updated_at=0)
            assert record.is_terminal is expected
