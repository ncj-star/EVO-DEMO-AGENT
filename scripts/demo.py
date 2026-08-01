# -*- coding: utf-8 -*-
"""Evo Agent Relay 一键端到端演示。

@author: ncj
@date: 2026/08/01
@description: 运行完整链路（无需真实模型，全部离线）：
    CLI -> Agent Runtime -> Mock EvoLink 模型 -> MCP 工具 -> A2A Server -> A2A Client
    演示内容：
    1. CLI 发现 MCP 工具与资源并读取 Resource
    2. CLI run：Tool Calling 只读工具 + 流式事件 + 最终答案
    3. 权限拒绝：有副作用工具未授权被拒，模型无法绕过
    4. A2A 发现：serve 后客户端读取 Agent Card
    5. A2A 长任务：提交 -> working -> completed + Artifact（真实触发 MCP 工具）
    6. input-required：补充输入后继续完成
    7. 取消 working 任务 -> canceled 终态
    8. 幂等：相同任务 ID 重复提交不重复执行
    用法: python scripts/demo.py [--port 8123] [--workdir 临时目录]
"""

import argparse
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evo_agent import __version__  # noqa: E402
from evo_agent.a2a.client import A2AClient  # noqa: E402
from evo_agent.a2a.server import run_a2a_server  # noqa: E402
from evo_agent.config import Config  # noqa: E402
from evo_agent.mcp.host import McpHost  # noqa: E402
from evo_agent.model.mock import MockModel  # noqa: E402
from evo_agent.runtime.agent import AgentRuntime  # noqa: E402
from evo_agent.security.policy import PermissionPolicy  # noqa: E402
from evo_agent.store.event_store import EventStore  # noqa: E402


def hr(title: str) -> None:
    """分隔标题。"""
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def print_events(store, task_id: str) -> None:
    """打印任务事件摘要。"""
    for event in store.read_events(task_id):
        etype = event["type"]
        data = event.get("data") or {}
        if etype == "model.delta":
            continue
        if etype == "tool.requested":
            print(f"   [事件] {etype}: {data.get('name')} args={data.get('arguments')}")
        elif etype in ("tool.completed", "tool.failed", "tool.denied", "tool.approved"):
            print(f"   [事件] {etype}: {data.get('name')} "
                  f"{('耗时 ' + str(data.get('duration_ms')) + 'ms') if data.get('duration_ms') is not None else ''}"
                  f"{(' ' + str(data.get('message', ''))[:60]) if data.get('message') else ''}")
        elif etype in ("model.requested", "model.completed"):
            print(f"   [事件] {etype}: {('stop=' + data.get('stop_reason', '')) if etype == 'model.completed' else ''}")
        elif etype.startswith("task."):
            print(f"   [事件] {etype}: {data.get('final_answer', '')[:40] or data.get('error', '') or ''}")


