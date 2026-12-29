# UI Settings Design

> 状态：**V1 已实现**（系统设置 / 常规设置 · providers / models / credentials · Worker Roles）
> 目标：Human 可以在 UI 里维护 LLM 注册表、运行策略和任务角色，同时不制造第二套配置权威。

## 1. 信息架构

```text
设置
├─ 系统设置
│  ├─ 服务商
│  ├─ 模型
│  ├─ API 凭据
│  └─ 系统信息（只读）
└─ 常规设置
   ├─ 运行
   ├─ Agent
   └─ Worker Roles
```

- **系统设置**写入 `config/llm.yaml` + `.env`，需要重启 Runtime 生效；
- **常规设置**写入 `runs/ui/ui_settings.json`，立即或新任务生效；
- **Worker Roles** 写入 `config/worker_roles.yaml`，下一个任务生效。

> 设置页统一使用「分组卡片 + 行式字段 + 底部保存栏」。
> Agent 页采用主从编辑：顶部设置 Front / Work 协作模式，左侧选择 Agent，
> 右侧编辑该 Agent 的启停与引擎。

## 2. 数据权威

| 内容 | 唯一权威 | 生效 |
|---|---|---|
| providers / models / credentials 引用 | `config/llm.yaml` | 重启 |
| API Key 明文 | `.env`（0600） | 重启 |
| Worker Roles | `config/worker_roles.yaml` | 下一个任务 |
| Front Agent / Front 模式 / Pi 工作模式 / 并行 / 引擎 / Agent 启停 | `runs/ui/ui_settings.json` | 立即 / 新任务 |
| Agent prompt / economy / cognition | `config/config.yaml` | 人工维护，V1 只读 |
| 配置备份 | `runs/ui/config_backups/` | — |

`config/config.yaml` 不再包含 `providers` / `models` / `credentials`。
`ConfigLoader` 会把 `config.yaml` 与同目录 `llm.yaml` 合并；同一段同时出现在
两份文件里会直接失败，避免出现第二个权威来源。

## 3. 系统设置

### 3.1 服务商

```text
name / adapter / base_url / timeout_seconds
default_model / request（高级 JSON）
```

- adapter 列表来自 `llm.router.adapter_specs()`，不是自由文本；
- `requires_base_url` 由 adapter 声明决定；
- 删除服务商前检查是否还有模型引用。

### 3.2 模型

```text
profile / provider / model_id
context_window / max_output_tokens / supports_reasoning / thinking_levels
tool_call_format
```

上下文语义：

| 概念 | 归属 | 说明 |
|---|---|---|
| `context_window` | 模型 | 模型总上下文窗口 |
| `max_output_tokens` | 模型 | 默认最大输出；同一 model profile 的所有 Agent 共享 |
| `thinking_levels` | 模型 | 固定思考强度集合，Agent 卡片选项只从这里来 |
| `tool_call_format` | 模型 | `standard` / `dsml`；只有声明 `dsml` 的模型才从 `content` 里恢复 DSML |
| `cognitive_budget` | Runtime | 单次调用输出硬上限（不能高于模型上限） |

`tool_call_format` 必须按 **model profile** 声明，不能按 provider 一刀切：
同一个 OpenAI-compatible 代理（例如 OpenCode）可能同时承载
DeepSeek（DSML）、Qwen / Kimi / GLM（标准 `tool_calls`）。

默认值由 **Provider** 决定（`core/` 不认识厂商，未声明时留空）：

```text
adapter = deepseek             → dsml（保持历史行为）
其他 adapter（含代理）          → standard
```

系统设置编辑模型时**合并**已有字段，不整体覆盖；
UI 表单之外的 `supports_image_input` 等字段不会被静默删除。
旧客户端不传 `tool_call_format` 时不会写入猜测值，Provider 默认值继续生效。

Agent 不再声明 `brain.max_tokens`；模型 profile 是上下文与输出配置的
**唯一来源**。原生 Brain 调用的实际输出上限：

```text
min(model.max_output_tokens, cognitive_budget)
```

Pi Work 的 `models.json` 使用：

- `contextWindow = context_window`
- `maxTokens = model.max_output_tokens`（Front / Pi Work 共用同一个模型上限）
- `reasoning = supports_reasoning`
- `thinkingLevelMap` 由 `thinking_levels` 生成；不支持的档位为 null

校验：`context_window > 0`、`max_output_tokens > 0`、
`max_output_tokens <= context_window`。

### 3.3 API 凭据

```text
profile / env / present / api_key（只写）
```

