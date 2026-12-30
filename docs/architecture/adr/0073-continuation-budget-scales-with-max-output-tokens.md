# ADR-0073：续写预算改为按 `max_output_tokens × 2` 计算

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：ADR-0071 / ADR-0072 中「续写累计输出 token 固定 16384」的数值约定
- **Superseded by**：无

## Context

- 单次模型调用上限由模型 profile 的 `max_output_tokens` 决定（例如 65536）。
- 原先续写预算固定为 16384，小于一次正常模型响应的输出上限：
  - Front：初始响应不计入，但第一轮续写输出后通常立刻超过 16384，实际只能续写 1 轮；
  - Tool Loop：初始响应也被计入预算，初始 `output_tokens=65536` 时直接判定耗尽，一次续写都不会发生。
- 固定值既不随模型配置缩放，也造成 Front 与 Tool Loop 的语义不一致。

## Decision

1. **续写预算 = 有效单次输出上限 × 2**：
   - `max_output_tokens` 取当前 Agent 的模型 profile 值；
   - 低于 Provider 结构下限 `256` 时按实际有效的 `256` 计算；
   - 模型配置未知时保留 `16384` 作为兜底。
   - 预算只统计**初始截断响应之后**的续写响应输出 token；
     初始响应永远不占用续写预算。
2. **Front**：`AIEOSController._front_runtime()` 按 Front Agent 的
   模型配置计算 `max_continuation_tokens` 并传入 `FrontAgentRuntime`。
3. **Tool Loop / Builtin**：`BuiltinNativeRuntime` 读取执行 Agent 的
   `max_output_tokens` 传给 `run_tool_loop`；Tool Loop 在每次新的
   （未被截断的）响应后重置当前续写链的累计 token，但保留全局的
   `max_truncation_retries = 40` 兜底。
4. 保留最多 40 次截断重试 / 续写轮数的全局上限。

## Consequences

**正面**：

- `max_output_tokens=65536` 时允许额外 `131072`（约 2 次完整响应）续写；
- `max_output_tokens=512` 时允许额外 `1024` 输出 token（约 2 次完整续写）；
- Front 与 Tool Loop 口径一致，且初始截断响应不会吞掉续写机会。

**负面 / 代价**：

- 高 `max_output_tokens` 配置下，极端长输出可能额外消耗大量 token
  （仍受 40 次重试上限与调用方超时约束）；
- 预算按模型上限放大，不再是一个固定的小额安全值。

**因此不能做的事**：

- 不能把初始被截断响应计入续写预算；
- 不能恢复成与 `max_output_tokens` 无关的固定小预算。
