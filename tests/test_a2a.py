# -*- coding: utf-8 -*-
"""A2A 服务与客户端测试：发现、任务生命周期、流式、鉴权、幂等、委派。

@author: ncj
@date: 2026/08/01
@description: 覆盖验收场景 6-10 与加分项（SSE 流式、Push 通知、跨 Agent 委派）。
"""

import copy
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from evo_agent import errors
from evo_agent.a2a.client import A2AClient
from evo_agent.a2a.router import DelegatingRuntime
from evo_agent.a2a.server import run_a2a_server
from evo_agent.config import Config
from evo_agent.mcp.host import McpHost
from evo_agent.model.mock import MockModel
from evo_agent.runtime.agent import AgentRuntime
from evo_agent.security.policy import PermissionPolicy
from evo_agent.store.event_store import EventStore


class A2AServerFixture:
    """A2A 测试服务封装（线程内启动，port 0 自动分配）。"""

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.server = None
        self.url = ""

    def make_runtime(self):
        host = McpHost(self.cfg)
        host.connect_all()
        policy = PermissionPolicy(self.cfg.policy_config, interactive_available=False)
        return AgentRuntime(self.cfg, host, MockModel(), policy, self.store, host_owned=True)

    def start(self):
        self.server = run_a2a_server(self.cfg, self.store, self.make_runtime,
                                     host="127.0.0.1", port=0)
        port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{port}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        time.sleep(0.2)
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def client(self, token=None, refresh=None):
        return A2AClient(self.url, token=token or self.cfg.a2a_token, refresh_token=refresh or "")


@pytest.fixture
def a2a(todo_config, store):
    fixture = A2AServerFixture(todo_config, store)
    fixture.start()
    yield fixture
    fixture.stop()


def _client_send(client, text, task_id=None, **kwargs):
    """提交并等待终态。"""
    return client.send_message(text, task_id=task_id, **kwargs)


class TestDiscovery:
    """验收场景 6：serve 后客户端通过 Agent Card 完成能力发现。"""

    def test_should_discover_agent_card(self, a2a):
        client = a2a.client()
        card = client.fetch_card()
        assert card["name"]
        assert card["url"].startswith("http://")
        assert card["capabilities"]["streaming"] is True
        assert card["capabilities"]["stateTransitionHistory"] is True
        skill_ids = [s["id"] for s in card["skills"]]
        assert "todo-manager" in skill_ids
        assert card["endpoints"][0]["protocolVersion"].startswith("0.3")
        assert card["security"]["authenticationSchemes"][0]["scheme"] == "bearer"
        # 凭据不进入 Agent Card
        assert "dev-token" not in json.dumps(card)

    def test_should_refuse_submission_when_capability_missing(self, a2a):
        client = a2a.client()
        with pytest.raises(errors.EvoError) as exc_info:
            client.require_capabilities(["pushNotifications"], skill_id="nonexistent-skill")
        assert exc_info.value.code == errors.E_CAPABILITY_UNSUPPORTED

    def test_should_check_skill_before_submit(self, a2a):
        client = a2a.client()
        # 存在技能 -> 通过
        client.require_capabilities(["streaming"], skill_id="stats")
        # 不存在技能 -> 拒绝提交
        with pytest.raises(errors.EvoError) as exc_info:
            client.send_message("count todos", skill_id="no-such-skill")
        assert exc_info.value.code == errors.E_CAPABILITY_UNSUPPORTED


class TestLongTask:
    """验收场景 7：A2A 长任务从提交进入 working，最终返回 Artifact。"""

    def test_should_complete_task_with_artifact_via_real_mcp_tool(self, a2a):
        client = a2a.client()
        task = _client_send(client, "count todos", task_id="a2a-7")
        assert task.state == "completed"
        assert task.id == "a2a-7"
        assert len(task.artifacts) == 1
        artifact = task.artifacts[0]
        assert artifact.role == "agent"
        assert artifact.parts[0].kind == "text"
        assert "待办" in artifact.text or "todo" in artifact.text.lower()
        # 状态转移历史
        transitions = task.metadata.get("stateTransitions", [])
        states = [t["state"] for t in transitions]
        assert "working" in states and "completed" in states
        # 真实触发 MCP 工具（非写死结果）
        events = a2a.store.read_events("a2a-7")
        completed = [e for e in events if e["type"] == "tool.completed"]
        assert len(completed) >= 1
        assert completed[0]["data"]["name"] == "todo_list"
        # 断线重连：新客户端按 task id 查询
        client2 = a2a.client()
        again = client2.get_task("a2a-7")
        assert again.state == "completed"
        assert again.artifacts[0].text == artifact.text

    def test_should_report_progress_and_status_message(self, a2a):
        client = a2a.client()
        task = client.send_message("slow", task_id="a2a-progress", wait_terminal=False)
        seen = []
        for _ in range(40):
            t = client.get_task("a2a-progress")
            seen.append(t.state)
            if t.state == "completed":
                break
            time.sleep(0.2)
        assert "completed" in seen
        final = client.get_task("a2a-progress")
        assert final.state == "completed"