- API Key 只写入 `.env`，UI 永不回显；
- `config/llm.yaml` 只保存环境变量名；
- 凭据独立于服务商：一个服务商可以有多个 key，一个 key 可被多个 Agent 引用；
- 删除凭据前检查 Agent 引用。

### 3.4 写入流程

```text
读取 llm.yaml
  → typed action
  → 与 config.yaml 合并
  → ConfigValidator + ConfigResolver 全量校验
  → 备份
  → 临时文件 + 原子替换
  → restart_required = true
```

任何一步失败都不会写入半份配置。

## 4. 常规设置

### 4.1 运行

- 最大并行任务数；
- 连续只读轮次上限（0 = 不限制）；
- Front 查询任务事实次数（inspect，0 = 不限制）；
- **Work 总时长开关与秒数**（内置引擎与 Pi 引擎共用；关闭后都不设总时限）；
- **Prompt 日志开关**（默认关闭）；
- **时区**：默认 `Asia/Shanghai`（北京时区），只影响 Front prompt 里的
  「当前时间」；所有持久化时间仍是 UTC；
- 设置立即生效，并持久化到 `ui_settings.json`。

> Front Agent / Front 模式 / Pi 工作模式属于 Agent 行为，已移到 Agent 页。

Prompt 日志写入：

```text
runs/ui/prompts/prompts-YYYY-MM-DD.jsonl
```

每行记录一次模型输入：

```json
{
  "at": "...",
  "agent_id": "agent_a",
  "job_id": "job_x",
  "task_id": "task_x",
  "phase": "front | cognition | work | pi",
  "provider": "deepseek",
  "model": "deepseek-flash",
  "purpose": "front / work / pi_work",
  "system": "...",
  "messages": [...],
  "message_count": 3
}
```

- 只记录输入，不记录响应；
- 保留完整消息结构：`content`、`tool_calls`、`tool_call_id`、`name`；
  因此能看到 assistant 到底调用了什么工具，而不只是 tool result；
- 不记录 API key / Authorization；
- 默认关闭；测试完应在设置页关闭；
- 写日志失败不影响模型调用。

### 4.2 Agent

| 设置 | 生效 |
|---|---|
| Agent 名称 | canonical `agents.<id>.name`；UI 显示中文名 |
| Front Agent / Front 模式 / Pi 工作模式 | 新任务 |
| 启用 / 停用 | 新任务 |
| 引擎 内置 / Pi | 新任务 |
| 模型 / 凭据 | 只读展示，来自系统设置 |
| 思考强度 | Agent 卡片直接切换；Prototype 固定 max |
| 新增 Agent | 写 `config/config.yaml`；重启后装配 |
| 归档 / 恢复 | `ui_settings.json`；归档即停用并隐藏 |
| Life 唤醒（消息 / 闹钟） | canonical `agents.<id>.life`；重启后生效 |
| AIC 余额 / 充值 | 余额只读（来自账本）；充值立即写入 `TOP_UP`，仅人类管理入口 |
| 状态 | 只读 |

- Agent 页是主从编辑：顶部统一设置 Front / Work 协作模式，左侧选择 Agent，
  右侧只显示该 Agent 的启停、引擎、模型、凭据与角色；
- 新增 Agent 的字段：`agent_id`、中文名、模型 profile、凭据 profile、初始余额；
  - 写入 `agents.<id>`，并带 `runtime: true`；
  - `build_runtime` 从 canonical `agents.<id>.runtime: true` 得到启动列表；
  - 重启 UI 后创建身份、钱包、Workspace 与初始资金；
  - 默认引擎内置，重启后可在 Agent 页切换 Pi；
- Agent 页直接配置 Life 唤醒（写入 canonical `agents.<id>.life`）：
  - `enabled` / `wake_on_message` / `wake_on_alarm`；
  - `accept_delegated_alarms`：是否接受 Front 设置的委托闹钟；
  - `max_turns_per_hour` / `min_interval_seconds` / `max_tokens_per_turn` /
    `max_cost_per_turn` / `max_conversation_turns`；
  - 保存后 `restart_required`，重启 UI 生效；
  - Front 使用自己的入站 / 闹钟链路，Life 开关对 Front 禁用；
  - 默认关闭，详见 [`AGENT_LIFE_WAKE_V1_DESIGN.md`](implementation/AGENT_LIFE_WAKE_V1_DESIGN.md)。
- Agent 详情显示当前 AIC 余额，并提供**人类充值**输入与确认弹窗：
  - 调用 `POST /api/economy/topup` → `Economy.top_up()` → Ledger `TOP_UP`；
  - 余额由账本实时推导，UI 不直接改余额；
  - 充值不是 Agent 动作：Agent 只能在 Life 层用 `transfer` 互相转账，
    Life 白名单里没有充值 / 铸币；
  - Worker / Pi Work prompt 不注入钱包、余额或转账规则。
