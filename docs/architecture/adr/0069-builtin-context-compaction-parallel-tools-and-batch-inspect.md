# ADR-0069：Builtin 上下文压缩、并行 Tool Call 与 Front 批量 Inspect

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：无
- **Superseded by**：无

## Context

1. Builtin 原生 Tool Calling Runtime 的长任务遇到过失控现象：
   - 没有上下文压缩，单次调用 prompt 可增长到 18 万 tokens，成本和延迟持续上升；
   - 工具调用串行执行，同一轮多个独立工具调用无法并行；
   - 配置里的历史 `max_builtin_turns` 不再作为内置引擎的轮次上限，任务只受总超时约束。
2. Front 的 `inspect` 是只读 Task 事实查询，提示词写着「每次输入最多 N 次」，
   但 runtime 要求 `decisions` 长度必须为 1；模型一次批量提交多个 `inspect` 时
   被误报为「inspect 不能和其他最终动作放在同一回合」。

## Decision

### 1. Builtin 上下文压缩

- 新增设置 `builtin_compact_remaining_percent`（默认 `30`，范围 `0–90`，`0` = 关闭）。
- 触发条件：上下文剩余比例低于阈值，即
  `context_tokens >= context_window * (1 - threshold_percent / 100)`。
  例：最大 100、剩余阈值 30% → 已用 70 时触发。
- `context_window` 从 Agent 当前模型配置读取，缺失时回退 `600000`。
- 压缩保留第一条初始任务消息、最近一段完整消息（不拆散
  `assistant(tool_calls)` 与对应 `tool` 结果），中间旧消息由同一 Agent Brain
  用独立摘要提示词生成摘要。
- 摘要失败时降级为截断的旧消息摘要，不中断任务。
- 压缩在 Tool Loop 每次模型调用前检查，发出 `context_compaction` /
  `context_compaction_skipped` 事件。

### 2. Builtin 并行工具调用

- `work/tool_loop.py` 在同一轮 assistant 返回多个 tool calls 时默认并行执行；
- 读 / 独立工具并行；写状态 / 控制类工具（文件写入、草稿、记忆更新、
  `message_send`、`work_complete` 等）按顺序执行，含写工具的批次整体降级为串行；
- 结果回填 `history`、round 日志与事件的顺序保持与 tool_calls 原始顺序一致；
- 保留取消、deadline、`max_tool_calls` 的既有语义。

### 3. Front 批量 `inspect`

- `decisions` 数组允许全部为 `inspect` 的批量提交；
- 仍禁止 `inspect` 和其他最终动作混在同一回合；
- 批量 `inspect` 合并计入 `max_inspect` 总上限；
- 提示词明确说明可一次在 `decisions` 中批量提交多个 `inspect`，合计不超过上限，
  且不能和其他最终动作混合。

## Consequences

**正面**：

- 长任务上下文不会再无界膨胀，接近阈值时自动压缩；
- 独立工具调用可以并行，缩短多工具轮次的墙钟时间；
- Front 可以按提示词语义批量查看多个 Task 事实，不再被 runtime 误判。

**负面 / 代价**：

- 压缩会额外产生一次摘要 LLM 调用（计入 Agent 成本）；
- 写工具批次仍串行，避免同文件 / 同状态并发覆盖；
- 未引入轮数上限；任务仍由模型自然完成、人工取消或总超时兜底；
- 压缩不修改 Task / Workspace / 记忆，只改变本次 Work run 的对话历史。

**因此不能做的事**：

- 不能把 `inspect` 与其他最终动作放在同一回合；
- 不能允许同一批写工具并发覆盖工作目录或任务状态；
- 不能让压缩摘要调用执行工具或修改文件。

## 证据

- `tests/test_context_compaction.py`：阈值、消息组保留、摘要失败降级、摘要提示词
- `tests/test_tool_loop.py`：压缩触发、失败降级、并行执行、并行异常隔离、
  写工具串行降级
- `tests/test_front_agent.py`：批量 `inspect`、上限计数、混合动作拒绝、
  提示词断言
- `tests/test_settings_controller.py` / `tests/test_aieos_ui.py`：设置保存、
  校验与页面字段
