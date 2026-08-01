"""MCP 服务端基类：请求分发、初始化握手、工具/资源注册与调用链。

@author: ncj
@date: 2026/08/01
@description: 同时服务于 stdio 与 Streamable HTTP 两种传输（传输层注入通知发送
    回调）。实现 initialize / ping / tools/list / tools/call / resources/list /
    resources/read / resources/subscribe / resources/unsubscribe 完整调用链，
    以及 progress / resources/updated 服务端通知。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from evo_agent import errors
from evo_agent.mcp import protocol
from evo_agent.mcp.protocol import (JSONRPC_INVALID_PARAMS, JSONRPC_INTERNAL_ERROR,
                                    JSONRPC_METHOD_NOT_FOUND, MCP_SUPPORTED_VERSIONS)

logger = logging.getLogger("evo.mcp.server")

NotifyFn = Callable[[str, Optional[Dict[str, Any]]], None]


@dataclass
class ToolDef:
    """工具定义。"""

    name: str
    description: str
    input_schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any], "ToolContext"], Dict[str, Any]]
    annotations: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """序列化为 tools/list 条目。"""
        item: Dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations:
            item["annotations"] = self.annotations
        return item


@dataclass
class ResourceDef:
    """资源定义。"""

    uri: str
    name: str
    description: str
    mime_type: str
    handler: Callable[[], str]

    def to_dict(self) -> Dict[str, Any]:
        """序列化为 resources/list 条目。"""
        return {"uri": self.uri, "name": self.name, "description": self.description,
                "mimeType": self.mime_type}


class ToolContext:
    """工具调用上下文：向客户端发进度通知 / 资源更新通知。

    @description: 进度通知参数按 MCP 规范 progressToken 回传。
    """

    def __init__(self, notify: Optional[NotifyFn], progress_token: Optional[Any] = None) -> None:
        self._notify = notify
        self._progress_token = progress_token

    def send_progress(self, progress: float, total: float, message: str = "") -> None:
        """发送进度通知（0~100）。"""
        if self._notify is None or self._progress_token is None:
            return
        params: Dict[str, Any] = {"progressToken": self._progress_token, "progress": progress, "total": total}
        if message:
            params["message"] = message
        self._notify("notifications/progress", params)

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        """发送任意服务端通知。"""
        if self._notify is None:
            return
        self._notify(method, params)


def tool_error(message: str, structured: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造工具失败结果（isError=True）。"""
    result: Dict[str, Any] = {"content": [{"type": "text", "text": message}], "isError": True}
    if structured is not None:
        result["structuredContent"] = structured
    return result


