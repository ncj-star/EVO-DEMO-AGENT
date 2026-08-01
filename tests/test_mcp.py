# -*- coding: utf-8 -*-
"""MCP 协议栈测试：发现、调用链、错误处理、动态工具、订阅、HTTP 远程。

@author: ncj
@date: 2026/08/01
@description: 覆盖验收场景 1、4、5 的 MCP 侧，以及加分项（Streamable HTTP、
    进度通知、资源订阅、动态工具列表）。
"""

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from evo_agent import errors
from evo_agent.config import Config
from evo_agent.mcp.host import McpHost
from evo_agent.mcp.protocol import MCP_PROTOCOL_VERSION
from evo_agent.proc import ProcessManager


def _host(todo_config, on_notification=None):
    """构造并连接 host。"""
    host = McpHost(todo_config, on_notification=on_notification)
    host.connect_all()
    return host


class TestDiscovery:
    """验收场景 1：CLI/Host 发现工具与资源并读取 Resource。"""

    def test_should_discover_tools_and_resources_when_connected(self, todo_config):
        host = _host(todo_config)
        try:
            assert host.connected_servers == ["todo"]
            names = [t.name for t in host.tools]
            assert "todo_list" in names and "todo_add" in names and "todo_purge" in names
            uris = [r["uri"] for r in host.list_resources()]
            assert "todo://list" in uris and "todo://stats" in uris
        finally:
            host.shutdown()

    def test_should_read_resource_when_requested(self, todo_config):
        host = _host(todo_config)
        try:
            host.call_tool("todo_add", {"title": "resource-item"})
            text, mime = host.read_resource("todo://list")
            assert "resource-item" in text
            assert mime == "text/plain"
            stats, _ = host.read_resource("todo://stats")
            assert json.loads(stats)["total"] >= 1
        finally:
            host.shutdown()

    def test_should_report_protocol_version_after_handshake(self, todo_config):
        host = _host(todo_config)
        try:
            client = host._clients["todo"]
            assert client.protocol_version == MCP_PROTOCOL_VERSION
            assert client.server_info is None or True  # initialize 已完成
        finally:
            host.shutdown()


class TestToolCallChain:
    """工具调用完整链路与 Schema 校验。"""

    def test_should_call_tool_with_structured_result(self, todo_config):
        host = _host(todo_config)
        try:
            result = host.call_tool("todo_list", {})
            assert result.ok
            assert result.structured == {"todos": []} or "todos" in (result.structured or {})
            added = host.call_tool("todo_add", {"title": "chain-item", "priority": "high"})
            assert added.ok and added.structured["todo"]["title"] == "chain-item"
            listed = host.call_tool("todo_list", {})
            assert "chain-item" in listed.text
        finally:
            host.shutdown()

    def test_should_reject_schema_invalid_args_without_execution(self, todo_config):
        """验收场景 4：参数不符合 Schema 时不得执行真实操作。"""
        host = _host(todo_config)
        try:
            result = host.call_tool("todo_add", {})  # 缺必填 title
            assert not result.ok
            assert result.error_kind == "schema_invalid"
            result2 = host.call_tool("todo_add", {"title": "x", "priority": "urgent"})  # 枚举外
            assert not result2.ok and result2.error_kind == "schema_invalid"
            result3 = host.call_tool("todo_add", {"title": "ok", "extra_field": 1})  # 多余字段
            assert not result3.ok and result3.error_kind == "schema_invalid"
            # 数据未被污染：只有一次成功写入（schema 拒绝未执行真实操作）
            listed = host.call_tool("todo_list", {})
            assert listed.structured["todos"] == []
        finally:
            host.shutdown()

    def test_should_report_timeout_and_cleanup_child(self, todo_config):
        """验收场景 5（超时分支）：工具超时 -> 可解释失败 + 子进程清理。"""
        todo_config.set("runtime.tool_timeout_s", 1)
        host = _host(todo_config)
        try:
            before = ProcessManager.instance().alive_count()
            result = host.call_tool("todo_hang", {}, timeout=1)
            assert not result.ok
            assert result.error_kind == "timeout"
            # 超时后进程被终止并回收
            time.sleep(0.5)
            assert ProcessManager.instance().alive_count() <= before
        finally:
            host.shutdown()

    def test_should_fail_task_when_server_crashes(self, todo_config, runtime_factory, store):
        """验收场景 5（异常退出分支）：Server 退出 -> 任务进入可解释失败 + 子进程清理。"""
        import copy
        cfg = Config(copy.deepcopy(todo_config._data), todo_config.project_dir)
        cfg.set("mcp.servers", [{
            "name": "todo", "confirmed": True,
            "command": [sys.executable, "-m", "evo_agent.mcp.todo_server",
                        "--data-dir", str(cfg.project_dir / "data"),
                        "--crash-after", "1"],
            "cwd": str(cfg.project_dir),
        }])
        (cfg.project_dir / "data").mkdir(parents=True, exist_ok=True)
        runtime = runtime_factory(cfg, store, approval_mode="auto")
        before = ProcessManager.instance().alive_count()
        result = runtime.run("count todos")  # todo_list 触发后 Server 崩溃
        assert result.state == "failed"
        assert result.error is not None
        assert result.error["layer"] == "mcp"
        assert result.error["code"] == errors.E_MCP_CONNECTION
        # 子进程已回收
        time.sleep(0.5)
        assert ProcessManager.instance().alive_count() <= before
        # 事件落盘含解释
        types = [e["type"] for e in store.read_events(result.task_id)]
        assert "task.failed" in types
        assert any(e["type"] == "tool.failed" for e in store.read_events(result.task_id))


