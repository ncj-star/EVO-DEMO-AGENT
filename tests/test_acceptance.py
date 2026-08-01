# -*- coding: utf-8 -*-
"""自动化验收场景 1-10：端到端链路（对应需求文档第五节）。

@author: ncj
@date: 2026/08/01
@description: 每个场景一个测试，全部离线（Mock 模型 + 本地 MCP 子进程 +
    A2A 本机 HTTP），验证链路的端到端行为而非单点逻辑。
"""

import sys
import threading
import time

import pytest

from evo_agent.a2a.client import A2AClient
from evo_agent.a2a.server import run_a2a_server
from evo_agent.mcp.host import McpHost
from evo_agent.runtime.agent import AgentRuntime
from evo_agent.security.policy import PermissionPolicy
from evo_agent.model.mock import MockModel


def _start_a2a(cfg, store, make_runtime):
    """启动 A2A 服务并返回 (url, server)。"""
    server = run_a2a_server(cfg, store, make_runtime, host="127.0.0.1", port=0)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.2)
    return url, server


def _send_and_wait(client, text, task_id):
    """提交任务并轮询到终态或 input-required。"""
    task = client.send_message(text, task_id=task_id, wait_terminal=False)
    for _ in range(200):
        if task.state in ("completed", "failed", "canceled", "input-required"):
            return task
        time.sleep(0.2)
        task = client.get_task(task_id)
    return task


