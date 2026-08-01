"""OpenAI 兼容模型适配器（对接 EvoLink / 任意 /v1/chat/completions 端点）。

@author: ncj
@date: 2026/08/01
@description: 与 Mock 模型同一接口；base_url + api_key 来自配置/环境变量，
    密钥只进请求头，绝不落日志。支持 stream=True 的 SSE 增量。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from evo_agent import errors
from evo_agent.model.base import DeltaFn, ModelAdapter, ModelResult, ModelToolCall

logger = logging.getLogger("evo.model.openai")


def _to_openai_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """内部消息格式 -> OpenAI ChatCompletion 消息格式。"""
    out: List[Dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            content = m.get("content") or ""
            # 错误标记通过前缀携带（OpenAI 无 is_error 字段）
            if m.get("is_error"):
                content = f"[EVO_ERR] {content}"
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""),
                        "name": m.get("name", ""), "content": content})
        elif role == "assistant":
            item: Dict[str, Any] = {"role": "assistant", "content": m.get("content")}
            tool_calls = m.get("tool_calls")
            if tool_calls:
                item["tool_calls"] = [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"],
                                  "arguments": json.dumps(tc["arguments"], ensure_ascii=False)}}
                    for tc in tool_calls
                ]
            out.append(item)
        else:
            out.append({"role": role, "content": m.get("content", "")})
    return out


def _parse_openai_result(choice: Dict[str, Any]) -> ModelResult:
    """解析 choices[0] -> ModelResult。"""
    message = choice.get("message") or {}
    content = message.get("content")
    tool_calls = message.get("tool_calls") or []
    calls = []
    for tc in tool_calls:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
            if not isinstance(args, dict):
                args = {}
        except ValueError:
            args = {}
        calls.append(ModelToolCall(id=tc.get("id", ""), name=fn.get("name", ""), arguments=args))
    stop_reason = choice.get("finish_reason") or ("tool_calls" if calls else "stop")
    if calls:
        return ModelResult(tool_calls=calls, stop_reason="tool_calls")
    return ModelResult(text=content or "", stop_reason=stop_reason)


class OpenAICompatModel(ModelAdapter):
    """OpenAI 兼容 Chat Completions 适配器。"""

    def __init__(self, base_url: str, api_key: str = "", model_name: str = "evo-mock-v1",
                 timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._name = model_name
        self.timeout = timeout

    @property
    def name(self) -> str:
        """适配器名称。"""
        return self._name

    def chat(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]],
             on_delta: Optional[DeltaFn] = None) -> ModelResult:
        """调用远程 /v1/chat/completions（含 SSE 流式解析）。"""
        payload: Dict[str, Any] = {
            "model": self._name,
            "messages": _to_openai_messages(messages),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        try:
            if on_delta is not None:
                payload["stream"] = True
                return self._chat_stream(payload, on_delta)
            return self._chat_once(payload)
        except errors.EvoError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise errors.model_error(errors.E_MODEL_REQUEST, f"模型请求失败: {exc}", cause=exc)

    def _chat_once(self, payload: Dict[str, Any]) -> ModelResult:
        """非流式请求。"""
        data = self._post(payload)
        choices = data.get("choices") or []
        if not choices:
            raise errors.model_error(errors.E_MODEL_UNEXPECTED, "模型响应缺少 choices")
        return _parse_openai_result(choices[0])

    def _chat_stream(self, payload: Dict[str, Any], on_delta: DeltaFn) -> ModelResult:
        """流式请求：SSE 增量 -> on_delta，最后解析完整结果。"""
        chunks = []
        for delta, choice in self._stream(payload):
            text = (choice.get("delta") or {}).get("content")
            if text:
                on_delta(text)
            chunks.append(choice)
        if not chunks:
            raise errors.model_error(errors.E_MODEL_UNEXPECTED, "模型流式响应为空")
        return _parse_openai_result(chunks[-1])

    # ---------- 底层 ----------
    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """POST 一次请求，返回 JSON。"""
        url = f"{self.base_url}/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise errors.model_error(errors.E_MODEL_REQUEST, f"模型 HTTP 错误 {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise errors.model_error(errors.E_MODEL_REQUEST, f"模型连接失败: {exc.reason}") from exc

    def _stream(self, payload: Dict[str, Any]):
        """SSE 流式请求，逐块 yield (delta_text, choice)。"""
        url = f"{self.base_url}/v1/chat/completions"
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                buf = b""
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    if line.startswith(b"data: "):
                        data = line[6:].strip()
                        if data == b"[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        choices = chunk.get("choices") or []
                        if choices:
                            yield choices[0]
        except urllib.error.HTTPError as exc:
            raise errors.model_error(errors.E_MODEL_REQUEST, f"模型 HTTP 错误 {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise errors.model_error(errors.E_MODEL_REQUEST, f"模型连接失败: {exc.reason}") from exc
