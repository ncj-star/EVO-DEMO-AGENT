"""待办事项 MCP Server：2 个以上工具 + 2 个资源 + 进度通知 + 动态工具 + 订阅。

@author: ncj
@date: 2026/08/01
@description: 演示用本地 MCP Server（stdio 传输）：
    - 只读工具：todo_list / todo_slow / todo_read_file / todo_fetch_url
    - 副作用工具：todo_add / todo_done / todo_purge / todo_set_maintenance
    - 资源：todo://list、todo://stats（可订阅，变更时发 resources/updated）
    - 动态工具列表：todo_set_maintenance 切换 todo_purge 是否可见
    - 确定性失败/重试：title 为 "retry" 首次失败（RETRYABLE）第二次成功；
      title 为 "boom" 恒失败
    - 路径防护：todo_read_file 只能读工作目录内文件
    - 网络限制：todo_fetch_url 走 netguard（拒绝私网地址）
    - 命令行参数：--data-dir / --slow-ms / --hang-ms / --crash-after
      （--crash-after N 在 N 次工具调用后退出，用于验收场景 5）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from evo_agent.mcp import framing, protocol
from evo_agent.mcp.base_server import McpServerBase, tool_error, tool_ok
from evo_agent.security.netguard import safe_get
from evo_agent.security.pathguard import resolve_within

_DATA_FILENAME = "todos.json"


class TodoStore:
    """待办数据存储：JSON 文件持久化 + 线程安全。"""

    def __init__(self, data_file: Path) -> None:
        self.data_file = Path(data_file)
        self._lock = threading.RLock()
        self._state = {"todos": [], "next_id": 1, "maintenance": False, "retry_attempts": 0}
        self._load()

    def _load(self) -> None:
        if self.data_file.exists():
            try:
                with open(self.data_file, "r", encoding="utf-8") as f:
                    self._state = json.load(f)
            except (ValueError, OSError):
                self._state = {"todos": [], "next_id": 1, "maintenance": False, "retry_attempts": 0}

    def _persist(self) -> None:
        tmp = self.data_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.data_file)

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._state["todos"])

    def add(self, title: str, priority: str = "normal") -> Dict[str, Any]:
        with self._lock:
            todo = {"id": self._state["next_id"], "title": title,
                    "priority": priority, "done": False, "created_at": time.time()}
            self._state["next_id"] += 1
            self._state["todos"].append(todo)
            self._persist()
            return todo

    def done(self, todo_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            for todo in self._state["todos"]:
                if todo["id"] == todo_id:
                    todo["done"] = True
                    self._persist()
                    return todo
            return None

    def purge(self) -> int:
        with self._lock:
            count = len(self._state["todos"])
            self._state["todos"] = []
            self._persist()
            return count

    @property
    def maintenance(self) -> bool:
        with self._lock:
            return bool(self._state.get("maintenance"))

    def set_maintenance(self, on: bool) -> None:
        with self._lock:
            self._state["maintenance"] = on
            self._persist()

    def is_retryable(self) -> bool:
        """首次对 title=retry 的写入返回可重试失败（确定性的重试场景）。"""
        with self._lock:
            self._state["retry_attempts"] += 1
            return self._state["retry_attempts"] == 1

    def stats(self) -> Dict[str, int]:
        with self._lock:
            todos = self._state["todos"]
            return {"total": len(todos), "done": sum(1 for t in todos if t["done"]),
                    "pending": sum(1 for t in todos if not t["done"])}


def render_todo_list(todos: List[Dict[str, Any]]) -> str:
    """把待办列表渲染为文本（资源与工具共用）。"""
    if not todos:
        return "（暂无待办事项）"
    lines = []
    for t in todos:
        mark = "✓" if t["done"] else "·"
        lines.append(f"[{t['id']}] {mark} {t['title']} (优先级: {t['priority']})")
    return "\n".join(lines)


class TodoMcpServer(McpServerBase):
    """待办 MCP Server 实现。"""

    server_name = "evo-todo-server"
    server_version = "0.1.0"

    def __init__(self, data_file: Path, *, slow_ms: int = 3000, hang_ms: int = 60000,
                 crash_after: int = 0) -> None:
        super().__init__()
        self.store = TodoStore(data_file)
        self.workspace = data_file.parent.resolve()
        self.slow_ms = slow_ms
        self.hang_ms = hang_ms
        self._crash_after = crash_after
        self._tool_calls = 0
        self._register_tools()
        self._register_resources()

    # ---------- 注册 ----------
    def _register_tools(self) -> None:
        """注册全部工具。"""
        self.register_tool(
            "todo_list", "列出当前全部待办事项（只读）",
            {"type": "object", "properties": {}, "additionalProperties": False},
            self._tool_todo_list,
            annotations={"readOnlyHint": True},
        )
        self.register_tool(
            "todo_add", "新增一条待办事项（有副作用）",
            {"type": "object", "properties": {
                "title": {"type": "string", "minLength": 1, "description": "待办标题"},
                "priority": {"type": "string", "enum": ["low", "normal", "high"]},
            }, "required": ["title"], "additionalProperties": False},
            self._tool_todo_add,
        )
        self.register_tool(
            "todo_done", "将指定待办标记为已完成（有副作用）",
            {"type": "object", "properties": {"id": {"type": "integer", "minimum": 1}},
             "required": ["id"], "additionalProperties": False},
            self._tool_todo_done,
        )
        self.register_tool(
            "todo_slow", "模拟耗时只读查询：发送进度通知后返回待办统计（只读）",
            {"type": "object", "properties": {"sleep": {"type": "number", "minimum": 0}},
             "additionalProperties": False},
            self._tool_todo_slow,
            annotations={"readOnlyHint": True},
        )
        self.register_tool(
            "todo_hang", "模拟挂起的工具调用（用于超时验收，只读）",
            {"type": "object", "properties": {}, "additionalProperties": False},
            self._tool_todo_hang,
            annotations={"readOnlyHint": True},
        )
        self.register_tool(
            "todo_read_file", "读取工作目录内文本文件（只读，路径受限）",
            {"type": "object", "properties": {"path": {"type": "string"}},
             "required": ["path"], "additionalProperties": False},
            self._tool_read_file,
            annotations={"readOnlyHint": True},
        )
        self.register_tool(
            "todo_fetch_url", "抓取远程 URL 文本（网络，受限）",
            {"type": "object", "properties": {"url": {"type": "string"}},
             "required": ["url"], "additionalProperties": False},
            self._tool_fetch_url,
            annotations={"openWorldHint": True},
        )
        self.register_tool(
            "todo_set_maintenance", "切换维护模式：控制 todo_purge 工具是否可见（有副作用）",
            {"type": "object", "properties": {"on": {"type": "boolean"}},
             "required": ["on"], "additionalProperties": False},
            self._tool_set_maintenance,
        )
        if not self.store.maintenance:
            self._register_purge_tool()

    def _register_purge_tool(self) -> None:
        """注册清空工具（维护模式下不注册 -> 动态工具列表）。"""
        self.register_tool(
            "todo_purge", "清空全部待办（破坏性操作，有副作用）",
            {"type": "object", "properties": {}, "additionalProperties": False},
            self._tool_purge,
            annotations={"destructiveHint": True},
        )

    def _register_resources(self) -> None:
        """注册资源。"""
        self.register_resource(
            "todo://list", "待办列表", "当前全部待办事项的文本视图", "text/plain",
            lambda: render_todo_list(self.store.list()),
        )
        self.register_resource(
            "todo://stats", "待办统计", "待办总数/完成数/未完成数", "application/json",
            lambda: json.dumps(self.store.stats(), ensure_ascii=False),
        )

    def _notify_resources_changed(self) -> None:
        """数据变更后广播资源更新通知。"""
        self.notify("notifications/resources/updated", {"uri": "todo://list"})
        self.notify("notifications/resources/updated", {"uri": "todo://stats"})

    # ---------- 工具实现 ----------
    def _tool_todo_list(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        todos = self.store.list()
        return tool_ok(render_todo_list(todos), {"todos": todos})

    def _tool_todo_add(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        title = args["title"]
        if title == "boom":
            return tool_error("模拟业务失败：该待办无法创建（服务器拒绝）",
                              {"error": "business_failure", "title": title})
        if title == "retry" and self.store.is_retryable():
            return tool_error("RETRYABLE: 瞬态故障，请重试一次",
                              {"error": "transient", "retryable": True})
        priority = args.get("priority", "normal")
        todo = self.store.add(title, priority)
        self._notify_resources_changed()
        return tool_ok(f"已添加待办 #{todo['id']}: {todo['title']} (优先级: {todo['priority']})",
                       {"todo": todo})

    def _tool_todo_done(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        todo = self.store.done(args["id"])
        if todo is None:
            return tool_error(f"待办不存在: #{args['id']}", {"error": "not_found"})
        self._notify_resources_changed()
        return tool_ok(f"已完成待办 #{todo['id']}: {todo['title']}", {"todo": todo})

    def _tool_todo_slow(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        sleep = float(args.get("sleep", 0))
        total_ms = int(sleep * 1000) if sleep > 0 else self.slow_ms
        steps = 5
        for i in range(1, steps + 1):
            time.sleep(total_ms / 1000 / steps)
            ctx.send_progress(i * 100 // steps, 100, f"查询中 {i}/{steps}")
        stats = self.store.stats()
        return tool_ok(json.dumps(stats, ensure_ascii=False), {"stats": stats})

    def _tool_todo_hang(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        time.sleep(self.hang_ms / 1000)
        return tool_ok("挂起结束", {})

    def _tool_read_file(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        try:
            resolved = resolve_within(self.workspace, args["path"])
        except Exception as exc:  # noqa: BLE001 - 越界错误转为工具错误结果
            return tool_error(str(exc), {"error": "path_escape"})
        try:
            content = resolved.read_text(encoding="utf-8", errors="replace")[:20000]
        except OSError as exc:
            return tool_error(f"读取失败: {exc}", {"error": "io_error"})
        return tool_ok(content, {"path": str(resolved)})

    def _tool_fetch_url(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        try:
            body, final_url = safe_get(args["url"], timeout=10.0)
        except Exception as exc:  # noqa: BLE001 - 网络受限转为工具错误结果
            return tool_error(str(exc), {"error": "network_restricted"})
        return tool_ok(body, {"url": final_url})

    def _tool_purge(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        count = self.store.purge()
        self._notify_resources_changed()
        return tool_ok(f"已清空 {count} 条待办", {"purged": count})

    def _tool_set_maintenance(self, args: Dict[str, Any], ctx: Any) -> Dict[str, Any]:
        on = args["on"]
        self.store.set_maintenance(on)
        if on:
            self.unregister_tool("todo_purge")
        else:
            self._register_purge_tool()
        self.notify("notifications/tools/list_changed", {})
        return tool_ok(f"维护模式: {'开' if on else '关'}（todo_purge 工具"
                       f"{'已隐藏' if on else '已恢复'}）", {"maintenance": on})

    # ---------- 工具调用计数（crash_after 验收） ----------
    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if protocol.is_request(msg) and msg.get("method") == "tools/call":
            self._tool_calls += 1
            if self._crash_after and self._tool_calls >= self._crash_after:
                # 模拟 Server 异常退出：直接终止进程
                os._exit(1)
        return super().handle_message(msg)


# ---------- stdio 传输主循环 ----------
def stdio_main(args: Optional[List[str]] = None) -> int:
    """stdio MCP Server 入口：逐帧读取 stdin、响应写 stdout。

    参数:
        args: 命令行参数（None 取 sys.argv）
    返回:
        进程退出码
    异常:
        无
    """
    parser = argparse.ArgumentParser(prog="evo-todo-server", description="Evo 待办 MCP Server (stdio)")
    parser.add_argument("--data-dir", default=".", help="数据目录（工作目录=该目录）")
    parser.add_argument("--slow-ms", type=int, default=3000, help="todo_slow 耗时毫秒")
    parser.add_argument("--hang-ms", type=int, default=60000, help="todo_hang 挂起毫秒")
    parser.add_argument("--crash-after", type=int, default=0, help="第 N 次工具调用后退出（0 不退出）")
    parsed = parser.parse_args(args)

    import logging
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    log = logging.getLogger("evo.todo-server")

    data_dir = Path(parsed.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    server = TodoMcpServer(data_dir / _DATA_FILENAME, slow_ms=parsed.slow_ms,
                           hang_ms=parsed.hang_ms, crash_after=parsed.crash_after)

    def write_notification(method: str, params: Optional[Dict[str, Any]]) -> None:
        try:
            sys.stdout.buffer.write(framing.encode_message(protocol.make_notification(method, params)))
            sys.stdout.buffer.flush()
        except (OSError, BrokenPipeError):
            pass

    server.set_notifier(write_notification)

    log.info("todo server 启动: data=%s", data_dir)
    try:
        while True:
            try:
                msg = framing.read_frame(sys.stdin.buffer)
            except ValueError as exc:
                log.error("帧解析失败: %s", exc)
                continue
            except OSError:
                break
            if msg is None:
                break
            response = server.handle_message(msg)
            if response is not None:
                try:
                    sys.stdout.buffer.write(framing.encode_message(response))
                    sys.stdout.buffer.flush()
                except (OSError, BrokenPipeError):
                    break
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(stdio_main())