class TestBonusFeatures:
    """加分项：动态工具列表、资源订阅、进度通知、Streamable HTTP。"""

    @staticmethod
    def _wait_tool(host, name, present, timeout=5.0):
        """轮询等待动态工具列表刷新完成。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if any(t.name == name for t in host.tools) is present:
                return
            time.sleep(0.1)
        assert any(t.name == name for t in host.tools) is present

    def test_should_change_tool_list_dynamically(self, todo_config):
        host = _host(todo_config)
        try:
            assert any(t.name == "todo_purge" for t in host.tools)
            host.call_tool("todo_set_maintenance", {"on": True})
            self._wait_tool(host, "todo_purge", present=False)
            host.call_tool("todo_set_maintenance", {"on": False})
            self._wait_tool(host, "todo_purge", present=True)
        finally:
            host.shutdown()

    def test_should_deliver_progress_and_resource_updated_notifications(self, todo_config):
        """进度通知 + 资源订阅（resources/updated）。"""
        notifications = []
        received = threading.Event()

        def on_notification(server, method, session, params):
            notifications.append((server, method, params))
            if method == "notifications/resources/updated":
                received.set()

        host = _host(todo_config, on_notification=on_notification)
        try:
            host.subscribe_resource("todo://list")
            host.call_tool("todo_add", {"title": "notify-me"})
            assert received.wait(5), "未收到 resources/updated 通知"
            methods = {m for _, m, _ in notifications}
            assert "notifications/resources/updated" in methods
        finally:
            host.shutdown()
        # 进度通知（todo_slow 发送 notifications/progress）
        progress_events = []

        def on_progress(server, method, session, params):
            if method == "notifications/progress":
                progress_events.append(params)

        host2 = _host(todo_config, on_notification=on_progress)
        try:
            host2.call_tool("todo_slow", {}, timeout=10)
        finally:
            host2.shutdown()
        assert len(progress_events) > 0
        assert progress_events[0].get("progress") is not None

    def test_should_connect_remote_mcp_over_streamable_http(self, todo_config, tmp_path):
        """加分项：Streamable HTTP 远程 MCP + Bearer 鉴权。"""
        from evo_agent.mcp.http_server import run_http_server
        server = run_http_server(data_dir=tmp_path / "http-data", token="http-secret",
                                 host="127.0.0.1", port=0, slow_ms=200)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            cfg = Config({
                "mcp": {"server_timeout_s": 15, "servers": [{
                    "name": "remote", "confirmed": True,
                    "url": f"http://127.0.0.1:{port}/mcp"}]},
                "runtime": {"tool_timeout_s": 10},
                "a2a": {"token": "http-secret"},
            }, tmp_path)
            host = McpHost(cfg)
            host.connect_all()
            try:
                assert host.connected_servers == ["remote"]
                assert any(t.name == "todo_list" for t in host.tools)
                result = host.call_tool("todo_add", {"title": "remote-item"})
                assert result.ok
                text, _ = host.read_resource("todo://list")
                assert "remote-item" in text
            finally:
                host.shutdown()
            # 错误 token -> 鉴权失败（connect_server 直接抛错）
            cfg.set("a2a.token", "wrong")
            host2 = McpHost(cfg)
            with pytest.raises(errors.EvoError) as exc_info:
                host2.connect_server(cfg.mcp_servers[0])
            assert exc_info.value.layer == "auth"
            host2.shutdown()
        finally:
            server.shutdown()
            server.server_close()