class TestAcceptanceScenario:
    """需求文档第五节：自动化验收场景。"""

    def test_scenario_1_cli_discovers_tools_and_reads_resource(self, todo_config):
        """CLI 发现 MCP Server 的工具与资源，并成功读取一个 Resource。"""
        host = McpHost(todo_config)
        host.connect_all()
        try:
            tools = [t.name for t in host.tools]
            resources = [r["uri"] for r in host.list_resources()]
            assert "todo_list" in tools and "todo_add" in tools
            assert "todo://list" in resources
            text, mime = host.read_resource("todo://list")
            assert isinstance(text, str) and mime
        finally:
            host.shutdown()

    def test_scenario_2_tool_calling_readonly_with_streaming(self, todo_config, runtime_factory, store):
        """Agent 通过 Tool Calling 调用只读 MCP 工具，流式显示事件并返回最终答案。"""
        deltas = []
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.on_event = lambda t, e: deltas.append(e) if t == "model.delta" else None
        result = runtime.run("count todos")
        assert result.state == "completed"
        assert len(deltas) > 0
        types = [e["type"] for e in store.read_events(result.task_id)]
        for required in ("model.requested", "model.delta", "tool.requested",
                         "tool.approved", "tool.completed", "task.completed"):
            assert required in types
        assert result.final_answer

    def test_scenario_3_side_effect_denied_and_model_cannot_bypass(self, todo_config, runtime_factory, store):
        """有副作用工具未获授权时被拒绝，且模型无法绕过。"""
        runtime = runtime_factory(todo_config, store, approval_mode="deny")
        result = runtime.run("add denied-item")
        types = [e["type"] for e in store.read_events(result.task_id)]
        assert "tool.denied" in types
        assert "tool.completed" not in types
        # 数据未改变
        host = McpHost(todo_config)
        host.connect_all()
        try:
            assert host.call_tool("todo_list", {}).structured["todos"] == []
        finally:
            host.shutdown()
        # 模型无法绕过：再次尝试（新 runtime + 不同输入避开重放拦截）仍被拒绝
        runtime2 = runtime_factory(todo_config, store, approval_mode="deny")
        result2 = runtime2.run("add bypass-try-2")
        types2 = [e["type"] for e in store.read_events(result2.task_id)]
        assert "tool.denied" in types2
        assert "tool.completed" not in types2

    def test_scenario_4_schema_invalid_not_executed(self, todo_config, runtime_factory, store):
        """Tool 参数不符合 Schema 时不得执行真实操作。"""
        runtime = runtime_factory(todo_config, store, approval_mode="auto",
                                  allow=["todo_add"])
        result = runtime.run("add")
        types = [e["type"] for e in store.read_events(result.task_id)]
        assert "tool.approved" not in types  # 校验在审批/执行之前
        assert "tool.completed" not in types
        host = McpHost(todo_config)
        host.connect_all()
        try:
            assert host.call_tool("todo_list", {}).structured["todos"] == []
        finally:
            host.shutdown()

    def test_scenario_5_server_timeout_or_crash_leads_to_explainable_failure(
            self, todo_config, runtime_factory, store, tmp_path):
        """MCP Server 超时或异常退出后，任务进入可解释失败状态且子进程被清理。"""
        from evo_agent.config import Config
        import copy
        # 崩溃分支：第 1 次工具调用后 Server 退出
        crash_cfg = Config(copy.deepcopy(todo_config._data), todo_config.project_dir)
        crash_cfg.set("mcp.servers", [{
            "name": "todo", "confirmed": True,
            "command": [sys.executable, "-m", "evo_agent.mcp.todo_server",
                        "--data-dir", str(todo_config.project_dir / "data"),
                        "--crash-after", "1"],
            "cwd": str(todo_config.project_dir),
        }])
        (todo_config.project_dir / "data").mkdir(parents=True, exist_ok=True)
        runtime = runtime_factory(crash_cfg, store, approval_mode="auto")
        from evo_agent.proc import ProcessManager
        before = ProcessManager.instance().alive_count()
        result = runtime.run("count todos")
        assert result.state == "failed"
        assert result.error is not None and result.error["layer"] == "mcp"
        assert "连接" in result.error["message"] or "MCP" in result.error["message"]
        time.sleep(0.5)
        assert ProcessManager.instance().alive_count() <= before

    def test_scenario_6_serve_and_card_discovery(self, todo_config, store):
        """serve 启动后，客户端能够通过 Agent Card 完成能力发现。"""
        from tests.test_a2a import A2AServerFixture
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        try:
            client = fixture.client()
            card = client.fetch_card()
            assert card["capabilities"]["streaming"]
            assert card["endpoints"]
            # 能力判定后提交
            task = client.send_message("count todos", task_id="s6",
                                       required_capabilities=["streaming"], skill_id="stats")
            assert task.state == "completed"
        finally:
            fixture.stop()

    def test_scenario_7_a2a_long_task_working_to_artifact(self, todo_config, store):
        """A2A 长任务从提交进入 working，最终返回 Artifact（真实触发 MCP 工具）。"""
        from tests.test_a2a import A2AServerFixture
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        try:
            client = fixture.client()
            task = client.send_message("count todos", task_id="s7", wait_terminal=False)
            seen = []
            for _ in range(100):
                t = client.get_task("s7")
                if t.state not in seen:
                    seen.append(t.state)
                if t.state in ("completed", "failed", "canceled"):
                    break
                time.sleep(0.15)
            assert "working" in seen
            assert t.state == "completed"
            assert t.artifacts and t.artifacts[0].parts[0].kind == "text"
            # 确实执行了 MCP 工具
            events = store.read_events("s7")
            assert any(e["type"] == "tool.completed" and e["data"]["name"] == "todo_list"
                       for e in events)
        finally:
            fixture.stop()

    def test_scenario_8_input_required_then_resume(self, todo_config, store):
        """A2A 任务进入 input-required，补充输入后可以继续完成。"""
        from tests.test_a2a import A2AServerFixture
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        try:
            client = fixture.client()
            first = _send_and_wait(client, "补充", "s8")
            assert first.state == "input-required"
            assert first.status.message and first.status.message.parts[0].text
            second = _send_and_wait(client, "count todos", "s8")
            assert second.state == "completed"
            assert second.artifacts[0].parts[0].text
        finally:
            fixture.stop()

    def test_scenario_9_cancel_working_task_terminal_state_not_overwritten(
            self, todo_config, store):
        """取消 working 任务后进入终态，后续结果不能覆盖 canceled。"""
        from tests.test_a2a import A2AServerFixture
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        try:
            client = fixture.client()
            task = client.send_message("hang", task_id="s9", wait_terminal=False)
            time.sleep(1.2)
            assert client.get_task("s9").state == "working"
            cancelled = client.cancel_task("s9")
            assert cancelled.state == "canceled"
            time.sleep(1.5)
            after = client.get_task("s9")
            assert after.state == "canceled"
            # 终态不可再改变
            assert after.status.state == "canceled"
        finally:
            fixture.stop()

    def test_scenario_10_duplicate_request_id_no_duplicate_side_effect(
            self, todo_config, store):
        """相同请求 ID/幂等键重复提交时，不会重复执行有副作用的 MCP Tool。"""
        from tests.test_a2a import A2AServerFixture
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        try:
            client = fixture.client()
            first = _send_and_wait(client, "add scenario10-item", "s10")
            assert first.state == "completed"
            second = _send_and_wait(client, "add scenario10-item", "s10")
            assert second.id == "s10"
            events = store.read_events("s10")
            completed = [e for e in events if e["type"] == "tool.completed"]
            assert len(completed) == 1  # 只执行一次副作用
            host = McpHost(todo_config)
            host.connect_all()
            try:
                todos = host.call_tool("todo_list", {}).structured["todos"]
                assert len(todos) == 1
            finally:
                host.shutdown()
        finally:
            fixture.stop()