def main() -> int:
    """演示主流程。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="evo-demo", description="Evo Agent Relay 端到端演示")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--workdir", default="")
    parser.add_argument("--keep", action="store_true", help="保留临时工作目录")
    args = parser.parse_args()

    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="evo-demo-"))
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"演示工作目录: {workdir}")

    # ---------- 配置 ----------
    cfg = Config({
        "project": {"name": "demo", "workspace": str(workdir)},
        "model": {"provider": "mock", "name": "evo-mock-v1"},
        "mcp": {"server_timeout_s": 15, "servers": [{
            "name": "todo", "confirmed": True,
            "command": [sys.executable, "-m", "evo_agent.mcp.todo_server",
                        "--data-dir", str(workdir / "data"), "--slow-ms", "1500"],
            "cwd": str(workdir),
        }]},
        "runtime": {"tool_timeout_s": 10, "max_steps": 10, "replay_policy": "refuse"},
        "policy": {"approval_mode": "auto", "auto_approve_read": True, "allow": ["todo_add"]},
        "a2a": {"host": "127.0.0.1", "port": args.port, "token": "dev-token-123"},
        "cli": {"stream": True},
    }, workdir)
    (workdir / "data").mkdir(parents=True, exist_ok=True)
    store = EventStore(cfg.event_dir)

    def make_runtime():
        host = McpHost(cfg)
        host.connect_all()
        policy = PermissionPolicy(cfg.policy_config, interactive_available=False)
        return AgentRuntime(cfg, host, MockModel(), policy, store, host_owned=True)

    print(f"evo-agent {__version__} | A2A 协议 v0.3.0 子集 | MCP 2025-06-18 子集 | Mock 模型离线演示")

    # ---------- 1. CLI 发现工具与资源 ----------
    hr("1) CLI 发现 MCP Server 工具与资源，读取 Resource")
    host = McpHost(cfg)
    host.connect_all()
    print(f"   已连接 Server: {host.connected_servers}")
    print(f"   工具 ({len(host.tools)}): {[t.name for t in host.tools]}")
    print(f"   资源: {[r['uri'] for r in host.list_resources()]}")
    text, mime = host.read_resource("todo://list")
    print(f"   读取 todo://list [{mime}]: {text[:60]}")
    host.shutdown()

    # ---------- 2. CLI run 只读工具 ----------
    hr("2) CLI run：Tool Calling 调用只读工具（流式事件 + 最终答案）")
    runtime = make_runtime()
    result = runtime.run("count todos")
    print_events(store, result.task_id)
    print(f"   [结果] state={result.state}\n   [答案] {result.final_answer[:80]}")
    print(f"   事件落盘: {cfg.event_dir / (result.task_id + '.jsonl')}")

    # ---------- 3. 权限拒绝 ----------
    hr("3) 权限拒绝：有副作用工具未授权（模型无法绕过）")
    cfg.set("policy.allow", [])
    cfg.set("policy.approval_mode", "deny")
    runtime = make_runtime()
    result = runtime.run("add buy-milk")
    denied = any(e["type"] == "tool.denied"
                 for e in store.read_events(result.task_id))
    print(f"   tool.denied 事件: {denied}")
    print(f"   [答案] {result.final_answer[:90]}")
    host = McpHost(cfg)
    host.connect_all()
    cnt = host.call_tool("todo_list", {}).text
    print(f"   服务端待办数据未被改动: {cnt[:50]}")
    host.shutdown()

    # ---------- 4. A2A 启动与发现 ----------
    hr("4) A2A serve：客户端读取 Agent Card 完成能力发现")
    cfg.set("policy.allow", ["todo_add"])
    server = run_a2a_server(cfg, store, make_runtime, host="127.0.0.1", port=args.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    time.sleep(0.3)
    client = A2AClient(url, token="dev-token-123")
    card = client.fetch_card()
    print(f"   Agent: {card['name']} @ {url}")
    print(f"   能力: {list((card['capabilities'] or {}).keys())}")
    print(f"   技能: {[s['id'] for s in card['skills']]}")
    print(f"   鉴权: {card['security']['authenticationSchemes'][0]['scheme']}（凭据不进入 Card）")
    client.require_capabilities(["streaming"], skill_id="stats")
    print("   能力检查通过，可提交任务")

    # ---------- 5. A2A 长任务 ----------
    hr("5) A2A 长任务：提交 -> working -> completed + Artifact（真实触发 MCP 工具）")
    task = client.send_message("count todos", task_id="demo-1", wait_terminal=False)
    states_seen = [task.state]
    while task.state not in ("completed", "failed", "canceled"):
        time.sleep(0.3)
        task = client.get_task("demo-1")
        if task.state not in states_seen:
            states_seen.append(task.state)
    print(f"   状态流转: {' -> '.join(states_seen)}")
    print(f"   状态转移历史: {task.metadata.get('stateTransitions')}")
    artifact_text = task.artifacts[0].parts[0].text if task.artifacts else "(无)"
    print(f"   Artifact: {artifact_text[:80]}")
    history = client.get_task("demo-1", history_length=10)
    print(f"   历史消息: {len(history.history)} 条（Message/Part 边界保留）")
    events = store.read_events("demo-1")
    tool_calls = [e for e in events if e["type"] == "tool.completed"]
    print(f"   实际执行 MCP 工具 {len(tool_calls)} 次: {[e['data']['name'] for e in tool_calls]}（非写死结果）")

    # ---------- 6. input-required ----------
    hr("6) A2A input-required：补充输入后继续完成")
    task2 = client.send_message("补充", task_id="demo-2")
    print(f"   首轮状态: {task2.state}，询问: {task2.status.message.parts[0].text[:40]}")
    task2b = client.send_message("count todos", task_id="demo-2")
    print(f"   补充后状态: {task2b.state}")
    print(f"   最终 Artifact: {task2b.artifacts[0].parts[0].text[:60] if task2b.artifacts else '(无)'}")

    # ---------- 7. 取消 ----------
    hr("7) 取消 working 任务 -> canceled 终态（后续结果不覆盖）")
    task3 = client.send_message("hang", task_id="demo-3", wait_terminal=False)
    time.sleep(1.2)
    mid = client.get_task("demo-3")
    print(f"   取消前状态: {mid.state}")
    cancelled = client.cancel_task("demo-3")
    print(f"   取消后状态: {cancelled.state}")
    time.sleep(1.5)
    after = client.get_task("demo-3")
    print(f"   1.5 秒后复查: {after.state}（终态未被覆盖）")

    # ---------- 8. 幂等 ----------
    hr("8) 幂等：相同任务 ID 重复提交不重复执行")
    before = len([e for e in store.read_events("demo-4")]) if store.get_task("demo-4") else 0
    task4a = client.send_message("add demo-item", task_id="demo-4")
    task4b = client.send_message("add demo-item", task_id="demo-4")
    events4 = store.read_events("demo-4")
    tool_calls4 = [e for e in events4 if e["type"] == "tool.completed"]
    print(f"   两次提交返回同一任务: {task4a.id == task4b.id == 'demo-4'}")
    print(f"   副作用工具实际执行次数: {len(tool_calls4)}（应为 1）")

    server.shutdown()
    print(f"\n演示完成 ✓  工作目录: {workdir}（--keep 可保留）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
