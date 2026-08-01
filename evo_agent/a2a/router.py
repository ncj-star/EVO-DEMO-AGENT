"""跨 Agent 委派路由（加分项：Agent 选择/路由）。

@author: ncj
@date: 2026/08/01
@description: 按消息关键词匹配路由规则（a2a.routes: [{match: [...], url}]），
    把任务委派给下游 Agent（A2A Client 提交），并把下游任务的 Artifact 作为
    本 Agent 的结果返回，metadata 中记录 delegatedTo。未命中路由时回退为
    本地 Runtime 执行。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from evo_agent import ids
from evo_agent.a2a.client import A2AClient
from evo_agent.runtime.agent import AgentRuntime
from evo_agent.runtime.state import COMPLETED, FAILED
from evo_agent.store.event_store import TaskRecord

logger = logging.getLogger("evo.a2a.router")


class DelegatingRuntime(AgentRuntime):
    """支持委派路由的 Runtime：命中路由时把任务转发给下游 Agent。"""

    def __init__(self, routes: List[Dict[str, Any]], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.routes = routes
        self.token = self.config.a2a_token

    def run(self, input_text: str, *, task_id: Optional[str] = None,
            session_id: Optional[str] = None, resume: Optional[TaskRecord] = None,
            skip_replay_check: bool = False):
        """命中路由则委派，否则本地执行。"""
        target = self._match_route(input_text)
        if target is None:
            return super().run(input_text, task_id=task_id, session_id=session_id,
                               resume=resume, skip_replay_check=skip_replay_check)
        # 委派执行：任务 ID 透传，下游可追溯
        self._active_task_id = task_id or ids.new_task_id()
        self._active_session_id = session_id or ids.new_session_id()
        self._emit("task.started", {"input": input_text[:200], "delegated_to": target})
        client = A2AClient(target, token=self.token)
        try:
            child = client.send_message(input_text, task_id=self._active_task_id,
                                        required_capabilities=["streaming"])
        except Exception as exc:  # noqa: BLE001
            self._emit("task.failed", {"error": {"layer": "a2a", "code": "a2a.delegation",
                                                 "message": str(exc)}})
            return self._result(task_id or ids.new_task_id(), self._active_session_id,
                                FAILED, "", error={"layer": "a2a", "code": "a2a.delegation",
                                                   "message": str(exc)},
                                metadata={"delegatedTo": target})
        texts = []
        for artifact in child.artifacts:
            for part in artifact.parts:
                if part.text:
                    texts.append(part.text)
        answer = "\n".join(texts) or "(下游 Agent 未返回文本 Artifact)"
        self._emit("task.completed", {"final_answer": answer, "delegatedTo": target})
        return self._result(task_id or ids.new_task_id(), self._active_session_id,
                            child.state if child.state in (COMPLETED, FAILED) else COMPLETED,
                            answer,
                            metadata={"delegatedTo": target, "childTask": child.id})

    def _match_route(self, text: str) -> Optional[str]:
        """按关键词匹配路由。"""
        for route in self.routes:
            for keyword in route.get("match", []):
                if keyword and keyword in text:
                    return route.get("url", "")
        return None

    def _result(self, task_id: str, session_id: str, state: str, answer: str, *,
                error: Optional[Dict[str, str]] = None,
                metadata: Optional[Dict[str, Any]] = None):
        """构造 TaskResult。"""
        from evo_agent.runtime.agent import TaskResult
        return TaskResult(task_id=task_id, session_id=session_id, trace_id=self.trace_id,
                          state=state, final_answer=answer, error=error,
                          artifact_parts=[{"kind": "text", "text": answer}] if answer else [],
                          metadata=metadata or {})
