"""MCP Streamable HTTP 客户端（远程 MCP Server，加分项）。

@author: ncj
@date: 2026/08/01
@description: 基于 http.client 实现 Streamable HTTP 子集：
    - POST JSON-RPC，Accept: text/event-stream，响应按 SSE 解析
    - initialize 后保存 Mcp-Session-Id，后续请求回传
    - GET /mcp 长连接接收服务端通知（进度/资源更新），独立线程读取
    - Authorization: Bearer 远程鉴权（token 由配置注入，不落日志）
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.parse
from http.client import HTTPConnection, HTTPSConnection
from typing import Any, Callable, Dict, Optional

from evo_agent import errors
from evo_agent.mcp import protocol

logger = logging.getLogger("evo.mcp.http-client")

NotificationHandler = Callable[[str, Optional[Dict[str, Any]]], None]


def _parse_sse_events(chunk_iter) -> list:
    """从 SSE 字节迭代器中解析事件块，返回 data 行 JSON 列表。"""
    events: list = []
    data_lines: list = []
    for raw in chunk_iter:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                payload = "\n".join(data_lines)
                try:
                    events.append(json.loads(payload))
                except ValueError:
                    pass
                data_lines = []
            continue
        if line.startswith("data:"):
            data_lines.append(line[len("data:"):].lstrip())
    return events


class McpHttpClient:
    """Streamable HTTP MCP 客户端连接。

    @description: 接口与 McpStdioClient 对齐（start/request/notify/shutdown/
        is_alive），Host 可透明使用。
    """

    def __init__(self, name: str, base_url: str, *, token: str = "",
                 on_notification: Optional[NotificationHandler] = None,
                 timeout: float = 15.0) -> None:
        self.name = name
        self.token = token
        self.on_notification = on_notification
        self._timeout = timeout
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in ("http", "https"):
            raise errors.config_error(errors.E_CONFIG_INVALID, f"非 HTTP 地址: {base_url}")
        self._use_https = parsed.scheme == "https"
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or (443 if self._use_https else 80)
        self._path = parsed.path or "/mcp"
        if not self._path.endswith("/"):
            self._path += "/" if self._path == "" else ""
        self._conn: Optional[HTTPConnection] = None
        self._session_id: str = ""
        self._lock = threading.RLock()
        self._next_id = 0
        self._stream_thread: Optional[threading.Thread] = None
        self._connected = False
        self.server_info: Optional[Dict[str, Any]] = None
        self.protocol_version: Optional[str] = None

    # ---------- 生命周期 ----------
    @property
    def is_alive(self) -> bool:
        """连接是否可用。"""
        return self._connected

    def start(self) -> None:
        """建立连接（HTTP 惰性连接，仅标记就绪）。"""
        self._connected = True

    def shutdown(self, grace: float = 1.0) -> None:
        """关闭连接与通知流。"""
        self._connected = False
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
        # 通知流线程随连接关闭自动退出

    def _ensure_conn(self) -> HTTPConnection:
        """获取复用连接。"""
        conn_cls = HTTPSConnection if self._use_https else HTTPConnection
        if self._conn is None:
            self._conn = conn_cls(self._host, self._port, timeout=self._timeout)
        return self._conn

    # ---------- 请求 ----------
    def request(self, method: str, params: Optional[Dict[str, Any]] = None,
                timeout: Optional[float] = None) -> Any:
        """发送 JSON-RPC 请求并返回 result。

        异常:
            EvoError(mcp.*): 连接/超时/协议错误
        """
        if not self._connected:
            raise errors.mcp_error(errors.E_MCP_CONNECTION, f"MCP Server 未连接: {self.name}")
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
        if params is None:
            params = {}
        if method == "tools/call" and "progressToken" not in params.get("_meta", {}):
            params = {**params, "_meta": {**params.get("_meta", {}),
                                          "progressToken": f"pt-{req_id}"}}
        msg = protocol.make_request(req_id, method, params)
        response = self._post(msg, timeout or self._timeout)
        if "error" in response:
            err = response["error"]
            raise errors.mcp_error(errors.E_TOOL_EXECUTION if method == "tools/call" else errors.E_MCP_CONNECTION,
                                   f"MCP 请求失败: {self.name}.{method} -> {err.get('message', err)}")
        # 长工具调用时启动通知流（惰性）
        self._ensure_notification_stream()
        return response.get("result")

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        """发送通知（无响应）。"""
        if not self._connected:
            return
        try:
            self._post(protocol.make_notification(method, params), self._timeout)
        except Exception:  # noqa: BLE001
            pass

    def _post(self, msg: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        """POST 一条报文并解析 SSE 响应。"""
        conn = self._ensure_conn()
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        try:
            conn.request("POST", self._path or "/", body=body, headers=headers)
            response = conn.getresponse()
        except OSError as exc:
            self._connected = False
            raise errors.mcp_error(errors.E_MCP_CONNECTION, f"MCP HTTP 连接失败: {self.name} ({exc})")
        if response.status == 401:
            try:
                response.read()
            except OSError:
                pass
            raise errors.auth_error(errors.E_AUTH_UNAUTHORIZED, "远程 MCP Server 鉴权失败 (401)")
        if response.status != 200:
            text = response.read(4096).decode("utf-8", errors="replace")
            self._connected = False
            raise errors.mcp_error(errors.E_MCP_CONNECTION, f"MCP HTTP 错误 {response.status}: {text}")
        session_id = response.getheader("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id
        events = _parse_sse_events(response)
        # 确保响应体完整消费，连接回到可复用状态（否则报 CannotSendRequest）
        try:
            response.read()
        except OSError:
            pass
        if not events:
            raise errors.mcp_error(errors.E_PROTOCOL_UNEXPECTED, "MCP HTTP 响应为空")
        return events[0]

    # ---------- 通知流 ----------
    def _ensure_notification_stream(self) -> None:
        """惰性启动 GET 通知流线程（幂等）。"""
        if self._stream_thread is not None and self._stream_thread.is_alive():
            return
        if not self._session_id:
            return
        self._stream_thread = threading.Thread(
            target=self._notification_stream_loop, name=f"mcp-http-stream-{self.name}", daemon=True)
        self._stream_thread.start()

    def _notification_stream_loop(self) -> None:
        """GET 长连接：接收服务端通知并分发。"""
        conn = HTTPConnection(self._host, self._port, timeout=self._timeout) \
            if not self._use_https else HTTPSConnection(self._host, self._port, timeout=self._timeout)
        headers = {"Accept": "text/event-stream", "Mcp-Session-Id": self._session_id}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            conn.request("GET", self._path or "/", headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                logger.warning("通知流建立失败: %d", response.status)
                return
            for event in _parse_sse_events(response):
                if not self._connected:
                    return
                if protocol.is_notification(event) and self.on_notification is not None:
                    try:
                        self.on_notification(event.get("method", ""), event.get("params") or {})
                    except Exception:  # noqa: BLE001
                        logger.exception("通知回调异常")
        except OSError as exc:
            logger.debug("通知流断开: %s", exc)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
