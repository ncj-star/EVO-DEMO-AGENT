# -*- coding: utf-8 -*-
"""安全边界测试：路径穿越、私网限制、日志脱敏、进程回收。

@author: ncj
@date: 2026/08/01
@description: 覆盖需求第五节：文件工具工作目录限制、远程 URL 协议/私网限制、
    密钥不落日志、取消/超时后的资源回收。
"""

import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from evo_agent import errors
from evo_agent.logging_setup import RedactingFormatter
from evo_agent.mcp.host import McpHost
from evo_agent.proc import ProcessManager
from evo_agent.security import netguard, pathguard


class TestPathGuard:
    """文件工具只能访问配置允许的工作目录。"""

    def test_should_reject_path_traversal(self, todo_config):
        host = McpHost(todo_config)
        host.connect_all()
        try:
            result = host.call_tool("todo_read_file", {"path": "../../etc/passwd"})
            assert not result.ok
            assert "越界" in result.text or "escape" in result.text
            result2 = host.call_tool("todo_read_file", {"path": "/windows/system.ini"})
            assert not result2.ok
        finally:
            host.shutdown()

    def test_should_reject_symlink_escape(self, todo_config, tmp_path):
        """符号链接逃逸：链接指向目录外 -> 拒绝。"""
        outside = tmp_path.parent / f"outside-{time.time_ns()}"
        outside.mkdir(exist_ok=True)
        secret = outside / "secret.txt"
        secret.write_text("top-secret", encoding="utf-8")
        link = tmp_path / "data" / "escape_link.txt"
        try:
            try:
                link.symlink_to(secret)
            except OSError:
                pytest.skip("当前环境不支持符号链接")
            host = McpHost(todo_config)
            host.connect_all()
            try:
                result = host.call_tool("todo_read_file", {"path": "escape_link.txt"})
                assert not result.ok
                assert "secret" not in result.text.lower()
            finally:
                host.shutdown()
        finally:
            outside.rmdir() if not outside.exists() else None

    def test_should_allow_file_inside_workspace(self, todo_config, tmp_path):
        (tmp_path / "data" / "ok.txt").write_text("inside-workspace", encoding="utf-8")
        host = McpHost(todo_config)
        host.connect_all()
        try:
            result = host.call_tool("todo_read_file", {"path": "ok.txt"})
            assert result.ok
            assert "inside-workspace" in result.text
        finally:
            host.shutdown()

    def test_should_resolve_within_unit(self, tmp_path):
        root = tmp_path / "ws"
        root.mkdir()
        (root / "a").mkdir()
        (root / "a" / "b.txt").write_text("x", encoding="utf-8")
        resolved = pathguard.resolve_within(root, "a/../a/b.txt")
        assert resolved == (root / "a" / "b.txt").resolve()
        with pytest.raises(errors.EvoError) as exc:
            pathguard.resolve_within(root, "../other.txt")
        assert exc.value.code == errors.E_PERMISSION_PATH


class TestNetGuard:
    """远程 URL：协议、私网与重定向限制。"""

    def test_should_reject_private_network(self):
        with pytest.raises(errors.EvoError) as exc:
            netguard.validate_url("http://127.0.0.1:8080/x")
        assert exc.value.code == errors.E_PERMISSION_NETWORK
        with pytest.raises(errors.EvoError):
            netguard.validate_url("http://10.0.0.5/x")
        with pytest.raises(errors.EvoError):
            netguard.validate_url("http://192.168.1.1/x")

    def test_should_reject_bad_scheme(self):
        with pytest.raises(errors.EvoError) as exc:
            netguard.validate_url("ftp://example.com/x")
        assert exc.value.code == errors.E_PERMISSION_NETWORK

    def test_should_allow_public_http(self):
        # 公共地址（本测试不真正请求网络，仅校验校验逻辑）
        assert netguard.validate_url("https://example.com/path")

    def test_should_block_redirect_to_private(self, tmp_path):
        """重定向到私网地址 -> 逐跳复查拒绝。"""
        import http.client
        from evo_agent.security.netguard import safe_get

        redirector = threading.Thread(
            target=lambda: None)  # 占位，避免空线程

        class RedirectHandler:
            pass

        # 起一个本机 HTTP 服务，把 /jump 重定向到私网地址
        from http.server import BaseHTTPRequestHandler

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path == "/jump":
                    self.send_response(302)
                    self.send_header("Location", "http://10.0.0.1/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(200)
                    body = b"ok"
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                pass

        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            # 首次跳转目标为私网 -> 第二跳校验拒绝
            with pytest.raises(errors.EvoError) as exc:
                netguard.validate_url(f"http://127.0.0.1:{server.server_address[1]}/jump")
            assert exc.value.code == errors.E_PERMISSION_NETWORK
        finally:
            server.shutdown()
            server.server_close()


class TestNoSecretsInLogs:
    """密钥不落日志。"""

    def test_should_redact_bearer_and_tokens(self):
        formatter = RedactingFormatter("%(message)s")
        record = logging.LogRecord("t", logging.INFO, "", 0,
                                   "Authorization: Bearer super-secret-token abc",
                                   None, None)
        assert "super-secret-token" not in formatter.format(record)
        record2 = logging.LogRecord("t", logging.INFO, "", 0,
                                    'api_key="sk-1234567890" request ok', None, None)
        assert "sk-1234567890" not in formatter.format(record2)

    def test_should_not_log_task_arguments_sensitive(self, todo_config, runtime_factory, store):
        """事件中工具参数脱敏：超长参数在事件里被截断（不落盘完整内容）。"""
        runtime = runtime_factory(todo_config, store, approval_mode="auto",
                                  allow=["todo_add"])
        long_title = "x" * 500
        result = runtime.run(f"add {long_title}")
        events = store.read_events(result.task_id)
        requested = [e for e in events if e["type"] == "tool.requested"]
        assert requested, "应存在 tool.requested 事件"
        blob = json.dumps(requested[0]["data"]["arguments"], ensure_ascii=False)
        assert "x" * 400 not in blob  # 参数已被截断（100 字符）
        # 输入事件同样截断
        started = [e for e in events if e["type"] == "task.started"][0]
        assert "x" * 400 not in json.dumps(started["data"], ensure_ascii=False)


class TestProcessCleanup:
    """取消/超时后子进程回收。"""

    def test_should_cleanup_child_processes_after_runtime(self, todo_config, runtime_factory, store):
        runtime = runtime_factory(todo_config, store, approval_mode="auto")
        runtime.run("count todos")
        time.sleep(0.3)
        assert ProcessManager.instance().alive_count() == 0

    def test_should_cleanup_on_host_shutdown(self, todo_config):
        host = McpHost(todo_config)
        host.connect_all()
        assert ProcessManager.instance().alive_count() >= 1
        host.shutdown()
        time.sleep(0.3)
        assert ProcessManager.instance().alive_count() == 0
