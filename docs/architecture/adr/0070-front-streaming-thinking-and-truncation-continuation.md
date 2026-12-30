# ADR-0070：Front 流式思考展示与截断续写

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：无
- **Superseded by**：无

## Context

1. Front 调用模型时 `stream: false`，`reasoning_content` / `content` 只在完整响应
   返回后出现；`job.front_thinking` 只有 `{enabled, effort}` 元数据，用户看不到
   模型正在思考的内容。
2. 模型输出撞到 token 上限（`finish_reason=length`）时，半截内容只留在
   `raw_output` / job log 里，Front 解析失败后进入 clarify；已输出的上下文
   没有被回喂给模型继续生成。
3. 流式改造应保持现有执行语义：增量事件只用于展示，不提前执行 Front 动作或
   Tool Call；最终仍返回统一的 `LLMResponse` 与正常记账。

## Decision

### 1. Provider 流式增量（`on_stream_delta`）

- `OpenAICompatibleProvider.generate(..., on_stream_delta=cb)` 在有回调时使用
  SSE 请求（`stream: true`，默认带 `stream_options: {"include_usage": true}`，
  可用 provider 配置 `stream_include_usage` 关闭）；没有回调时保持原有非流式
  请求与测试注入点不变。
- 增量事件只包含三类：`reasoning_delta`、`content_delta`、`tool_call_delta`。
  `reasoning` 与 `content` 始终分开，**不回填、不拼接**。
- 流式 chunk 聚合为与非流式相同形状的响应后交给既有 `parse_response`，
  因此 `LLMResponse`、token 用量、成本记录、finish_reason 语义不变；
  usage 缺失时仍标记 unknown，不估算。
- `MockProvider` 同样支持回调（一次性 `content_delta`），非流式 provider
  忽略回调。

### 2. Front 实时思考展示（仅内存）

- `FrontAgentRuntime` 支持 `stream_callback` 与 `last_response_fn`；
  每轮 think 开始时发 `reset`，截断续写时发 `continuation`。
- `AIEOSController` 维护当前 Front 调用的内存流缓冲
  （`reasoning` / `content` 分开，各自上限 20000 字符；不落库、不进 job log），
  在 `/api/state` 的 `front_stream` 与 `/api/events` 的 `front_stream` 事件中
  暴露（SSE 约 10Hz 检查，有变化才推送）。
- UI 在对话区与输入框之间显示「Front 思考中」面板，分层显示模型推理与生成中
  输出；思考结束后面板消失，最终消息照常进入消息列表。

### 3. 截断自动续写

- 当最近一次响应 `finish_reason == "length"` 且已输出非空内容时，
  `FrontAgentRuntime` 自动发起续写，单次最多 `FRONT_MAX_CONTINUATIONS = 3` 轮。
- 续写通过多轮消息回喂：`user(原始 prompt) → assistant(已输出半截内容) →
  user(续写指令)`；无多轮通道时退回单段 prompt（内嵌半截内容与续写指令）。
- 续写指令原文：
  `你上一轮的输出因 token 上限被截断。请紧接上面的最后一个字符继续输出剩余内容：不要重复已经输出的内容，不要解释，不要添加前言。`
- 拼接时若模型重写完整前缀或重复较长前缀（≥8 字符）则去重；每轮续写都是独立
  LLM 调用，照常计费并记录。
- 内容为空（如只输出 reasoning）不触发续写，沿用原有空输出重试逻辑；
  续写轮数耗尽后返回已累计内容，后续仍走现有解析 / clarify 兜底。

## Consequences

**正面**：

- 用户能在 Front 思考期间看到模型推理与逐步生成内容；
- 截断不再直接丢掉已生成的上下文，Front 有机会在同一回合得到完整 JSON；
- Provider / Brain 的 `on_stream_delta` 为后续 Worker / Life 流式展示留出统一入口；
- 流式不改变业务执行语义、Token 记账与协议。

**负面 / 代价**：

- 流式请求依赖上游 SSE 与 `stream_options`；若上游不支持 include_usage，
  token 会标记为 unknown（不伪造）；
- 续写最多增加 3 次 LLM 调用，产生额外 token / 延迟成本；
- 实时思考缓冲只在内存，不持久化，页面刷新或进程重启后不可恢复；
- SSE 每 0.1 秒检查一次快照，带来轻微轮询开销。

**因此不能做的事**：

- 不能把 `reasoning_delta` 写入 `content` 或当作 Front 最终回答；
- 不能因流式展示在响应完成前执行动作或 Tool Call；
- 不能把实时思考缓冲当作 Task / Workspace / Shared Context 的事实来源。

## 证据

- `tests/test_front_streaming.py`：SSE 聚合（reasoning / content / tool_calls /
  usage）、Mock 回调、截断续写多轮消息、纯文本兜底、续写上限、前缀去重、
  Controller 流缓冲与 UI 接线
- 全量回归：除既有 7 项配置 / 模型 profile 基线失败外全部通过
