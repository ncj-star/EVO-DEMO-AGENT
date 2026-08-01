"""A2A Agent 服务端：任务管理、SSE 流式、Push 通知、鉴权、终态不可变。

@author: ncj
@date: 2026/08/01
@description:
    - /.well-known/agent-card.json：Agent Card（身份/能力/Skills/鉴权方式，无凭据）
    - POST /：JSON-RPC，支持 message/send、tasks/get、tasks/cancel、
      tasks/pushNotificationConfig、message/stream（SSE）
    - 鉴权：Authorization: Bearer <token>，token 列表来自配置（含续期 token），
      401 返回 WWW-Authenticate
    - 幂等：相同 task id 重复提交不重复执行；终态任务返回既有结果
    - 断线重连：tasks/get 可随时查询；服务重启后从事件存储恢复任务状态
    - Push 通知：tasks/pushNotificationConfig 注册 webhook，状态变更 POST
    - 状态流转含 stateTransitionHistory（metadata），终态不可覆盖
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from evo_agent import errors, ids
from evo_agent.a2a.protocol import (Message, Part, Task, TaskStatus, TERMINAL_STATES,
                                    jsonrpc_error, jsonrpc_result, now_ts)
from evo_agent.config import Config
from evo_agent.runtime import events as ev
from evo_agent.runtime.agent import AgentRuntime
from evo_agent.runtime.state import CANCELED, COMPLETED, FAILED, INPUT_REQUIRED, WORKING
from evo_agent.store.event_store import EventStore, TaskRecord

logger = logging.getLogger("evo.a2a.server")

RuntimeFactory = Callable[[], AgentRuntime]
# 每次任务创建新 host + runtime（host_owned=True，任务结束后自动回收子进程）

EVENT_BUFFER_MAX = 500


@dataclass
class A2ATask:
    """运行中的 A2A 任务（含事件缓冲与状态机保护）。"""

    id: str
    task: Task
    record: Optional[TaskRecord]
    runtime: Optional[AgentRuntime] = None
    buffer: List[Tuple[str, Dict[str, Any]]] = field(default_factory=list)  # (event, task_dict)
    condition: threading.Condition = field(default_factory=threading.Condition)
    push_url: str = ""
    push_token: str = ""
    running: bool = False
    cancel_requested: bool = False

    def push_event(self, event: str, task_dict: Dict[str, Any]) -> None:
        """缓冲事件并唤醒等待者（终态后不再变更任务对象）。"""
        with self.condition:
            if self.task.is_terminal and event != "task_ended":
                return
            self.buffer.append((event, task_dict))
            if len(self.buffer) > EVENT_BUFFER_MAX:
                self.buffer = self.buffer[-EVENT_BUFFER_MAX:]
            self.condition.notify_all()

    def snapshot(self, history_length: int = 0) -> Dict[str, Any]:
        """任务当前快照。"""
        with self.condition:
            return self.task.to_dict(history_length=history_length)

    def set_status(self, state: str, message: Optional[Message] = None,
                   progress: Optional[Dict[str, Any]] = None) -> None:
        """更新状态（终态不可覆盖）。"""
        with self.condition:
            if self.task.is_terminal:
                return
            self.task.status = TaskStatus(state=state, message=message, timestamp=now_ts(),
                                          progress=progress)
            transitions = self.task.metadata.setdefault("stateTransitions", [])
            if not transitions or transitions[-1].get("state") != state:
                transitions.append({"state": state, "ts": now_ts()})


class A2ATaskManager:
    """A2A 任务注册表。

    @description: 管理任务生命周期；handle_* 方法返回 JSON-RPC 响应体。
    """

    def __init__(self, config: Config, store: EventStore, runtime_factory: RuntimeFactory) -> None:
        self.config = config
        self.store = store
        self.runtime_factory = runtime_factory
        self._tasks: Dict[str, A2ATask] = {}
        self._lock = threading.RLock()
        self._seq = 0

    # ---------- 查询 ----------
    def get(self, task_id: str) -> Optional[A2ATask]:
        """按 ID 取任务（含从事件存储恢复的终态任务）。"""
        with self._lock:
            wrapper = self._tasks.get(task_id)
        if wrapper is not None:
            return wrapper
        record = self.store.get_task(task_id)
        if record is None:
            return None
        # 从落盘恢复（服务重启后仍可查询）
        return self._restore_from_record(record)

    def _restore_from_record(self, record: TaskRecord) -> A2ATask:
        """从 TaskRecord 重建 A2A Task（终态；状态不可再变）。"""
        parts = [Part.text_part(record.final_answer)] if record.final_answer else []
        for extra in record.artifact_parts:
            if extra.get("kind") == "text" and extra.get("text") != record.final_answer:
                parts.append(Part.text_part(extra["text"]))
        artifacts = [Message(role="agent", parts=parts)] if parts else []
        status_msg = None
        if record.error:
            status_msg = Message(role="agent", parts=[Part.text_part(
                f"[{record.error.get('layer')}][{record.error.get('code')}] {record.error.get('message')}")])
        task = Task(
            id=record.task_id, session_id=record.session_id,
            status=TaskStatus(state=record.state, message=status_msg, timestamp=record.updated_at),
            artifacts=artifacts,
            metadata={"restored": True, "stateTransitions": record.metadata.get("stateTransitions", []),
                      "trace_id": record.trace_id},
        )
        return A2ATask(id=record.task_id, task=task, record=record)

    # ---------- JSON-RPC 方法 ----------
    def handle_send(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """message/send：创建任务或恢复 input-required 任务（幂等）。"""
        task_id = str(params.get("id") or ids.new_task_id())
        message = Message.from_dict(params.get("message") or {})
        text = message.text.strip()
        if not text:
            return jsonrpc_error(req_id, -32602, "message.parts 必须包含非空文本")

        existing = self.get(task_id)
        if existing is not None:
            if existing.task.state == INPUT_REQUIRED:
                return self._resume_task(req_id, existing, task_id, text)
            # 重复提交：返回既有任务，绝不重复执行（验收场景 10）
            logger.info("幂等命中：任务 %s 已存在（state=%s），不重复执行", task_id, existing.task.state)
            snap = existing.snapshot()
            # 标记缓存命中（用副本，避免污染内存任务对象的 metadata），供客户端提示
            md = dict(snap.get("metadata") or {})
            md["replayed"] = True
            snap["metadata"] = md
            return jsonrpc_result(req_id, snap)
        return self._create_task(req_id, task_id, text, message)

    def _create_task(self, req_id: Any, task_id: str, text: str,
                     message: Message) -> Dict[str, Any]:
        """创建并后台执行任务。"""
        wrapper = A2ATask(id=task_id,
                          task=Task(id=task_id, status=TaskStatus(state="submitted", timestamp=now_ts())),
                          record=None)
        with self._lock:
            self._tasks[task_id] = wrapper
        wrapper.task.metadata["trace_id"] = ids.new_trace_id()
        wrapper.task.metadata["sessionId"] = ids.new_session_id()
        wrapper.task.history = [message]
        worker = threading.Thread(target=self._run_worker, args=(wrapper, text),
                                  name=f"a2a-task-{task_id}", daemon=True)
        wrapper.running = True
        worker.start()
        return jsonrpc_result(req_id, wrapper.snapshot())

    def _resume_task(self, req_id: Any, wrapper: A2ATask, task_id: str, text: str) -> Dict[str, Any]:
        """恢复 input-required 任务（补充输入后继续执行）。"""
        if wrapper.running:
            return jsonrpc_error(req_id, -32602, f"任务 {task_id} 正在执行中")
        wrapper.task.history.append(Message.user_message(text))
        # 同步置 working，避免客户端轮询时读到旧的 input-required 提前返回
        wrapper.set_status(WORKING, message=Message(role="agent", parts=[Part.text_part("任务继续执行")]))
        self._broadcast(wrapper, "task_update")
        worker = threading.Thread(target=self._run_worker, args=(wrapper, text, True),
                                  name=f"a2a-resume-{task_id}", daemon=True)
        wrapper.running = True
        worker.start()
        return jsonrpc_result(req_id, wrapper.snapshot())

    # ---------- 执行 ----------
    def _run_worker(self, wrapper: A2ATask, text: str, is_resume: bool = False) -> None:
        """后台执行任务：运行 runtime 并把事件翻译为 A2A Task 更新。"""
        task = wrapper.task
        try:
            wrapper.set_status(WORKING,
                               message=Message(role="agent", parts=[Part.text_part("任务已开始执行")]))
            self._broadcast(wrapper, "task_update")

            runtime: AgentRuntime = self.runtime_factory()
            wrapper.runtime = runtime
            if wrapper.cancel_requested:
                runtime.cancel()

            def on_event(event_type: str, event: Dict[str, Any]) -> None:
                self._translate_event(wrapper, event_type, event)

            # MCP 进度通知桥接（Host -> A2A progress）
            def on_host_notification(server_name: str, method: str, session_id: str,
                                     params: Optional[Dict[str, Any]]) -> None:
                if method == "notifications/progress":
                    wrapper.set_status(WORKING, progress={
                        "current": params.get("progress", 0),
                        "total": params.get("total", 100),
                        "message": params.get("message", ""),
                    })
                    self._broadcast(wrapper, "task_update")

            runtime.host.on_notification = on_host_notification

            record = wrapper.record if is_resume else None
            result = runtime.run(text, task_id=task.id,
                                 session_id=task.metadata.get("sessionId", ""),
                                 resume=record, skip_replay_check=True)
            wrapper.record = self.store.get_task(task.id)  # runtime 已落盘
            # 合并 runtime 元数据（如委派目标 delegatedTo）
            for key, value in (result.metadata or {}).items():
                if key != "input_hash":
                    task.metadata.setdefault(key, value)

            # 已被取消的终态不可覆盖（验收场景 9）
            if wrapper.task.state in TERMINAL_STATES:
                wrapper.running = False
                self._broadcast(wrapper, "task_ended")
                return

            # 翻译终态到 A2A Task
            if result.state == COMPLETED:
                parts = [Part.text_part(result.final_answer)]
                if result.artifact_parts:
                    parts = [Part.from_dict(p) if isinstance(p, dict) else p
                             for p in result.artifact_parts]
                artifact = Message(role="agent", parts=parts)
                task.artifacts = [artifact]
                task.history.append(artifact)
                task.status = TaskStatus(state=COMPLETED, message=None, timestamp=now_ts())
            elif result.state == FAILED:
                err = result.error or {"layer": "internal", "code": "unknown", "message": "未知错误"}
                task.status = TaskStatus(
                    state=FAILED,
                    message=Message(role="agent", parts=[Part.text_part(
                        f"[{err.get('layer')}][{err.get('code')}] {err.get('message')}")]),
                    timestamp=now_ts())
            elif result.state == CANCELED:
                task.status = TaskStatus(state=CANCELED, timestamp=now_ts())
            elif result.state == INPUT_REQUIRED:
                question = result.final_answer or "请补充输入"
                msg = Message(role="agent", parts=[Part.text_part(question)])
                task.status = TaskStatus(state=INPUT_REQUIRED, message=msg, timestamp=now_ts())
                task.history.append(msg)
            # 状态转移历史
            transitions = task.metadata.setdefault("stateTransitions", [])
            if not transitions or transitions[-1].get("state") != task.state:
                transitions.append({"state": task.state, "ts": now_ts()})
            if task.state in TERMINAL_STATES:
                task.metadata["completedAt"] = now_ts()
            self._broadcast(wrapper, "task_update")
            self._push_webhook(wrapper, "task_update")
        except Exception as exc:  # noqa: BLE001 - 任务执行兜底
            logger.exception("任务执行异常: %s", task.id)
            task.status = TaskStatus(
                state=FAILED,
                message=Message(role="agent", parts=[Part.text_part(f"内部错误: {exc}")]),
                timestamp=now_ts())
            self._broadcast(wrapper, "task_update")
            self._push_webhook(wrapper, "task_update")
        finally:
            wrapper.running = False
            self._broadcast(wrapper, "task_ended")

    def _translate_event(self, wrapper: A2ATask, event_type: str, event: Dict[str, Any]) -> None:
        """把 Runtime 事件翻译为 A2A 状态/进度更新。"""
        task = wrapper.task
        data = event.get("data") or {}
        if event_type == ev.TOOL_REQUESTED:
            name = data.get("name", "?")
            wrapper.set_status(WORKING, message=Message(role="agent",
                                                        parts=[Part.text_part(f"正在调用工具 {name}")]))
        elif event_type == ev.TOOL_COMPLETED:
            name = data.get("name", "?")
            wrapper.set_status(WORKING, message=Message(role="agent",
                                                        parts=[Part.text_part(f"工具 {name} 执行完成")]))
        elif event_type == ev.TOOL_DENIED:
            name = data.get("name", "?")
            wrapper.set_status(WORKING, message=Message(role="agent",
                                                        parts=[Part.text_part(f"工具 {name} 被权限策略拒绝")]))
        elif event_type == ev.TOOL_PROGRESS:
            p = data.get("progress")
            total = data.get("total")
            if isinstance(p, (int, float)):
                wrapper.task.status.progress = {"current": p, "total": total or 100,
                                                "message": data.get("message", "")}
        else:
            return
        self._broadcast(wrapper, "task_update")

    def _broadcast(self, wrapper: A2ATask, event: str) -> None:
        """缓冲 + webhook 推送任务更新。"""
        wrapper.push_event(event, wrapper.snapshot())
        self._push_webhook(wrapper, event)

    # ---------- 其他方法 ----------
    def handle_get(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """tasks/get：查询任务（断线重连后仍可查询）。"""
        task_id = str(params.get("id", ""))
        wrapper = self.get(task_id)
        if wrapper is None:
            return jsonrpc_error(req_id, -32001, f"任务不存在: {task_id}")
        history_length = int(params.get("historyLength") or 0)
        return jsonrpc_result(req_id, wrapper.snapshot(history_length))

    def handle_cancel(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """tasks/cancel：取消 working 任务（终态返回既有结果）。"""
        task_id = str(params.get("id", ""))
        wrapper = self.get(task_id)
        if wrapper is None:
            return jsonrpc_error(req_id, -32001, f"任务不存在: {task_id}")
        if wrapper.task.is_terminal:
            return jsonrpc_result(req_id, wrapper.snapshot())
        wrapper.cancel_requested = True
        if wrapper.runtime is not None:
            wrapper.runtime.cancel()
        wrapper.set_status(CANCELED)
        self._broadcast(wrapper, "task_update")
        return jsonrpc_result(req_id, wrapper.snapshot())

    def handle_push_config(self, req_id: Any, params: Dict[str, Any]) -> Dict[str, Any]:
        """tasks/pushNotificationConfig：注册 Push 通知 webhook（加分项）。"""
        task_id = str(params.get("id", ""))
        cfg = params.get("pushNotificationConfig") or {}
        wrapper = self.get(task_id)
        if wrapper is None:
            return jsonrpc_error(req_id, -32001, f"任务不存在: {task_id}")
        wrapper.push_url = str(cfg.get("url", ""))
        wrapper.push_token = str(cfg.get("token", ""))
        return jsonrpc_result(req_id, {"url": wrapper.push_url, "token": bool(wrapper.push_token)})

    def _push_webhook(self, wrapper: A2ATask, event: str) -> None:
        """向注册的 webhook POST 任务更新（后台线程）。"""
        if not wrapper.push_url or event != "task_update":
            return
        payload = {"type": "task_update", "task": wrapper.snapshot()}

        def do_push() -> None:
            import urllib.request
            headers = {"Content-Type": "application/json"}
            if wrapper.push_token:
                headers["Authorization"] = f"Bearer {wrapper.push_token}"
            req = urllib.request.Request(
                wrapper.push_url, data=json.dumps(payload).encode("utf-8"), headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp.read()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Push 通知失败 %s: %s", wrapper.push_url, exc)

        threading.Thread(target=do_push, name=f"a2a-push-{wrapper.id}", daemon=True).start()

    # ---------- 流式 ----------
    def stream_task(self, task_id: str, resume_from_end: bool = False) -> Iterator[Tuple[str, Dict[str, Any]]]:
        """迭代任务事件流（SSE）：先重放缓冲，再等待新事件至终态。

        参数:
            task_id: 任务 ID
            resume_from_end: 只接收新事件（跳过缓冲重放）
        返回:
            (event_name, task_dict) 生成器
        """
        wrapper = self.get(task_id)
        if wrapper is None:
            return
        seen = 0
        last_event = ""
        last_data: Optional[Dict[str, Any]] = None
        while True:
            with wrapper.condition:
                if not resume_from_end and seen < len(wrapper.buffer):
                    event, data = wrapper.buffer[seen]
                    seen += 1
                    yield event, data
                    continue
                seen = len(wrapper.buffer)
                if wrapper.task.is_terminal:
                    return
                wrapper.condition.wait(timeout=10)
                if wrapper.task.is_terminal and seen >= len(wrapper.buffer):
                    return

    # ---------- 心跳 ----------
    def task_count(self) -> int:
        """当前任务数。"""
        with self._lock:
            return len(self._tasks)


class _A2AHandler(BaseHTTPRequestHandler):
    """A2A HTTP 请求处理。"""

    protocol_version = "HTTP/1.1"
    server_version = "EvoA2AServer/0.1"
    manager: A2ATaskManager = None  # type: ignore[assignment]
    tokens: List[str] = []
    card: Dict[str, Any] = {}
    public_url: str = ""

    # ---------- 鉴权 ----------
    def _authorized(self) -> bool:
        """Bearer token 校验（凭据不写日志）。"""
        if not self.tokens:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return header[len("Bearer "):] in self.tokens
        return False

    # ---------- 路由 ----------
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/.well-known/agent-card.json":
            self._send_json(self.card, 200)
            return
        self._send_json({"error": {"message": f"路径不存在: {self.path}"}}, 404)

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer realm="evo-a2a"')
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > 16 * 1024 * 1024:
            self._send_json(jsonrpc_error(None, -32600, "非法报文长度"), 400)
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self._send_json(jsonrpc_error(None, -32700, "非法 JSON"), 400)
            return
        method = body.get("method", "")
        req_id = body.get("id")
        params = body.get("params") or {}

        accept_stream = "text/event-stream" in self.headers.get("Accept", "")
        if method == "message/stream" and not accept_stream:
            self._send_json(jsonrpc_error(req_id, -32602, "message/stream 需要 Accept: text/event-stream"), 400)
            return
        if method == "message/stream":
            self._handle_stream(req_id, params)
            return

        handlers = {
            "message/send": self.manager.handle_send,
            "tasks/get": self.manager.handle_get,
            "tasks/cancel": self.manager.handle_cancel,
            "tasks/pushNotificationConfig": self.manager.handle_push_config,
        }
        handler = handlers.get(method)
        if handler is None:
            self._send_json(jsonrpc_error(req_id, -32601, f"方法不存在: {method}"), 400)
            return
        self._send_json(handler(req_id, params), 200)

    def _handle_stream(self, req_id: Any, params: Dict[str, Any]) -> None:
        """message/stream：SSE 流式任务事件。"""
        task_id = str(params.get("id", ""))
        wrapper = self.manager.get(task_id)
        if wrapper is None:
            self._send_json(jsonrpc_error(req_id, -32001, f"任务不存在: {task_id}"), 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            for event, task_dict in self.manager.stream_task(task_id):
                data = json.dumps(task_dict, ensure_ascii=False)
                self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.wfile.close()

    # ---------- 响应 ----------
    def _send_json(self, obj: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # 不打印请求行（含 Authorization 头安全由底层负责，这里静默）
        pass


def build_agent_card(config: Config, public_url: str) -> Dict[str, Any]:
    """构造 Agent Card。

    参数:
        config: 项目配置
        public_url: Agent 对外端点 URL
    返回:
        Agent Card 字典（不含任何凭据）
    """
    skills = config.a2a_config.get("skills") or [
        {"id": "todo-manager", "name": "待办管理",
         "description": "查询、添加、完成待办事项；支持长任务与进度上报"},
        {"id": "stats", "name": "统计",
         "description": "统计待办数量、完成情况；可触发只读工具调用"},
    ]
    return {
        "name": config.get("project.name", "evo-agent"),
        "description": "Evo Agent Relay：本地 Agent 开发工具暴露的 A2A Agent（MCP 工具驱动）",
        "url": public_url,
        "version": "0.1.0",
        "capabilities": {
            "streaming": True,
            "pushNotifications": True,
            "stateTransitionHistory": True,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": skills,
        "endpoints": [{"url": public_url, "protocolVersion": "0.3.0"}],
        "security": {
            "authenticationSchemes": [
                {"scheme": "bearer", "credentials": "header",
                 "description": "Authorization: Bearer <token>"}
            ]
        },
        "auth": {"schemes": ["bearer"]},
    }


def run_a2a_server(config: Config, store: EventStore, runtime_factory: RuntimeFactory,
                   host: str = "127.0.0.1", port: int = 8123,
                   public_url: str = "") -> ThreadingHTTPServer:
    """启动 A2A Agent 服务（阻塞式 serve_forever 由调用方控制）。

    参数:
        config: 项目配置
        store: 事件存储（任务落盘/恢复）
        runtime_factory: 每任务创建 Runtime 的工厂
        host/port: 监听地址
        public_url: 对外 URL（空则按监听地址推导）
    返回:
        已启动的 HTTPServer
    """
    manager = A2ATaskManager(config, store, runtime_factory)
    if not public_url:
        public_url = f"http://{host}:{port}/"
    else:
        public_url = public_url.rstrip("/") + "/"
    card = build_agent_card(config, public_url)
    handler = type("A2AHandler", (_A2AHandler,), {
        "manager": manager,
        "tokens": config.a2a_tokens,
        "card": card,
        "public_url": public_url,
    })
    server = ThreadingHTTPServer((host, port), handler)
    server.manager = manager  # type: ignore[attr-defined]
    return server
