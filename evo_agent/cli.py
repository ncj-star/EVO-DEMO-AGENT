"""evo-agent 命令行入口。

@author: ncj
@date: 2026/08/01
@description: 提供等价命令：
    init / mcp add|remove|list|tools|resources|read|serve-http /
    run / serve / task send|get|cancel|watch / events / model serve
    统一错误处理：按 layer 告知开发者失败发生在模型/MCP/A2A/权限/本地进程层；
    Ctrl+C 安全退出并回收子进程；密钥只经环境变量，不落日志。
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from evo_agent import __version__, errors, ids
from evo_agent.config import (Config, ensure_project, load_a2a_state, load_config,
                              save_a2a_state)
from evo_agent.logging_setup import configure_logging, get_logger
from evo_agent.mcp.host import McpHost
from evo_agent.model.mock import MockModel
from evo_agent.model.openai_compat import OpenAICompatModel
from evo_agent.runtime.agent import AgentRuntime, RuntimeConfig
from evo_agent.security.policy import PermissionPolicy, default_confirm_fn
from evo_agent.store.event_store import EventStore

logger = get_logger("cli")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_AUTH = 3
EXIT_PROTOCOL = 4
EXIT_CAPABILITY = 5
EXIT_TIMEOUT = 6
EXIT_CANCELLED = 130
EXIT_PERMISSION = 8
EXIT_TOOL = 9
EXIT_MODEL = 10
EXIT_INTERNAL = 11

_LAYER_EXIT = {
    errors.LAYER_CONFIG: EXIT_CONFIG,
    errors.LAYER_AUTH: EXIT_AUTH,
    errors.LAYER_PROTOCOL: EXIT_PROTOCOL,
    errors.LAYER_CAPABILITY: EXIT_CAPABILITY,
    errors.LAYER_PERMISSION: EXIT_PERMISSION,
    errors.LAYER_MODEL: EXIT_MODEL,
    "runtime": EXIT_TIMEOUT,
    errors.LAYER_A2A: EXIT_PROTOCOL,
    errors.LAYER_LOCAL: EXIT_ERROR,
    errors.LAYER_MCP: EXIT_TOOL,
    errors.LAYER_INTERNAL: EXIT_INTERNAL,
}


def _layer_name(layer: str) -> str:
    """层的中文名（错误定位提示）。"""
    return {
        errors.LAYER_CONFIG: "配置",
        errors.LAYER_AUTH: "鉴权",
        errors.LAYER_PROTOCOL: "协议",
        errors.LAYER_CAPABILITY: "能力",
        errors.LAYER_MODEL: "模型",
        errors.LAYER_MCP: "MCP",
        errors.LAYER_A2A: "A2A",
        errors.LAYER_PERMISSION: "权限",
        errors.LAYER_LOCAL: "本地进程",
        errors.LAYER_INTERNAL: "内部",
    }.get(layer, layer)


def _exit_code_for(layer: str) -> int:
    """按层映射退出码。"""
    return _LAYER_EXIT.get(layer, EXIT_ERROR)


def print_error(exc: BaseException) -> int:
    """打印统一错误（含分层定位）并返回退出码。"""
    if isinstance(exc, errors.EvoError):
        sys.stderr.write(f"错误 [layer={exc.layer}({_layer_name(exc.layer)})][code={exc.code}] {exc.message}\n")
        return _exit_code_for(exc.layer)
    sys.stderr.write(f"错误 [layer=internal][code=internal.unexpected] {exc}\n")
    return EXIT_INTERNAL


def _confirm(prompt: str) -> bool:
    """TTY 交互确认；非 TTY 返回 False。"""
    if not sys.stdin.isatty():
        return False
    try:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        answer = sys.stdin.readline().strip().lower()
    except (OSError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def _check_servers_confirmed(config: Config, yes: bool = False) -> None:
    """MCP Server 启动命令首启前完整展示并获得确认（需求 5.1）。"""
    changed = False
    for server in config.mcp_servers:
        if server.confirmed:
            continue
        sys.stdout.write(f"MCP Server '{server.name}' 启动命令尚未确认：\n  {server.display_command()}\n")
        if yes or _confirm("确认保存该配置并允许启动? [y/N] "):
            server.confirmed = True
            changed = True
        else:
            raise errors.permission_error(
                errors.E_PERMISSION_NOT_APPROVED,
                f"MCP Server '{server.name}' 启动命令未获确认，拒绝启动")
    if changed:
        for server in config.mcp_servers:
            config.set("mcp.servers", [s.to_dict() for s in config.mcp_servers])
        config.save()


def _build_runtime(config: Config, *, yes: bool = False, approval: str = "") -> AgentRuntime:
    """构造带 Host/Policy/Model/Store 的 Runtime（host_owned）。"""
    _check_servers_confirmed(config, yes=yes)
    if approval:
        config.set("policy.approval_mode", approval)
    if yes:
        config.set("policy.approval_mode", "auto")
    host = McpHost(config)
    host.connect_all()
    store = EventStore(config.event_dir)
    policy = PermissionPolicy(config.policy_config,
                              confirm_fn=default_confirm_fn() if sys.stdin.isatty() else None,
                              interactive_available=sys.stdin.isatty())
    model_cfg = config.model_config
    if model_cfg.get("provider", "mock") == "openai-compatible":
        if not model_cfg.get("base_url"):
            raise errors.config_error(errors.E_CONFIG_MISSING,
                                      "model.provider=openai-compatible 需要配置 model.base_url")
        model = OpenAICompatModel(model_cfg["base_url"], api_key=config.model_api_key,
                                  model_name=model_cfg.get("name", "evo-mock-v1"))
    else:
        model = MockModel(model_cfg.get("name", "evo-mock-v1"))
    return AgentRuntime(config, host, model, policy, store, host_owned=True)


def _print_event(event_type: str, event: Dict[str, Any]) -> None:
    """流式打印运行事件。"""
    data = event.get("data") or {}
    try:
        if event_type == "model.delta":
            sys.stdout.write(str(data.get("text", "")))
            sys.stdout.flush()
        elif event_type == "model.completed":
            sys.stdout.write("\n")
        elif event_type == "tool.requested":
            sys.stdout.write(f"\n[tool] 调用 {data.get('name')}({json.dumps(data.get('arguments', {}), ensure_ascii=False)})\n")
        elif event_type == "tool.approved":
            sys.stdout.write(f"[tool] 已批准: {data.get('name')}（{data.get('reason', '')}）\n")
        elif event_type == "tool.denied":
            sys.stdout.write(f"[tool] 已拒绝: {data.get('name')}（{data.get('message', '')}）\n")
        elif event_type == "tool.completed":
            sys.stdout.write(f"[tool] 完成: {data.get('name')} ({data.get('duration_ms', 0)}ms)\n")
        elif event_type == "tool.failed":
            sys.stdout.write(f"[tool] 失败: {data.get('name')}（{data.get('message', '')[:120]}）\n")
        elif event_type == "task.started":
            sys.stdout.write(f"[task] 开始 (id={data.get('task_id')}, model={data.get('model')})\n")
        elif event_type == "task.input_required":
            sys.stdout.write(f"[task] 需要补充输入: {data.get('question', '')}\n")
        elif event_type == "task.completed":
            sys.stdout.write(f"[task] 完成 (id={data.get('task_id')})\n")
        elif event_type == "task.failed":
            sys.stdout.write(f"[task] 失败: {data.get('error')}\n")
        elif event_type == "task.cancelled":
            sys.stdout.write(f"[task] 已取消 (id={data.get('task_id')})\n")
    except OSError:
        pass


# ==================== 命令实现 ====================

def cmd_init(args: argparse.Namespace) -> int:
    """初始化项目配置。"""
    project_dir = Path(args.dir) if args.dir else Path.cwd()
    config = ensure_project(project_dir)
    sys.stdout.write(f"已初始化项目配置: {config.config_file}\n")
    sys.stdout.write(f"事件目录: {config.event_dir}\n")
    sys.stdout.write(f"工作目录: {config.workspace}\n")
    sys.stdout.write("下一步：\n"
                     f"  evo-agent mcp add todo \"{sys.executable} -m evo_agent.mcp.todo_server --data-dir {project_dir}\"\n"
                     "  evo-agent run \"统计待办\"\n")
    return EXIT_OK


def cmd_mcp(args: argparse.Namespace) -> int:
    """MCP 子命令。"""
    config = ensure_project()
    if args.mcp_action == "add":
        return _mcp_add(config, args)
    if args.mcp_action == "remove":
        if config.remove_mcp_server(args.name):
            sys.stdout.write(f"已移除 MCP Server: {args.name}\n")
        else:
            sys.stdout.write(f"未找到 MCP Server: {args.name}\n")
        return EXIT_OK
    if args.mcp_action == "list":
        servers = config.mcp_servers
        if not servers:
            sys.stdout.write("（未配置 MCP Server，可用 evo-agent mcp add 添加）\n")
        for server in servers:
            status = "已确认" if server.confirmed else "未确认"
            sys.stdout.write(f"- {server.name} [{status}]: {server.display_command()}\n")
        return EXIT_OK
    if args.mcp_action == "serve-http":
        return _mcp_serve_http(config, args)
    # 需要连接 Server 的操作
    _check_servers_confirmed(config, yes=args.yes)
    host = McpHost(config)
    host.connect_all()
    if not host.connected_servers:
        sys.stderr.write("错误 [layer=local][code=mcp.not_connected] 没有可用的 MCP Server 连接\n")
        return EXIT_TOOL
    try:
        if args.mcp_action == "tools":
            return _mcp_tools(config, host, args)
        if args.mcp_action == "resources":
            return _mcp_resources(config, host, args)
        if args.mcp_action == "read":
            return _mcp_read(config, host, args)
    finally:
        host.shutdown()
    return EXIT_OK


def _mcp_add(config: Config, args: argparse.Namespace) -> int:
    """添加 MCP Server 配置（命令需确认；URL 走远程）。"""
    from evo_agent.config import McpServerConfig
    value = args.value
    if value.startswith("http://") or value.startswith("https://"):
        server = McpServerConfig(name=args.name, url=value)
    else:
        try:
            # Windows 下关闭 POSIX 转义，避免反斜杠路径被吞（D:\xxx -> D:xxx）
            command = shlex.split(value, posix=(os.name != "nt"))
        except ValueError as exc:
            sys.stderr.write(f"错误 [layer=config][code=config.invalid] 命令解析失败: {exc}\n")
            return EXIT_CONFIG
        if not command:
            sys.stderr.write("错误 [layer=config][code=config.invalid] 命令为空\n")
            return EXIT_CONFIG
        server = McpServerConfig(name=args.name, command=command)
    sys.stdout.write(f"MCP Server '{args.name}' 启动命令：\n  {server.display_command()}\n")
    confirmed = args.yes or _confirm("确认保存该配置? [y/N] ")
    server.confirmed = confirmed
    try:
        config.add_mcp_server(server)
    except errors.EvoError as exc:
        sys.stderr.write(f"错误 [{exc.layer}][{exc.code}] {exc.message}\n")
        return EXIT_CONFIG
    if confirmed:
        sys.stdout.write("已添加（已确认）。可用 evo-agent mcp tools 查看工具。\n")
    else:
        sys.stdout.write("已添加（未确认，首次使用需确认启动命令）。\n")
    return EXIT_OK


def _mcp_tools(config: Config, host: McpHost, args: argparse.Namespace) -> int:
    """列出 Server 工具（需求命令 mcp tools <name>）。"""
    target = args.name
    tools = [t for t in host.tools if t.server == target or target == "all" or target == t.name]
    if not tools:
        sys.stdout.write(f"Server '{target}' 没有发现工具\n")
        return EXIT_OK
    for tool in tools:
        hints = tool.annotations
        cap = "只读" if hints.get("readOnlyHint") else "有副作用"
        if hints.get("openWorldHint"):
            cap = "网络"
        sys.stdout.write(f"- {tool.name} [{cap}] {tool.description}\n")
    return EXIT_OK


def _mcp_resources(config: Config, host: McpHost, args: argparse.Namespace) -> int:
    """列出 Server 资源。"""
    target = args.name
    resources = [r for r in host.list_resources()
                 if r.get("server") == target or target == "all"]
    if not resources:
        sys.stdout.write(f"Server '{target}' 没有发现资源\n")
        return EXIT_OK
    for res in resources:
        sys.stdout.write(f"- {res['uri']} ({res.get('mimeType', 'text/plain')}) {res.get('description', '')}\n")
    return EXIT_OK


def _mcp_read(config: Config, host: McpHost, args: argparse.Namespace) -> int:
    """读取资源（验收场景 1）。"""
    try:
        text, mime = host.read_resource(args.uri)
    except errors.EvoError as exc:
        return print_error(exc)
    sys.stdout.write(f"资源 {args.uri} [{mime}]:\n{text}\n")
    return EXIT_OK


def _mcp_serve_http(config: Config, args: argparse.Namespace) -> int:
    """把 MCP Server 暴露为 Streamable HTTP（加分项）。"""
    from evo_agent.mcp.http_server import run_http_server
    port = args.port or int(config.a2a_config.get("port", 8123)) + 1
    token = args.token if args.token is not None else config.a2a_token
    server = run_http_server(data_dir=Path(args.data_dir or str(Path.cwd() / ".evo-agent" / "mcp-http")),
                             token=token, host=args.host, port=port)
    sys.stdout.write(f"MCP HTTP Server: http://{args.host}:{port}/mcp "
                     f"（token={'已配置' if token else '未配置'}）\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    """运行一个 Agent 任务（流式显示模型文本/工具调用/结果/最终答案）。"""
    config = ensure_project()
    try:
        runtime = _build_runtime(config, yes=args.yes, approval=args.approval)
        if args.max_steps:
            runtime.rcfg.max_steps = args.max_steps
        if args.reuse:
            runtime.rcfg.replay_policy = "reuse"
        elif args.force:
            runtime.rcfg.replay_policy = "reexecute"
    except errors.EvoError as exc:
        return print_error(exc)

    result = None
    try:
        result = runtime.run(args.prompt)
    except errors.EvoError as exc:
        if exc.code == errors.E_CANCELLED:
            return EXIT_CANCELLED
        return print_error(exc)
    except KeyboardInterrupt:
        sys.stderr.write("\n收到中断信号，正在取消任务并回收子进程...\n")
        runtime.cancel()
        runtime.host.shutdown()
        return EXIT_CANCELLED
    finally:
        runtime.host.shutdown()

    if result.state == "completed":
        sys.stdout.write(f"\n最终答案:\n{result.final_answer}\n")
        sys.stdout.write(f"任务 {result.task_id}（session={result.session_id}）事件已落盘: "
                         f"{config.event_dir / (result.task_id + '.jsonl')}\n")
        return EXIT_OK
    if result.state == "input-required":
        sys.stdout.write(f"\n[task] 需要补充输入: {result.final_answer}\n")
        return EXIT_OK
    if result.state == "canceled":
        return EXIT_CANCELLED
    err = result.error or {}
    sys.stderr.write(f"错误 [layer={err.get('layer', 'runtime')}][code={err.get('code', 'unknown')}] "
                     f"{err.get('message', '未知错误')}\n")
    return EXIT_TIMEOUT


def cmd_serve(args: argparse.Namespace) -> int:
    """把 Agent Runtime 暴露为 A2A 服务。"""
    config = ensure_project()
    try:
        _check_servers_confirmed(config, yes=args.yes)
    except errors.EvoError as exc:
        return print_error(exc)
    from evo_agent.a2a.server import run_a2a_server

    store = EventStore(config.event_dir)

    def runtime_factory() -> AgentRuntime:
        host = McpHost(config)
        host.connect_all()
        policy = PermissionPolicy(config.policy_config, interactive_available=False)
        model_cfg = config.model_config
        if model_cfg.get("provider", "mock") == "openai-compatible":
            model = OpenAICompatModel(model_cfg["base_url"], api_key=config.model_api_key,
                                      model_name=model_cfg.get("name", "evo-mock-v1"))
        else:
            model = MockModel(model_cfg.get("name", "evo-mock-v1"))
        return AgentRuntime(config, host, model, policy, store, host_owned=True)

    host_addr = args.host or config.a2a_config.get("host", "127.0.0.1")
    port = args.port or int(config.a2a_config.get("port", 8123))
    server = run_a2a_server(config, store, runtime_factory, host=host_addr, port=port)
    url = f"http://{host_addr}:{server.server_address[1]}/"
    save_a2a_state(Path.cwd(), {"url": url, "pid": os.getpid(),
                                "card": f"{url}.well-known/agent-card.json"})
    sys.stdout.write(f"A2A Agent 已启动: {url}\n")
    sys.stdout.write(f"Agent Card: {url}.well-known/agent-card.json\n")
    sys.stdout.write("Ctrl+C 停止服务\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stdout.write("\n正在停止 A2A 服务并回收子进程...\n")
    finally:
        server.shutdown()
        server.server_close()
    return EXIT_OK


def _resolve_agent_url(args: argparse.Namespace, config: Config) -> str:
    """解析 Agent URL：参数 > a2a 状态文件 > 配置。"""
    url = getattr(args, "url", "") or ""
    if not url:
        url = config.a2a_config.get("public_url", "")
    if not url:
        state = load_a2a_state(Path.cwd())
        url = state.get("url", "")
    if not url:
        url = f"http://{config.a2a_config.get('host', '127.0.0.1')}:{config.a2a_config.get('port', 8123)}/"
    return url


def _make_client(url: str, config: Config):
    """构造 A2A 客户端（token 来自配置/环境）。"""
    from evo_agent.a2a.client import A2AClient
    return A2AClient(url, token=config.a2a_token)


def cmd_task(args: argparse.Namespace) -> int:
    """A2A 任务子命令。"""
    config = ensure_project()
    try:
        if args.task_action == "send":
            return _task_send(args, config)
        if args.task_action == "get":
            return _task_get(args, config)
        if args.task_action == "cancel":
            return _task_cancel(args, config)
        if args.task_action == "watch":
            return _task_watch(args, config)
    except errors.EvoError as exc:
        return print_error(exc)
    return EXIT_ERROR


def _task_send(args: argparse.Namespace, config: Config) -> int:
    """提交任务：先读 Agent Card 判断能力，再发送（可指定幂等 id）。"""
    from evo_agent.a2a.client import A2AClient
    url = _resolve_agent_url(args, config)
    client = A2AClient(url, token=config.a2a_token)
    card = client.fetch_card()
    sys.stdout.write(f"Agent Card: {card.get('name')} @ {url}\n"
                     f"  技能: {[s.get('id') for s in card.get('skills', [])]}\n"
                     f"  能力: {list((card.get('capabilities') or {}).keys())}\n")
    client.require_capabilities(["streaming"], skill_id=args.skill or None)
    task_id = args.id or ids.new_task_id()
    task = client.send_message(args.prompt, task_id=task_id, wait_terminal=False)
    if task.metadata.get("replayed"):
        sys.stdout.write(f"任务 {task.id} 之前已执行过（状态 {task.state}），本次返回缓存结果，未重新执行。\n"
                         f"  如需重新执行，请使用新任务 ID（去掉 --id），或删除事件记录后重试。\n")
    else:
        sys.stdout.write(f"任务已提交: {task.id}（{task.state}）\n")
    last_state = task.state
    while task.state not in ("completed", "failed", "canceled", "input-required"):
        time.sleep(0.3)
        task = client.get_task(task.id)
        if task.state != last_state:
            sys.stdout.write(f"  状态: {task.state}\n")
            last_state = task.state
    if task.state == "input-required":
        sys.stdout.write(f"[task] 需要补充输入: {task.status.message.parts[0].text}\n")
        return EXIT_OK
    if task.state == "completed":
        for artifact in task.artifacts:
            for part in artifact.parts:
                if part.text:
                    sys.stdout.write(f"\nArtifact:\n{part.text}\n")
        return EXIT_OK
    if task.state == "canceled":
        sys.stderr.write("任务已取消\n")
        return EXIT_CANCELLED
    sys.stderr.write(f"任务失败: {(task.status.message.parts[0].text if task.status.message else '')}\n")
    return EXIT_ERROR


def _task_get(args: argparse.Namespace, config: Config) -> int:
    """查询任务（断线重连后仍可查询）。"""
    url = _resolve_agent_url(args, config)
    client = _make_client(url, config)
    task = client.get_task(args.task_id, history_length=args.history)
    sys.stdout.write(f"任务 {task.id} [state={task.state}]\n")
    if task.artifacts:
        for artifact in task.artifacts:
            for part in artifact.parts:
                if part.text:
                    sys.stdout.write(f"Artifact:\n{part.text}\n")
    if task.status.message:
        for part in task.status.message.parts:
            if part.text:
                sys.stdout.write(f"状态消息: {part.text}\n")
    if task.history:
        sys.stdout.write(f"历史消息: {len(task.history)} 条\n")
        for msg in task.history[-3:]:
            texts = " | ".join(p.text or (p.name or p.kind) for p in msg.parts if p.text or p.name)
            sys.stdout.write(f"  [{msg.role}] {texts[:80]}\n")
    return EXIT_OK


def _task_cancel(args: argparse.Namespace, config: Config) -> int:
    """取消任务。"""
    url = _resolve_agent_url(args, config)
    client = _make_client(url, config)
    task = client.cancel_task(args.task_id)
    sys.stdout.write(f"任务 {task.id} 当前状态: {task.state}\n")
    return EXIT_OK


def _task_watch(args: argparse.Namespace, config: Config) -> int:
    """SSE 流式查看任务事件。"""
    url = _resolve_agent_url(args, config)
    client = _make_client(url, config)
    for event, task in client.stream_task(args.task_id):
        sys.stdout.write(f"[{event}] state={task.state}")
        if task.status.message:
            texts = " ".join(p.text for p in task.status.message.parts if p.text)
            sys.stdout.write(f" {texts[:60]}")
        sys.stdout.write("\n")
    return EXIT_OK


def cmd_events(args: argparse.Namespace) -> int:
    """查看已落盘事件记录（重启后可查）。"""
    config = ensure_project()
    store = EventStore(config.event_dir)
    if args.events_action == "ls":
        tasks = store.list_tasks()
        if not tasks:
            sys.stdout.write("（暂无任务记录）\n")
        for record in tasks:
            sys.stdout.write(f"- {record.task_id} [{record.state}] {record.input_text[:40]} "
                             f"({record.created_at:.0f})\n")
        return EXIT_OK
    events = store.read_events(args.task_id)
    if not events:
        sys.stderr.write(f"错误 [layer=local][code=store.not_found] 任务 {args.task_id} 无事件记录\n")
        return EXIT_ERROR
    for event in events:
        data = event.get("data") or {}
        summary = json.dumps(data, ensure_ascii=False)[:100]
        sys.stdout.write(f"#{event['seq']} {event['type']} trace={event['trace_id']} "
                         f"sess={event['session_id']} {summary}\n")
    return EXIT_OK


def cmd_model(args: argparse.Namespace) -> int:
    """启动 Mock EvoLink 模型 HTTP 服务。"""
    from evo_agent.model.mock_server import run_mock_model_server
    server = run_mock_model_server(args.host, args.port)
    sys.stdout.write(f"Mock 模型服务: http://{args.host}:{args.port}/v1/chat/completions\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


# ==================== 参数解析 ====================

def build_parser() -> argparse.ArgumentParser:
    """构造参数解析器。"""
    parser = argparse.ArgumentParser(prog="evo-agent", description="Evo Agent Relay 本地 Agent 开发工具")
    parser.add_argument("--version", action="version", version=f"evo-agent {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化项目配置")
    p_init.add_argument("--dir", default="", help="项目目录（默认当前目录）")
    p_init.set_defaults(handler=cmd_init)

    p_mcp = sub.add_parser("mcp", help="MCP Server 管理")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_action", required=True)
    p_add = mcp_sub.add_parser("add", help="添加 MCP Server（命令或 URL）")
    p_add.add_argument("name")
    p_add.add_argument("value", help="启动命令（如 python -m evo_agent.mcp.todo_server）或 http(s) URL")
    p_add.add_argument("--yes", action="store_true", help="自动确认")
    p_add.set_defaults(handler=cmd_mcp)
    p_rm = mcp_sub.add_parser("remove", help="移除 MCP Server")
    p_rm.add_argument("name")
    p_rm.set_defaults(handler=cmd_mcp)
    p_ls = mcp_sub.add_parser("list", help="列出 MCP Server")
    p_ls.set_defaults(handler=cmd_mcp)
    p_tools = mcp_sub.add_parser("tools", help="列出 Server 工具")
    p_tools.add_argument("name", help="Server 名或 all")
    p_tools.add_argument("--yes", action="store_true")
    p_tools.set_defaults(handler=cmd_mcp)
    p_res = mcp_sub.add_parser("resources", help="列出 Server 资源")
    p_res.add_argument("name", help="Server 名或 all")
    p_res.add_argument("--yes", action="store_true")
    p_res.set_defaults(handler=cmd_mcp)
    p_read = mcp_sub.add_parser("read", help="读取资源（如 todo://list）")
    p_read.add_argument("uri", help="资源 URI")
    p_read.add_argument("--yes", action="store_true")
    p_read.set_defaults(handler=cmd_mcp)
    p_http = mcp_sub.add_parser("serve-http", help="把本地 MCP Server 暴露为 Streamable HTTP")
    p_http.add_argument("--host", default="127.0.0.1")
    p_http.add_argument("--port", type=int, default=0)
    p_http.add_argument("--data-dir", default="")
    p_http.add_argument("--token", default=None, help="Bearer token（默认取配置 a2a.token）")
    p_http.set_defaults(handler=cmd_mcp)

    p_run = sub.add_parser("run", help="运行 Agent 任务（Tool Calling + 流式显示）")
    p_run.add_argument("prompt", help="任务内容")
    p_run.add_argument("--approval", choices=["interactive", "auto", "deny"], default="",
                       help="审批模式（默认取配置 policy.approval_mode）")
    p_run.add_argument("--yes", action="store_true", help="自动批准全部有副作用工具（仅本地开发）")
    p_run.add_argument("--reuse", action="store_true", help="相同输入复用历史结果")
    p_run.add_argument("--force", action="store_true", help="相同输入强制重新执行")
    p_run.add_argument("--max-steps", type=int, default=0, help="最大工具调用步数")
    p_run.set_defaults(handler=cmd_run)

    p_serve = sub.add_parser("serve", help="启动 A2A Agent 服务")
    p_serve.add_argument("--host", default="")
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--yes", action="store_true")
    p_serve.set_defaults(handler=cmd_serve)

    p_task = sub.add_parser("task", help="A2A 任务操作")
    task_sub = p_task.add_subparsers(dest="task_action", required=True)
    p_send = task_sub.add_parser("send", help="向 Agent 提交任务（先做能力发现）")
    p_send.add_argument("url", help="Agent URL，如 http://127.0.0.1:8123/")
    p_send.add_argument("prompt", help="任务内容")
    p_send.add_argument("--id", default="", help="幂等任务 ID（重复提交不重复执行）")
    p_send.add_argument("--skill", default="", help="要求 Agent Card 声明该技能")
    p_send.set_defaults(handler=cmd_task)
    p_get = task_sub.add_parser("get", help="查询任务")
    p_get.add_argument("task_id")
    p_get.add_argument("-u", "--url", default="", help="Agent URL（默认取 serve 状态）")
    p_get.add_argument("--history", type=int, default=0, help="返回最近 N 条历史消息")
    p_get.set_defaults(handler=cmd_task)
    p_cancel = task_sub.add_parser("cancel", help="取消任务")
    p_cancel.add_argument("task_id")
    p_cancel.add_argument("-u", "--url", default="")
    p_cancel.set_defaults(handler=cmd_task)
    p_watch = task_sub.add_parser("watch", help="SSE 流式查看任务事件")
    p_watch.add_argument("task_id")
    p_watch.add_argument("-u", "--url", default="")
    p_watch.set_defaults(handler=cmd_task)

    p_events = sub.add_parser("events", help="查看已落盘事件")
    ev_sub = p_events.add_subparsers(dest="events_action", required=True)
    p_ev_ls = ev_sub.add_parser("ls", help="列出任务")
    p_ev_ls.set_defaults(handler=cmd_events)
    p_ev_show = ev_sub.add_parser("show", help="查看任务事件流")
    p_ev_show.add_argument("task_id")
    p_ev_show.set_defaults(handler=cmd_events)

    p_model = sub.add_parser("model", help="Mock 模型服务")
    p_model.add_argument("--host", default="127.0.0.1")
    p_model.add_argument("--port", type=int, default=8200)
    p_model.set_defaults(handler=cmd_model)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 主入口。

    参数:
        argv: 命令行参数（None 取 sys.argv[1:]）
    返回:
        进程退出码
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    # 日志：写项目 .evo-agent/logs，控制台 stderr（错误定位用）
    try:
        cfg = ensure_project()
        configure_logging(cfg.log_dir)
    except Exception:  # noqa: BLE001
        configure_logging(None, to_stderr=False)
    try:
        return args.handler(args)
    except errors.EvoError as exc:
        return print_error(exc)
    except KeyboardInterrupt:
        sys.stderr.write("\n已中断\n")
        return EXIT_CANCELLED
    except Exception as exc:  # noqa: BLE001
        logger.exception("未捕获异常")
        return print_error(exc)


if __name__ == "__main__":
    sys.exit(main())
