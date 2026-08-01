# -*- coding: utf-8 -*-
"""CLI 测试：init / mcp / run / 错误分层与退出码。

@author: ncj
@date: 2026/08/01
@description: 通过 cli.main() 直接调用（进程内），验证命令行为、配置落盘、
    环境变量覆盖、错误分层定位与退出码。
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

from evo_agent import errors
from evo_agent.cli import main
from evo_agent.config import load_config


@pytest.fixture
def project_dir(tmp_path, monkeypatch):
    """切换工作目录到临时项目。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _add_todo(project_dir, yes=True, slow_ms=200):
    """在项目里添加 todo Server 配置。"""
    cmd = [sys.executable, "-m", "evo_agent.mcp.todo_server",
           "--data-dir", str(project_dir / "data"), "--slow-ms", str(slow_ms)]
    value = " ".join(cmd)
    args = ["mcp", "add", "todo", value] + (["--yes"] if yes else [])
    return main(args)


class TestInit:
    def test_should_init_project_config(self, project_dir, capsys):
        assert main(["init"]) == 0
        cfg_file = project_dir / ".evo-agent" / "config.json"
        assert cfg_file.exists()
        config = load_config(project_dir)
        assert config.mcp_servers == []
        assert config.policy_config["approval_mode"] == "interactive"
        out = capsys.readouterr().out
        assert ".evo-agent" in out

    def test_should_reject_mcp_command_without_confirmation(self, project_dir):
        """非交互环境（无 TTY）：命令未确认 -> 权限拒绝。"""
        main(["init"])
        cmd = [sys.executable, "-m", "evo_agent.mcp.todo_server",
               "--data-dir", str(project_dir / "data")]
        rc = main(["mcp", "add", "todo", " ".join(cmd)])  # 不加 --yes，且无 TTY
        assert rc == 0  # add 本身允许未确认保存
        config = load_config(project_dir)
        assert config.mcp_servers[0].confirmed is False
        # 使用未确认的 Server -> 拒绝启动（permission 层）
        rc = main(["mcp", "tools", "todo"])
        assert rc != 0


class TestMcp:
    def test_should_add_list_and_remove_server(self, project_dir, capsys):
        assert _add_todo(project_dir) == 0
        assert main(["mcp", "list"]) == 0
        out = capsys.readouterr().out
        assert "todo" in out and "已确认" in out
        assert main(["mcp", "remove", "todo"]) == 0
        config = load_config(project_dir)
        assert config.mcp_servers == []

    def test_should_list_tools_and_read_resource(self, project_dir, capsys):
        """验收场景 1 的 CLI 形态。"""
        _add_todo(project_dir)
        assert main(["mcp", "tools", "todo"]) == 0
        out = capsys.readouterr().out
        assert "todo_list" in out and "todo_add" in out
        assert main(["mcp", "read", "todo://list"]) == 0
        assert "待办" in capsys.readouterr().out

    def test_should_report_errors_with_layer(self, project_dir, capsys):
        _add_todo(project_dir)
        rc = main(["mcp", "read", "todo://nonexistent"])
        assert rc != 0
        err = capsys.readouterr().err
        assert "layer=mcp" in err


class TestRun:
    def test_should_run_task_with_replay_refuse(self, project_dir, capsys):
        """CLI run：流式执行 + 相同输入重放拒绝 + 退出码。"""
        _add_todo(project_dir)
        rc = main(["run", "count todos", "--approval", "auto"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "最终答案" in out
        # 相同输入 -> 拒绝（replay.denied，local 层，退出码 1）
        rc2 = main(["run", "count todos", "--approval", "auto"])
        assert rc2 == 1
        err = capsys.readouterr().err
        assert "replay.denied" in err
        # --reuse 复用
        rc3 = main(["run", "count todos", "--approval", "auto", "--reuse"])
        assert rc3 == 0
        out3 = capsys.readouterr().out
        assert "最终答案" in out3

    def test_should_deny_side_effect_in_deny_mode(self, project_dir, capsys):
        """CLI run 权限拒绝（approval=deny）-> 权限层错误/拒绝事件。"""
        _add_todo(project_dir)
        rc = main(["run", "add denied-cli", "--approval", "deny"])
        assert rc == 0  # 模型完成回答（说明被拒绝）
        out = capsys.readouterr().out
        assert "拒绝" in out or "权限" in out

    def test_should_honor_env_override(self, project_dir, monkeypatch, capsys):
        """环境变量覆盖配置（EVO_AGENT_APPROVAL 等）。"""
        _add_todo(project_dir)
        monkeypatch.setenv("EVO_AGENT_APPROVAL", "deny")
        main(["run", "add env-denied", "--approval", "deny"])
        config = load_config(project_dir)
        assert config.policy_config["approval_mode"] == "deny"
        assert config.policy_config["approval_mode"] == "deny"

    def test_should_show_events_after_run(self, project_dir, capsys):
        _add_todo(project_dir)
        main(["run", "count todos", "--approval", "auto"])
        assert main(["events", "ls"]) == 0
        out = capsys.readouterr().out
        assert "count todos" in out


class TestErrors:
    def test_should_return_config_error_exit_code(self, project_dir, tmp_path):
        """配置非法 -> config 层错误。"""
        cfg_dir = project_dir / ".evo-agent"
        cfg_dir.mkdir()
        (cfg_dir / "config.json").write_text("{not-json", encoding="utf-8")
        rc = main(["run", "count todos"])
        assert rc == 2  # EXIT_CONFIG

    def test_should_map_unknown_command(self, project_dir):
        with pytest.raises(SystemExit):
            main(["nonexistent-command"])
