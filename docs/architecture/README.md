# 架构文档索引

> 这里是 AI Economy OS 的**长期架构知识**。
> 与 README（怎么跑）和 COMMANDS（有哪些命令）不同，
> 这里的文档回答**「为什么这样设计、什么不能动」**。

---

## 从哪开始

| 你的角色 | 建议顺序 |
|---|---|
| **第一次接触这个项目** | [`../../AGENTS.md`](../../AGENTS.md) → 本页 → [Constitution](ARCHITECTURE_CONSTITUTION.md) |
| **AI Coding Agent** | [`../../AGENTS.md`](../../AGENTS.md)（入口）→ Constitution §12（Guard 规范） |
| **要改某个模块** | Constitution §11（各层职责）→ §6（Memory 四层）→ 对应的 ADR |
| **想加新功能** | Constitution §15（V1 范围 / 旧称 `FORBIDDEN NOW`）→ 确认是否已解锁 |

---

## 文档清单

| 文档 | 长度 | 作用 | 什么时候读 |
|---|---|---|---|
| [`../PROJECT_STATUS.md`](../PROJECT_STATUS.md) | 中 | **当前版本 `v0.3.2` 的真实状态、推荐模式、已知限制** | 想知道「现在到底能做什么 / 不能用什么」时 |
| [`AGENT_SELF_IMPROVEMENT.md`](AGENT_SELF_IMPROVEMENT.md) | 中 | **Agent 学习资产（私有 workspace V1）** —— 目录 / index 注入 / 任务后反思（`CURRENT`，ADR-0075） | 做 Agent 学习 / 自我改进 / 私有 workspace 资产时 |
| [AGENT_CORE_MODEL_V1.md](AGENT_CORE_MODEL_V1.md) | **高** | **Agent 是什么 · World · Gateway · Capability · Cognitive Substrate**（上层架构地图，全部标 `CONFIRMED` / `PROVISIONAL` / `OPEN`） | **讨论任何新概念之前先读** —— Autonomous Agent / Tool / Browser / Game / Multi-World / 生产资料 |
| [`../../AGENTS.md`](../../AGENTS.md) | 短 | **Developer Context** —— 导航与入口 | **每次开始工作前** |
| [AIEOS_CLI.md](AIEOS_CLI.md) | 中 | **AIEOS Launcher CLI** —— 启动 / 停止 / 重启 / 参数 / 日志 / doctor（Phase 1 `CURRENT`） | 启动服务或修改启动参数时 |
| [ARCHITECTURE_CONSTITUTION.md](ARCHITECTURE_CONSTITUTION.md) | 长 | **长期 Source of Truth** —— 完整架构事实 | 动手改架构之前 |
| [TASK_SHARED_CONTEXT.md](TASK_SHARED_CONTEXT.md) | 中 | Task Shared Context / Alignment 的数据模型规范 | 做 Shared Context 相关工作时 |
| [PUBLIC_WORKING_MEMORY.md](PUBLIC_WORKING_MEMORY.md) | 中 | **公共工作记忆**：Task 范围计划 / 分工 / 清单 / 进度（`CURRENT`，公共区） | 做工作记忆 / owner 确认清单 / 验收门时 |
| [PRIVATE_WORKING_MEMORY.md](PRIVATE_WORKING_MEMORY.md) | 中 | **私有工作记忆**：单个 Agent 的抽象结构 / 分支 / 发现 / 问题（`CURRENT`） | 做私有记忆 / 工作结构 / 短期记忆前置时 |
| [PRIVATE_SHORT_TERM_MEMORY.md](PRIVATE_SHORT_TERM_MEMORY.md) | 中 | **私有短期记忆**：跨任务摘要，固定容量 8，超过一半触发 Agent 抽象（`CURRENT`） | 做短期/长期记忆、任务总结时 |
| [PRIVATE_LONG_TERM_MEMORY.md](PRIVATE_LONG_TERM_MEMORY.md) | 中 | **私有长期记忆**：短期记忆的高级抽象 + 权重反馈 + 具体存档（`CURRENT`） | 做长期记忆 / 权重 / 记忆检索时 |
| [TASK_WORKSPACE.md](TASK_WORKSPACE.md) | 长 | **Task Workspace 正式架构定义**（`FUTURE`） | 做 Workspace / Permission / Write Lock 时 |
| [TASK_ORIGIN_LINEAGE.md](TASK_ORIGIN_LINEAGE.md) | 中 | **Task Origin / Creator / Lineage / Funding 逻辑模型**（`FUTURE`） | 做 Child Task / 任务谱系 / 外包时 |
| [RESOURCE_LAYER.md](RESOURCE_LAYER.md) | 中 | **Resource · Controller · Authorization · Delegation · Cascade Revocation**（`FUTURE`） | 做 Workspace 内部资源控制时 |
| [LOCK_MODEL.md](LOCK_MODEL.md) | 中 | **Directory/File Lock · Explicit/Implicit · Effective Lock · Edit Session · Handoff**（`FUTURE`） | 做 Lock / 并行修改 / 交接时 |
| [RECOVERY_MODEL.md](RECOVERY_MODEL.md) | 中 | **异常检测 ≠ 治理决策 · Human Confirmation · 未来 AI Governance**（`FUTURE`） | 做 Agent 异常 / Recovery / 治理时 |
| [COMMUNICATION_MODEL.md](COMMUNICATION_MODEL.md) | 中 | **Communication 是 Agent 基础能力（不绑 Task）· Workspace Event ≠ Agent Message · Runtime Inbox** | 做通信 / Conversation / Inbox 时 |
| [implementation/AGENT_INBOX_V1_DESIGN.md](implementation/AGENT_INBOX_V1_DESIGN.md) | 中 | **Agent Inbox V1 —— Runtime 持有、持久化、checkpoint 消费**（Phase 0–4 `CURRENT`；Phase 5 V1 `CURRENT`，其余 `DESIGNED`） | 做收件箱 / Agent Runtime / Life 层通信时 |
| [implementation/AGENT_WAKEUP_V1_DESIGN.md](implementation/AGENT_WAKEUP_V1_DESIGN.md) | 中 | **Agent Wakeup V1 —— 定时唤醒 / 闹钟 / Activity Record**（Phase W1–W4.1 `CURRENT`；Worker handler 与委托闹钟见 Life Wake V1） | 做定时唤醒 / Life Loop / Agent 自我调度时 |
| [implementation/AGENT_LIFE_WAKE_V1_DESIGN.md](implementation/AGENT_LIFE_WAKE_V1_DESIGN.md) | 中 | **Agent Life Wake V1 —— 消息 / 闹钟唤醒 + Life Turn**（`CURRENT`） | 做 Agent 间消息唤醒 / 委托闹钟 / Life 层回复时 |
| [implementation/WORK_ENGINE_NAMING_REFACTOR.md](implementation/WORK_ENGINE_NAMING_REFACTOR.md) | 中 | **Work 引擎语义改造 —— Solo ≠ 内置引擎 · 任务拓扑 / 执行引擎拆分**（`CURRENT`） | 改 Work 引擎 / UI 引擎标签 / Worker 命名时 |
| [UI_COMMUNICATION_INTEGRATION.md](UI_COMMUNICATION_INTEGRATION.md) | 中 | **UI 通信接入 · Human↔Front · Front↔Worker · Task 生命周期 · Pi inbox/outbox**（Phase 1–4 `CURRENT`） | 做 UI / Front / Worker / Task 通信时 |
| [TOOL_RUNTIME_V1_DESIGN.md](TOOL_RUNTIME_V1_DESIGN.md) | 中 | **受控代码执行 / 测试 · 公共只读工具库 · 独立 run 目录**（`CURRENT`） | 做代码执行 / 测试 / 工具时 |
| [AGENT_SANDBOX_ISOLATION.md](AGENT_SANDBOX_ISOLATION.md) | 中 | **Agent 执行沙箱与隔离（`FUTURE` 待办）** —— 当前无 OS 级隔离的风险、主流 harness 调研、候选方向（容器 / Seatbelt / 审批层） | 做隔离 / 安全 / 容器化评估时 |
| [TRUNCATION_CONTINUATION_IMPROVEMENTS.md](TRUNCATION_CONTINUATION_IMPROVEMENTS.md) | 中 | **截断与续写改进（`FUTURE` 待改进项）** —— 截断分类、预算升级、reasoning-only、Front JSON、DeepSeek prefix completion 与主流 harness 调研 | 做截断续写策略改进时 |
| [OUTPUT_COMMIT.md](OUTPUT_COMMIT.md) | 短 | **已移除（`REMOVED`）**：历史 Output Commit 设计 | 仅查历史时 |
| [PROJECT_WORKDIR.md](PROJECT_WORKDIR.md) | 短 | **工作目录模型（简化版 `CURRENT`）**：默认 workspace/ 或用户选择目录 | 做工作目录 / 目录锁时 |
| [DISCUSSION_MODE.md](DISCUSSION_MODE.md) | 中 | **工作讨论区：生活区 / 工作区 + 懒创建 + 安全 Markdown + @ 唤醒 + Front 权限**（`CURRENT`） | 做讨论区 / 工作讨论 / 唤醒 / 帖子渲染时 |
| [ROLE_LIBRARY.md](ROLE_LIBRARY.md) | 短 | **专家角色资料库：只读资料、按需查阅、来源与维护约定**（`CURRENT`） | 给角色补充资料 / 调整查询方式时 |
| [DEPENDENCIES.md](DEPENDENCIES.md) | 中 | **Task 级依赖安装与资料下载**（`CURRENT` Phase 1，默认 `ask`；pip/npm + asset_fetch + environment_request） | 做依赖安装 / 资料下载 / 审批流程时 |
| [PLATFORM_COMPATIBILITY.md](PLATFORM_COMPATIBILITY.md) | 中 | **平台支持矩阵 · PlatformAdapter 适配指南 · Windows 待办**（POSIX `CURRENT` / Windows `DESIGNED`） | 做 Windows / WSL 移植时 |
| [PROMPT_WRITING_GUIDELINES.md](PROMPT_WRITING_GUIDELINES.md) | 短 | **Prompt 编写约定 · 事实边界优先 · 硬边界 / 软启发 · 变更流程**（`CURRENT`） | 写 / 改任何注入 LLM 的 prompt 时 |
| [PROMPT_SPECIFICATION.md](PROMPT_SPECIFICATION.md) | 中 | **Prompt 编写注意点 · 分层 / 动作参数 / 正向约束 · 避免返工**（`DRAFT`，待确认） | 写 / 改 prompt，或设计新动作说明时 |
| [adr/](adr/README.md) | 中 | **单个决策**的历史与理由 | 想知道「为什么当初这样定」时 |