- 删除用归档替代：隐藏 + 停用，不删除身份、账本、任务、消息和记忆；
- Agent 卡片的 Thinking 选项来自模型 `thinking_levels`；
- **Prototype 固定 max**，卡片设置只影响 Engineering / Evolution；
- `Auto` → Engineering high / Evolution medium；固定档位覆盖后续阶段；
- 停用 Agent 不删除身份、账本、记忆和历史；
- Front Agent 不能被停用；
- 运行中的任务不受停用或引擎切换影响。

### 4.3 Worker Roles

- `role_id` 创建后不可改，历史 Task 的 `acceptance["role"]` 引用它；
- 删除使用归档（`archived=true`），不硬删除；
- 归档角色不出现在 Front 目录里，但历史 Task resume 仍可读取；
- `generalist` 不能归档，且至少保留一个可用角色；
- 内置角色可编辑，也可恢复默认；
- 角色只保存 `system_prompt`（工作方式与专业要求）；不再保存阶段要求
  (`phase_requirements`) 或额外总结项 (`summary_sections`)；
- 旧配置里的 `phase_requirements` / `summary_sections` 会被忽略，下次保存不再写出；
- 保存前校验：ID、名称、描述、`system_prompt`；
- 角色设置页采用主从布局（左侧列表、右侧编辑区），点击编辑无需滚动到页面底部；
- UI 提供 Front 目录与实际 Worker prompt 的预览。

角色仍然是**任务级专业视角**，不是 Agent 身份、权限、能力或预算。
Front 可在任务中分配多个角色（`acceptance.roles`，第一个为主角色，最多 3 个）；
任务 Owner 在讨论区邀请成员时也可通过 `roles` 给成员分配多个角色（仅当前讨论有效）。

## 5. 边界

- 系统设置写 `config/llm.yaml`，不直接改写带注释的 `config/config.yaml`；
- secret 只存在于 `.env`，配置与 API 响应只包含变量名和 `present`；
- 系统设置修改不热更新正在运行的 Runtime，UI 显示“重启后生效”；
- 常规设置不使用“立即生效”伪装需要重启的字段；
- 不提供 Agent 硬删除：归档保留身份、账本、任务、消息和记忆；
- 不提供 Agent 删除、AIC 预算、Acceptance、权限/ACL 设置；
- 不提供任意 YAML 文本编辑器；
- 所有删除操作先做引用完整性检查。

## 6. API

```text
GET  /api/settings                 设置快照（系统 + 常规 + 角色 + Agent）
POST /api/settings                 常规设置
POST /api/settings/system          系统设置 typed action
POST /api/settings/roles           Worker Role action
```

系统设置 action：

```text
provider.upsert / provider.delete
model.upsert    / model.delete
credential.upsert / credential.delete
agent.create
agent.update（可含 model / credential / life / system_prompt）
system.prompt.update（写入 config.yaml :: system.world_prompt）
```

设置页新增两个提示词编辑入口：

- **系统设置 → 统一提示词**（`system.world_prompt`，所有 Agent 共享；
  写入 config/config.yaml，保存后重启 AIEOS 生效）；
- **Agent 详情 → Agent 系统提示词（人设 / 倾向 / 语气）**
  （`agents.<id>.brain.system_prompt`，保存后重启 AIEOS 生效）。

平台规则、权限边界始终优先于个性提示词；统一世界提示词位于系统提示词最前，
随后是平台规则、身份、Agent 系统提示词与角色提示词。

`POST /api/settings` 额外接受 `archived_agents`；归档会同时加入
`disabled_agents`，不会删除任何历史数据。

角色 action：

```text
upsert / archive / reset
```

## 7. 已验证

```text
系统设置读取：4 providers / 6 models / 8 credentials
Provider / Model / Credential 新增与删除引用检查
API Key 只写 .env，llm.yaml 不含明文
context_window / max_output_tokens 解析与 Pi models.json 注入
Worker Role 新增 / 归档 / 恢复默认 / 持久化
Front Agent / 并行数 / 单任务轮次 / Agent 启停 API
设置面板：7 个角色、5 个 Agent、系统/常规导航
设置页统一分组卡片；Agent 主从编辑；底部保存栏带脏状态
Agent 中文名 / 新增（写配置 + 重启）/ 归档 / 恢复
真实 Pi 任务 task_6fb3b194 COMPLETED，Pi contextWindow 128000
```
