# ADR-0071：Front 续写预算与截断显式提示

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：ADR-0070 中「最多续写 3 轮」这一数值约定
- **Superseded by**：无

## Context

真实试验（`job_45384ed0d0`，Front 模型 `glm-5.3-flash`，`max_output_tokens=100`，
经 Provider 结构下限裁剪后实际每次 `max_tokens=256`）：

- 每次调用输出 256 tokens 即 `finish_reason=length`；
- ADR-0070 的最多 3 轮续写只覆盖 4 次调用，约产出 10 章《道德经》；
- 模型回复开头承诺「八十一章全背出来」，实际只有十章；
- 续写预算耗尽后返回的半截内容仍被 prose fallback 当成完整 `direct_reply`
  展示，没有任何截断提示；
- JSON 形式的半截 `direct_reply` 还会因为始终无法闭合而触发第二次完整重试，
  额外消耗了一整轮生成。

## Decision

1. **续写预算从固定 3 轮改为「轮数 + 输出 token 总量」双重约束**：
   - `FRONT_MAX_CONTINUATIONS = 40`；
   - `FRONT_MAX_CONTINUATION_TOKENS = 16384`；
   - 每轮续写都计入输出 token；预算或轮数任一到上限即停止；
   - 空正文响应（推理模型把预算花在 reasoning 上）允许少量连续重试，
     之后停止；模型重复完全相同内容也停止，避免空转。
2. **截断状态显式传递**：
   - `FrontAgentRuntime.last_truncated` 标记最终响应是否仍为
     `finish_reason=length`；
   - `FrontTurn` 增加 `truncated` / `continuations` 字段并进入 `to_dict()`；
   - `WorkJob.front_decision` 记录 `truncated` / `continuations`；
   - 若最终仍截断，Controller 在 Front 回复之后追加系统提示：
     `⚠️ Front 输出达到模型 token 上限：已自动续写 N 次仍未结束，以上内容可能不完整。`

## Consequences

**正面**：

- 在极小 `max_tokens` 下可以继续多次回喂，足以完成万字以内长回复；
- 极高 `max_tokens` 或模型反复截断时仍有 token 总量上限兜底；
- 用户能明确区分「完整回复」和「被截断的回复」，不会被模型开头的承诺误导。

**负面 / 代价**：

- 极端小 `max_tokens` 下可能触发几十次真实 LLM 调用，耗时与 AIC 成本随之增加
  （每次调用仍照常记账）；
- 续写仍受预算上限约束，超长输出最终仍可能截断并附带系统提示。

**因此不能做的事**：

- 不能把 `truncated` 当作解析成功、也不得让截断内容无提示地冒充完整回复；
- 不能取消 token 总量上限而只保留轮数上限。
