# DESIGN.md — Evo Agent Relay 设计文档

@author: ncj
@date: 2026/08/01

## 1. Runtime 状态机

### 1.1 任务状态（与 A2A `TaskStatus.state` 对齐）

```text
                  +-------------------+
                  |     submitted     |
                  +-------------------+
                          |
                          v
                  +-------------------+
   +-------------->     working       | <-------------------+
   |              +-------------------+                     |
   |                      |                                 |
   |                      v (模型请求补充输入)                | (补充输入后继续)
   |              +-------------------+                     |
   |              |  input-required   | --------------------+
   |              +-------------------+
   |
   +----> completed | failed | canceled   （终态，不可再变）
```

- 流转合法性由 `TaskStateMachine` 强制：终态集合为 `{completed, failed, canceled}`；终态无任何出边（A2A 层同样在写入前校验 `task.is_terminal`）。
- `input-required` 是唯一可逆状态：运行时在事件存储中保存对话快照（`resume_messages` + `resume_steps`），补充输入后从断点继续（消息历史追加新用户输入，`_latest_user_text` 只取最近一条用户消息做决策，避免历史关键词误触发）。

### 1.2 运行循环（`AgentRuntime.run`）

```text
while True:
    1. 取消标志 → canceled
    2. steps >= max_steps → failed(runtime.max_steps)
    3. now > deadline → failed(timeout.runtime)
    4. model.chat(messages, tools, on_delta)   # 单步超时 step_timeout_s
    5. input_required? → 保存快照 → input-required
    6. tool_calls? 对每个调用：
         a. 工具存在性检查（缺失 → tool.failed(missing)，回填模型）
         b. Schema 校验（执行前拦截 → tool.failed(schema_invalid)）
         c. 权限检查（deny → tool.denied；白名单/只读 → tool.approved）
         d. 执行（tool_timeout_s；超时 fail_fast → failed(timeout.tool)；连接断开 → failed(mcp.connection_lost)）
         e. 结果回填模型（工具输出按不可信数据处理）
    7. 无 tool_calls → completed（final answer 作为 Artifact）
```

- 取消传播：`cancel()` 置位 `threading.Event` 并 `host.abort_pending()` 中止在途 MCP 请求 → 循环在下一次检查点收敛为 `canceled`；`finally` 中统一回收子进程（`host_owned=True` 时 `host.shutdown()`）。
- 模型单步超时的实现说明：模型调用运行在单线程 `ThreadPoolExecutor`，主循环 `future.result(step_timeout_s)`；超时后放弃该 future 并让任务进入 `failed(timeout.model)`（无法强杀线程是 Python 的已知限制，已作为实现边界说明）。

## 2. 事件模型

事件类型与需求一致（`runtime/events.py`），每条事件携带 `seq/ts/task_id/session_id/trace_id/type/data`：

| 事件 | 载荷要点 |
|---|---|
| `task.started` | task_id、输入（截断脱敏）、模型名、new/resume |
| `model.requested` / `model.delta` / `model.completed` | 步数 / 文本增量 / stop_reason |
| `tool.requested` / `tool.approved` / `tool.denied` | 工具名、参数（脱敏）、批准理由 |
| `tool.completed` / `tool.failed` | 耗时 ms / error_kind（timeout、schema_invalid、connection、missing、execution…） |
| `tool.progress` | MCP 进度通知透传（current/total） |
| `resource.updated` | MCP 资源变更通知透传 |
| `task.input_required` / `task.completed` / `task.failed` / `task.cancelled` | 问题 / 最终答案 / 错误信息 |

- 落盘：`events/<task_id>.jsonl`（追加写）+ `tasks.json`（原子写索引）。进程重启后 `EventStore` 重建索引，`evo-agent events show <task_id>` 可回放；A2A `tasks/get` 可恢复终态任务（`restored` 标记）。
- 链路关联：一次 CLI 调用或 A2A 请求产生 `trace_id`；一个任务对应 `session_id + task_id`；三者贯穿日志（`ContextFilter` 线程局部注入）与事件存储。

## 3. 权限策略（最小权限）

```text
黑名单 deny ──> 白名单 allow ──> 只读工具自动批准 ──> 进程执行类一律拒绝
        └──────────> 其余副作用工具：interactive（人工确认）/ auto / deny（非交互环境降级为 deny）
```

