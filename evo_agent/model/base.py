"""模型适配器抽象接口。

@author: ncj
@date: 2026/08/01
@description: Runtime 只依赖 ModelAdapter 接口；Mock 与 OpenAI 兼容实现可互换。
    工具调用必须携带结构化参数（arguments: dict），禁止字符串拼接执行。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

# 模型可见的消息格式（与 OpenAI ChatCompletion 对齐的子集）：
#   {"role": "user"|"assistant"|"tool", "content": str|None,
#    "tool_calls": [{"id","name","arguments"}], "tool_call_id": str,
#    "name": str, "is_error": bool}


@dataclass
class ModelToolCall:
    """模型发起的工具调用（结构化）。"""

    id: str
    name: str
    arguments: Dict[str, Any]


@dataclass
class ModelResult:
    """模型一次调用结果。"""

    text: Optional[str] = None                  # 最终文本（无工具调用时）
    tool_calls: List[ModelToolCall] = field(default_factory=list)
    input_required: bool = False                # 模型请求补充输入
    question: str = ""                          # input_required 时的提问
    stop_reason: str = "stop"                   # stop | tool_calls | input_required


DeltaFn = Callable[[str], None]


class ModelAdapter(ABC):
    """模型适配器抽象基类。"""

    @property
    @abstractmethod
    def name(self) -> str:
        """适配器名称。"""

    @abstractmethod
    def chat(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
             on_delta: Optional[DeltaFn] = None) -> ModelResult:
        """执行一次模型调用。

        参数:
            messages: 对话消息（含工具结果）
            tools: 模型可见的工具定义列表
            on_delta: 文本增量回调（流式）
        返回:
            ModelResult
        异常:
            EvoError(model.*): 请求失败
        """
