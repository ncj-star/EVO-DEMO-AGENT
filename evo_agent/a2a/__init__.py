"""A2A 协议与服务包。

@author: ncj
@date: 2026/08/01
@description: 自实现的 A2A v0.3.0 子集（未使用官方 SDK）：
    Agent Card 发现、message/send、tasks/get、tasks/cancel、message/stream (SSE)、
    tasks/pushNotificationConfig、Bearer 鉴权、跨 Agent 委派路由。
"""

A2A_PROTOCOL_VERSION = "0.3.0"

__all__ = ["A2A_PROTOCOL_VERSION"]