- 工具能力分类：依据 MCP `annotations`（`readOnlyHint` / `destructiveHint` / `openWorldHint`）与名称约定，分为只读 / 写入 / 网络 / 进程执行四类。
- 判定不依赖任何模型或工具输出——不存在"工具结果里的指令自动扩大权限"的路径；模型反复发起未授权调用会被逐轮拒绝（`tool.denied` 事件计数可验证）。
- MCP Server 启动命令在首次执行前完整展示并获得确认（`mcp add` 时交互确认并落盘 `confirmed` 标记；手工编辑配置后运行时再次展示确认，非交互环境拒绝启动）。
- 文件工具：`pathguard.resolve_within` 对目标路径 normalize + 逐级解析符号链接后与工作目录做前缀比较（Windows 忽略大小写），拒绝 `..` 逃逸与链接逃逸。
- 网络工具：`netguard` 仅允许 http/https；DNS 全解析结果逐 IP 校验私网/回环/链路本地地址；重定向每跳重新校验（≤3 跳）。
- 审批提示只展示工具名、描述与参数（参数截断），交互确认回调仅返回布尔值，不注入任何执行能力。

## 4. 幂等与恢复

| 场景 | 机制 |
|---|---|
| CLI 相同输入重放 | `input_hash = sha256(input_text + 工具集签名)`；命中历史终态任务时按 `replay_policy`：`reuse`（返回缓存结果，标记 `reused`）/ `ask|refuse`（抛出 `replay.denied` 并说明可 `--reuse` / `--force`）/ `reexecute`（继续执行） |
| A2A 相同 task id 重复提交 | `TaskManager` 按 task id 去重：已存在则返回既有任务，**不重新执行**（working 中返回当前任务；终态返回结果） |
| 服务重启 | 任务索引落盘；重启后 `tasks/get` 从存储恢复终态任务；重复提交已终态任务仍不重跑 |
| 断线重连 | 客户端始终可按 task id `tasks/get` 查询；SSE `message/stream` 带事件缓冲（≤500 条），晚到订阅者先重放再等待新事件，不会漏事件 |
| input-required 恢复 | 对话快照落盘（`resume_messages`/`resume_steps`），补充输入后断点续跑 |

## 5. 错误模型

统一 `EvoError(layer, code, message)`，CLI 按 layer 映射退出码并提示失败层（配置/鉴权/协议/能力/模型/MCP/A2A/权限/本地进程/内部）：

```text
config.* / auth.* / protocol.* / capability.* / timeout.* / cancelled.*
permission.* / tool.* / model.* / mcp.* / replay.* / internal.*
```

## 6. 生产隔离方案（超出 10 小时范围的设计说明）

本实现以本地开发工具为目标，未实现完整容器沙箱；生产版本建议：

- **进程隔离**：每个任务/租户一个受管子进程组（本实现已按任务 `host_owned` 回收 MCP 子进程）；生产升级为每租户独立容器（OCI），CPU/内存限额 + seccomp 默认白名单，禁用 `ptrace`/`mount`。
- **文件系统隔离**：工具工作目录放入容器只读根下的可写卷，`chroot`/overlayfs 兜底；宿主机仅暴露经过白名单校验的挂载点；符号链接与 bind mount 逐级校验（本实现 `pathguard` 为最小版本）。
- **网络隔离**：容器默认无网络或仅经 egress 代理（HTTP CONNECT + URL 白名单），代理侧执行协议/域名/私网校验（本实现 `netguard` 为进程内最小版本）；DNS 解析与连接建立分离，防 DNS 重绑定。
- **密钥隔离**：模型密钥与 A2A token 存放于密钥管理服务（Vault/KMS），按租户签发短期凭证；日志采集层正则脱敏（本实现 `RedactingFormatter` 为最小版本）；审计日志只记事件类型与 ID，不记参数。
- **租户隔离**：任务/事件存储按租户分目录 + 数据表加 `tenant_id` 过滤；A2A 端点按租户签发独立 token，跨租户委派需显式授权；工具白名单按租户策略模板生成。

## 7. 实现边界与已知限制

- 模型单步超时无法强杀线程（Python 限制），超时后任务以 `timeout.model` 失败；工具超时则可靠（杀死 MCP 子进程树）。
- MCP stdio 帧写入固定为 2025-06-18 新行分隔 JSON-RPC；读取端兼容 LSP 帧。
- A2A Push 通知载荷为自定 `{type: "task_update", task: {...}}`（协议未强制载荷结构，README 已声明）。
- 符号链接逃逸测试在无管理员权限的 Windows 环境会 skip（创建链接需要特权）。
