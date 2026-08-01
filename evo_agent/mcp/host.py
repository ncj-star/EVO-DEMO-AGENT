"""MCP Host：启动/连接 Server、初始化握手、工具与资源发现、调用编排。

@author: ncj
@date: 2026/08/01
@description: Host 负责：
    - 启动 stdio 子进程或连接远程 Streamable HTTP Server
    - 完整调用链：initialize -> tools/list / resources/list -> tools/call / resources/read
    - 工具调用超时、Server 异常退出、重复调用与无效 Schema 的错误处理
    - 将服务端通知（progress / resources/updated / list_changed）转成回调事件
    - 关联 session / server / tool 名 / 耗时 / 结果状态，但不记录敏感参数
    Host 本身不做权限判断（由 PermissionPolicy 在 Runtime 层决定）。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from evo_agent import errors
from evo_agent.config import Config, McpServerConfig
from evo_agent.mcp.client import McpStdioClient
from evo_agent.mcp.http_client import McpHttpClient
from evo_agent.proc import ProcessManager

logger = logging.getLogger("evo.mcp.host")

# 服务端通知事件
NOTIFY_PROGRESS = "notifications/progress"
NOTIFY_RESOURCE_UPDATED = "notifications/resources/updated"
NOTIFY_TOOLS_CHANGED = "notifications/tools/list_changed"

HostNotificationFn = Callable[[str, str, str, Optional[Dict[str, Any]]], None]
# 参数: (server_name, notification_method, session_id?, params)


@dataclass
class HostTool:
    """Host 视角的工具（跨 Server 命名空间）。"""

    name: str
    server: str
    description: str
    input_schema: Dict[str, Any]
    annotations: Dict[str, Any] = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        """带 Server 前缀的完整名。"""
        return f"{self.server}.{self.name}"

    def to_model_dict(self) -> Dict[str, Any]:
        """转模型可见的工具定义。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


@dataclass
class ToolCallResult:
    """工具调用结果（结构化）。"""

    ok: bool
    text: str
    structured: Optional[Dict[str, Any]] = None
    error_kind: str = ""           # schema_invalid / timeout / connection / execution / denied
    duration_ms: int = 0
    server: str = ""


