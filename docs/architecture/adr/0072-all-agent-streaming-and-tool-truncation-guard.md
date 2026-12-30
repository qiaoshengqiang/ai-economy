# ADR-0072：所有 Agent 的流式输出与工具截断保护

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：无
- **Superseded by**：无

## Context

ADR-0070 / 0071 只覆盖了 Front 的流式展示与续写。实际使用中，
Worker（Builtin / Pi）、Life 唤醒、讨论回复同样需要实时看到思考、
输出和工具调用生成情况；同时 Tool Loop 收到 `finish_reason=length`
时若带着半截 `tool_calls`，直接执行会产生参数不完整或危险的调用。

## Decision

### 1. 统一 Agent 流事件协议

所有内置入口统一接受 `stream_callback` / `on_stream_delta`，事件类型：

- `reset`：新一轮模型调用开始，清空当前轮的思考 / 输出 / 工具缓冲；
- `reasoning_delta` / `content_delta`：模型推理与正文增量；
- `tool_call_delta`：工具调用参数生成增量（index / id / name / arguments）；
- `tool_start` / `tool_done`：工具执行状态；
- `status`：`thinking` / `continuing` / `tool`；
- `stream_end`：本次运行结束，移除该实时流。

接入范围：

- `work/tool_loop.py` + `BuiltinNativeRuntime`（Worker）；
- `LifeTurnRuntime` + `LifeWakeService`（Life / 讨论唤醒）；
- `DiscussionTurnRuntime`（讨论回合）；
- `PiWorkRuntime` + `AIEOSLLMProxy`（从 Pi 的上游 SSE 解析增量，
  并映射 Pi 的 `tool_execution_start/end`）；
- Front 保持原有 `front_stream` 通道。

### 2. Controller 实时流注册表

- `_agent_streams` 按 `stream_id` 维护内存流缓冲：
  - Work：`task:<task_id>`
  - Life / 讨论唤醒：`life:<agent_id>`
- 每个流保存 `agent_id / agent_name / task_id / kind / title / status /
  seq / reasoning / content / tool_calls`，文本上限 20000 字符、
  工具参数上限 4000 字符；不落库。
- `/api/state` 暴露 `agent_streams`；`/api/events` 增加 `agent_streams`
  事件（约 10Hz，有变化才推送）；`/api/task/<id>` 附带该任务的
  `streams`。
- UI：
  - 首页输入框上方显示当前所有 Agent 的实时流卡片；
  - Task 详情页顶部显示「实时输出」卡片（思考 / 输出 / 工具调用）；
  - SSE / Desktop 事件直接增量更新，不触发整页重绘。

### 3. Tool Loop 截断保护与续写

- `finish_reason=length` 的响应：
  - **绝不执行**其中的 `tool_calls`；只保留已产生的正文，追加
    user 提示词：
    `上一次响应因 token 上限被截断，工具调用参数不完整，未执行。请重新输出完整的工具调用，或直接给出最终回答。`
  - 无工具调用的正文被截断时，回喂半截 assistant 文本并追加：
    `你上一轮的输出因 token 上限被截断。请紧接上面的最后一个字符继续输出剩余内容：不要重复已经输出的内容，不要解释，不要添加前言。`
  - 正文为空时追加：
    `上一次没有输出任何内容。请直接输出下一步：调用工具，或给出最终回答。`
- 续写 / 重试预算：最多 40 次截断响应、累计输出 token 上限 16384；
  耗尽后停止并返回 `stop_reason=truncated`，不把半截结果当正常完成。
- 每次截断在 `ToolLoopResult.events` 记录 `truncated` 事件。

## Consequences

**正面**：

- 所有内置 Agent 的思考、正文、工具参数生成与执行状态可实时查看；
- Pi 复用现有 LLM Proxy 的 SSE 数据即可获得流式展示，不改 Pi 协议；
- 截断的工具调用不会再被执行，长文本可自动续写并合并；
- 流式展示仍然只读，不改变 Tool / Task / 账本语义。

**负面 / 代价**：

- 所有流缓冲只在内存，刷新或重启后不保留；
- SSE 推送约 10Hz 检查，UI 需处理高频刷新但不触发整页重载；
- 截断续写会增加真实 LLM 调用与成本（仍受预算约束）。

**因此不能做的事**：

- 不能执行被截断响应里的 `tool_calls`；
- 不能把 `reasoning_delta` 混入 `content_delta` 或作为最终结果；
- 不能把实时流作为 Task / Workspace 的事实来源。

## 证据

- `tests/test_agent_streaming.py`：Tool Loop 流事件、截断工具不执行与重试、
  正文续写合并、Life 回调、Proxy 增量、Controller 流注册表与 UI 接线
- `tests/test_builtin_native_runtime.py`：Builtin Runtime 透传回调与
  `stream_end`
- `tests/test_tool_loop.py` / `tests/test_life_turn.py` /
  `tests/test_pi_work_runtime.py` / `tests/test_aieos_ui.py` 回归通过
