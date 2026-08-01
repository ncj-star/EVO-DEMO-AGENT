"""Mock EvoLink 模型 HTTP 服务：/v1/chat/completions（OpenAI 兼容）。

@author: ncj
@date: 2026/08/01
@description: 把确定性 MockModel 暴露为 OpenAI 兼容 HTTP 端点，支持 stream。
    用于离线验收"Mock EvoLink/OpenAI-compatible 模型接口"；也可让
    OpenAICompatModel 通过 HTTP 驱动 Runtime（与真实 EvoLink 等价链路）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

from evo_agent.model.mock import MockModel
from evo_agent.model.openai_compat import _to_openai_messages


class _MockOpenAIHandler(BaseHTTPRequestHandler):
    """处理 /v1/chat/completions。"""

    protocol_version = "HTTP/1.1"
    server_version = "EvoMockOpenAI/0.1"
    model: MockModel = None  # type: ignore[assignment]

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/chat/completions":
            self._send_json({"error": {"message": f"路径不存在: {self.path}"}}, 404)
            return
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > 16 * 1024 * 1024:
            self._send_json({"error": {"message": "非法请求体"}}, 400)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self._send_json({"error": {"message": "非法 JSON"}}, 400)
            return

        messages = _from_openai_messages(payload.get("messages") or [])
        tools = payload.get("tools") or []
        stream = bool(payload.get("stream"))
        model_name = payload.get("model", "evo-mock-v1")
        try:
            self.model = MockModel(model_name)
            result = self.model.chat(messages, tools, on_delta=None)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": {"message": str(exc)}}, 500)
            return

        choice_message: Dict[str, Any] = {"role": "assistant", "content": None}
        finish_reason = "stop"
        if result.tool_calls:
            choice_message["tool_calls"] = [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.name,
                              "arguments": json.dumps(tc.arguments, ensure_ascii=False)}}
                for tc in result.tool_calls
            ]
            finish_reason = "tool_calls"
        else:
            choice_message["content"] = result.text or ""

        if stream:
            self._send_stream(choice_message, finish_reason, model_name)
        else:
            self._send_json({
                "id": "chatcmpl-mock-1",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model_name,
                "choices": [{"index": 0, "message": choice_message, "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

    def _send_stream(self, message: Dict[str, Any], finish_reason: str, model_name: str) -> None:
        """SSE 流式响应。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        content = message.get("content")
        if content:
            chunk_size = 8
            for i in range(0, len(content), chunk_size):
                piece = content[i:i + chunk_size]
                delta = {"role": "assistant", "content": piece}
                self._sse_chunk(delta, None, model_name)
        if message.get("tool_calls"):
            self._sse_chunk({"role": "assistant", "tool_calls": message["tool_calls"]}, "tool_calls", model_name)
        else:
            self._sse_chunk({}, finish_reason, model_name)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _sse_chunk(self, delta: Dict[str, Any], finish_reason: Optional[str], model_name: str) -> None:
        chunk = {
            "id": "chatcmpl-mock-1",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model_name,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _send_json(self, obj: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


def _from_openai_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """OpenAI 消息格式 -> 内部格式。"""
    out: List[Dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            content = str(m.get("content", ""))
            is_error = content.startswith("[EVO_ERR]")
            if is_error:
                content = content[len("[EVO_ERR]"):].strip()
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""),
                        "name": m.get("name", ""), "content": content, "is_error": is_error})
        elif role == "assistant":
            item: Dict[str, Any] = {"role": "assistant", "content": m.get("content")}
            tool_calls = m.get("tool_calls")
            if tool_calls:
                item["tool_calls"] = []
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    item["tool_calls"].append({"id": tc.get("id", ""), "name": fn.get("name", ""),
                                               "arguments": args})
            out.append(item)
        else:
            out.append({"role": role, "content": m.get("content", "")})
    return out


def run_mock_model_server(host: str = "127.0.0.1", port: int = 8200) -> ThreadingHTTPServer:
    """启动 Mock 模型 HTTP 服务（线程内）。"""
    handler = type("MockHandler", (_MockOpenAIHandler,), {"model": MockModel()})
    return ThreadingHTTPServer((host, port), handler)


def main(argv: Optional[list] = None) -> int:
    """命令行入口：evo-agent model serve。"""
    parser = argparse.ArgumentParser(prog="evo-mock-model", description="Mock EvoLink 模型 HTTP 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8200)
    args = parser.parse_args(argv)
    server = run_mock_model_server(args.host, args.port)
    print(f"Mock 模型服务监听: http://{args.host}:{args.port}/v1/chat/completions", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
