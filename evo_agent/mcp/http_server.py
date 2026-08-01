"""MCP Streamable HTTP Server（远程 MCP 服务，加分项）。

@author: ncj
@date: 2026/08/01
@description: 把 TodoMcpServer 暴露为 Streamable HTTP 端点：
    - POST /mcp：JSON-RPC 请求，SSE 响应；initialize 创建会话（Mcp-Session-Id）
    - GET /mcp：带 Mcp-Session-Id 的长连接，推送服务端通知（SSE）
    - 可选 Bearer 鉴权（--token），401 拒绝
    - 会话空闲超时清理（默认 5 分钟）
"""

from __future__ import annotations

import argparse
import json
import queue
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from evo_agent.mcp import protocol
from evo_agent.mcp.todo_server import TodoMcpServer

SESSION_TTL_S = 300
KEEPALIVE_S = 15


class McpHttpSession:
    """HTTP 会话：持有一个 Server 实例与通知队列。"""

    def __init__(self, session_id: str, server: TodoMcpServer) -> None:
        self.id = session_id
        self.server = server
        self.notifications: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.last_active = time.monotonic()
        self.started = False
        # 服务端通知 -> 会话队列
        server.set_notifier(self._push)

    def _push(self, method: str, params: Optional[Dict[str, Any]]) -> None:
        try:
            self.notifications.put_nowait(protocol.make_notification(method, params))
        except queue.Full:
            pass

    def touch(self) -> None:
        """刷新活跃时间。"""
        self.last_active = time.monotonic()

    @property
    def expired(self) -> bool:
        """会话是否过期。"""
        return time.monotonic() - self.last_active > SESSION_TTL_S


class _McpHttpHandler(BaseHTTPRequestHandler):
    """HTTP 请求处理：POST 请求响应、GET 通知流。"""

    protocol_version = "HTTP/1.1"
    server_version = "EvoMcpHttp/0.1"

    sessions: Dict[str, McpHttpSession] = {}
    sessions_lock = threading.Lock()
    token: str = ""
    server_factory: Any = None

    # ---------- 鉴权 ----------
    def _authorized(self) -> bool:
        """校验 Bearer token（未配置 token 时不要求鉴权）。"""
        if not self.token:
            return True
        header = self.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        return header == expected

    # ---------- 路由 ----------
    def do_POST(self) -> None:  # noqa: N802 - http.server 命名约定
        if not self._authorized():
            self._send_unauthorized()
            return
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > 16 * 1024 * 1024:
            self._send_json_error(400, "非法报文长度")
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self._send_json_error(400, "非法 JSON")
            return

        session_id = self.headers.get("Mcp-Session-Id", "")
        session = self._get_session(session_id)
        if session is None:
            if body.get("method") != "initialize":
                self._send_json_error(400, "未初始化会话")
                return
            session_id = secrets.token_hex(16)
            session = McpHttpSession(session_id, self.server_factory())
            with self.sessions_lock:
                self.sessions[session_id] = session
            session.started = True
        session.touch()

        response = session.server.handle_message(body)
        if response is not None:
            payload = json.dumps(response, ensure_ascii=False)
            sse = f"event: message\ndata: {payload}\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Mcp-Session-Id", session_id)
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
        else:
            self._send_json({"ok": True})

    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            self._send_unauthorized()
            return
        session_id = self.headers.get("Mcp-Session-Id", "")
        session = self._get_session(session_id)
        if session is None:
            self._send_json_error(400, "会话不存在")
            return
        session.touch()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_push = time.monotonic()
        try:
            while True:
                try:
                    msg = session.notifications.get(timeout=1.0)
                    data = json.dumps(msg, ensure_ascii=False)
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_push = time.monotonic()
                except queue.Empty:
                    if time.monotonic() - last_push > KEEPALIVE_S:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                        last_push = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.wfile.close()

    # ---------- 会话 ----------
    def _get_session(self, session_id: str) -> Optional[McpHttpSession]:
        with self.sessions_lock:
            return self.sessions.get(session_id)

    # ---------- 响应 ----------
    def _send_unauthorized(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Bearer realm="evo-mcp"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, obj: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json_error(self, status: int, message: str) -> None:
        self._send_json({"jsonrpc": "2.0", "error": {"code": -32600, "message": message}}, status)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 基类签名
        # 请求日志不打印 Authorization 头（安全）；仅记录状态行
        pass


def _cleanup_sessions(sessions: Dict[str, McpHttpSession], lock: threading.Lock) -> None:
    """后台清理过期会话。"""
    while True:
        time.sleep(SESSION_TTL_S)
        now = time.monotonic()
        with lock:
            expired = [sid for sid, s in sessions.items() if now - s.last_active > SESSION_TTL_S]
            for sid in expired:
                sessions.pop(sid, None)


def run_http_server(*, data_dir: Path, token: str, host: str, port: int,
                    slow_ms: int = 3000, hang_ms: int = 60000) -> ThreadingHTTPServer:
    """启动 Streamable HTTP MCP Server（阻塞式）。

    参数:
        data_dir: 数据目录
        token: Bearer token（空串不鉴权）
        host/port: 监听地址
    返回:
        已启动的 HTTPServer
    """
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    def factory() -> TodoMcpServer:
        return TodoMcpServer(data_dir / "todos.json", slow_ms=slow_ms, hang_ms=hang_ms)

    handler = type("Handler", (_McpHttpHandler,), {
        "token": token,
        "server_factory": staticmethod(factory),
    })
    server = ThreadingHTTPServer((host, port), handler)
    cleaner = threading.Thread(target=_cleanup_sessions, args=(handler.sessions, handler.sessions_lock),
                               daemon=True, name="mcp-http-cleaner")
    cleaner.start()
    return server


def main(argv: Optional[list] = None) -> int:
    """HTTP MCP Server 命令行入口。"""
    parser = argparse.ArgumentParser(prog="evo-mcp-http", description="Evo MCP Server (Streamable HTTP)")
    parser.add_argument("--data-dir", default=".", help="数据目录")
    parser.add_argument("--token", default="", help="Bearer token（空则不鉴权）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8124)
    parser.add_argument("--slow-ms", type=int, default=3000)
    args = parser.parse_args(argv)
    import logging
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    server = run_http_server(data_dir=Path(args.data_dir), token=args.token,
                             host=args.host, port=args.port, slow_ms=args.slow_ms)
    print(f"MCP HTTP Server 监听: http://{args.host}:{args.port}/mcp", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