**三层分工，不要重复**：

```
Constitution   ← 完整 Source of Truth（长）
     ↑
AGENTS.md      ← 导航和入口（短，不复制 Constitution）
     ↑
ADR            ← 单个决策的历史与理由（中）
```

---

## 标注纪律

**每一条关于系统的陈述都必须归入四态之一。**
把未来设计写成「现在已有」是本项目最严重的文档错误。

| 标记 | 含义 |
|---|---|
| **`CURRENT`** | 代码里**已经实现**，有测试 |
| **`DESIGNED`** | 已经设计清楚，**尚未实现** |
| **`FUTURE`** | 方向明确，但还没有设计 |
| **`FORBIDDEN NOW`** | 当前阶段**明确禁止**实现 |

### 本项目的真实例子

✅ 正确：

> `CURRENT` — 任务通过 `TaskWorkspaceRef` 持有一个 `workspace_id`。
> 它只是逻辑引用，没有路径、没有权限、没有 I/O。

❌ 错误：

> 系统已经存在完整的 Workspace Permission。

后半句把 `FUTURE` 写成了 `CURRENT`。
这会直接误导下一个开发者去调用一个不存在的 API。

---

## 当前状态速查

| | |
|---|---|
| **版本** | **`v0.3.2`**（当前状态见 [`../PROJECT_STATUS.md`](../PROJECT_STATUS.md)） |
| **阶段** | Agent Core V1 · Tool Runtime V1 · 统一工作目录 · 统一 Work 执行链路（可选工作讨论）· Builtin Native Tool Calling · 讨论区（生活区 / 工作区）· 学习资产（私有 workspace）· Front 结构化提问窗口 / 任务摘要 · 统一 Agent Inbox · macOS 桌面客户端（推荐入口）已实现 |
| **测试** | 以 `./dev.sh test` 当前输出为准（最近：6177 passed, 2 skipped, 30 deselected；11 项既有配置 / 模型 profile / 未跟踪产物基线失败） |
| **协议** | v1 |
| **Memory 四层** | **Layer 1 `CURRENT`** · **Layer 2 `CURRENT`** · Layer 3/4 `FUTURE`（见 AGENTS.md §4） |
| **Task Workspace** | `TaskWorkspaceRef` 仍是纯引用；**Workspace Core v1 已实现**（资源树 / 锁 / 版本，ADR-0029） |
| **Tool Runtime** | **V1 `CURRENT`**：公共只读工具库 python/pytest/node/playwright；独立 run 目录（ADR-0040） |
| **下一步** | 任务详情页改版 + macOS 桌面客户端打包 + API 流式输出 · 观察实验闭环 · Change Pipeline Patch（见 [`AGENTS.md`](../../AGENTS.md) §2） |

---

## 变更规则

1. **任何架构边界的改动，必须先改 Constitution** —— 不是「先写代码，回头补文档」
2. **每个重要决策写一条 ADR**（[模板](adr/README.md)）
3. **不要把 `DESIGNED` / `FUTURE` 写成 `CURRENT`**
4. **文档与代码矛盾时，先确认真实状态，再决定改哪一边** —— 不允许默默不一致
