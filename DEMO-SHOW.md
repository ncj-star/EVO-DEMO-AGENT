# Evo Agent 演示脚本（3-5 分钟，四个环节）

> @author: ncj
> @date: 2026/08/01
> @description: CLI Tool Calling、权限拒绝、A2A 发现与长任务、取消或恢复 的录屏演示脚本。

## 演示前准备（一次性）

```powershell
cd F:\PyProjects\EVO-LINK-AGENT
chcp 65001                     # 修 Windows 控制台中文乱码（重要！）
```

> ⚠️ **四个必知前提**（都是实际踩过的坑）：
> 1. `todo_add` 已加入白名单（`config.json` 的 `policy.allow`），否则 A2A 调用会被拒
> 2. `task send` 的 **url 是必填位置参数**
> 3. **`--id` 是幂等键，重复用会命中缓存不执行**——演示每个任务用不同 id 或不用 id
> 4. **`--approval deny` 对白名单工具无效**（白名单优先级最高）。要演示权限拒绝，需临时把 `policy.allow` 清空（见环节 2）

---

## 环节 1：CLI Tool Calling（约 1 分钟）

```powershell
python -m evo_agent init
python -m evo_agent mcp add todo "python -m evo_agent.mcp.todo_server --data-dir ./.evo-agent/data" --yes
python -m evo_agent mcp tools todo          # 工具发现
python -m evo_agent mcp read todo://list     # 读取资源
python -m evo_agent run "统计待办数量" --approval auto
```

**预期输出**：流式显示 `model.delta`、`tool.approved`、`tool.completed` 事件，最终答案"当前共有 N 条待办事项"。

**旁白要点**：完整调用链 `initialize → tools/list → tools/call`；只读工具自动批准；事件落盘在 `.evo-agent/events/`。

---

## 环节 2：权限拒绝（约 30 秒）

> ⚠️ `todo_add` 在白名单里时 `--approval deny` **拦不住**（白名单优先）。
> 必须先临时清空白名单，演示完再恢复。

```powershell
# 1. 临时清空白名单（让 todo_add 变成"未授权"工具）
python -c "import json,pathlib;p=pathlib.Path('.evo-agent/config.json');d=json.loads(p.read_text(encoding='utf-8'));d['policy']['allow']=[];p.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8')"

# 2. 未授权工具 + deny 模式 → 被拒绝
#    （--force 绕过重放保护；否则相同输入的历史任务会先触发 replay.denied）
python -m evo_agent run "添加 买牛奶" --approval deny --force

# 3. 读资源证明数据未被改动
python -m evo_agent mcp read todo://list

# 4. 恢复白名单（后续 A2A 环节需要 todo_add 可用）
python -c "import json,pathlib;p=pathlib.Path('.evo-agent/config.json');d=json.loads(p.read_text(encoding='utf-8'));d['policy']['allow']=['todo_add'];p.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8')"
```

**预期输出**：第 2 步 `tool.denied`，模型回答"无法完成任务：权限拒绝"；第 3 步读资源，待办数据没多。

**旁白要点**：权限策略在 Runtime 层强制，模型输出无法绕过；白名单外 + deny 模式 = 拒绝；权限拒绝是"最小权限"的体现。

---

## 环节 3：A2A 发现与长任务（约 1.5 分钟）

**终端 A**（启动服务）：
```powershell
python -m evo_agent serve --port 8123
```

**终端 B**：
```powershell
python -m evo_agent task send http://127.0.0.1:8123/ "添加 买牛奶" --id demo-add-1
python -m evo_agent task send http://127.0.0.1:8123/ "添加 洗衣服" --id demo-add-2
python -m evo_agent task send http://127.0.0.1:8123/ "统计待办数量" --id demo-count-1
```

**预期输出**：每次提交先打印 Agent Card（技能、能力、鉴权方式）→ 状态流转 `working → completed` → Artifact。统计显示"共有 2 条"。

**旁白要点**：客户端先读 `/.well-known/agent-card.json` 做能力发现再提交；任务实际触发 MCP 工具（可用 `python -m evo_agent events show demo-add-1` 展示 `tool.completed: todo_add`）。

---

## 环节 4：取消 或 恢复（约 1 分钟，二选一或都演示）

**恢复（input-required）**：
```powershell
python -m evo_agent task send http://127.0.0.1:8123/ "补充" --id demo-resume-1
# 预期: 状态 input-required，提示"请补充你的需求描述"
python -m evo_agent task send http://127.0.0.1:8123/ "统计待办数量" --id demo-resume-1
# 预期: 断点续跑，状态 completed，返回统计
```

**取消（长任务）**：
```powershell
python -m evo_agent task send http://127.0.0.1:8123/ "hang" --id demo-cancel-1
# 立即另开一个终端，或在 send 卡住时 Ctrl+C 后执行：
python -m evo_agent task cancel demo-cancel-1
python -m evo_agent task get demo-cancel-1
# 预期: canceled 终态，不可再变
```

**旁白要点**：`input-required` 是唯一可逆状态，对话快照落盘、断点续跑；取消是终态不可覆盖。

---

## 收尾（30 秒）

```powershell
python -m pytest tests/ -q    # 80 passed
```

**旁白要点**：全部离线验收（Mock 模型 + 本地 MCP + 本机 A2A），无真实密钥。

---

**总时长**：约 4.5 分钟，可自由裁剪。

**录制建议**：
- 如果嫌手动准备麻烦，可直接跑 `python scripts/demo.py` 一键端到端（8 步自动跑完），但**讲解节奏**不如手动分段好
- 录屏前先 `chcp 65001`，否则中文全乱码
- 环节 4 两个子场景都可选，时间不够只演示"取消"即可（恢复需要多一轮交互）
