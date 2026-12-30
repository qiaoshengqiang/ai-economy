# ADR-0074：流式输出检查点、断点续写与成本审计

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：ADR-0072 中「流缓冲只在内存、不落库」的阶段性约定
- **Superseded by**：无

## Context

ADR-0070–0073 让 Front 与所有内置 Agent 具备实时流、截断自动续写与
`max_output_tokens × 2` 预算，但存在三个缺口：

1. 实时流只存在 Controller 内存里：网络中断后已生成的部分文本丢失，
   只能从头重试；进程重启后所有流状态消失。
2. 续写没有成本上限，也没有把续写次数、token 预算、成本、停止原因
   持久化，事后无法审计一次生成的完整决策。
3. 流增量与最终 `llm_calls` 记录没有共用 ID；无法把检查点与账本行对上。

## Decision

### 1. 独立的流检查点（不进 Task / Workspace / 数据库表）

新增 `llm/stream_checkpoint.py`：

- `StreamCheckpoint` 保存一次生成过程的状态：
  - 身份：`checkpoint_id` / `stream_id` / `call_id` / `call_ids` /
    `agent_id` / `task_id` / `kind` / `title`；
  - 内容：`reasoning` / `content` / `tool_calls`（完整增量；UI 展示仍受
    20000 字符上限约束）；
  - 续写审计：`continuation` / `continuation_tokens` /
    `continuation_cost_ai` / `total_cost_ai` /
    `max_output_tokens` / `max_continuations` /
    `max_continuation_tokens` / `max_continuation_cost_ai` /
    `finish_reason` / `truncated` / `overrun_reason`；
  - 生命周期：`status`（`active` / `completed` / `interrupted` /
    `resumed` / `failed`）、`resumable`、`error`、时间戳；
  - `prompt` 仅用于生成续写回喂，**不进入** `public_dict()` / API。
- `StreamCheckpointStore` 使用本地 JSON 文件（Controller 目录为
  `task_root / "stream_checkpoints"`，位于运行产物目录内），无目录时退化为进程内 map；
  写文件使用临时文件 + replace；支持按 `checkpoint_id`、`call_id`/`call_ids`
  查找、`delete`、`prune`（仅清理旧的已完成检查点，保留可续写项）。
- 它只是**生成过程**的检查点，不是 Task Core 事实、不是 Agent Memory、
  不是 Workspace 资源；**不新增数据库表**（保持 36 表守卫不变）。

### 2. call_id 贯穿流增量与 llm_calls

- `Brain.generate()` 预分配本次 `call_id`，在把 `on_stream_delta` 转给
  Provider 前补上 `call_id` / `agent_id`；
- `LLMCallRecorder.record()` 接受调用方传入的 `call_id`；
  成功与失败路径写入的 `llm_calls.call_id` 与流增量、检查点一致。
- 检查点累积 `call_ids`（一次生成链可包含初始调用与多次续写调用）。
- `llm_calls` 保持每次调用一行不变；链级审计字段放在检查点中，通过
  `call_id` 关联，不复制第二份调用事实。

### 3. 网络中断续写

- Front：每次增量同步写入检查点（内存即时更新；磁盘按 0.25s / 256 字符
  节流，首批非空增量与结构化事件强制 flush）。首次调用抛异常时，
  `_think_with_retry()` 读取检查点中的半截 `content` / `reasoning`，
  通过 `_resume_from_state()` 把半截内容回喂给模型继续，而不是从头再来；
  续写次数 / token / 成本接着原检查点累计。
- Tool Loop：在模型流回调外再包一层增量捕获。`agent.generate()` 在已产生
  部分增量后抛异常时，按已产生的正文 / 工具调用分别追加续写或重试提示，
  最多重试 `max_interruption_retries`（默认 2）；没有任何增量时仍按原
  行为返回 `stop_reason="error"`。

### 4. 进程重启恢复

- Controller 启动时调用 `mark_stale_interrupted()`：把残留的 `active`
  检查点标为 `interrupted`，有内容/推理/续写痕迹的标记 `resumable=True`。
- 新的 Front Job 提交时，按 `metadata.human_text` 匹配最近的可续写 Front
  检查点；匹配到的检查点被标记 `resumed` 并注入 `FrontAgentRuntime`，
  生成继续从半截内容续写。旧检查点立即消费，不会重复重放。
- 其他 Agent 的检查点可通过 `stream_checkpoint_for_call(call_id)`、
  `stream_checkpoints_snapshot()`、`resumable_stream_checkpoints()` 查询；
  `/api/state` 暴露 `stream_checkpoints` 摘要（默认裁剪 content/reasoning
  并排除 prompt）。

### 5. 成本上限与停止原因审计

- Front 新增 `FRONT_MAX_CONTINUATION_COST_AI = 5.0`：续写累计
  `cost_ai` 达到上限即停止；初始响应/续写调用通过 `last_usage_fn` 读取
  真实 `last_usage`。
- Tool Loop 新增 `max_continuation_cost_ai`（默认 5.0）与
  `DEFAULT_MAX_INTERRUPTION_RETRIES = 2`；成本上限只统计初始响应之后的
  续写调用，与 token 预算口径一致。
- 统一 `overrun_reason`：
  `max_continuations` / `token_budget` / `cost_cap` / `empty_output` /
  `duplicate_output`。
- `ToolLoopResult` 与 Front 事件 / 检查点记录：续写次数、续写 token、
  续写成本、总成本、预算上限、输出上限与停止原因。

## Consequences

**正面**：

- 网络中断不会丢失已生成的正文/推理，续写预算与成本可跨重试累计；
- 进程重启后 Front 可自动从检查点恢复，其他 Agent 至少可查询可恢复状态；
- 一次生成链的审计事实完整（次数 / token / 成本 / 上限 / 原因 / call_id）；
- 不新增表，不影响 Task / Workspace / 经济账本的边界。

**负面 / 代价**：

- 检查点是本地 JSON 文件，磁盘写入有节流，进程被强杀可能丢失最后不到
  0.25s / 256 字符的增量（已保存部分仍可续写）；
- 检查点包含原始输出与 Front prompt，属于本地运行产物，需要按目录
  清洁策略清理（`cleanup_stream_checkpoints()`）；
- 续写成本上限是固定默认值 5.0 AIC，暂未接入按 Agent/模型配置覆盖。

**因此不能做的事**：

- 不能把检查点当作 Task 状态 / Shared Context / 第二套 Domain State；
- 不能把 `prompt` / 凭据写入 `public_dict()` 或 `/api/state`；
- 不能把检查点审计字段复制成 `llm_calls` 的重复事实源。

## 证据

- `tests/test_stream_checkpoints.py`：存储持久化 / 按 call_id 查找 /
  重启标记 / prune / Front 网络中断续写 / 进程重启恢复 / 成本上限 /
  Tool Loop 网络中断续写 / Tool Loop 成本上限 / 检查点 API。
- 既有 `tests/test_front_streaming.py`、`tests/test_agent_streaming.py`、
  `tests/test_tool_loop.py`、`tests/test_builtin_native_runtime.py` 回归通过。
