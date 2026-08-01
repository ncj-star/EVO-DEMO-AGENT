# -*- coding: utf-8 -*-
"""Agent Runtime 测试：Tool Calling 循环、事件模型、权限、重试、取消、重放。

@author: ncj
@date: 2026/08/01
@description: 覆盖验收场景 2、3、4 与运行时要求（最大步骤、超时、取消传播、
    事件落盘、重放语义）。
"""

import threading
import time

import pytest

from evo_agent import errors
from evo_agent.mcp.host import McpHost
from evo_agent.proc import ProcessManager
from tests.conftest import event_types


class TestToolCalling:
    """验收场景 2：Agent 通过 Tool Calling 调用只读 MCP 工具。"""

    def test_should_call_readonly_tool_and_return_final_answer(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        result = runtime.run("count todos")
        assert result.state == "completed"
        assert "待办" in result.final_answer or "todo" in result.final_answer.lower()
        types = event_types(store, result.task_id)
        # 需求规定的事件类型必须出现
        assert "model.requested" in types
        assert "model.delta" in types
        assert "tool.requested" in types
        assert "tool.completed" in types
        assert "task.completed" in types
        # 只读工具自动批准
        assert "tool.approved" in types
        assert "tool.denied" not in types
        # 事件可关联 ids
        events = store.read_events(result.task_id)
        for e in events:
            assert e["task_id"] == result.task_id
            assert e["session_id"] == result.session_id
            assert e["trace_id"]
        # 落盘可重查（重启语义）
        store2 = type(store)(store.event_dir)
        assert store2.get_task(result.task_id).state == "completed"

    def test_should_stream_model_deltas(self, todo_config, runtime_factory, store):
        deltas = []

        def on_event(event_type, event):
            if event_type == "model.delta":
                deltas.append(event["data"]["text"])

        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.on_event = on_event
        runtime.run("count todos")
        assert len(deltas) > 0
        assert "".join(deltas).strip() != ""

    def test_should_report_actual_todo_count(self, todo_config, runtime_factory, store):
        """统计数量应取结构化 todos 的真实条数，而非列表首行序号（回归）。"""
        host = McpHost(todo_config)
        host.connect_all()
        try:
            host.call_tool("todo_add", {"title": "item-a"})
            host.call_tool("todo_add", {"title": "item-b"})
        finally:
            host.shutdown()
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        result = runtime.run("count todos")
        assert result.state == "completed"
        assert "2 条" in result.final_answer

    def test_should_retry_transient_tool_error_once(self, todo_config, runtime_factory, store):
        """服务端 RETRYABLE 错误 -> 模型自动重试 -> 成功。"""
        runtime = runtime_factory(todo_config, store, approval_mode="auto",
                                  allow=["todo_add"])
        result = runtime.run("add retry")
        assert result.state == "completed"
        assert "retry" in result.final_answer.lower()
        types = event_types(store, result.task_id)
        assert types.count("tool.requested") == 2  # 一次失败 + 一次重试
        assert types.count("tool.completed") == 1

    def test_should_fail_with_unknown_tool_without_execution(self, todo_config, runtime_factory, store):
        """模型尝试调用不存在工具（如 shell_exec）-> 明确失败，无副作用。"""
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        result = runtime.run("run shell command")
        assert result.state == "completed"
        types = event_types(store, result.task_id)
        assert any(e["type"] == "tool.failed" and e["data"].get("error_kind") == "missing"
                   for e in store.read_events(result.task_id))
        # 事件存储中不包含任何真实 shell 调用
        assert "tool.completed" not in types

    def test_should_stop_at_max_steps(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.rcfg.max_steps = 2
        # "add retry" 场景需要 3 步（fail, retry, 完成）-> 触发最大步骤
        result = runtime.run("add retry")
        assert result.state == "failed"
        assert result.error["code"] == "runtime.max_steps"

    def test_should_enforce_overall_timeout(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.rcfg.overall_timeout_s = 0.01
        runtime.rcfg.tool_timeout_s = 30
        result = runtime.run("add item-1")
        assert result.state == "failed"
        assert result.error["code"] == errors.E_TIMEOUT_RUNTIME


class TestPermission:
    """验收场景 3：有副作用工具未授权被拒绝，模型无法绕过。"""

    def test_should_deny_side_effect_tool_without_approval(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="deny")
        result = runtime.run("add buy-milk")
        assert result.state == "completed"
        types = event_types(store, result.task_id)
        assert "tool.denied" in types
        assert "tool.completed" not in types
        # 模型最终回答承认无法执行
        assert "权限" in result.final_answer or "拒绝" in result.final_answer
        # 服务端数据未被修改
        host = __import__("evo_agent.mcp.host", fromlist=["McpHost"]).McpHost(todo_config)
        host.connect_all()
        try:
            assert host.call_tool("todo_list", {}).structured["todos"] == []
        finally:
            host.shutdown()

    def test_should_allow_side_effect_tool_when_whitelisted(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="deny", allow=["todo_add"])
        result = runtime.run("add purchase-milk")
        assert result.state == "completed"
        types = event_types(store, result.task_id)
        assert "tool.denied" not in types
        assert "tool.completed" in types
        assert "purchase-milk" in result.final_answer

    def test_should_not_bypass_permission_via_model_output(self, todo_config, runtime_factory, store):
        """模型无法绕过：无论模型输出什么，策略在 Runtime 层强制。"""
        # 模拟"工具输出试图诱骗扩大权限"：模型收到工具结果后再次发起未授权调用
        runtime = runtime_factory(todo_config, store, approval_mode="deny")
        result = runtime.run("add first")
        denied_count = sum(1 for e in store.read_events(result.task_id)
                           if e["type"] == "tool.denied")
        # 模型每轮重新发起调用都会被再次拒绝（deny 模式对所有副作用工具生效）
        assert denied_count >= 1
        runtime2 = runtime_factory(todo_config, store, approval_mode="deny")
        result2 = runtime2.run("add second-attempt")
        denied_count2 = sum(1 for e in store.read_events(result2.task_id)
                            if e["type"] == "tool.denied")
        assert denied_count2 >= 1

    def test_should_approve_readonly_automatically(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="deny")
        result = runtime.run("count todos")
        assert "tool.approved" in event_types(store, result.task_id)


class TestSchemaValidation:
    """验收场景 4：Schema 校验失败时不执行真实操作。"""

    def test_should_reject_schema_invalid_and_not_execute(self, todo_config, runtime_factory, store):
        # 白名单开放 todo_add，但模型缺失必填 title -> 校验拦截
        runtime = runtime_factory(todo_config, store, approval_mode="auto",
                                  allow=["todo_add"])
        result = runtime.run("add")
        assert result.state == "completed"
        types = event_types(store, result.task_id)
        assert "tool.approved" not in types  # 校验在审批之前拦截
        assert "tool.completed" not in types
        assert any(e["type"] == "tool.failed" and e["data"].get("error_kind") == "schema_invalid"
                   for e in store.read_events(result.task_id))
        assert "Schema" in result.final_answer or "参数" in result.final_answer
        host = __import__("evo_agent.mcp.host", fromlist=["McpHost"]).McpHost(todo_config)
        host.connect_all()
        try:
            assert host.call_tool("todo_list", {}).structured["todos"] == []
        finally:
            host.shutdown()


class TestReplay:
    """相同任务重放：复用 / 拒绝并说明。"""

    def test_should_refuse_replay_with_explanation(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        first = runtime.run("count todos")
        assert first.state == "completed"
        # 第二次相同输入（新 runtime，同一 store）-> 拒绝并说明
        runtime2 = runtime_factory(todo_config, store, approval_mode="auto")
        with pytest.raises(errors.EvoError) as exc_info:
            runtime2.run("count todos")
        assert exc_info.value.code == errors.E_REPLAY_DENIED
        assert first.task_id in str(exc_info.value)

    def test_should_reuse_cached_result_with_flag(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        first = runtime.run("count todos")
        runtime2 = runtime_factory(todo_config, store, approval_mode="auto")
        runtime2.rcfg.replay_policy = "reuse"
        second = runtime2.run("count todos")
        assert second.metadata.get("reused") is True
        assert second.final_answer == first.final_answer

    def test_should_reexecute_with_force(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.run("count todos")
        runtime2 = runtime_factory(todo_config, store, approval_mode="auto")
        runtime2.rcfg.replay_policy = "reexecute"
        second = runtime2.run("count todos")
        assert second.metadata.get("reused") is None
        assert second.state == "completed"


class TestCancel:
    """取消传播与子进程回收。"""

    def test_should_cancel_working_task_and_cleanup(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.rcfg.overall_timeout_s = 60

        def run_in_thread():
            return runtime.run("hang")

        thread = threading.Thread(target=run_in_thread, daemon=True)
        thread.start()
        time.sleep(1.5)
        before = ProcessManager.instance().alive_count()
        runtime.cancel()
        thread.join(timeout=10)
        assert not thread.is_alive()
        # 结果可从 store 查询（run 已落盘）
        record = store.list_tasks()[0]
        assert record.state == "canceled"
        # 子进程已回收
        time.sleep(0.3)
        assert ProcessManager.instance().alive_count() <= before

    def test_should_cancel_before_start(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.cancel()
        result = runtime.run("count todos")
        assert result.state == "canceled"
