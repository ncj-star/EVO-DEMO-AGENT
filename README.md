# Evo Agent Relay

面向开发者的本地 Agent 基础设施：CLI、Agent Runtime、MCP 工具与资源连接、基于 A2A 的跨 Agent 协作。全链路离线可验收（Mock 模型，无真实密钥，零第三方运行时依赖）。

```text
CLI 用户
  -> Agent Runtime
  -> Mock EvoLink 模型
  -> MCP 工具
  -> A2A Server
  -> 另一个 CLI/A2A Client
```

## 快速开始（10 分钟跑通核心链路）

要求：Python 3.10+（Windows / macOS / Linux）。**运行时零第三方依赖**；测试需要 pytest。

```bash
# 1. 安装（一条命令；网络受限环境自动降级为免安装启动器）
install.cmd                      # Windows
# ./install.sh                   # Linux/macOS（也可直接使用 evo-agent.sh）

# 2. 初始化项目并添加本地 MCP Server
evo-agent init
evo-agent mcp add todo "python -m evo_agent.mcp.todo_server --data-dir ./.evo-agent/data" --yes

# 3. 启动演示（一条命令：CLI Tool Calling -> 权限拒绝 -> A2A 发现 -> 长任务 -> 取消 -> 幂等）
python scripts/demo.py

# 4. 运行测试（一条命令）
python -m pytest tests/          # 79 passed（全部离线）
```

> 免安装用法：`evo-agent.cmd`（Windows）/ `./evo-agent.sh`（POSIX）等价于 `evo-agent`；
> 也可直接 `python -m evo_agent <命令>`。子进程启动 MCP Server 时自动注入 PYTHONPATH，无需安装。

### 核心演示（对照验收场景）

```bash
# 场景 1：发现工具与资源，读取 Resource
evo-agent mcp tools todo
evo-agent mcp read todo://list

# 场景 2：Tool Calling 只读工具（流式事件 + 最终答案）
evo-agent run "count todos" --approval auto

# 场景 3：有副作用工具未授权被拒（模型无法绕过）
evo-agent run "add buy-milk" --approval deny

# 场景 6-10：启动 A2A 服务，另一客户端发现、提交长任务、取消、幂等重提
evo-agent serve --port 8123                       # 终端 A
evo-agent task send http://127.0.0.1:8123/ "count todos" --id demo-1   # 终端 B
evo-agent task get demo-1
evo-agent task cancel demo-1
evo-agent task send http://127.0.0.1:8123/ "count todos" --id demo-1   # 不重复执行
```

## 架构

```text
┌────────────────────────────── evo-agent (CLI) ─────────────────────────────┐
│  init / mcp / run / serve / task / events / model                          │
└──────────┬────────────────────────────────────────────────────────────┬────┘
           │ run                       serve(内嵌 Runtime)              │
           ▼                                                             ▼
┌─────────────────── Agent Runtime ───────────────────┐   ┌───────────────────────────┐
│ 用户输入 → 模型 → 权限检查 → Schema 校验 → MCP 工具   │   │ A2A Server (HTTP)          │
│        → 结果回填模型 → 最终答案（≤最大步骤/超时/取消）│   │  Agent Card / message/send │
│ 事件模型: model.* / tool.* / task.*                  │   │  tasks/* / SSE / Push      │
└───────────┬──────────────────────────┬──────────────┘   └──────────┬────────────────┘
            ▼                          ▼                             ▼
┌──────────────────────┐  ┌───────────────────────┐   ┌─────────────────────────┐
│ Mock EvoLink 模型     │  │ MCP Host               │   │ A2A Client               │
│ (确定性 Tool Calling) │  │ stdio / Streamable HTTP│   │ 发现→能力检查→提交/查询/取消 │
└──────────────────────┘  │ Todo Server (工具+资源) │   └─────────────────────────┘
                          └───────────────────────┘
Event Store: .evo-agent/events/*.jsonl + tasks.json（trace_id/session_id/task_id 全关联）
```

## 模块边界（需求六）

| 模块 | 位置 | 职责 |
|---|---|---|
| CLI | `evo_agent/cli.py` | 命令解析、流式展示、错误分层、信号处理、进程回收 |
| Runtime | `evo_agent/runtime/` | Tool Calling 循环、状态机、事件模型、重放语义 |
| Model Adapter | `evo_agent/model/` | Mock（确定性）/ OpenAI 兼容（HTTP + SSE） |
| MCP Host / Client / Server | `evo_agent/mcp/` | stdio + Streamable HTTP、工具/资源发现与调用链、Schema 校验 |
| A2A Server / Client | `evo_agent/a2a/` | Agent Card、任务生命周期、SSE、Push、跨 Agent 委派 |
| Permission Policy | `evo_agent/security/` | 工具能力分类、白名单/自动批准/交互确认、路径与网络边界 |
| Event Store | `evo_agent/store/` | JSONL 事件流 + 任务索引（重启可查） |
| 进程管理 | `evo_agent/proc.py` | 子进程跟踪、超时终止、进程树清理 |

