"""错误模型：统一的分层错误码与异常类型。

@author: ncj
@date: 2026/08/01
@description: 按需求文档第六节，错误至少区分：配置、鉴权、协议不兼容、能力不支持、
    超时、取消、权限拒绝、工具执行、模型和内部错误。所有错误带 layer 与 code，
    CLI 依据 layer 告知开发者失败发生在模型 / MCP / A2A / 权限 / 本地进程哪一层。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


# 错误发生层（CLI 提示开发者定位问题的第一线索）
LAYER_CONFIG = "config"          # 配置文件/环境变量错误
LAYER_AUTH = "auth"              # 鉴权失败
LAYER_PROTOCOL = "protocol"      # 协议不兼容 / 非法报文
LAYER_CAPABILITY = "capability"  # 能力不支持
LAYER_MODEL = "model"            # 模型层错误
LAYER_MCP = "mcp"                # MCP 连接/工具执行错误
LAYER_A2A = "a2a"                # A2A 服务/客户端错误
LAYER_PERMISSION = "permission"  # 权限拒绝
LAYER_LOCAL = "local"            # 本地进程/IO 错误
LAYER_INTERNAL = "internal"      # 内部错误

# 错误码（分层前缀）
E_CONFIG_MISSING = "config.missing"          # 缺少必要配置
E_CONFIG_INVALID = "config.invalid"          # 配置非法
E_AUTH_UNAUTHORIZED = "auth.unauthorized"    # 未认证 / token 无效
E_AUTH_FORBIDDEN = "auth.forbidden"          # 已认证但无权限
E_PROTOCOL_INCOMPATIBLE = "protocol.incompatible"  # 协议版本不兼容
E_PROTOCOL_INVALID_JSON = "protocol.invalid_json"  # 非法 JSON/报文
E_PROTOCOL_UNEXPECTED = "protocol.unexpected"      # 意外报文
E_CAPABILITY_UNSUPPORTED = "capability.unsupported"  # 对方不支持所需能力
E_CAPABILITY_MISSING_TOOL = "capability.missing_tool"  # 工具不存在
E_TIMEOUT_TOOL = "timeout.tool"            # 工具调用超时
E_TIMEOUT_RUNTIME = "timeout.runtime"      # 整体任务超时
E_TIMEOUT_MODEL = "timeout.model"          # 模型单步超时
E_TIMEOUT_NETWORK = "timeout.network"      # 网络超时
E_CANCELLED = "cancelled.by_user"          # 用户取消
E_CANCELLED_TIMEOUT = "cancelled.timeout"  # 超时取消
E_PERMISSION_DENIED = "permission.denied"          # 权限拒绝
E_PERMISSION_NOT_APPROVED = "permission.not_approved"  # 未获批准
E_PERMISSION_PATH = "permission.path_escape"        # 路径越界
E_PERMISSION_NETWORK = "permission.network_restricted"  # 网络受限
E_TOOL_NOT_FOUND = "tool.not_found"        # 工具不存在
E_TOOL_SCHEMA = "tool.schema_invalid"      # 参数不符合 Schema
E_TOOL_EXECUTION = "tool.execution_failed"  # 工具执行失败
E_TOOL_UNKNOWN = "tool.unknown"            # 未知工具
E_MODEL_REQUEST = "model.request_failed"   # 模型请求失败
E_MODEL_UNEXPECTED = "model.unexpected_stop"  # 模型意外停止
E_INTERNAL = "internal.unexpected"         # 内部错误
E_MCP_CONNECTION = "mcp.connection_lost"   # MCP 连接断开
E_MCP_NOT_CONNECTED = "mcp.not_connected"  # MCP 未连接
E_REPLAY_DENIED = "replay.denied"          # 相同任务重放被拒绝
E_CANCEL_INVALID = "cancel.invalid"        # 无法取消（已终态）


@dataclass(frozen=True)
class ErrorInfo:
    """错误信息载体：layer + code + 人类可读消息。"""

    layer: str
    code: str
    message: str


class EvoError(Exception):
    """统一业务异常，携带分层错误码。"""

    def __init__(self, layer: str, code: str, message: str, cause: Optional[BaseException] = None) -> None:
        super().__init__(message)
        self.layer = layer
        self.code = code
        self.message = message
        self.cause = cause

    def to_info(self) -> ErrorInfo:
        """转换为 ErrorInfo 供序列化 / 展示。"""
        return ErrorInfo(layer=self.layer, code=self.code, message=self.message)

    def __str__(self) -> str:
        return f"[{self.layer}][{self.code}] {self.message}"

    @classmethod
    def from_info(cls, info: ErrorInfo) -> "EvoError":
        """由 ErrorInfo 还原异常。"""
        return cls(info.layer, info.code, info.message)


def config_error(code: str, message: str) -> EvoError:
    """构造配置层错误。"""
    return EvoError(LAYER_CONFIG, code, message)


def auth_error(code: str, message: str) -> EvoError:
    """构造鉴权层错误。"""
    return EvoError(LAYER_AUTH, code, message)


def protocol_error(code: str, message: str) -> EvoError:
    """构造协议层错误。"""
    return EvoError(LAYER_PROTOCOL, code, message)


def capability_error(code: str, message: str) -> EvoError:
    """构造能力层错误。"""
    return EvoError(LAYER_CAPABILITY, code, message)


def model_error(code: str, message: str, cause: Optional[BaseException] = None) -> EvoError:
    """构造模型层错误。"""
    return EvoError(LAYER_MODEL, code, message, cause)


def mcp_error(code: str, message: str, cause: Optional[BaseException] = None) -> EvoError:
    """构造 MCP 层错误。"""
    return EvoError(LAYER_MCP, code, message, cause)


def a2a_error(code: str, message: str) -> EvoError:
    """构造 A2A 层错误。"""
    return EvoError(LAYER_A2A, code, message)


def permission_error(code: str, message: str) -> EvoError:
    """构造权限层错误。"""
    return EvoError(LAYER_PERMISSION, code, message)


def local_error(code: str, message: str, cause: Optional[BaseException] = None) -> EvoError:
    """构造本地进程层错误。"""
    return EvoError(LAYER_LOCAL, code, message, cause)


def internal_error(message: str, cause: Optional[BaseException] = None) -> EvoError:
    """构造内部错误。"""
    return EvoError(LAYER_INTERNAL, E_INTERNAL, message, cause)
