# ADR-0075：Agent 学习资产放在私有 workspace，由 Agent 自己维护

- **状态**：Accepted（V1 已实现）
- **Supersedes**：无
- **相关**：`docs/architecture/AGENT_SELF_IMPROVEMENT.md`

## Context

Agent 需要跨任务沉淀经验、启发式规则、流程和工具。一个自然的方案是
建立学习服务专管 schema、检索和写入审批，但 Pi 本身已经能用原生工具
读写私有 workspace，Builtin 也有 `private_*` 工具。再把这些文件变成
只有学习服务能写的受管资源，会重复权限并削弱 Agent 自主性。

## Decision

学习资产就是 Agent 私有 workspace 下的普通目录与文件：

- 新增 Agent 时创建目录、`README.md`、`index.md` 模板，之后幂等补齐；
- 任务开始时把 `index.md` 全文与事实边界放进任务初始提示词；
- Agent 用现有工具直接读、写、维护资产；
- 任务终态触发一次独立反思提示，由 Agent 自己决定是否更新资产。

程序不解析 front matter、不做检索打分、不做状态机校验或写入拦截。

## Consequences

**正面**：
- 最小闭环：目录 → 提示词 → 执行 → 反思 → 下次任务可见；
- Pi 与 Builtin 共用同一目录约定与提示词；
- 不新增数据库表、不新增 Agent 权限。

**负面 / 代价**：
- 资产质量和状态升级依赖 Agent 遵守 README/提示词约定；
- 无法在程序层保证每条反例、验证和旧版本都被记录。

**因此不能做的事**：
- 不把学习资产当作 Task 状态或 Self Model 的权威来源；
- 不声称私有 workspace 是 OS 级沙箱。

## 备选方案

- **强校验学习服务**：规定 schema、状态迁移、检索评分并拒绝不合规写入。
  过于笨重，也与 Pi 已有私有目录访问能力重复，故不采用。
- **把索引注入系统提示词或整库注入**：增加常驻上下文，且索引已经会随
  任务更新；改为任务初始提示词注入 `index.md`。

## 证据

- `tests/test_agent_learning.py`：目录脚手架、创建 Agent 时建目录、
  Builtin / Pi 索引注入与任务后反思写入。
