"""项目级配置管理：JSON 配置文件 + 环境变量覆盖。

@author: ncj
@date: 2026/08/01
@description: 配置写入 <project>/.evo-agent/config.json，支持 EVO_AGENT_* 环境变量
    覆盖；密钥一律通过环境变量注入，绝不写入配置文件与日志。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from evo_agent import errors

CONFIG_DIR_NAME = ".evo-agent"
CONFIG_FILE_NAME = "config.json"
A2A_STATE_FILE = "a2a.json"

# 环境变量白名单（避免任意环境变量污染配置）
_ENV_MAP = {
    "EVO_AGENT_MODEL_PROVIDER": ("model", "provider"),
    "EVO_AGENT_MODEL_BASE_URL": ("model", "base_url"),
    "EVO_AGENT_MODEL_NAME": ("model", "name"),
    "EVO_AGENT_API_KEY": ("model", "api_key"),
    "EVO_AGENT_APPROVAL": ("policy", "approval_mode"),
    "EVO_AGENT_MAX_STEPS": ("runtime", "max_steps"),
    "EVO_AGENT_TOOL_TIMEOUT_S": ("runtime", "tool_timeout_s"),
    "EVO_AGENT_STEP_TIMEOUT_S": ("runtime", "step_timeout_s"),
    "EVO_AGENT_OVERALL_TIMEOUT_S": ("runtime", "overall_timeout_s"),
    "EVO_AGENT_A2A_HOST": ("a2a", "host"),
    "EVO_AGENT_A2A_PORT": ("a2a", "port"),
    "EVO_AGENT_A2A_TOKEN": ("a2a", "token"),
    "EVO_AGENT_A2A_TOKENS": ("a2a", "tokens"),
    "EVO_AGENT_MCP_SERVER_TIMEOUT_S": ("mcp", "server_timeout_s"),
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "project": {"name": "default", "workspace": "."},
    "model": {
        "provider": "mock",          # mock | openai-compatible
        "base_url": "",              # openai-compatible 时必填
        "name": "evo-mock-v1",       # 模型名
        "api_key": "",               # 仅环境变量注入，不落盘
    },
    "mcp": {
        "server_timeout_s": 15,
        "servers": [],               # [{name, command, url?, confirmed, cwd?}]
    },
    "policy": {
        "approval_mode": "interactive",   # interactive | auto | deny
        "auto_approve_read": True,
        "allow": [],                      # 白名单工具名
        "deny": [],                       # 黑名单工具名（优先级最高）
        "network": {"allowed": True, "allow_private": False, "max_redirects": 3},
    },
    "runtime": {
        "max_steps": 10,
        "step_timeout_s": 60,
        "overall_timeout_s": 300,
        "tool_timeout_s": 15,
        "fail_fast_on_tool_timeout": True,
        "replay_policy": "ask",          # ask | refuse | reuse | reexecute
    },
    "a2a": {
        "host": "127.0.0.1",
        "port": 8123,
        "token": "dev-token-123",        # 仅开发用途；生产必须环境变量覆盖
        "public_url": "",
        "routes": [],                    # 跨 Agent 路由/委派: [{match:[...], url}]
    },
    "cli": {
        "stream": True,
        "default_approval_yes": False,
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并字典（override 覆盖 base）。"""
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