def tool_ok(text: str, structured: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造工具成功结果。"""
    result: Dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if structured is not None:
        result["structuredContent"] = structured
    return result


class McpServerBase:
    """MCP 服务端基类。

    @description: 子类注册工具与资源后，由传输层逐条喂入 handle_message。
    """

    server_name = "evo-mcp-base"
    server_version = "0.1.0"
    capabilities: Dict[str, Any] = {
        "tools": {"listChanged": True},
        "resources": {"subscribe": True, "listChanged": True},
        "logging": {},
    }

    def __init__(self) -> None:
        self._tools: Dict[str, ToolDef] = {}
        self._resources: Dict[str, ResourceDef] = {}
        self._lock = threading.RLock()
        self._notify: Optional[NotifyFn] = None
        self.protocol_version: Optional[str] = None
        self.client_capabilities: Dict[str, Any] = {}

    # ---------- 传输层接口 ----------
    def set_notifier(self, notify: Optional[NotifyFn]) -> None:
        """注入通知发送回调（由传输层提供）。"""
        self._notify = notify

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        """服务端主动通知（如 resources/updated）。"""
        if self._notify is not None:
            try:
                self._notify(method, params)
            except Exception:  # noqa: BLE001
                logger.exception("发送通知失败: %s", method)

    # ---------- 注册 ----------
    def register_tool(self, name: str, description: str, input_schema: Dict[str, Any],
                      handler: Callable[[Dict[str, Any], ToolContext], Dict[str, Any]],
                      annotations: Optional[Dict[str, Any]] = None) -> None:
        """注册工具（含输入 Schema 与执行函数）。"""
        with self._lock:
            self._tools[name] = ToolDef(name, description, input_schema, handler, annotations or {})

    def unregister_tool(self, name: str) -> bool:
        """注销工具（动态工具列表演示）。"""
        with self._lock:
            return self._tools.pop(name, None) is not None

    def register_resource(self, uri: str, name: str, description: str, mime_type: str,
                          handler: Callable[[], str]) -> None:
        """注册资源。"""
        with self._lock:
            self._resources[uri] = ResourceDef(uri, name, description, mime_type, handler)

    def list_tools(self) -> List[Dict[str, Any]]:
        """当前工具列表（动态）。"""
        with self._lock:
            return [t.to_dict() for t in self._tools.values()]

    def list_resources(self) -> List[Dict[str, Any]]:
        """当前资源列表。"""
        with self._lock:
            return [r.to_dict() for r in self._resources.values()]

    # ---------- 消息分发 ----------
    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """处理一条 JSON-RPC 报文，返回响应或 None（通知）。

        参数:
            msg: 解析后的报文
        返回:
            响应报文；通知返回 None
        异常:
            无（内部错误转为 JSON-RPC error 响应）
        """
        if protocol.is_notification(msg):
            self._handle_notification(msg)
            return None
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}
        try:
            result = self._dispatch(method, params)
        except errors.EvoError as exc:
            return protocol.make_error_response(req_id, JSONRPC_INTERNAL_ERROR, str(exc))
        except Exception as exc:  # noqa: BLE001 - 服务端兜底
            logger.exception("处理请求异常: %s", method)
            return protocol.make_error_response(req_id, JSONRPC_INTERNAL_ERROR, f"internal error: {exc}")
        if result is None:
            return protocol.make_response(req_id, {})
        return protocol.make_response(req_id, result)

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Any:
        """方法分发。"""
        handlers = {
            "initialize": self._handle_initialize,
            "ping": lambda _p: {},
            "tools/list": self._handle_tools_list,
            "tools/call": self._handle_tools_call,
            "resources/list": self._handle_resources_list,
            "resources/read": self._handle_resources_read,
            "resources/subscribe": self._handle_resources_subscribe,
            "resources/unsubscribe": self._handle_resources_unsubscribe,
            "logging/setLevel": lambda _p: {},
        }
        handler = handlers.get(method)
        if handler is None:
            raise errors.protocol_error(JSONRPC_METHOD_NOT_FOUND, f"方法不存在: {method}")
        return handler(params)

    def _handle_notification(self, msg: Dict[str, Any]) -> None:
        """处理通知（initialized 等）。"""
        method = msg.get("method", "")
        params = msg.get("params") or {}
        if method == "notifications/initialized":
            logger.info("客户端已完成初始化: %s", params.get("clientInfo"))
        elif method == "notifications/cancelled":
            logger.info("客户端取消请求: %s", params)
        else:
            logger.debug("忽略通知: %s", method)

    # ---------- 方法实现 ----------
    def _handle_initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        client_version = params.get("protocolVersion", "")
        if client_version in MCP_SUPPORTED_VERSIONS:
            self.protocol_version = client_version
        else:
            # 规范：版本不一致时服务端以自己的版本响应
            self.protocol_version = MCP_SUPPORTED_VERSIONS[0]
        self.client_capabilities = params.get("capabilities") or {}
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": self.capabilities,
            "serverInfo": {"name": self.server_name, "version": self.server_version},
        }

    def _handle_tools_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"tools": self.list_tools()}

    def _handle_tools_call(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name", "")
        args = params.get("arguments") or {}
        with self._lock:
            tool = self._tools.get(name)
        if tool is None:
            return tool_error(f"工具不存在: {name}", {"error": "tool_not_found"})
        # Schema 校验（服务端二次校验，双保险）
        from evo_agent.mcp.json_schema import validate_args
        schema_errors = validate_args(tool.input_schema, args)
        if schema_errors:
            return tool_error(f"参数不符合 Schema: {'; '.join(schema_errors)}",
                              {"error": "schema_invalid", "errors": schema_errors})
        ctx = ToolContext(self._notify, progress_token=params.get("_meta", {}).get("progressToken"))
        return tool.handler(args, ctx)

    def _handle_resources_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"resources": self.list_resources()}

    def _handle_resources_read(self, params: Dict[str, Any]) -> Dict[str, Any]:
        uri = params.get("uri", "")
        with self._lock:
            resource = self._resources.get(uri)
        if resource is None:
            raise errors.protocol_error(JSONRPC_INVALID_PARAMS, f"资源不存在: {uri}")
        return {"contents": [{"uri": uri, "mimeType": resource.mime_type, "text": resource.handler()}]}

    def _handle_resources_subscribe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        uri = params.get("uri", "")
        with self._lock:
            if uri not in self._resources:
                raise errors.protocol_error(JSONRPC_INVALID_PARAMS, f"资源不存在: {uri}")
        logger.info("资源订阅: %s", uri)
        return {}

    def _handle_resources_unsubscribe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {}
