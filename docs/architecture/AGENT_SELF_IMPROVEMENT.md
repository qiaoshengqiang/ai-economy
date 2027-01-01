# Agent 自我改进与学习资产（私有 workspace V1）

> 状态：`CURRENT`（V1）
>
> 相关：ADR-0075 · [`ARCHITECTURE_CONSTITUTION.md`](ARCHITECTURE_CONSTITUTION.md)

## 1. 是什么

每个 Agent 在自己的私有 workspace 下拥有学习资产目录与 `index.md`：

```text
agents/<agent_id>/workspace/
  README.md                 # 目录用途与记录约定
  index.md                  # Agent 维护：工具/经验索引与使用说明
  knowledge/experiences/
  knowledge/heuristics/
  knowledge/principles/
  workflows/
  tools/scripts/
  tools/utilities/
  experiments/records/
  experiments/evaluations/
  history/
```

它们是 Agent 自己的普通文件，可直接用现有工具读写：Pi 使用原生
`read/write/bash`，Builtin 使用 `private_read/write/list/delete`。
不新增权限、不做 schema 校验、不做写入拦截，也不新增数据库表。

**边界**：学习资产不是 Task 状态权威，不是私有记忆 / Self Model 的替代，
也不是第二套 Experience 数据库。资产的适用范围与正确性由 Agent 自己判断。

## 2. 目录与模板何时建立

- 用户通过设置新增 Agent 时，配置校验并写入成功后立即建立目录与模板；
- `Workspace` 初始化时幂等补齐缺失目录/模板（启动恢复或 `Economy.create_agent`）；
- 只补缺失项，不覆盖已有 `README.md`、`index.md` 或资产文件。

Front 同样使用自己的私有 workspace 和学习资产：Front 每轮决策的首个步骤
会收到学习资产目录与 `index.md` 全文，可以读写其中的经验、工具说明和代码文件，
并通过 `private_write` 更新索引；当前阶段 Front **没有代码执行能力**，
写入的工具属于待验证资产，执行能力留到后续受控 Tool Runtime 方案。

## 3. 任务开始

若运行时挂有 `LearningService`，任务初始提示词附加：

1. 私有 workspace 路径与学习资产目录约定；
2. 事实边界：这些资产属于本 Agent，可读写；不修改系统代码、设置或其他 Agent 目录；
3. `index.md` 的完整内容。

不检索、不筛选、不调用 LLM；Agent 看到索引后自行决定是否读取详情文件。
提示词片段只放在任务初始用户消息，不放入系统提示词。

Pi 在每轮任务的首个 phase 注入一次；Builtin 在 `_initial_prompt` 注入。

## 4. 任务结束反思

仅在任务终态（完成或终态失败）且运行时挂有 `LearningService` 时触发；
等待人类、等待讨论、中断不触发。

- Pi：在任务完成后、同一会话中追加一次反思提示，Agent 用原生工具更新资产；
- Builtin：任务完成后追加一次只包含私有资产工具（以及可选 `run_tool`）的
  reflection tool loop，不提供修改任务工作目录的工具。

反思提示允许“无值得保留内容就不新增”，并提醒：反例先修订适用条件或例外、
工具旧版本保留到 `history/`、同步更新 `index.md`。反思失败不影响任务结果与
任务状态；额外 tokens 计入 `WorkResult.tokens`，并新增 `learning` 调用用途标记。

## 5. 已知限制

- 资产质量靠 README、提示词和 Agent 自觉维护，程序不强制格式或状态流转；
- Pi 通过 LLM Proxy 的反思调用在代理层仍可能按现有方式记录用途；
- Pi 的 bash 不是 OS 级沙箱，既有宿主机权限边界未在本次扩大。


## 实证调查

- 2027-01-01 私有记忆与私有空间积累现状：[`docs/experiments/2027-01-01-agent-private-memory-and-workspace-report.md`](../experiments/2027-01-01-agent-private-memory-and-workspace-report.md)