@dataclass
class McpServerConfig:
    """MCP Server 配置条目。"""

    name: str
    command: List[str] = field(default_factory=list)
    url: str = ""                 # Streamable HTTP 远程地址
    confirmed: bool = False       # 启动命令是否已完整展示并获得确认
    cwd: str = ""

    def display_command(self) -> str:
        """命令的完整展示形态。"""
        if self.url:
            return f"remote: {self.url}"
        return " ".join(self.command)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "McpServerConfig":
        """从配置字典构建。"""
        return cls(
            name=data.get("name", ""),
            command=list(data.get("command") or []),
            url=data.get("url", ""),
            confirmed=bool(data.get("confirmed", False)),
            cwd=data.get("cwd", ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化为配置字典。"""
        return {
            "name": self.name,
            "command": self.command,
            "url": self.url,
            "confirmed": self.confirmed,
            "cwd": self.cwd,
        }


class Config:
    """项目配置：读取/合并/写回，支持环境变量覆盖。

    @description: 配置层级：默认值 < 项目配置文件 < 环境变量（EVO_AGENT_*）。
    """

    def __init__(self, data: Dict[str, Any], project_dir: Path) -> None:
        self._data = data
        self.project_dir = Path(project_dir)

    # ---------- 路径 ----------
    @property
    def config_dir(self) -> Path:
        """配置目录 .evo-agent。"""
        return self.project_dir / CONFIG_DIR_NAME

    @property
    def config_file(self) -> Path:
        """配置文件路径。"""
        return self.config_dir / CONFIG_FILE_NAME

    @property
    def event_dir(self) -> Path:
        """事件落盘目录。"""
        return self.config_dir / "events"

    @property
    def log_dir(self) -> Path:
        """日志目录。"""
        return self.config_dir / "logs"

    @property
    def workspace(self) -> Path:
        """受信任的工作目录（文件工具只能访问该目录）。"""
        ws = self._data.get("project", {}).get("workspace", ".")
        p = Path(ws)
        if not p.is_absolute():
            p = self.project_dir / p
        return p.resolve()

    # ---------- 通用 ----------
    def get(self, key: str, default: Any = None) -> Any:
        """按点分路径读取配置，如 model.provider。"""
        node: Any = self._data
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, key: str, value: Any) -> None:
        """按点分路径写入配置。"""
        parts = key.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    # ---------- 语义化访问 ----------
    @property
    def model_config(self) -> Dict[str, Any]:
        """模型配置。"""
        return self._data.get("model", {})

    @property
    def runtime_config(self) -> Dict[str, Any]:
        """Runtime 配置。"""
        return self._data.get("runtime", {})

    @property
    def policy_config(self) -> Dict[str, Any]:
        """权限策略配置。"""
        return self._data.get("policy", {})

    @property
    def a2a_config(self) -> Dict[str, Any]:
        """A2A 配置。"""
        return self._data.get("a2a", {})

    @property
    def a2a_token(self) -> str:
        """A2A 鉴权 token（环境变量优先）。"""
        token = self.a2a_config.get("token") or ""
        return token if token else ""

    @property
    def a2a_tokens(self) -> List[str]:
        """A2A 可接受 token 列表（含续期 token）。"""
        raw = self.a2a_config.get("tokens") or ""
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(t) for t in parsed]
            except (ValueError, TypeError):
                pass
        tokens = [self.a2a_token]
        return [t for t in tokens if t]

    @property
    def mcp_servers(self) -> List[McpServerConfig]:
        """MCP Server 配置列表。"""
        return [McpServerConfig.from_dict(d) for d in self._data.get("mcp", {}).get("servers", [])]

    @property
    def model_api_key(self) -> str:
        """模型 API Key（环境变量注入）。"""
        return self.model_config.get("api_key") or ""

    # ---------- 持久化 ----------
    def save(self) -> None:
        """把当前配置写回配置文件（原子写）。"""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.config_file)

    def add_mcp_server(self, server: McpServerConfig) -> None:
        """新增 MCP Server 配置条目。"""
        servers = self._data.setdefault("mcp", {}).setdefault("servers", [])
        for item in servers:
            if item.get("name") == server.name:
                raise errors.config_error(errors.E_CONFIG_INVALID, f"MCP Server 名称已存在: {server.name}")
        servers.append(server.to_dict())
        self.save()

    def remove_mcp_server(self, name: str) -> bool:
        """删除 MCP Server 配置条目。"""
        servers = self._data.setdefault("mcp", {}).setdefault("servers", [])
        kept = [s for s in servers if s.get("name") != name]
        removed = len(kept) != len(servers)
        self._data["mcp"]["servers"] = kept
        if removed:
            self.save()
        return removed


def _apply_env_overrides(data: Dict[str, Any]) -> Dict[str, Any]:
    """把 EVO_AGENT_* 环境变量合并进配置。"""
    for env_name, (section, key) in _ENV_MAP.items():
        value = os.environ.get(env_name)
        if value is None:
            continue
        if section not in data:
            data[section] = {}
        data[section][key] = _coerce_env(section, key, value)
    return data


def _coerce_env(section: str, key: str, value: str) -> Any:
    """环境变量值类型转换（数值/布尔）。"""
    if key.endswith("_s") or key in ("max_steps", "port", "max_redirects"):
        try:
            return int(value)
        except ValueError:
            return value
    if key in ("auto_approve_read", "allowed", "allow_private", "fail_fast_on_tool_timeout", "stream", "confirmed"):
        return value.lower() in ("1", "true", "yes", "on")
    return value


def default_config(project_dir: Path) -> Config:
    """构造默认配置。"""
    return Config(_apply_env_overrides(json.loads(json.dumps(DEFAULT_CONFIG))), project_dir)


def load_config(project_dir: Optional[Path] = None) -> Config:
    """加载项目配置：配置文件存在则合并，否则用默认值。

    参数:
        project_dir: 项目根目录，None 表示当前工作目录
    返回:
        Config 对象
    异常:
        EvoError(config.invalid): 配置文件 JSON 非法
    """
    project_dir = Path(project_dir) if project_dir else Path.cwd()
    data = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg_file = project_dir / CONFIG_DIR_NAME / CONFIG_FILE_NAME
    if cfg_file.exists():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                file_data = json.load(f)
            if not isinstance(file_data, dict):
                raise ValueError("配置文件顶层必须是对象")
            data = _deep_merge(data, file_data)
        except (ValueError, OSError) as exc:
            raise errors.config_error(errors.E_CONFIG_INVALID, f"配置文件非法: {cfg_file} ({exc})")
    data = _apply_env_overrides(data)
    return Config(data, project_dir)


def ensure_project(project_dir: Optional[Path] = None) -> Config:
    """确保项目配置存在（不存在则创建默认配置）。

    参数:
        project_dir: 项目根目录
    返回:
        Config 对象
    """
    project_dir = Path(project_dir) if project_dir else Path.cwd()
    cfg = load_config(project_dir)
    if not cfg.config_file.exists():
        cfg.save()
    cfg.event_dir.mkdir(parents=True, exist_ok=True)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def save_a2a_state(project_dir: Path, state: Dict[str, Any]) -> None:
    """保存 A2A serve 运行状态（URL、pid），供 task 命令默认寻址。"""
    path = Path(project_dir) / CONFIG_DIR_NAME / A2A_STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def load_a2a_state(project_dir: Optional[Path] = None) -> Dict[str, Any]:
    """读取 A2A serve 状态；不存在返回空字典。"""
    path = (Path(project_dir) if project_dir else Path.cwd()) / CONFIG_DIR_NAME / A2A_STATE_FILE
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError):
        return {}
