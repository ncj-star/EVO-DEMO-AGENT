"""A2A 客户端：Agent Card 发现、能力检查、任务提交/查询/取消/流式。

@author: ncj
@date: 2026/08/01
@description:
    - 读取 /.well-known/agent-card.json，先判断对方能力与技能再提交任务
      （缺少所需能力时拒绝，错误码 capability.unsupported）
    - 凭据只进 Authorization 头；401 时若配置了续期 token 自动重试一次
    - 断线重连：通过 task id 随时 tasks/get 查询结果
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator, List, Optional, Tuple

from evo_agent import errors
from evo_agent.a2a.protocol import Message, Task
from evo_agent.a2a import A2A_PROTOCOL_VERSION

logger = logging.getLogger("evo.a2a.client")

SEND_TIMEOUT_S = 120.0      # message/send 等待终态的兜底超时
GET_TIMEOUT_S = 30.0


class A2AClient:
    """A2A 客户端。

    @description: 面向单个 Agent 端点；token 由构造参数注入（来自配置/环境变量）。
    """

    def __init__(self, base_url: str, token: str = "", refresh_token: str = "",
                 timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.token = token
        self.refresh_token = refresh_token
        self.timeout = timeout
        self.card: Optional[Dict[str, Any]] = None

    # ---------- 发现 ----------
    def fetch_card(self) -> Dict[str, Any]:
        """读取 Agent Card 并缓存。

        异常:
            EvoError(a2a.*): 获取失败
        """
        url = urllib.parse.urljoin(self.base_url, ".well-known/agent-card.json")
        req = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                self.card = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise errors.a2a_error(errors.E_PROTOCOL_UNEXPECTED, f"Agent Card 获取失败 HTTP {exc.code}")
        except urllib.error.URLError as exc:
            raise errors.a2a_error(errors.E_TIMEOUT_NETWORK if isinstance(exc.reason, TimeoutError)
                                   else errors.E_MCP_CONNECTION, f"Agent Card 获取失败: {exc.reason}")
        return self.card

    def require_capabilities(self, required: Optional[List[str]] = None,
                             skill_id: Optional[str] = None) -> Dict[str, Any]:
        """按 Agent Card 判断对方是否支持所需能力（不满足则拒绝提交）。

        参数:
            required: 必需能力列表（streaming 等）
            skill_id: 必需的技能 ID
        返回:
            Agent Card
        异常:
            EvoError(capability.unsupported): 能力/技能缺失
        """
        card = self.fetch_card()
        caps = card.get("capabilities") or {}
        for cap in (required or []):
            if not caps.get(cap):
                raise errors.capability_error(
                    errors.E_CAPABILITY_UNSUPPORTED,
                    f"Agent 不支持能力 {cap}（端点 {self.base_url}）")
        if skill_id is not None:
            skills = card.get("skills") or []
            if not any(s.get("id") == skill_id for s in skills):
                raise errors.capability_error(
                    errors.E_CAPABILITY_UNSUPPORTED,
                    f"Agent 不支持技能 {skill_id}（端点 {self.base_url}）")
        protocol_ok = False
        for ep in card.get("endpoints") or []:
            if ep.get("protocolVersion", "").startswith("0."):
                protocol_ok = True
        if not protocol_ok:
            raise errors.protocol_error(errors.E_PROTOCOL_INCOMPATIBLE,
                                        f"Agent Card 未声明兼容的 A2A 协议版本（期望 {A2A_PROTOCOL_VERSION}）")
        return card

    # ---------- 任务操作 ----------
    def send_message(self, text: str, *, task_id: Optional[str] = None,
                     required_capabilities: Optional[List[str]] = None,
                     skill_id: Optional[str] = None,
                     wait_terminal: bool = True) -> Task:
        """创建任务（幂等键 task_id 保证不重复执行）。

        参数:
            text: 用户输入
            task_id: 幂等键（重复提交返回既有任务）
            required_capabilities: 提交前必须验证的能力
            skill_id: 必须验证的技能
            wait_terminal: 是否轮询等待终态（或 input-required）
        返回:
            Task
        """
        if required_capabilities is not None or skill_id is not None:
            self.require_capabilities(required_capabilities, skill_id)
        elif self.card is None:
            self.fetch_card()
        params: Dict[str, Any] = {
            "message": {"role": "user", "parts": [{"kind": "text", "text": text}]},
        }
        if task_id:
            params["id"] = task_id
        result = self._rpc("message/send", params, timeout=SEND_TIMEOUT_S)
        task = Task.from_dict(result)
        if wait_terminal:
            return self._wait_terminal(task.id)
        return task

    def _wait_terminal(self, task_id: str, timeout: float = SEND_TIMEOUT_S) -> Task:
        """轮询 tasks/get 直到终态或 input-required（超时返回当前任务）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = self.get_task(task_id)
            if task.state in ("completed", "failed", "canceled", "input-required"):
                return task
            time.sleep(0.3)
        return self.get_task(task_id)

    def get_task(self, task_id: str, history_length: int = 0) -> Task:
        """按 ID 查询任务（断线重连后使用）。"""
        result = self._rpc("tasks/get", {"id": task_id, "historyLength": history_length},
                           timeout=GET_TIMEOUT_S)
        return Task.from_dict(result)

    def cancel_task(self, task_id: str) -> Task:
        """取消任务。"""
        result = self._rpc("tasks/cancel", {"id": task_id}, timeout=GET_TIMEOUT_S)
        return Task.from_dict(result)

    def stream_task(self, task_id: str) -> Iterator[Tuple[str, Task]]:
        """SSE 流式订阅任务事件。

        返回:
            (event_name, Task) 生成器
        """
        url = self.base_url
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "message/stream",
                              "params": {"id": task_id}}).encode("utf-8")
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json",
                                              "Accept": "text/event-stream"})
        self._apply_auth(req, self.token)
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                event = ""
                data_lines: List[str] = []
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    line = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line.startswith("event:"):
                        event = line[len("event:"):].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[len("data:"):].lstrip())
                    elif not line and data_lines:
                        payload_str = "\n".join(data_lines)
                        data_lines = []
                        try:
                            task_data = json.loads(payload_str)
                            if isinstance(task_data, dict) and "status" in task_data:
                                yield event or "task_update", Task.from_dict(task_data)
                        except ValueError:
                            continue
        except urllib.error.HTTPError as exc:
            raise errors.a2a_error(errors.E_AUTH_UNAUTHORIZED if exc.code == 401
                                   else errors.E_MCP_CONNECTION, f"流式订阅失败 HTTP {exc.code}")

    def register_push(self, task_id: str, webhook_url: str, token: str = "") -> Dict[str, Any]:
        """注册 Push 通知 webhook（加分项）。"""
        params = {"id": task_id, "pushNotificationConfig": {"url": webhook_url, "token": token}}
        return self._rpc("tasks/pushNotificationConfig", params, timeout=GET_TIMEOUT_S)

    # ---------- 底层 ----------
    def _rpc(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        """JSON-RPC 请求（带 401 续期重试）。"""
        attempts = [self.token, self.refresh_token] if self.refresh_token else [self.token]
        last_exc: Optional[BaseException] = None
        for token in attempts:
            try:
                return self._rpc_once(method, params, timeout, token)
            except errors.EvoError as exc:
                if exc.code == errors.E_AUTH_UNAUTHORIZED and token == self.token and self.refresh_token:
                    last_exc = exc
                    continue
                raise
        raise errors.auth_error(errors.E_AUTH_UNAUTHORIZED, f"鉴权失败: {last_exc}")

    def _rpc_once(self, method: str, params: Dict[str, Any], timeout: float,
                  token: str) -> Dict[str, Any]:
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                              "params": params}).encode("utf-8")
        req = urllib.request.Request(self.base_url, data=payload,
                                     headers={"Content-Type": "application/json"})
        self._apply_auth(req, token)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise errors.auth_error(errors.E_AUTH_UNAUTHORIZED, "A2A 鉴权失败 (401)")
            raise errors.a2a_error(errors.E_PROTOCOL_UNEXPECTED, f"A2A HTTP 错误 {exc.code}")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise errors.a2a_error(errors.E_TIMEOUT_NETWORK, f"A2A 请求超时: {method}")
            raise errors.a2a_error(errors.E_MCP_CONNECTION, f"A2A 连接失败: {exc.reason}")
        if "error" in body:
            err = body["error"]
            raise errors.a2a_error(
                errors.E_TOOL_EXECUTION if err.get("code") == -32001 else errors.E_PROTOCOL_UNEXPECTED,
                f"A2A {method} 失败: {err.get('message', err)}")
        result = body.get("result")
        if not isinstance(result, dict):
            raise errors.a2a_error(errors.E_PROTOCOL_UNEXPECTED, f"A2A {method} 返回非法结果")
        return result

    @staticmethod
    def _apply_auth(req: urllib.request.Request, token: str) -> None:
        """注入 Authorization 头（凭据不进日志）。"""
        if token:
            req.add_header("Authorization", f"Bearer {token}")
