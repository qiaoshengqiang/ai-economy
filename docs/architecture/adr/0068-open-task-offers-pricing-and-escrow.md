# ADR-0068：开放任务池、Front 定价与任务托管

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-30
- **Supersedes**：无
- **Superseded by**：无

## Context

指定 Agent 的 handoff 可以让 Worker 忙时排队；但没有指定 Agent 时，系统原先
只能自动挑一个空闲 Worker，而且任务没有价格、没有付款，Worker 执行 LLM 的
成本只出不进，经济不闭环。另一方面，不能用“立即唤醒所有 Worker 招投标”的
方式处理不紧急任务——Front 不替 Agent 做选择，也不打扰空闲 Agent。

## Decision

1. **没有 `preferred_agent` 的 handoff 发布为 `OFFERED` 开放任务**，由 Front
   创建（`creator = Front`），不提前选择 Worker。
2. **Front 定价**：`budget` 为任务报酬（AIC，> 0）。人类明确给出预算时必须
   原样使用；否则由 Front 自己定。发布时从 Front 钱包冻结预算（Escrow），
   领取时全额结算给 Worker；未领取被取消或过期则退回 Front。
3. **先到先得**：空闲 Agent 只在 Life 周期唤醒中看到开放任务，自己决定
   `task_claim` 或忽略；不主动发通知、不额外唤醒、不招投标。`task_claim`
   原子完成：校验 IDLE / workdir / OFFERED / 未过期；
   `Task.accept(budget, contractor=Worker)` → `ACCEPTED`；写 `TaskAgreementRecord`；
   释放 Escrow；启动 Work。
4. **过期与取消**：`expires_at` 可选，默认永不过期；到期后台扫描转
   `EXPIRED` 并退款。Front 可取消尚未领取的 `OFFERED` 任务（`CANCELLED`）
   并退回预算；已领取任务走既有 interrupt/cancel。
5. **指定 `preferred_agent`** 的任务保留队列语义：忙时等待，不自动替换。
6. **LLM 成本仍从执行者钱包扣除**：任务收入 - 实际成本形成 Worker 的净收益；
   任务报酬不是成本上限。

## Consequences

**正面**：
- 无指定 Agent 的任务不依赖调度器选人，也没有招投标/周期等待复杂度；
- Agent 在周期唤醒中基于报酬、余额、角色自己判断是否接单；
- 账本可审计：预算冻结、报酬结算、LLM 成本、退款各有一条 Ledger 事实；
- 取消/过期不会重复退款。

**负面 / 代价**：
- 开放任务依赖 Agent 的 Life 周期唤醒，领取可能延迟；
- 任务先到先得，不保证最合适/最便宜的人接到；
- 接单即结算意味着任务失败后不自动追回报酬（首版限制）；
- 开放任务 `creator = Front`、`contractor = Worker`，商业 Solo 的
  VERIFY / COMPLETE 仍按 Solo 例外由承接方完成，不等同于 Front 验收；
- 队列仍在进程内，进程重启丢失等待中的指定 Work。

**因此不能做的事**：
- 不得用系统评分/隐藏规则替 Agent 选择领取者；
- 不得在未冻结 Front 预算时发布开放任务；
- 不得把开放任务重复退款或重复领取；
- 不得把 Escrow 余额做成第二套可写余额字段（Ledger 是唯一事实源）。

## 证据

- `tests/test_open_tasks.py`：托管冻结/释放/退款、先到先得、过期、Front 取消、
  Front 定价、Worker 执行后 Task 完成与余额变化；
- `tests/test_front_batch_dispatch.py`：批量任务不再因 Worker 忙整批失败；
- 账本 `Economy.audit()` 在所有托管操作后保持平衡。
