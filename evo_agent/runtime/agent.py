"""Agent Runtime：最小但真实的 Tool Calling 循环。

@author: ncj
@date: 2026/08/01
@description: 循环链路：
    用户输入 -> 模型决定调用工具 -> 权限检查 -> Schema 校验 -> 执行工具
        -> 工具结果返回模型 -> 最终答案或继续下一步
    特性：
    - 最大步骤数 / 单步超时 / 整体超时 / 取消传播
    - 事件日志（model.requested、model.delta、tool.requested/approved/denied/
      completed/failed、task.completed/failed/cancelled）
    - 结构化参数 + Schema 校验，禁止任意 Shell
    - 重放语义：相同输入哈希命中历史终态任务时，按 replay_policy
      复用（reuse）/ 拒绝并说明（ask|refuse）/ 重新执行（reexecute）
    - 工具输出视为不可信数据，仅以文本回填模型，不参与任何权限决策
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from evo_agent import errors
from evo_agent.config import Config
from evo_agent.ids import new_session_id, new_task_id, new_trace_id
from evo_agent.logging_setup import clear_log_context, set_log_context
from evo_agent.mcp.host import McpHost, ToolCallResult
from evo_agent.mcp.json_schema import validate_args
from evo_agent.model.base import ModelAdapter, ModelResult
from evo_agent.runtime import events as ev
from evo_agent.runtime.state import (CANCELED, COMPLETED, FAILED, INPUT_REQUIRED,
                                     SUBMITTED, WORKING, TaskStateMachine)
from evo_agent.security.policy import ApprovalDecision, PermissionPolicy
from evo_agent.store.event_store import EventStore, TaskRecord, hash_input

logger = logging.getLogger("evo.runtime")

EventFn = Callable[[str, Dict[str, Any]], None]
# 参数: (event_type, event_data)


@dataclass
class RuntimeConfig:
    """Runtime 运行参数。"""

    max_steps: int = 10
    step_timeout_s: float = 60.0
    overall_timeout_s: float = 300.0
    tool_timeout_s: float = 15.0
    fail_fast_on_tool_timeout: bool = True
    replay_policy: str = "ask"      # ask | refuse | reuse | reexecute

    @classmethod
    def from_config(cls, config: Config) -> "RuntimeConfig":
        """从项目配置构建（缺省用默认值）。"""
        raw = config.runtime_config
        known = {name: raw.get(name, field_def.default)
                 for name, field_def in cls.__dataclass_fields__.items()}  # type: ignore[attr-defined]
        return cls(**known)


@dataclass
class TaskResult:
    """任务运行结果。"""

    task_id: str
    session_id: str
    trace_id: str
    state: str
    final_answer: str = ""
    error: Optional[Dict[str, str]] = None
    messages: List[Dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    artifact_parts: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        """是否终态。"""
        return self.state in (COMPLETED, FAILED, CANCELED)


class AgentRuntime:
    """Agent Runtime 执行器。

    @description: 一次 run() 即一个任务；host_owned=True 时由本 runtime 负责
        回收 MCP 子进程（取消/失败路径同样清理）。
    """

    def __init__(self, config: Config, host: McpHost, model: ModelAdapter,
                 policy: PermissionPolicy, store: EventStore, *,
                 runtime_config: Optional[RuntimeConfig] = None,
                 on_event: Optional[EventFn] = None,
                 host_owned: bool = False) -> None:
        self.config = config
        self.host = host
        self.model = model
        self.policy = policy
        self.store = store
        self.rcfg = runtime_config or RuntimeConfig.from_config(config)
        self.on_event = on_event
        self.host_owned = host_owned
        self.trace_id = new_trace_id()
        self._cancel_event = threading.Event()
        self._executor: Optional[ThreadPoolExecutor] = None  # 惰性创建，支持多次 run
        self._active_task_id = ""
        self._active_session_id = ""

    # ---------- 取消 ----------
    def cancel(self) -> None:
        """请求取消：传播给运行循环与在途 MCP 请求。"""
        self._cancel_event.set()
        self.host.abort_pending()

    # ---------- 主入口 ----------
    def run(self, input_text: str, *, task_id: Optional[str] = None,
            session_id: Optional[str] = None,
            resume: Optional[TaskRecord] = None,
            skip_replay_check: bool = False) -> TaskResult:
        """执行一个任务。

        参数:
            input_text: 用户输入
            task_id: 外部指定任务 ID（如 A2A 消息 id），默认生成
            session_id: 会话 ID，默认生成
            resume: 从 input-required 快照恢复的 TaskRecord
            skip_replay_check: 跳过重放检查（A2A 按 task id 去重，需跳过）
        返回:
            TaskResult
        """
        session_id = session_id or new_session_id()
        # 外部提供的 ID 原样使用（A2A 幂等键）；仅自动生成时加 task- 前缀
        task_id = str(task_id) if task_id else new_task_id()
        self._active_task_id = task_id
        self._active_session_id = session_id
        set_log_context(self.trace_id, session_id, task_id)

        # 输入哈希 + 工具签名（重放判定）
        tool_sig = self._tool_signature()
        input_hash = hash_input(input_text, tool_sig)
        if resume is None and not skip_replay_check:
            cached = self.store.find_by_input_hash(input_hash)
            if cached is not None:
                handled = self._handle_replay(cached)
                if handled is not None:
                    return handled
                # reexecute：返回 None 继续走正常执行路径

        # 快照恢复：保留历史消息并追加本次新输入
        messages = list(resume.resume_messages) if resume is not None else []
        if resume is not None:
            messages.append({"role": "user", "content": input_text})
        elif not messages:
            messages = [{"role": "user", "content": input_text}]
        start_steps = resume.resume_steps if resume is not None else 0

        deadline = time.monotonic() + self.rcfg.overall_timeout_s
        started_at = time.monotonic()

        self._emit(ev.TASK_STARTED, {"task_id": task_id, "input": self._redact(input_text),
                                     "model": self.model.name,
                                     "replay": "resume" if resume else "new"})

        steps = start_steps
        final_text = ""
        error_info: Optional[Dict[str, str]] = None
        final_state: str = WORKING
        tool_calls_made: List[Dict[str, Any]] = []

        try:
            while True:
                # 取消传播
                if self._cancel_event.is_set():
                    final_state = CANCELED
                    break
                # 最大步骤
                if steps >= self.rcfg.max_steps:
                    final_state = FAILED
                    error_info = {"layer": "runtime", "code": "runtime.max_steps",
                                  "message": f"超过最大步骤数({self.rcfg.max_steps})"}
                    break
                # 整体超时
                if time.monotonic() > deadline:
                    final_state = FAILED
                    error_info = {"layer": "runtime", "code": errors.E_TIMEOUT_RUNTIME,
                                  "message": f"任务整体超时({self.rcfg.overall_timeout_s}s)"}
                    break

                # 模型调用
                model_result = self._model_step(messages)
                if model_result is None:  # 单步超时/中断
                    if self._cancel_event.is_set():
                        final_state = CANCELED
                    else:
                        final_state = FAILED
                        error_info = {"layer": "model", "code": errors.E_TIMEOUT_MODEL,
                                      "message": f"模型单步超时({self.rcfg.step_timeout_s}s)"}
                    break

                if model_result.input_required:
                    final_state = INPUT_REQUIRED
                    final_text = model_result.question
                    messages.append({"role": "assistant", "content": model_result.question})
                    break

                if model_result.tool_calls:
                    messages.append({"role": "assistant", "content": None,
                                     "tool_calls": [{"id": tc.id, "name": tc.name,
                                                     "arguments": tc.arguments}
                                                    for tc in model_result.tool_calls]})
                    for tc in model_result.tool_calls:
                        steps += 1
                        tool_calls_made.append({"name": tc.name, "arguments": tc.arguments})
                        outcome = self._execute_tool_call(tc, messages)
                        if outcome in ("fatal_timeout", "fatal_connection"):
                            final_state = FAILED
                            if outcome == "fatal_timeout":
                                error_info = {"layer": "mcp", "code": errors.E_TIMEOUT_TOOL,
                                              "message": f"工具调用超时（{self.rcfg.tool_timeout_s}s），任务失败"}
                            else:
                                error_info = {"layer": "mcp", "code": errors.E_MCP_CONNECTION,
                                              "message": "MCP Server 连接断开，任务失败"}
                            if self._cancel_event.is_set():
                                final_state = CANCELED
                                error_info = None
                            break
                        if self._cancel_event.is_set():
                            final_state = CANCELED
                            break
                    if final_state != WORKING:
                        break
                    continue

                # 最终答案
                final_text = model_result.text or ""
                final_state = COMPLETED
                break
        finally:
            # 子进程与连接回收（取消/超时/失败路径同样清理）
            if self.host_owned:
                self.host.shutdown()
            if self._executor is not None:
                self._executor.shutdown(wait=False)
            self._executor = None

        # 终态落盘
        record = TaskRecord(
            task_id=task_id, session_id=session_id, input_text=input_text, input_hash=input_hash,
            state=final_state, created_at=started_at, updated_at=time.time(),
            final_answer=final_text, error=error_info, trace_id=self.trace_id,
            metadata={"steps": steps, "tool_calls": tool_calls_made, "model": self.model.name},
            resume_messages=messages if final_state == INPUT_REQUIRED else [],
            resume_steps=steps if final_state == INPUT_REQUIRED else 0,
        )
        if final_state == COMPLETED:
            record.artifact_parts = [{"kind": "text", "text": final_text}]
        self.store.save_task(record)

        if final_state == COMPLETED:
            self._emit(ev.TASK_COMPLETED, {"task_id": task_id, "final_answer": final_text})
        elif final_state == FAILED:
            self._emit(ev.TASK_FAILED, {"task_id": task_id, "error": error_info})
        elif final_state == CANCELED:
            self._emit(ev.TASK_CANCELLED, {"task_id": task_id})
        else:  # INPUT_REQUIRED
            self._emit(ev.TASK_INPUT_REQUIRED, {"task_id": task_id, "question": final_text})

        clear_log_context()
        return TaskResult(task_id=task_id, session_id=session_id, trace_id=self.trace_id,
                          state=final_state, final_answer=final_text, error=error_info,
                          messages=messages, steps=steps,
                          artifact_parts=record.artifact_parts,
                          metadata={"input_hash": input_hash})

    # ---------- 模型步 ----------
    def _model_step(self, messages: List[Dict[str, Any]]) -> Optional[ModelResult]:
        """单步模型调用（带步骤超时与流式事件）。"""
        self._emit(ev.MODEL_REQUESTED, {"step": len(messages)})
        tools = [t.to_model_dict() for t in self.host.tools]

        def on_delta(text: str) -> None:
            self._emit(ev.MODEL_DELTA, {"text": text})

        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="evo-model")
        future = self._executor.submit(self.model.chat, messages, tools, on_delta)
        try:
            result = future.result(timeout=self.rcfg.step_timeout_s)
        except FutureTimeout:
            logger.warning("模型单步超时: task=%s", self._active_task_id)
            return None
        self._emit(ev.MODEL_COMPLETED, {"stop_reason": result.stop_reason,
                                        "tool_calls": len(result.tool_calls)})
        return result

    # ---------- 工具步 ----------
    def _execute_tool_call(self, tc, messages: List[Dict[str, Any]]) -> str:
        """执行一次工具调用。

        返回:
            continue: 继续循环（模型可继续）
            fatal_timeout: 工具超时且 fail_fast
            fatal_connection: 连接断开
        """
        self._emit(ev.TOOL_REQUESTED, {"name": tc.name,
                                       "arguments": self._redact_args(tc.arguments)})
        tool = self.host.get_tool(tc.name)
        if tool is None:
            msg = f"工具不存在: {tc.name}"
            self._emit(ev.TOOL_FAILED, {"name": tc.name, "error_kind": "missing", "message": msg})
            messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                             "content": msg, "is_error": True})
            return "continue"

        # 1) Schema 校验（执行前拦截，验收场景 4）
        schema_errors = validate_args(tool.input_schema, tc.arguments)
        if schema_errors:
            msg = f"参数不符合 Schema: {'; '.join(schema_errors)}"
            self._emit(ev.TOOL_FAILED, {"name": tc.name, "error_kind": "schema_invalid",
                                        "message": msg})
            messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                             "content": msg, "is_error": True})
            return "continue"

        # 2) 权限检查（模型无法绕过，验收场景 3）
        decision: ApprovalDecision = self.policy.check(tool, tc.arguments)
        if decision.verdict == "deny":
            msg = f"权限拒绝：{decision.message}"
            self._emit(ev.TOOL_DENIED, {"name": tc.name, "reason": decision.reason,
                                        "message": msg})
            messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                             "content": msg, "is_error": True})
            return "continue"
        self._emit(ev.TOOL_APPROVED, {"name": tc.name, "reason": decision.reason})

        # 3) 执行（Host 内带超时；取消时在途请求被中止）
        result: ToolCallResult = self.host.call_tool(tc.name, tc.arguments,
                                                     timeout=self.rcfg.tool_timeout_s)
        if result.error_kind == "timeout":
            msg = f"工具超时({self.rcfg.tool_timeout_s}s): {tc.name}"
            self._emit(ev.TOOL_FAILED, {"name": tc.name, "error_kind": "timeout", "message": msg})
            if self.rcfg.fail_fast_on_tool_timeout:
                return "fatal_timeout"
            messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                             "content": msg, "is_error": True})
            return "continue"
        if result.error_kind == "connection":
            msg = f"MCP 连接断开: {tc.name} ({result.text})"
            self._emit(ev.TOOL_FAILED, {"name": tc.name, "error_kind": "connection", "message": msg})
            return "fatal_connection"
        if result.error_kind == "cancelled":
            self._emit(ev.TOOL_FAILED, {"name": tc.name, "error_kind": "cancelled",
                                        "message": result.text})
            return "continue"

        if result.ok:
            self._emit(ev.TOOL_COMPLETED, {"name": tc.name, "duration_ms": result.duration_ms})
        else:
            self._emit(ev.TOOL_FAILED, {"name": tc.name, "error_kind": result.error_kind or "execution",
                                        "message": result.text})
        messages.append({"role": "tool", "tool_call_id": tc.id, "name": tc.name,
                         "content": result.text, "is_error": not result.ok,
                         "structured": result.structured})
        return "continue"

    # ---------- 重放 ----------
    def _handle_replay(self, cached: TaskRecord) -> Optional[TaskResult]:
        """处理重放命中：复用结果 / 拒绝并说明 / 重新执行（None 表示继续执行）。

        参数:
            cached: 历史终态任务
        返回:
            TaskResult（reuse 时复用结果）；reexecute 返回 None 继续执行；
            否则抛 EvoError(replay.denied) 说明拒绝原因
        """
        policy = self.rcfg.replay_policy
        if policy == "reexecute":
            logger.info("重放重新执行（replay_policy=reexecute），历史任务: %s", cached.task_id)
            return None
        if policy == "reuse":
            logger.info("重放复用历史结果: %s", cached.task_id)
            return TaskResult(task_id=f"reused-{cached.task_id}", session_id=cached.session_id,
                              trace_id=self.trace_id, state=cached.state,
                              final_answer=cached.final_answer, error=cached.error,
                              artifact_parts=cached.artifact_parts,
                              metadata={"reused": True, "original_task": cached.task_id})
        raise errors.EvoError(
            errors.LAYER_LOCAL, errors.E_REPLAY_DENIED,
            f"检测到相同输入的历史任务 {cached.task_id}（state={cached.state}）。"
            f"为避免重复副作用，本次拒绝执行。可用 --reuse 复用该结果，"
            f"或用 --force 重新执行。",
        )

    # ---------- 事件 ----------
    def _emit(self, event_type: str, data: Dict[str, Any]) -> None:
        """落盘事件并回调。"""
        event = self.store.append_event(self._active_task_id, self._active_session_id,
                                        self.trace_id, event_type, data)
        if self.on_event is not None:
            try:
                self.on_event(event_type, event)
            except Exception:  # noqa: BLE001
                logger.exception("事件回调异常: %s", event_type)

    # ---------- 工具 ----------
    def _tool_signature(self) -> str:
        """工具集签名：用于重放判定（工具变化后不误判复用）。"""
        sigs = sorted(f"{t.server}.{t.name}:{t.input_schema}" for t in self.host.tools)
        return ";".join(sigs)

    @staticmethod
    def _redact(text: str) -> str:
        """输入脱敏（基础）。"""
        return text[:200] + "..." if len(text) > 200 else text

    @staticmethod
    def _redact_args(args: Dict[str, Any]) -> Dict[str, Any]:
        """参数脱敏：长文本截断，不落盘敏感内容。"""
        out: Dict[str, Any] = {}
        for k, v in args.items():
            out[k] = v[:100] + "..." if isinstance(v, str) and len(v) > 100 else v
        return out
