# DEMO_SCRIPT.md — 3-5 分钟演示视频录制脚本

@author: ncj
@date: 2026/08/01

> 录制建议：屏幕录制 + 旁白（中文）。全程无真实密钥、无网络依赖。
> 等价操作已封装为 `python scripts/demo.py`（一次跑通 8 步），视频可按下面脚本逐段展示以获得更好的讲解节奏。

## 0:00-0:30 开场与安装（15 秒）

- 展示项目结构（`evo_agent/` 六大模块）与协议锁定声明（README 中的协议表格）。
- 命令：`install.cmd`（或 `evo-agent.cmd --version`），说明零第三方运行时依赖。

## 0:30-1:30 CLI + Tool Calling（60 秒）

```bash
evo-agent init
evo-agent mcp add todo "python -m evo_agent.mcp.todo_server --data-dir ./.evo-agent/data" --yes
evo-agent mcp tools todo          # 场景 1：工具/资源发现
evo-agent mcp read todo://list    # 场景 1：读取 Resource
evo-agent run "count todos" --approval auto
```

旁白要点：完整调用链 `initialize -> tools/list -> tools/call`；流式显示 `model.delta`、`tool.approved`、`tool.completed`；事件落盘位置；`trace/session/task` 三 ID。

## 1:30-2:00 权限拒绝（30 秒）

```bash
evo-agent run "add buy-milk" --approval deny
```

旁白要点：`tool.denied`；模型最终回答承认无法执行；用 `mcp read todo://list` 证明服务端数据未被改动；强调"策略在 Runtime 层强制，模型输出无法绕过"。

## 2:00-3:00 A2A 发现与长任务（60 秒）

终端 A：`evo-agent serve --port 8123`
终端 B：

```bash
evo-agent task send http://127.0.0.1:8123/ "count todos" --id demo-1
```

旁白要点：客户端先读 `/.well-known/agent-card.json`（身份/能力/技能/鉴权方式，无凭据）再提交；任务实际触发 MCP 工具（用 `evo-agent events show demo-1` 展示 `tool.completed: todo_list`）；Artifact 以 Message/Part 边界返回；`tasks/get` 断线重连可查。

## 3:00-3:40 input-required 与取消（40 秒）

```bash
evo-agent task send http://127.0.0.1:8123/ "补充" --id demo-2   # input-required
evo-agent task send http://127.0.0.1:8123/ "count todos" --id demo-2   # 恢复完成
evo-agent task send http://127.0.0.1:8123/ "hang" --id demo-3    # 挂起任务
evo-agent task cancel demo-3
evo-agent task get demo-3          # canceled，终态不可覆盖
```

## 3:40-4:20 幂等与恢复（40 秒）

```bash
evo-agent task send http://127.0.0.1:8123/ "add item-x" --id demo-4
evo-agent task send http://127.0.0.1:8123/ "add item-x" --id demo-4   # 同一 id
evo-agent events show demo-4       # tool.completed 仅 1 次
# 重启服务后
evo-agent task get demo-4          # 仍可查询（事件存储恢复）
```

## 4:20-5:00 收尾（40 秒）

- `python -m pytest tests/` 展示 79 passed（强调 10 个验收场景全离线）。
- 一句话说明未实现范围（容器沙箱等）与生产方案（DESIGN.md 第六节）。
