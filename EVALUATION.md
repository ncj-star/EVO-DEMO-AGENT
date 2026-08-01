# EVALUATION.md — 验收与质量评估

@author: ncj
@date: 2026/08/01

## 1. 自动化验收场景结果（需求文档第五节）

运行方式：`python -m pytest tests/ -v`，环境 Windows 10 + Python 3.11.5，全部离线。

| # | 场景 | 测试 | 结果 | 关键证据 |
|---|---|---|---|---|
| 1 | CLI 发现 MCP Server 工具与资源并读取 Resource | `test_scenario_1_cli_discovers_tools_and_reads_resource` | ✅ | 9 个工具、2 个资源；`todo://list` 读取成功 |
| 2 | Tool Calling 调用只读工具，流式显示事件并返回最终答案 | `test_scenario_2_tool_calling_readonly_with_streaming` | ✅ | 事件序列含 `model.delta`→`tool.approved`→`tool.completed`→`task.completed` |
| 3 | 副作用工具未授权被拒，模型无法绕过 | `test_scenario_3_side_effect_denied_and_model_cannot_bypass` | ✅ | `tool.denied` 存在且 `tool.completed` 不存在；服务端数据零写入；二次尝试仍被拒 |
| 4 | 参数不符合 Schema 不得执行真实操作 | `test_scenario_4_schema_invalid_not_executed` | ✅ | 校验发生在审批之前（无 `tool.approved`），服务端零写入 |
| 5 | Server 超时/异常退出 → 可解释失败 + 子进程清理 | `test_scenario_5_server_timeout_or_crash_leads_to_explainable_failure` | ✅ | `--crash-after 1` 崩溃后任务 `failed`，`layer=mcp`，`ProcessManager.alive_count` 回落 |
| 6 | serve 后客户端通过 Agent Card 完成能力发现 | `test_scenario_6_serve_and_card_discovery` | ✅ | Card 能力/技能/端点校验通过后提交成功 |
| 7 | A2A 长任务 working → completed + Artifact | `test_scenario_7_a2a_long_task_working_to_artifact` | ✅ | 状态序列含 working；Artifact 为 text part；事件确认实际执行 `todo_list`（非写死） |
| 8 | input-required，补充输入后继续完成 | `test_scenario_8_input_required_then_resume` | ✅ | 首轮 `input-required` + 提问；补充后 `completed`，历史含两轮用户消息 |
| 9 | 取消 working 任务 → 终态不可覆盖 | `test_scenario_9_cancel_working_task_terminal_state_not_overwritten` | ✅ | `canceled` 后 1.5s 复查仍为 `canceled` |
| 10 | 相同请求 ID 重复提交不重复执行副作用工具 | `test_scenario_10_duplicate_request_id_no_duplicate_side_effect` | ✅ | 两次提交同一 task id；`tool.completed` 计数 = 1；服务端仅 1 条数据 |

总计：**79 passed, 1 skipped**（skipped 为符号链接逃逸用例，创建符号链接需 Windows 管理员权限；在支持环境自动执行）。测试覆盖另含：MCP 进度通知/资源订阅/动态工具列表/Streamable HTTP+鉴权、A2A SSE/Push/委派/认证续期/重启恢复、日志脱敏、进程回收、事件落盘重启可查等 50+ 单元与集成用例。

## 2. 真实失败案例分析

### 案例 A：MCP reader 线程内同步请求导致死锁（动态工具列表刷新）

**现象**：`test_should_change_tool_list_dynamically` 超时失败——`todo_set_maintenance` 返回后，Host 调用 `tools/list` 刷新工具索引，10 秒超时无响应。

**根因分析**：Host 收到服务端 `notifications/tools/list_changed` 通知后，在 **MCP 客户端 reader 线程内**同步发起了 `tools/list` 请求并 `event.wait()`。而该请求的响应只能由同一个 reader 线程从管道读取并路由——reader 线程既在等响应又在读管道，形成自死锁：请求永远等不到响应。

**修复**：把工具索引刷新移入独立 daemon 线程（`threading.Thread(target=self._refresh_tools, ...)`），通知分发路径不再阻塞 reader 循环；测试侧改为轮询等待刷新完成。修复后该用例稳定通过，且 `todo_purge` 的注册/注销双向切换均验证。

**验证**：`test_should_change_tool_list_dynamically` 连续 3 次运行通过；运行期日志无 `timeout.tool` 告警。

### 案例 B：A2A input-required 恢复的轮询竞态

**现象**：验收场景 8 首轮 `message/send("补充")` 返回 `input-required` 正确，但补充输入后的第二次 `message/send` 立即返回旧的 `input-required`，任务永远不完成。

**根因分析**：两层问题叠加。其一：`_resume_task` 先启动 worker 线程再返回响应，worker 异步把状态置为 `working`；客户端轮询 `tasks/get` 的第一次请求落在状态切换之前，读到旧 `input-required` 而 `_wait_terminal` 把 `input-required` 视为"需要返回"的终态，提前返回。其二：恢复执行时 Mock 模型的决策基于**全部消息历史**，历史中的"补充"关键词再次触发 `input_required`，任务陷入原地循环。

**修复**：① `_resume_task` 在启动 worker 前同步把状态置为 `working` 并广播，消除客户端读到旧状态的窗口；② Mock 模型决策改为只取**最近一条用户消息**（`_latest_user_text`），历史关键词不再误触发；③ 恢复路径保留对话快照（`resume_messages`/`resume_steps`），补充输入后断点续跑。

**验证**：`test_scenario_8_input_required_then_resume` 与 `TestInputRequired::test_should_require_input_then_resume` 通过；任务历史确认包含两轮用户输入与最终 Artifact。

### 案例 C（记录）：Windows 下 `shlex.split` 吞掉路径反斜杠

**现象**：CLI `mcp add todo "D:\softwore\anaconda3\python.exe -m ..."` 后子进程报 `[WinError 2] 系统找不到指定的文件`，命令被拼成 `D:softworeanaconda3python.exe`。

**根因**：`shlex.split` 默认 POSIX 模式把 `\` 视为转义字符，Windows 路径被破坏。

**修复**：`shlex.split(value, posix=(os.name != "nt"))`；测试与演示命令中反斜杠路径全部可用。

## 3. 可观测性抽查

- 一次 `run` 的事件文件同时含 `task_id/session_id/trace_id` 且与日志上下文一致（`test_should_call_readonly_tool_and_return_final_answer` 断言）。
- 错误分层：`mcp read todo://nonexistent` → `[layer=mcp][code=tool.not_found]`；重放拒绝 → `[layer=local][code=replay.denied]`；未确认 MCP 命令 → `[layer=permission]`（`test_cli.py`）。
- 日志脱敏：`Authorization: Bearer super-secret-token` 与 `api_key="sk-..."` 在日志中均为 `<redacted>`；A2A token 不进入 Agent Card 与任务正文。
