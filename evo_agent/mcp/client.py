"""MCP stdio 客户端：进程管理、帧读取、请求/通知路由、超时与清理。

@author: ncj
@date: 2026/08/01
@description: 作为 MCP Host 与 stdio Server 之间的协议面：支持 initialize 握手、
    请求-响应路由、服务端通知分发（progress / resources/updated / message）、
    工具超时、Server 异常退出检测、取消时中止在途请求并清理子进程。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from evo_agent import errors
from evo_agent.mcp import framing, protocol
from evo_agent.proc import ProcessManager, kill_tree, spawn_process

logger = logging.getLogger("evo.mcp.client")

NotificationHandler = Callable[[str, Optional[Dict[str, Any]]], None]


class PendingRequest:
    """在途请求：等待结果/错误/中止。"""

    def __init__(self, req_id: Any) -> None:
        self.req_id = req_id
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[Dict[str, Any]] = None
        self.cancelled = False


class McpStdioClient:
    """MCP stdio 客户端连接。

    @description: 一条连接对应一个 MCP Server 进程；shutdown() 保证子进程回收。
    """

    def __init__(self, name: str, command: List[str], *,
                 env: Optional[Dict[str, str]] = None,
                 cwd: Optional[str] = None,
                 on_notification: Optional[NotificationHandler] = None,
                 on_connection_lost: Optional[Callable[[], None]] = None,
                 manager: Optional[ProcessManager] = None) -> None:
        self.name = name
        self.command = command
        self._env = env
        self._cwd = cwd
        self.on_notification = on_notification
        self.on_connection_lost = on_connection_lost
        self._manager = manager
        self._proc = None
        self._pending: Dict[Any, PendingRequest] = {}
        self._lock = threading.Lock()
        self._next_id = 0
        self._started = False
        self._connected = False
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self.server_info: Optional[Dict[str, Any]] = None
        self.protocol_version: Optional[str] = None

    # ---------- 生命周期 ----------
    @property
    def is_alive(self) -> bool:
        """进程是否存活且已连接。"""
        return self._connected and self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        """启动子进程并读取服务端信息（不握手）。"""
        if self._started:
            return
        self._proc = spawn_process(self.command, cwd=self._cwd, env=self._env, manager=self._manager)
        self._started = True
        self._connected = True
        self._reader_thread = threading.Thread(target=self._read_loop, name=f"mcp-reader-{self.name}", daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._drain_stderr, name=f"mcp-stderr-{self.name}", daemon=True)
        self._stderr_thread.start()

    def shutdown(self, grace: float = 1.0) -> None:
        """关闭连接：中止在途请求并终止子进程（进程树清理）。"""
        with self._lock:
            self._connected = False
            pending = list(self._pending.values())
            self._pending.clear()
        for req in pending:
            req.event.set()
        if self._proc is not None:
            proc = self._proc
            if proc.poll() is None:
                # 先尝试温和退出，再强杀进程树
                try:
                    proc.terminate()
                    proc.wait(timeout=grace)
                except Exception:  # noqa: BLE001
                    pass
                if proc.poll() is None:
                    kill_tree(proc)
            (self._manager or ProcessManager.instance()).unregister(proc)
            self._proc = None

    def abort_pending(self) -> None:
        """取消全部在途请求（不杀进程），用于任务取消时的快速返回。"""
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for req in pending:
            req.cancelled = True
            req.event.set()

    # ---------- 请求/通知 ----------
    def request(self, method: str, params: Optional[Dict[str, Any]] = None,
                timeout: float = 15.0) -> Any:
        """发送请求并等待结果。

        参数:
            method: JSON-RPC 方法名
            params: 请求参数
            timeout: 超时秒数
        返回:
            响应 result
        异常:
            EvoError(mcp.connection_lost / mcp.request_timeout / protocol.* / mcp.tool_execution)
        """
        if not self.is_alive:
            raise errors.mcp_error(errors.E_MCP_CONNECTION, f"MCP Server 连接已断开: {self.name}")
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
            pending = PendingRequest(req_id)
            self._pending[req_id] = pending
        if params is None:
            params = {}
        # 工具调用携带进度 token（服务端据此回传 notifications/progress）
        if method == "tools/call" and "progressToken" not in params.get("_meta", {}):
            params = {**params, "_meta": {**params.get("_meta", {}),
                                          "progressToken": f"pt-{req_id}"}}
        frame = protocol.make_request(req_id, method, params)
        try:
            self._proc.stdin.write(framing.encode_message(frame))
            self._proc.stdin.flush()
        except OSError as exc:
            self._drop_pending(req_id)
            raise errors.mcp_error(errors.E_MCP_CONNECTION, f"写入 MCP Server 失败: {self.name}", cause=exc)
        if not pending.event.wait(timeout):
            self._drop_pending(req_id)
            raise errors.mcp_error(errors.E_TIMEOUT_TOOL, f"MCP 请求超时({timeout}s): {self.name}.{method}")
        if pending.cancelled:
            raise errors.mcp_error(errors.E_CANCELLED, f"MCP 请求已取消: {self.name}.{method}")
        if pending.error is not None:
            raise errors.mcp_error(
                errors.E_TOOL_EXECUTION if method == "tools/call" else errors.E_MCP_CONNECTION,
                f"MCP 请求失败: {self.name}.{method} -> {pending.error.get('message', pending.error)}",
            )
        return pending.result

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        """发送通知（无响应）。"""
        if not self.is_alive:
            return
        try:
            self._proc.stdin.write(framing.encode_message(protocol.make_notification(method, params)))
            self._proc.stdin.flush()
        except OSError:
            pass

    # ---------- 内部 ----------
    def _drop_pending(self, req_id: Any) -> None:
        """移除并标记在途请求失败。"""
        with self._lock:
            pending = self._pending.pop(req_id, None)
        if pending is not None:
            pending.error = {"code": -32000, "message": "connection lost"}
            pending.event.set()

    def _read_loop(self) -> None:
        """读取帧循环：路由响应/通知；EOF 视为连接断开。"""
        while True:
            try:
                msg = framing.read_frame(self._proc.stdout)
            except ValueError as exc:
                logger.error("MCP 帧解析失败 (%s): %s", self.name, exc)
                msg = None
            except OSError as exc:
                logger.error("MCP 管道读取失败 (%s): %s", self.name, exc)
                msg = None
            if msg is None:
                break
            if protocol.is_response(msg):
                self._route_response(msg)
            elif protocol.is_notification(msg):
                self._route_notification(msg)
            else:
                logger.warning("收到意外请求报文，忽略: %s", msg.get("method"))
        self._handle_eof()

    def _route_response(self, msg: Dict[str, Any]) -> None:
        """路由响应到在途请求。"""
        req_id = msg.get("id")
        with self._lock:
            pending = self._pending.pop(req_id, None)
        if pending is None:
            logger.debug("收到未知请求 id 的响应: %s", req_id)
            return
        if "error" in msg:
            pending.error = msg["error"]
        else:
            pending.result = msg.get("result")
        pending.event.set()

    def _route_notification(self, msg: Dict[str, Any]) -> None:
        """分发服务端通知到回调。"""
        handler = self.on_notification
        if handler is None:
            return
        try:
            handler(msg.get("method", ""), msg.get("params") or {})
        except Exception:  # noqa: BLE001 - 通知回调失败不影响协议面
            logger.exception("通知回调异常: %s", msg.get("method"))

    def _drain_stderr(self) -> None:
        """排空 stderr，避免管道阻塞；服务端日志写入本端日志。"""
        if self._proc is None:
            return
        try:
            for line in self._proc.stderr:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.debug("[%s] %s", self.name, text)
        except OSError:
            pass

    def _handle_eof(self) -> None:
        """连接断开：全部在途请求失败并通知上层。"""
        if not self._connected:
            return
        self._connected = False
        logger.warning("MCP Server 连接断开: %s (pid=%s)", self.name, self._proc.pid if self._proc else "?")
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for req in pending:
            req.error = {"code": -32000, "message": "server exited unexpectedly"}
            req.event.set()
        callback = self.on_connection_lost
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001
                logger.exception("on_connection_lost 回调异常")
