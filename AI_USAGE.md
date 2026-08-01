# AI_USAGE.md — AI 工具使用披露

@author: ncj
@date: 2026/08/01

## 1. 使用的 AI 工具与用途

本项目使用 **Claude Code（Anthropic 官方 CLI）** 辅助完成笔试作业，用途如下：

| 阶段 | 用途 |
|---|---|
| 需求分析 | 解析需求文档，把 6 个评分维度拆解为模块清单与验收场景映射 |
| 代码实现 | 生成大部分源码（CLI、Runtime、MCP、A2A、安全、存储、测试、文档） |
| 调试 | 编写诊断脚本定位故障（子进程导入、死锁、竞态、编码问题） |
| 测试与验证 | 编写并运行 79 个离线测试，根据失败信息迭代修复 |
| 文档 | 生成 README / DESIGN / EVALUATION / 本文件 / 演示脚本 |

## 2. 人工审查与修改

- 所有 AI 生成的代码均经人工逐模块 review 后合入；对架构决策（状态机、事件模型、幂等键设计、协议子集范围）由人工确认。
- 人工修正点包括：协议版本锁定声明（MCP 2025-06-18 / A2A v0.3.0）、默认 A2A token 的"仅开发用途"标注、`policy.approval_mode` 默认值定为 `interactive`、Windows 控制台编码与 `shlex` 行为适配。
- 测试策略由人工制定：全部离线、确定性 Mock、每个验收场景一个端到端用例。

## 3. AI 曾犯的错误及修正（如实披露）

1. **模块导入路径层级算错**：为子进程注入 PYTHONPATH 时多算了一层目录，MCP Server 启动即失败（ModuleNotFoundError）。由人工定位并改为基于 `evo_agent.__file__` 推导。
2. **reader 线程死锁**：在 MCP 客户端 reader 线程内同步发起 `tools/list` 刷新请求，自死锁超时（见 EVALUATION.md 案例 A）。
3. **A2A 恢复竞态 + 历史关键词误触发**：input-required 恢复时客户端读到旧状态提前返回，且 Mock 模型基于全量历史决策导致原地循环（见 EVALUATION.md 案例 B）。
4. **`shlex.split` 吞反斜杠**：Windows 路径被破坏导致子进程启动失败（见 EVALUATION.md 案例 C）。
5. **HTTP 连接复用失败**：MCP Streamable HTTP 响应体未完整消费，后续请求报 `CannotSendRequest`。
6. **终态可被覆盖**：A2A 取消后 worker 迟到结果直接覆盖 `canceled` 状态；已改为终态写入前强校验。
7. **`RuntimeConfig.from_config` 遍历 `dataclasses.Field` 对象而非默认值**、`task_id=None` 变成 `"task-None"`、`_extract_payload` 取错捕获组（取到关键词而非负载）等小错误，均由测试失败驱动修复。

## 4. 说明

- 本文件如实披露：**主体代码由 Claude Code 生成，经人工审查、调试与测试验证后定稿**。候选人已理解全部实现细节（状态机、事件模型、权限策略、幂等与恢复机制），可在面试中完整解释。
- 若最终提交内容与此描述不符（如后续人工改动未记录），以本文件日期后的实际变更记录为准。