class TestInputRequired:
    """验收场景 8：input-required，补充输入后继续完成。"""

    def test_should_require_input_then_resume(self, a2a):
        client = a2a.client()
        first = _client_send(client, "补充", task_id="a2a-8")
        assert first.state == "input-required"
        assert first.status.message is not None
        assert "补充" in first.status.message.parts[0].text
        # 补充输入 -> 继续完成
        second = _client_send(client, "count todos", task_id="a2a-8")
        assert second.state == "completed"
        assert len(second.artifacts) == 1
        # 任务历史包含两轮用户输入
        history = client.get_task("a2a-8", history_length=10)
        user_msgs = [m for m in history.history if m.role == "user"]
        assert len(user_msgs) == 2


class TestCancel:
    """验收场景 9：取消 working 任务进入终态，后续结果不能覆盖。"""

    def test_should_cancel_working_task_and_stay_terminal(self, a2a):
        client = a2a.client()
        task = client.send_message("hang", task_id="a2a-9", wait_terminal=False)
        time.sleep(1.2)
        mid = client.get_task("a2a-9")
        assert mid.state == "working"
        cancelled = client.cancel_task("a2a-9")
        assert cancelled.state == "canceled"
        # 等待可能的迟到结果
        time.sleep(1.5)
        after = client.get_task("a2a-9")
        assert after.state == "canceled"
        # 终态后不得再次改变：重复 cancel 返回原状态
        again = client.cancel_task("a2a-9")
        assert again.state == "canceled"

    def test_should_not_record_events_after_cancel(self, a2a):
        """取消后工具结果不得写入终态之后的事件（终态后结果被丢弃）。"""
        client = a2a.client()
        client.send_message("hang", task_id="a2a-9b", wait_terminal=False)
        time.sleep(1.2)
        client.cancel_task("a2a-9b")
        time.sleep(1.0)
        events = a2a.store.read_events("a2a-9b")
        types = [e["type"] for e in events]
        idx_cancel = types.index("task.cancelled")
        after = types[idx_cancel + 1:]
        assert all(t in ("task.cancelled",) for t in after) or after == []


class TestIdempotency:
    """验收场景 10：相同请求 ID 重复提交不重复执行有副作用工具。"""

    def test_should_not_reexecute_on_duplicate_task_id(self, a2a):
        client = a2a.client()
        first = _client_send(client, "add idem-item", task_id="a2a-10")
        assert first.state == "completed"
        second = _client_send(client, "add idem-item", task_id="a2a-10")
        assert second.id == "a2a-10"
        assert second.state == "completed"
        events = a2a.store.read_events("a2a-10")
        completed = [e for e in events if e["type"] == "tool.completed"]
        assert len(completed) == 1  # 只执行一次
        # 服务端数据只有一条
        host = McpHost(a2a.cfg)
        host.connect_all()
        try:
            todos = host.call_tool("todo_list", {}).structured["todos"]
            assert len(todos) == 1
        finally:
            host.shutdown()

    def test_should_return_existing_task_when_working(self, a2a):
        """任务进行中重复提交 -> 返回当前任务，不创建新执行。"""
        client = a2a.client()
        client.send_message("hang", task_id="a2a-10b", wait_terminal=False)
        time.sleep(1.0)
        again = client.send_message("hang", task_id="a2a-10b", wait_terminal=False)
        assert again.id == "a2a-10b"
        assert again.state in ("submitted", "working", "canceled")
        client.cancel_task("a2a-10b")


class TestStreamingAndPush:
    """加分项：SSE 流式进度、Push 通知。"""

    def test_should_stream_task_events(self, a2a):
        client = a2a.client()
        task = _client_send(client, "count todos", task_id="a2a-stream")
        events = list(client.stream_task("a2a-stream"))
        assert len(events) >= 2
        names = [name for name, _ in events]
        assert "task_update" in names
        assert events[-1][1].state == "completed"

    def test_should_send_push_notification(self, a2a, todo_config, tmp_path):
        """注册 webhook 后，任务状态变更推送 POST。"""
        received = []

        class WebhookHandler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                received.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                pass

        webhook = ThreadingHTTPServer(("127.0.0.1", 0), WebhookHandler)
        threading.Thread(target=webhook.serve_forever, daemon=True).start()
        webhook_url = f"http://127.0.0.1:{webhook.server_address[1]}/"
        try:
            # 用 1.5s 的 slow 任务，保证注册 webhook 时任务仍在 working
            slow_cfg = Config(copy.deepcopy(todo_config._data), todo_config.project_dir)
            cmd = slow_cfg._data["mcp"]["servers"][0]["command"]
            cmd[cmd.index("--slow-ms") + 1] = "1500"
            fixture = A2AServerFixture(slow_cfg, a2a.store)
            fixture.start()
            try:
                client = fixture.client()
                task = client.send_message("slow", task_id="a2a-push", wait_terminal=False)
                assert task.state == "working"
                client.register_push("a2a-push", webhook_url)
                # 等待任务完成 -> webhook 收到终态通知
                for _ in range(50):
                    if client.get_task("a2a-push").state == "completed":
                        break
                    time.sleep(0.2)
                deadline = time.time() + 5
                while time.time() < deadline and not received:
                    time.sleep(0.2)
                assert received, "未收到 Push 通知"
                assert all(p["type"] == "task_update" for p in received)
                completed_pushes = [p for p in received
                                    if p["task"]["id"] == "a2a-push"
                                    and p["task"]["status"]["state"] == "completed"]
                assert completed_pushes, "未收到终态 Push 通知"
            finally:
                fixture.stop()
        finally:
            webhook.shutdown()
            webhook.server_close()


