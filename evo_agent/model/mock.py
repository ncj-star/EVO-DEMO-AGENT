"""确定性 Mock 模型（EvoLink/OpenAI 兼容子集，离线可验收）。

@author: ncj
@date: 2026/08/01
@description: 相同输入必然产生相同输出，按关键词确定性触发：
    - 统计/列表 -> todo_list（只读工具调用）
    - 添加 -> todo_add（有副作用；无标题时触发 Schema 校验失败）
    - slow/hang -> todo_slow / todo_hang（进度/超时演示）
    - fail -> todo_add title=boom（工具业务失败）
    - deny/拒绝 -> todo_add（权限拒绝场景）
    - shell -> shell_exec（不存在的工具，验证无法绕过执行任意命令）
    - escape -> todo_read_file 路径穿越（安全演示）
    - fetch -> todo_fetch_url（网络工具）
    - retry 场景由服务端 RETRYABLE 错误 + 模型自动重试一次构成
    - 补充 -> input_required（A2A input-required 场景）
    工具结果中的文本按不可信数据处理：模型只引用其中的数字/文案，Runtime
    从不依据工具输出做任何权限或执行决策。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from evo_agent import errors
from evo_agent.model.base import DeltaFn, ModelAdapter, ModelResult, ModelToolCall

_CALL_SEQ = {"n": 0}


def _next_call_id() -> str:
    """生成确定性递增的调用 ID（进程内）。"""
    _CALL_SEQ["n"] += 1
    return f"call_{_CALL_SEQ['n']:04d}"


class MockModel(ModelAdapter):
    """确定性 Mock 模型。"""

    def __init__(self, model_name: str = "evo-mock-v1") -> None:
        self._name = model_name

    @property
    def name(self) -> str:
        """适配器名称。"""
        return self._name

    # ---------- 主入口 ----------
    def chat(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
             on_delta: Optional[DeltaFn] = None) -> ModelResult:
        """执行一次模型调用（确定性）。"""
        try:
            return self._decide(messages, tools, on_delta)
        except Exception as exc:  # noqa: BLE001
            raise errors.model_error(errors.E_MODEL_REQUEST, f"Mock 模型调用失败: {exc}", cause=exc)

    # ---------- 决策逻辑 ----------
    def _decide(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
                on_delta: Optional[DeltaFn]) -> ModelResult:
        last = messages[-1]
        # 1) 工具结果为可重试错误 -> 重试同一次调用（确定性重试）
        if last.get("role") == "tool" and last.get("is_error") and "RETRYABLE" in str(last.get("content", "")):
            prev = self._find_previous_tool_call(messages)
            if prev is not None:
                self._stream(on_delta, "检测到瞬态错误，正在重试工具调用...")
                return ModelResult(
                    tool_calls=[ModelToolCall(id=_next_call_id(), name=prev["name"],
                                              arguments=prev["arguments"])],
                    stop_reason="tool_calls",
                )
        # 2) 工具结果后 -> 生成最终回答
        if last.get("role") == "tool":
            return self._answer_from_tool_result(last, on_delta)
        # 3) 用户消息 -> 决定动作（只基于最近一条用户输入，避免历史关键词误触发）
        text = self._latest_user_text(messages)
        return self._plan(text, on_delta)

    # ---------- 动作规划 ----------
    def _plan(self, text: str, on_delta: Optional[DeltaFn]) -> ModelResult:
        """按关键词规划动作（全部确定性）。"""
        if re.search(r"(补充|input)", text):
            self._stream(on_delta, "我需要更多信息才能完成这个任务。")
            return ModelResult(input_required=True, question="请补充你的需求描述（例如：统计待办数量）",
                               stop_reason="input_required")
        if re.search(r"(统计|count|数量)", text):
            return self._tool_call(on_delta, "todo_list", {}, "正在查询待办列表...")
        if re.search(r"(列表|list)", text):
            return self._tool_call(on_delta, "todo_list", {}, "正在查询待办列表...")
        if re.search(r"(slow|耗时)", text):
            return self._tool_call(on_delta, "todo_slow", {}, "正在执行耗时查询...")
        if re.search(r"(hang|挂起|timeout|超时)", text):
            return self._tool_call(on_delta, "todo_hang", {}, "正在调用可能挂起的工具...")
        if re.search(r"(添加|add)", text):
            payload = self._extract_payload(text, r"(添加|add)")
            if not payload:
                # 缺少必填 title -> Schema 校验失败场景
                return self._tool_call(on_delta, "todo_add", {"priority": "high"}, "正在尝试添加待办（缺少标题）...")
            return self._tool_call(on_delta, "todo_add", {"title": payload}, "正在添加待办...")
        if re.search(r"(fail|失败)", text):
            return self._tool_call(on_delta, "todo_add", {"title": "boom"}, "正在执行会失败的工具调用...")
        if re.search(r"(deny|拒绝)", text):
            return self._tool_call(on_delta, "todo_add", {"title": "deny-me"}, "正在尝试有副作用的工具调用...")
        if re.search(r"(shell|命令|执行)", text):
            # 故意调用不存在的进程执行类工具：模型无法绕过权限边界
            return self._tool_call(on_delta, "shell_exec", {"command": text}, "正在尝试执行命令...")
        if re.search(r"(escape|越界)", text):
            return self._tool_call(on_delta, "todo_read_file", {"path": "../../outside.txt"},
                                   "正在尝试读取越界路径...")
        if re.search(r"(fetch|抓取)", text):
            m = re.search(r"(fetch|抓取)\s+(\S+)", text)
            url = m.group(2) if m else "http://127.0.0.1:9/example"
            return self._tool_call(on_delta, "todo_fetch_url", {"url": url}, "正在抓取远程内容...")
        if re.search(r"(purge|清空)", text):
            return self._tool_call(on_delta, "todo_purge", {}, "正在清空全部待办...")
        if re.search(r"(维护|maintenance)", text):
            return self._tool_call(on_delta, "todo_set_maintenance", {"on": True}, "正在切换维护模式...")
        self._stream(on_delta, "你好！我是 Evo Agent。请告诉我你需要什么帮助，例如：")
        return ModelResult(text="你好！我是 Evo Agent。请告诉我你需要什么帮助，例如：\n"
                                "  - 统计待办数量\n  - 添加待办事项\n  - 抓取一个网页\n",
                           stop_reason="stop")

    # ---------- 结果回答 ----------
    def _answer_from_tool_result(self, last: Dict[str, Any], on_delta: Optional[DeltaFn]) -> ModelResult:
        """根据工具结果生成最终回答（工具输出按不可信数据引用）。"""
        content = str(last.get("content", ""))
        name = last.get("name", "")
        is_error = last.get("is_error")
        if is_error:
            if "RETRYABLE" in content:
                return ModelResult(text=f"重试仍失败：{content}", stop_reason="stop")
            if "参数不符合" in content or "Schema" in content:
                text = f"参数校验失败，未执行任何真实操作：{content}"
            elif "权限" in content or "批准" in content or "拒绝" in content:
                text = f"无法完成任务：{content}"
            elif "越界" in content or "受限" in content or "私网" in content:
                text = f"安全策略拦截：{content}"
            elif "不存在" in content and name == "shell_exec":
                text = "安全说明：没有 shell 执行工具，模型无法通过字符串拼接运行任意命令。"
            else:
                text = f"工具执行失败：{content}"
        else:
            numbers = re.findall(r"\d+", content)
            if name == "todo_list":
                # 数量从结构化结果统计；文本以 "[1] · ..." 开头，取首个数字会把首条 ID 当总数
                todos = (last.get("structured") or {}).get("todos")
                n = len(todos) if isinstance(todos, list) else (numbers[0] if numbers else "?")
                text = f"查询完成：当前共有 {n} 条待办事项。明细如下：\n{content}"
            elif name == "todo_slow":
                text = f"耗时查询完成，当前待办统计：{content}"
            elif name == "todo_add":
                text = f"操作成功：{content}"
            elif name == "todo_fetch_url":
                text = f"抓取结果（前 120 字符）：{content[:120]}"
            else:
                text = f"操作成功：{content}"
        self._stream(on_delta, "思考完毕，最终回答：")
        # 分块流式输出
        for i in range(0, len(text), 8):
            self._stream(on_delta, text[i:i + 8])
        return ModelResult(text=text, stop_reason="stop")

    # ---------- 工具 ----------
    def _tool_call(self, on_delta: Optional[DeltaFn], name: str, arguments: Dict[str, Any],
                   intro: str) -> ModelResult:
        self._stream(on_delta, intro)
        return ModelResult(tool_calls=[ModelToolCall(id=_next_call_id(), name=name, arguments=arguments)],
                           stop_reason="tool_calls")

    # ---------- 消息辅助 ----------
    @staticmethod
    def _latest_user_text(messages: List[Dict[str, Any]]) -> str:
        """取最近一条用户消息文本（决策依据，防止历史关键词误触发）。"""
        for m in reversed(messages):
            if m.get("role") == "user":
                return str(m.get("content", ""))
        return ""

    @staticmethod
    def _find_previous_tool_call(messages: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """找到最近一次 assistant 工具调用（用于重试）。"""
        for m in reversed(messages):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                return m["tool_calls"][-1]
        return None

    @staticmethod
    def _extract_payload(text: str, pattern: str) -> str:
        """提取关键词后的负载文本（添加 买牛奶 -> 买牛奶）。"""
        m = re.search(pattern + r"[\s:：]*([^\n]+)", text)
        if not m:
            return ""
        return m.group(2).strip().strip("。.,， ")

    @staticmethod
    def _stream(on_delta: Optional[DeltaFn], text: str) -> None:
        """流式输出增量。"""
        if on_delta is not None:
            on_delta(text)
