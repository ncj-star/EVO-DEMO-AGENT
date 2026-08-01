"""日志基础设施：上下文过滤、敏感信息脱敏、文件+控制台输出。

@author: ncj
@date: 2026/08/01
@description: 日志必须能关联 trace_id / session_id / task_id；禁止把密钥、
    token 写入日志（RedactingFormatter 统一脱敏）。
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from pathlib import Path
from typing import Dict, Optional

# 线程本地上下文：注入 trace/session/task id
_ctx = threading.local()

_SENSITIVE_PATTERNS = [
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s,;\"']+"),
    re.compile(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*[\"']?)[^\s,;\"']+"),
    re.compile(r"(?i)(token[\"']?\s*[:=]\s*[\"']?)[^\s,;\"']+"),
]


class RedactingFormatter(logging.Formatter):
    """日志格式化器：把常见的密钥形态统一替换为 <redacted>。"""

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)
        for pat in _SENSITIVE_PATTERNS:
            msg = pat.sub(lambda m: m.group(1) + "<redacted>", msg)
        return msg


class ContextFilter(logging.Filter):
    """为日志记录注入 trace_id / session_id / task_id。"""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = getattr(_ctx, "ids", None) or {}
        record.trace_id = ctx.get("trace_id", "-")
        record.session_id = ctx.get("session_id", "-")
        record.task_id = ctx.get("task_id", "-")
        return True


def set_log_context(trace_id: Optional[str] = None, session_id: Optional[str] = None,
                    task_id: Optional[str] = None) -> None:
    """设置当前线程的日志上下文（线程局部）。"""
    ctx = getattr(_ctx, "ids", {}) or {}
    if trace_id is not None:
        ctx["trace_id"] = trace_id
    if session_id is not None:
        ctx["session_id"] = session_id
    if task_id is not None:
        ctx["task_id"] = task_id
    _ctx.ids = ctx


def get_log_context() -> Dict[str, str]:
    """读取当前线程日志上下文。"""
    return dict(getattr(_ctx, "ids", {}) or {})


def clear_log_context() -> None:
    """清空当前线程日志上下文。"""
    _ctx.ids = {}


_FORMAT = "%(asctime)s [%(levelname)s] [trace=%(trace_id)s sess=%(session_id)s task=%(task_id)s] %(name)s: %(message)s"

_configured = False
_file_handler: Optional[logging.FileHandler] = None


def configure_logging(log_dir: Optional[Path] = None, level: int = logging.INFO,
                      to_stderr: bool = True) -> None:
    """配置全局日志：文件（.evo-agent/logs/）+ 可选控制台（stderr）。

    参数:
        log_dir: 日志目录，None 表示不写文件
        level: 日志级别
        to_stderr: 是否输出到 stderr
    返回:
        无
    异常:
        无
    """
    global _configured, _file_handler
    root = logging.getLogger("evo")
    root.setLevel(level)
    fmt = RedactingFormatter(_FORMAT)
    ctx_filter = ContextFilter()

    if to_stderr:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(fmt)
        handler.addFilter(ctx_filter)
        root.addHandler(handler)

    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        _file_handler = logging.FileHandler(log_dir / "evo-agent.log", encoding="utf-8")
        _file_handler.setFormatter(fmt)
        _file_handler.addFilter(ctx_filter)
        root.addHandler(_file_handler)

    root.propagate = False
    _configured = True


def get_logger(name: str) -> logging.Logger:
    """获取带 evo 前缀的 logger。"""
    return logging.getLogger(f"evo.{name}")


def log_json(logger: logging.Logger, level: int, message: str, **payload: object) -> None:
    """记录带 JSON payload 的结构化日志（用于事件落盘之外的审计）。"""
    safe = {k: (_redact_secret(v) if isinstance(v, str) else v) for k, v in payload.items()}
    logger.log(level, "%s %s", message, json.dumps(safe, ensure_ascii=False, default=str))


def _redact_secret(value: str) -> str:
    """对字符串中的密钥形态做脱敏。"""
    for pat in _SENSITIVE_PATTERNS:
        value = pat.sub(lambda m: m.group(1) + "<redacted>", value)
    return value