class McpHost:
    """MCP Host 管理器。

    @description: 管理全部已配置 Server 连接；启动失败记录但不阻断其他 Server。
    """

    def __init__(self, config: Config, *,
                 on_notification: Optional[HostNotificationFn] = None,
                 manager: Optional[ProcessManager] = None) -> None:
        self.config = config
        self.on_notification = on_notification
        self._manager = manager
        self._clients: Dict[str, Any] = {}
        self._lock = threading.RLock()
        self._tools: Dict[str, HostTool] = {}
        self._resources: Dict[str, Dict[str, Any]] = {}
        self._connected_servers: List[str] = []

    # ---------- 连接管理 ----------
    def connect_all(self) -> None:
        """连接全部已配置 Server 并发现工具/资源。"""
        for server_cfg in self.config.mcp_servers:
            try:
                self.connect_server(server_cfg)
            except errors.EvoError as exc:
                logger.error("连接 MCP Server 失败 [%s]: %s", server_cfg.name, exc)

    def connect_server(self, server_cfg: McpServerConfig) -> None:
        """连接单个 Server 并完成初始化与发现。

        参数:
            server_cfg: Server 配置
        异常:
            EvoError(mcp.*): 连接/握手/发现失败
        """
        if server_cfg.name in self._clients:
            return
        timeout = float(self.config.get("mcp.server_timeout_s", 15))
        if server_cfg.url:
            client: Any = McpHttpClient(server_cfg.name, server_cfg.url,
                                        token=self.config.a2a_token,
                                        on_notification=self._make_notifier(server_cfg.name))
        else:
            if not server_cfg.command:
                raise errors.config_error(errors.E_CONFIG_INVALID,
                                          f"MCP Server '{server_cfg.name}' 缺少 command 或 url")
            # 保证子进程可导入本包（-m evo_agent.*）：注入 PYTHONPATH
            import evo_agent  # noqa: PLC0415 - 取包根目录
            pkg_root = str(Path(evo_agent.__file__).resolve().parent.parent)
            env = {"PYTHONPATH": pkg_root + os.pathsep + os.environ.get("PYTHONPATH", "")}
            client = McpStdioClient(server_cfg.name, server_cfg.command, cwd=server_cfg.cwd or None,
                                    env=env,
                                    on_notification=self._make_notifier(server_cfg.name),
                                    manager=self._manager)
        client.start()
        # 初始化握手（协议版本/能力协商）
        result = client.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {"subscribe": True}},
            "clientInfo": {"name": "evo-agent-host", "version": "0.1.0"},
        }, timeout=timeout)
        version = result.get("protocolVersion", "")
        if version not in ("2025-06-18", "2025-03-26", "2024-11-05"):
            logger.warning("Server 返回未知协议版本: %s", version)
        client.protocol_version = version
        client.notify("notifications/initialized", {"clientInfo": {"name": "evo-agent-host"}})
        with self._lock:
            self._clients[server_cfg.name] = client
            self._connected_servers.append(server_cfg.name)
        self._discover(server_cfg.name, timeout)

    def _make_notifier(self, server_name: str) -> Callable[[str, Optional[Dict[str, Any]]], None]:
        """构造 Server 通知回调（带上 server 名与会话上下文）。"""

        def notify(method: str, params: Optional[Dict[str, Any]]) -> None:
            session_id = ""
            if method == NOTIFY_TOOLS_CHANGED:
                # 动态工具列表：异步刷新（不能在 reader 线程内同步请求，会死锁）
                threading.Thread(target=self._refresh_tools, args=(server_name,),
                                 daemon=True, name=f"mcp-refresh-{server_name}").start()
            handler = self.on_notification
            if handler is not None:
                try:
                    handler(server_name, method, session_id, params)
                except Exception:  # noqa: BLE001
                    logger.exception("Host 通知回调异常: %s", method)

        return notify

    def _refresh_tools(self, server_name: str, timeout: float = 10.0) -> None:
        """按 list_changed 通知刷新指定 Server 的工具索引。"""
        client = self._clients.get(server_name)
        if client is None:
            return
        tools = client.request("tools/list", timeout=timeout).get("tools", [])
        with self._lock:
            # 移除该 Server 的旧工具，再按新列表注册
            for key in [k for k, t in self._tools.items() if t.server == server_name]:
                self._tools.pop(key, None)
            for t in tools:
                key = t["name"]
                if key in self._tools and self._tools[key].server != server_name:
                    key = f"{server_name}.{t['name']}"
                self._tools[key] = HostTool(
                    name=key, server=server_name,
                    description=t.get("description", ""),
                    input_schema=t.get("inputSchema", {}),
                    annotations=t.get("annotations") or {},
                )

    def _discover(self, server_name: str, timeout: float) -> None:
        """发现工具与资源并写入索引。"""
        client = self._clients[server_name]
        tools = client.request("tools/list", timeout=timeout).get("tools", [])
        resources = client.request("resources/list", timeout=timeout).get("resources", [])
        with self._lock:
            for t in tools:
                key = t["name"]
                if key in self._tools and self._tools[key].server != server_name:
                    key = f"{server_name}.{t['name']}"  # 跨 Server 重名加前缀
                self._tools[key] = HostTool(
                    name=key, server=server_name,
                    description=t.get("description", ""),
                    input_schema=t.get("inputSchema", {}),
                    annotations=t.get("annotations") or {},
                )
            for r in resources:
                uri = f"{server_name}:{r['uri']}" if r["uri"] in self._resources else r["uri"]
                self._resources[uri] = {"uri": r["uri"], "server": server_name, **r}
                self._resources[r["uri"]] = {"uri": r["uri"], "server": server_name, **r}

    # ---------- 查询 ----------
    @property
    def connected_servers(self) -> List[str]:
        """已连接 Server 列表。"""
        with self._lock:
            return list(self._connected_servers)

    @property
    def tools(self) -> List[HostTool]:
        """已发现工具。"""
        with self._lock:
            return list(self._tools.values())

    def get_tool(self, name: str) -> Optional[HostTool]:
        """按名称取工具（先精确后前缀匹配）。"""
        with self._lock:
            tool = self._tools.get(name)
            if tool is not None:
                return tool
            for key, tool in self._tools.items():
                if key.endswith(f".{name}") or key == name:
                    return tool
        return None

    def list_resources(self) -> List[Dict[str, Any]]:
        """已发现资源。"""
        with self._lock:
            return list(self._resources.values())

    def get_resource(self, uri: str) -> Optional[Dict[str, Any]]:
        """按 URI 取资源。"""
        with self._lock:
            return self._resources.get(uri)

    # ---------- 调用链 ----------
    def call_tool(self, tool_name: str, args: Dict[str, Any], *,
                  timeout: Optional[float] = None) -> ToolCallResult:
        """调用工具（含 Schema 校验、超时、连接错误处理）。

        参数:
            tool_name: Host 内工具名
            args: 结构化参数（禁止字符串拼接执行）
            timeout: 超时秒数，None 用配置
        返回:
            ToolCallResult（结构化结果，永不抛异常）
        """
        tool = self.get_tool(tool_name)
        if tool is None:
            return ToolCallResult(ok=False, text=f"工具不存在: {tool_name}", error_kind="missing")
        if timeout is None:
            timeout = float(self.config.runtime_config.get("tool_timeout_s", 15))
        # Schema 校验（执行前拦截，验收场景 4）
        from evo_agent.mcp.json_schema import validate_args
        schema_errors = validate_args(tool.input_schema, args)
        if schema_errors:
            return ToolCallResult(ok=False, text=f"参数不符合 Schema: {'; '.join(schema_errors)}",
                                  error_kind="schema_invalid", server=tool.server)
        client = self._clients.get(tool.server)
        if client is None:
            return ToolCallResult(ok=False, text=f"MCP Server 未连接: {tool.server}",
                                  error_kind="connection", server=tool.server)
        started = time.monotonic()
        try:
            result = client.request("tools/call", {"name": tool.name, "arguments": args}, timeout=timeout)
        except errors.EvoError as exc:
            duration = int((time.monotonic() - started) * 1000)
            if exc.code == errors.E_CANCELLED:
                return ToolCallResult(ok=False, text=str(exc), error_kind="cancelled",
                                      duration_ms=duration, server=tool.server)
            if exc.code == errors.E_TIMEOUT_TOOL:
                return ToolCallResult(ok=False, text=str(exc), error_kind="timeout",
                                      duration_ms=duration, server=tool.server)
            return ToolCallResult(ok=False, text=str(exc), error_kind="connection",
                                  duration_ms=duration, server=tool.server)
        duration = int((time.monotonic() - started) * 1000)
        content = result.get("content") or []
        text = " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
        is_error = bool(result.get("isError"))
        structured = result.get("structuredContent")
        kind = "execution" if is_error else ""
        logger.info("tool 调用完成 [server=%s tool=%s ok=%s duration=%dms]",
                    tool.server, tool.name, not is_error, duration)
        return ToolCallResult(ok=not is_error, text=text, structured=structured,
                              error_kind=kind, duration_ms=duration, server=tool.server)

    def read_resource(self, uri: str, *, timeout: Optional[float] = None) -> Tuple[str, str]:
        """读取资源。

        参数:
            uri: 资源 URI（原始或带 server 前缀）
            timeout: 超时秒数
        返回:
            (文本内容, mimeType)
        异常:
            EvoError(mcp.*): 读取失败
        """
        info = self.get_resource(uri)
        if info is None:
            raise errors.mcp_error(errors.E_TOOL_NOT_FOUND, f"资源不存在: {uri}")
        server = info["server"]
        client = self._clients.get(server)
        if client is None:
            raise errors.mcp_error(errors.E_MCP_CONNECTION, f"MCP Server 未连接: {server}")
        if timeout is None:
            timeout = float(self.config.get("mcp.server_timeout_s", 15))
        result = client.request("resources/read", {"uri": info["uri"]}, timeout=timeout)
        contents = result.get("contents") or []
        first = contents[0] if contents else {}
        return str(first.get("text", "")), str(first.get("mimeType", "text/plain"))

    def subscribe_resource(self, uri: str) -> None:
        """订阅资源变更通知。"""
        info = self.get_resource(uri)
        if info is None:
            raise errors.mcp_error(errors.E_TOOL_NOT_FOUND, f"资源不存在: {uri}")
        client = self._clients.get(info["server"])
        if client is None:
            return
        client.request("resources/subscribe", {"uri": info["uri"]}, timeout=10.0)

    def abort_pending(self) -> None:
        """中止全部在途 MCP 请求（取消传播，不杀进程）。"""
        with self._lock:
            clients = list(self._clients.values())
        for client in clients:
            try:
                client.abort_pending()
            except Exception:  # noqa: BLE001
                logger.exception("中止在途请求失败")

    # ---------- 生命周期 ----------
    def shutdown(self) -> None:
        """关闭全部连接并回收子进程。"""
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._connected_servers.clear()
            self._tools.clear()
            self._resources.clear()
        for client in clients:
            try:
                client.shutdown()
            except Exception:  # noqa: BLE001
                logger.exception("关闭 MCP 客户端失败")

    def __enter__(self) -> "McpHost":
        self.connect_all()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.shutdown()
