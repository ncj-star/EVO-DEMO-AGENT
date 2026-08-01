"""模型适配层包。

@author: ncj
@date: 2026/08/01
@description: ModelAdapter 抽象 + Mock 模型（确定性）+ OpenAI 兼容适配器。
"""

from evo_agent.model.base import ModelAdapter, ModelResult, ModelToolCall
from evo_agent.model.mock import MockModel

__all__ = ["ModelAdapter", "ModelResult", "ModelToolCall", "MockModel"]
