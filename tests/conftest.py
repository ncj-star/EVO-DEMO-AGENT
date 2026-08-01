# -*- coding: utf-8 -*-
"""pytest 共享夹具：项目配置、MCP Server、Runtime 工厂。

@author: ncj
@date: 2026/08/01
@description: 所有测试离线运行：Mock 模型 + 本地 stdio MCP Server 子进程。
"""

import sys
from pathlib import Path

import pytest

from evo_agent.config import Config
from evo_agent.mcp.host import McpHost
from evo_agent.model.mock import MockModel
from evo_agent.runtime.agent import AgentRuntime, RuntimeConfig
from evo_agent.security.policy import PermissionPolicy
from evo_agent.store.event_store import EventStore
from evo_agent.proc import ProcessManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def todo_server_command(tmp_path):
    """todo MCP Server 启动命令（快：slow 200ms，hang 60s）。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return {
        "command": [sys.executable, "-m", "evo_agent.mcp.todo_server",
                    "--data-dir", str(data_dir), "--slow-ms", "200", "--hang-ms", "60000"],
        "cwd": str(tmp_path),
    }


@pytest.fixture
def make_config(tmp_path):
    """构造项目配置的工厂。"""

    def _make(servers=None, policy=None, runtime=None, a2a=None):
        data = {
            "project": {"name": "test", "workspace": str(tmp_path)},
            "model": {"provider": "mock", "name": "evo-mock-v1"},
            "mcp": {"server_timeout_s": 15,
                    "servers": servers if servers is not None else []},
            "runtime": {"tool_timeout_s": 10, "max_steps": 10, "replay_policy": "refuse"},
            "policy": {"approval_mode": "auto", "auto_approve_read": True, "allow": []},
            "a2a": {"host": "127.0.0.1", "port": 0, "token": "dev-token-123"},
        }
        if policy:
            data["policy"].update(policy)
        if runtime:
            data["runtime"].update(runtime)
        if a2a:
            data["a2a"].update(a2a)
        return Config(data, tmp_path)

    return _make


@pytest.fixture
def todo_config(make_config, todo_server_command):
    """带 todo Server 的配置。"""
    server = {"name": "todo", "confirmed": True, **todo_server_command}
    return make_config(servers=[server])


@pytest.fixture
def store(tmp_path):
    """事件存储。"""
    return EventStore(tmp_path / ".evo-agent" / "events")


@pytest.fixture
def runtime_factory():
    """构造 runtime 的工厂（每调用新建 host，host_owned）。"""

    def _make(cfg, store_, approval_mode=None, allow=None, interactive=False):
        if approval_mode:
            cfg.set("policy.approval_mode", approval_mode)
        if allow is not None:
            cfg.set("policy.allow", allow)
        host = McpHost(cfg)
        host.connect_all()
        policy = PermissionPolicy(cfg.policy_config,
                                  interactive_available=interactive,
                                  confirm_fn=None)
        return AgentRuntime(cfg, host, MockModel(), policy, store_, host_owned=True)

    return _make


@pytest.fixture(autouse=True)
def _cleanup_processes():
    """每个测试结束后回收遗留子进程。"""
    yield
    ProcessManager.instance().terminate_all("test cleanup")


def event_types(store, task_id):
    """读取任务事件类型序列。"""
    return [e["type"] for e in store.read_events(task_id)]
