"""MCP 协议栈包。

@author: ncj
@date: 2026/08/01
@description: 自实现的 MCP 子集：stdio（2025-06-18 新行分隔 JSON-RPC，兼容读取
    LSP Content-Length 帧）、Streamable HTTP、客户端/服务端/Host。
"""

from evo_agent.mcp.protocol import MCP_PROTOCOL_VERSION, MCP_SUPPORTED_VERSIONS

__all__ = ["MCP_PROTOCOL_VERSION", "MCP_SUPPORTED_VERSIONS"]
