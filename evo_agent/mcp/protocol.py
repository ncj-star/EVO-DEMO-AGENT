"""MCP 协议常量与消息构造。

@author: ncj
@date: 2026/08/01
@description: 锁定协议版本为 MCP 2025-06-18（子集实现，未使用官方 SDK）。
    stdio 传输采用规范的新行分隔 JSON-RPC 消息；读取端同时兼容 LSP 风格
    Content-Length 帧（自动检测），以便与官方 SDK 互操作。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

# 我们支持并锁定的协议版本（初始化时回显客户端版本）
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_SUPPORTED_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]

# JSON-RPC 错误码（MCP 规范）
JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603


def make_request(req_id: Any, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造 JSON-RPC 请求。"""
    msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def make_response(req_id: Any, result: Optional[Any] = None) -> Dict[str, Any]:
    """构造 JSON-RPC 成功响应。"""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def make_error_response(req_id: Any, code: int, message: str, data: Optional[Any] = None) -> Dict[str, Any]:
    """构造 JSON-RPC 错误响应。"""
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def make_notification(method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造 JSON-RPC 通知（无 id）。"""
    msg: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def parse_message(line: str) -> Dict[str, Any]:
    """解析一条 JSON-RPC 报文；非法时抛 ValueError。"""
    msg = json.loads(line)
    if not isinstance(msg, dict):
        raise ValueError("JSON-RPC 报文必须是对象")
    return msg


def is_notification(msg: Dict[str, Any]) -> bool:
    """是否通知（无 id）。"""
    return "id" not in msg


def is_response(msg: Dict[str, Any]) -> bool:
    """是否响应（含 result 或 error，且有 id）。"""
    return "id" in msg and ("result" in msg or "error" in msg)


def is_request(msg: Dict[str, Any]) -> bool:
    """是否请求（有 method 且无 result/error）。"""
    return "method" in msg and "result" not in msg and "error" not in msg