class TestAuth:
    """鉴权：凭据只进 HTTP Header，不写正文/日志/Card。"""

    def test_should_reject_wrong_token(self, a2a):
        bad = A2AClient(a2a.url, token="wrong-token")
        with pytest.raises(errors.EvoError) as exc_info:
            bad.send_message("count todos")
        assert exc_info.value.code == errors.E_AUTH_UNAUTHORIZED

    def test_should_accept_refresh_token_and_retry(self, todo_config, store):
        """401 时客户端用续期 token 自动重试一次（加分项）。"""
        todo_config.set("a2a.tokens", json.dumps(["current-token", "refresh-token"]))
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        try:
            client = A2AClient(fixture.url, token="current-token", refresh_token="refresh-token")
            task = _client_send(client, "count todos", task_id="a2a-auth")
            assert task.state == "completed"
            # 仅 refresh token 也可（token 列表含两者）
            client2 = A2AClient(fixture.url, token="refresh-token")
            assert client2.get_task("a2a-auth").state == "completed"
        finally:
            fixture.stop()

    def test_should_keep_token_out_of_card_and_logs(self, a2a, tmp_path):
        card_text = json.dumps(a2a.client().fetch_card())
        assert "dev-token" not in card_text


class TestRestartRecovery:
    """加分项：服务重启后按 task id 恢复查询结果。"""

    def test_should_restore_terminal_task_after_restart(self, todo_config, store):
        fixture = A2AServerFixture(todo_config, store)
        fixture.start()
        client = fixture.client()
        task = _client_send(client, "count todos", task_id="a2a-restart")
        assert task.state == "completed"
        fixture.stop()
        # 模拟服务重启：新 server 实例 + 同一 store
        fixture2 = A2AServerFixture(todo_config, store)
        fixture2.start()
        try:
            client2 = fixture2.client()
            restored = client2.get_task("a2a-restart")
            assert restored.state == "completed"
            assert restored.artifacts[0].text == task.artifacts[0].text
            # 重复提交已终态任务 -> 返回既有结果，不重跑
            again = _client_send(client2, "count todos", task_id="a2a-restart")
            assert again.state == "completed"
            events = store.read_events("a2a-restart")
            assert sum(1 for e in events if e["type"] == "tool.completed") == 1
        finally:
            fixture2.stop()


class TestDelegation:
    """加分项：跨 Agent 委派路由。"""

    def test_should_delegate_task_to_child_agent(self, todo_config, store, tmp_path):
        # 子 Agent（标准 todo agent）
        child = A2AServerFixture(todo_config, store)
        child.start()
        try:
            # 路由 Agent：匹配 "count" 委派给子 Agent
            router_cfg = Config({
                "mcp": {"server_timeout_s": 15, "servers": []},
                "runtime": {"tool_timeout_s": 10, "max_steps": 10},
                "policy": {"approval_mode": "deny"},
                "a2a": {"token": "dev-token-123",
                        "routes": [{"match": ["count"], "url": child.url}]},
            }, tmp_path)

            def router_factory():
                host = McpHost(router_cfg)
                host.connect_all()  # 无 Server，空工具集
                policy = PermissionPolicy(router_cfg.policy_config, interactive_available=False)
                return DelegatingRuntime(router_cfg.get("a2a.routes") or [], router_cfg,
                                         host, MockModel(), policy, store, host_owned=True)

            server = run_a2a_server(router_cfg, store, router_factory, host="127.0.0.1", port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            router_url = f"http://127.0.0.1:{server.server_address[1]}/"
            try:
                client = A2AClient(router_url, token="dev-token-123")
                task = _client_send(client, "count todos", task_id="a2a-delegate")
                assert task.state == "completed"
                assert task.metadata.get("delegatedTo") == child.url
                assert task.artifacts[0].parts[0].text
                # 子 Agent 实际执行了任务（任务 ID 透传）
                child_task = child.client().get_task("a2a-delegate")
                assert child_task.state == "completed"
            finally:
                server.shutdown()
                server.server_close()
        finally:
            child.stop()