## 协议版本（锁定）

| 协议 | 版本 | 实现方式 | 说明 |
|---|---|---|---|
| MCP | **2025-06-18**（兼容 2025-03-26 / 2024-11-05） | 自实现子集，**未使用官方 SDK** | stdio 采用新行分隔 JSON-RPC，读取端兼容 LSP `Content-Length` 帧（可与官方 SDK 互操作）；`tools/list`、`tools/call`、`resources/list`、`resources/read`、`resources/subscribe`、进度通知（`_meta.progressToken`）、动态工具列表通知 |
| A2A | **v0.3.0** | 自实现子集，**未使用官方 SDK** | `/.well-known/agent-card.json`、`message/send`、`tasks/get`、`tasks/cancel`、`tasks/pushNotificationConfig`、`message/stream`(SSE)、Bearer 鉴权、stateTransitionHistory |

**SDK 提供 vs 本人实现**：本作业未使用任何官方 MCP/A2A SDK，以下行为均为本人实现并说明：MCP 帧编解码与 JSON-RPC 路由、初始化握手与能力协商、进度/资源更新通知、Streamable HTTP 会话与 SSE 响应；A2A Agent Card 构建、任务状态机（含 input-required 恢复与终态不可变）、SSE 事件流与事件缓冲（断线重连重放）、Push webhook、Bearer 鉴权与续期 token、按技能匹配的跨 Agent 委派。

## 已实现 / 未实现范围

**已实现（覆盖评分各维度）**
- CLI：全部等价命令 + `mcp resources/read`、`events ls/show`、`model serve`（Mock 模型 HTTP 服务）、`mcp serve-http`（远程 MCP）
- Runtime：工具调用循环、最大步骤/单步/整体超时、取消传播、事件落盘、重放（复用/拒绝/重执行）
- MCP：stdio + Streamable HTTP（Bearer 鉴权）、进度通知、资源订阅、动态工具列表、Schema 校验、超时/崩溃错误处理
- A2A：发现、能力检查、长任务、input-required 恢复、取消（终态不可覆盖）、幂等（task id 去重 + 服务重启恢复）、SSE、Push、委派路由、认证续期
- 安全：命令首启确认、工具能力分类（只读自动批准/白名单/交互确认/默认最小权限）、路径穿越与符号链接拒绝、私网/协议/重定向限制、工具输出不可信、子进程回收、日志脱敏
- 工程：trace/session/task 三 ID 关联、错误分层（config/auth/protocol/capability/timeout/cancel/permission/tool/model/internal）、79 个离线测试

**未实现（诚实说明）**
- 完整容器沙箱（DESIGN.md 已给出生产方案）；不依赖官方 SDK 的 A2A push 采用自定 webhook 载荷；MCP 采样（sampling）回调、A2A 上下文（contexts）未实现。

## 测试

```bash
python -m pytest tests/ -v        # 79 passed, 1 skipped（符号链接用例需特权环境）
```

- `tests/test_acceptance.py`：需求文档第五节 10 个验收场景（端到端）
- `tests/test_mcp.py` / `test_runtime.py` / `test_a2a.py` / `test_security.py` / `test_store.py` / `test_cli.py`：单元与集成测试
- 全部离线：Mock 模型 + 本地 MCP 子进程 + 本机 A2A HTTP

## 关键配置（`.evo-agent/config.json`，环境变量 `EVO_AGENT_*` 可覆盖）

```jsonc
{
  "model": { "provider": "mock", "base_url": "", "api_key": "" },   // api_key 仅环境变量注入
  "policy": {
    "approval_mode": "interactive",   // interactive | auto | deny
    "auto_approve_read": true,
    "allow": ["todo_add"],            // 副作用工具白名单
    "deny": []
  },
  "runtime": { "max_steps": 10, "step_timeout_s": 60, "overall_timeout_s": 300,
               "tool_timeout_s": 15, "replay_policy": "ask" },
  "a2a": { "host": "127.0.0.1", "port": 8123, "token": "dev-token-123" }  // 生产必须环境变量覆盖
}
```

密钥管理：`EVO_AGENT_API_KEY` / `EVO_AGENT_A2A_TOKEN` 只经环境变量注入；日志统一脱敏（`Authorization: Bearer xxx`、`api_key=...` 等形态）；Agent Card 与任务正文不含任何凭据。

## 文档

- [DESIGN.md](DESIGN.md)：Runtime 状态机、事件模型、权限策略、幂等与恢复、生产隔离方案
- [EVALUATION.md](EVALUATION.md)：10 个验收场景结果 + 真实失败案例分析
- [AI_USAGE.md](AI_USAGE.md)：AI 工具使用披露
- [DEMO_SCRIPT.md](DEMO_SCRIPT.md)：3-5 分钟演示视频录制脚本
