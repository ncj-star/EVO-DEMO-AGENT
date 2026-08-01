"""MCP stdio 传输帧编解码。

@author: ncj
@date: 2026/08/01
@description: 编码为 2025-06-18 规范的新行分隔 JSON-RPC；解码自动检测两种帧格式：
    以 "{" 开头视为新行分隔 JSON，否则按 LSP 风格 Content-Length 头解析，
    保证与官方 SDK（默认 LSP 帧）互操作。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, BinaryIO, Dict, Optional

logger = logging.getLogger("evo.mcp.framing")

MAX_FRAME_SIZE = 16 * 1024 * 1024  # 16MB 报文上限


def encode_message(msg: Dict[str, Any]) -> bytes:
    """编码为输出字节（新行分隔 JSON + 换行）。"""
    return json.dumps(msg, ensure_ascii=False, default=str).encode("utf-8") + b"\n"


def read_frame(stream: BinaryIO) -> Optional[Dict[str, Any]]:
    """从二进制流读取一帧 JSON-RPC 报文；EOF 返回 None。

    参数:
        stream: 二进制输入流（stdout/stdin 管道）
    返回:
        解析后的字典；流结束返回 None
    异常:
        ValueError: 帧格式非法或超限
    """
    line = stream.readline()
    if not line:
        return None
    line = line.strip()
    if not line:
        return None
    if line.startswith(b"{"):
        return json.loads(line.decode("utf-8"))
    # LSP 风格：Content-Length: N\r\n\r\n + payload
    content_length = None
    while True:
        header_line = stream.readline()
        if not header_line:
            return None
        if header_line in (b"\r\n", b"\n", b""):
            break
        key, sep, value = header_line.partition(b":")
        if sep and key.strip().lower() == b"content-length":
            try:
                content_length = int(value.strip())
            except ValueError as exc:
                raise ValueError(f"非法 Content-Length: {value!r}") from exc
    if content_length is None:
        raise ValueError("LSP 帧缺少 Content-Length 头")
    if content_length > MAX_FRAME_SIZE:
        raise ValueError(f"帧过大: {content_length} > {MAX_FRAME_SIZE}")
    payload = bytearray()
    while len(payload) < content_length:
        chunk = stream.read(content_length - len(payload))
        if not chunk:
            break
        payload.extend(chunk)
    if len(payload) != content_length:
        raise ValueError(f"帧不完整: 期望 {content_length} 字节，实际 {len(payload)}")
    return json.loads(payload.decode("utf-8"))
