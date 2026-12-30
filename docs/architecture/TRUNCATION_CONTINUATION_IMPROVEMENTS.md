# 截断与续写改进（`FUTURE` 待改进项）

> **状态：`FUTURE`** —— 本文记录当前 v0.3.1 之后计划改进的方向与主流 harness 调研，
> 不代表已经实现。已实现的遍历/续写基础见 ADR-0070–ADR-0074。

## 当前已实现（`CURRENT`）

- 检测 `finish_reason = "length"`；正文截断时保留半截 assistant 内容 + continuation nudge 续写；
- 截断响应中的 `tool_calls` 永不执行，要求重新生成完整工具调用；
- 续写预算按 `max_output_tokens × 2`（ADR-0073），并有次数上限（40）、续写成本上限（默认 5.0 AIC）；
- 流检查点持久化到 `task_root/stream_checkpoints`，按 `call_id` 查找，支持网络中断续写与进程重启恢复（ADR-0074）；
- 实时展示窗口滚动尾部（不再因 20k 字符上限停止更新）、轮次完成即时落盘、SSE 轮次修订通知；
- 流式请求增加空闲超时（默认 90 秒），避免上游 SSE 卡死等待完整的 300 秒请求超时。

## 待改进项（`FUTURE`）

### 1. 截断分类处理

目前只按 `finish_reason=length` 统一走续写/重试，后续应按截断形态分类：

| 截断形态 | 建议策略 |
|---|---|
| `text_only`：有正文、无 tool call | 保留半截 assistant 内容 + continuation nudge 续写（当前路径保留） |
| `tool_call`：含不完整 tool call | 不执行；丢弃/重试完整 tool call；必要时要求分块写文件 |
| `reasoning_only`：只有 reasoning、无正文 | 降低或关闭 thinking / 提高预算后重试，不追加空 assistant 消息 |
| `structured_json`（Front / JSON 决策） | 不做简单字符串拼接；丢弃半截 JSON 后以更高预算/更短要求重试，或拆分为独立结构化通道 |

### 2. 输出预算升级与上下文余量

- 计算有效输出预算：

  ```text
  effective_output = min(request max_output_tokens,
                         model/provider output cap,
                         context_window - prompt_tokens - reserved_overhead)
  ```

- 首次截断时先尝试一次有界的预算提升（例如 2×，受模型硬上限与上下文余量约束），
  再进入多轮续写，避免每轮都撞同一个上限。
- 若上下文余量不足，先 compaction（或导出结果后新会话），不要盲目续写。

### 3. DeepSeek 模型特化

- DeepSeek thinking 模式下 `reasoning_content` 与正文共享 `max_tokens`；
  需要识别 `finish_reason=length && content="" && reasoning_content` 的 reasoning-only 截断，
  续写时降级 reasoning effort / 临时关闭 thinking，避免再次烧完预算。
- 可评估启用 DeepSeek Beta **Chat Prefix Completion**（`/beta` + 最后一条 assistant 消息
  `prefix: true`），服务端只返回续写部分；需作为可选 provider 能力，尊重网关兼容性。
- 参考：<https://api-docs.deepseek.com/api/create-chat-completion/> ·
  <https://api-docs.deepseek.com/guides/thinking_mode/>

### 4. Front 结构化输出不裸拼接

- Front 输出 JSON decision 时，半截 JSON + nudge 拼接存在重复/非法 JSON 风险；
  应改为：
  - 结构化决策截断 → 丢弃并重新生成（带预算提升 / 更短输出要求）；或
  - 将长正文回复与结构化 decision 分离（正文文本续写，decision 独立生成）；
  - 或引入严格 tool/JSON schema 通道，截断只重试完整工具调用。

### 5. 主流 Harness 调研记录

- **DeepSeek Harness（DSH）**：`finish_reason: length` 映射为 `max-tokens` 终止原因，保留半截
  assistant 内容，sticky 于 turn；不派发截断步骤里的 tool call；核心不自动续写，UI 给出手动 Continue；
  社区 host 插件 `dsh-max-tokens-continue` / `dsh-continue-on-limit-host` 在 `agent/turn-stopping`
  注入有上限的 user continuation，默认丢弃截断 tool call。
  - <https://github.com/deepseek-ai/deepseek-harness/discussions/11298>
  - <https://github.com/deepseek-ai/deepseek-harness/discussions/10743>
  - <https://github.com/argszero/dsh-max-tokens-continue>
  - <https://github.com/Soulize/dsh-continue-on-limit-host>
- **Claude Code / Anthropic**：默认输出预算（8k）截断时先升级到 64k 重试同一请求；
  仍截断则注入 continuation nudge（最多约 3 次）；不执行截断 tool call；
  Anthropic API 另有 Resumable Messages beta 的 resumption token。
  - <https://code.claude.com/docs/en/errors>
  - <https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons>
- **OpenAI Codex / Hermes 类**：Responses API `response.incomplete` + `reason=max_output_tokens`
  作为独立 incomplete 终止原因，不当作网络重试；保留 partial、不让截断 function call 毒化历史；
  文本续写有次数上限，并可按预算提升策略重试。
  - <https://github.com/openai/codex/issues/38831>
  - <https://github.com/openai/codex/issues/56850>
- **Cline / Roo / OpenHands / Hermes**：文本截断保留 partial + bounded continuation；
  tool call/XML 截断不执行，重试完整调用；部分实现先 compaction 再重试；
  thinking-only 截断关闭 reasoning 后再重试。

### 6. 后续测试与验收标准

- 四类截断分别有单元测试与 mock provider 回放；
- 预算升级不超过模型/上下文硬上限，且不会无限循环；
- 结构化 JSON 截断不产生重复/非法拼接；
- reasoning-only 截断不会空转烧 token；
- 真实 provider 上验证 DeepSeek thinking + tools 场景。
