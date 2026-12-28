# Completion / Acceptance 最小闭环 —— 实现报告

**状态**：已实现，**未 commit**（HEAD 仍是 `b7489a1`，暂存区为空）
**测试**：**4169 passed, 2 skipped, 30 deselected, 0 failed**
**依据**：`TASK_COMPLETION_ACCEPTANCE_AUDIT.md` + `实现Completion:Acceptance 最小闭环.rtf`

---

## A. 修改文件

**修改（9 个）**

| 文件 | 改动 |
|---|---|
| `core/task.py` | `TRANSITIONS[CREATED] += IN_PROGRESS`；新增 `Task.claim_producer()`；`start()` docstring |
| `core/task_execution.py` | 新增 `COMPLETION_PROPOSAL_KEY` / `CriteriaStatus` / `CompletionProposal`（+204 行） |
| `core/task_shared_context.py` | 新增 `ACCEPTANCE_RESPONSIBILITY` 常量 + `assignees_for()` / `acceptors()` / `has_acceptance_responsibility()` / `acceptance_criteria_list()` / `has_definition_of_done()`（+87） |
| `services/task_execution_service.py` | `ExecutionRole.ACCEPTOR`；`REQUIRED_ROLE` 改为角色**集合**；`ALLOWED_STATES[START] += CREATED`；`acceptors_of` / `criteria_of` **注入**；`actor_role` 加 acceptor 且 contractor 优先；`validate_role` 三处新规则；`apply_start` 承接；`apply_submit` 落 Proposal；新增 `definition_of_done` / `latest_completion_proposal` / `validate_completion_proposal` / `completion_blockers`（+393） |
| `services/task_handlers.py` | `SubmitHandler` 校验 + 传递 Proposal（+12） |
| `services/task_message_mapper.py` | `SubmitIntent.proposal`；`parse_submit` 解析并**以消息为权威**覆盖 `task_id` / `proposed_by`（+55） |
| `main.py` | 组合根注入 `_acceptors_of` / `_criteria_of`（+33） |
| `experiments/heterogeneous_production/production.py` | **修 claims_done 聚合**；新增 `_try_complete_task` / `_completion_facts` / `_manuscript_ref` / `_close_stage` / `_ensure_completion_setup` / `_task_message`；常量 `PRODUCER` / `ACCEPTOR` / `DEFINITION_OF_DONE`；PROMPT 新增「完成标准与验收状态」段（+385） |
| `tests/test_task.py` | `IN_PROGRESS` 从「非法跳步」列表移除 + 2 条新正向测试（+36） |

**新增（1 个）**

| 文件 | 内容 |
|---|---|
| `tests/test_task_completion_acceptance.py` | **28 项**测试，覆盖规格 §10 的 23 项 + §11 完整链 + 2 项附加守卫 |

**未新增**：数据库表 0 个、Task 状态 0 个、角色系统 0 个、文件 0 个（除测试）。

**未 commit** —— `git log -1` 仍是 `b7489a1`。

---

## B. Completion Proposal 数据结构

`core/task_execution.py`（**新增一个 frozen dataclass，不新增表**）：

```python
class CriteriaStatus:
    MET = "MET"          # 对照 DoD 全部达标 → outstanding_gaps 必须为空
    PARTIAL = "PARTIAL"
    NOT_MET = "NOT_MET"
    ALL = (MET, PARTIAL, NOT_MET)

@dataclass(frozen=True)
class CompletionProposal:
    proposal_id: str
    task_id: str
    proposed_by: str
    submitted_at: str = ""
    criteria_status: str = CriteriaStatus.PARTIAL
    evidence: Tuple[TaskResultRef, ...] = ()
    outstanding_gaps: Tuple[str, ...] = ()
```

**6 条校验**（全部在 `__post_init__` —— 「让非法状态无法被表达」）：

| # | 校验 | 规格 §3 |
|---|---|---|
| 1 | `proposal_id` 非空 | — |
| 2 | `task_id` 非空 | ② |
| 3 | `proposed_by` 非空 | ① |
| 4 | `criteria_status` ∈ `CriteriaStatus.ALL` | ③ |
| 5 | `evidence` 非空 | ⑤ |
| 6 | 🔴 **`MET` 时 `outstanding_gaps` 必须为空** | ④ |

第 6 条是整个类型存在的**核心**理由：让「Agent 说完成了」和「真的完成了」在**数据层**就能分开。另有规格 §3 的第 ⑥ 条「Proposal 本身不改变 Task 状态」—— 这是**结构性**保证：`CompletionProposal` 是一个纯值对象，没有 store / 状态机 / 网络访问能力。

**「必须是 Task Participant」**（①）在 `TaskExecutionService.validate_completion_proposal()` 里，因为它需要 Task —— 领域值对象不该知道 TaskStore。

### B1. 落地方式（规格 §3「优先挂在 SUBMIT 上」）

```
POST payload.completion_proposal
   ↓ services/task_message_mapper.py::parse_submit
SubmitIntent.proposal                    ← 🔒 task_id / proposed_by 以**消息**为权威
   ↓ SubmitHandler.extra_errors
validate_completion_proposal()           ← DoD 存在 + Participant + task 匹配
   ↓ SubmitHandler.apply
apply_submit(..., proposal=...)
   ↓ 造一个新的 TaskResultRef（immutable 语义）
result.metadata["completion_proposal"] = proposal.to_dict()
   ↓ TaskStore.record_execution
task_executions.result_metadata（TEXT/JSON）   ← **复用既有列，不新增表**
```

读回：`TaskExecutionService.latest_completion_proposal(task_id)` 倒序遍历 `submissions_for()` 解 JSON。

**测试证据**（`test_02`）：提交后 `latest_completion_proposal()` 能读回 `proposed_by` / `criteria_status` / `evidence` 数量。

---

## C. Acceptance Responsibility 如何复用 AssignmentRecord

**没有新增角色系统。** 复用 `AssignmentRecord.responsibility` —— 它本来就是「谁负责什么」，而且已经有 `ASSIGN` 变更类型、对齐规则、修订历史与持久化。

```python
# core/task_shared_context.py
ACCEPTANCE_RESPONSIBILITY = "acceptance"     # 唯一新增的常量

def assignees_for(self, responsibility) -> Tuple[str, ...]   # 只读、去重、排序
def acceptors(self) -> Tuple[str, ...]                       # = assignees_for(ACCEPTANCE_RESPONSIBILITY)
def has_acceptance_responsibility(self) -> bool
```

**为什么是常量而不是枚举/白名单**：`responsibility` 是**开放文本**（研究任务写 "research"、翻译任务写 "translation"）。设白名单会把「Agent 自主决定分工」变成「系统规定有哪些分工」—— 那是把 Agent Strategy 写进系统。所以只给最常用的那一个起名字，让「谁负责验收」可**查询**。

**筛选规则**：`RELEASED` 不算（显式解除责任）；`DONE` / `BLOCKED` 仍算（返工后还要能再验收；卡住不等于不负责）。

**注入而非直读**（AGENTS.md §3：`services/` 不直接依赖 `storage/`）：

```python
# main.py（组合根）
def _acceptors_of(task_id):  rev = contexts.current(task_id); return rev.context.acceptors() if rev else ()
def _criteria_of(task_id):   rev = contexts.current(task_id); return rev.context.acceptance_criteria_list() if rev else ()
task_execution = TaskExecutionService(store=tasks, acceptors_of=..., criteria_of=...)
```

两个回调都 **fail-closed**：读不到 → 返回空 → **挡住结项**，而不是放行。默认 `None` ⇒ 行为与以前完全一致（既有 132 项执行测试不受影响）。

**建立方式（Agent 自主）**：走现有 `ASSIGN` 变更 —— 实验 runner 里就是 `alignment.propose(change_type="ASSIGN", new_value={"agent_id":…, "responsibility": "acceptance"})` + `alignment.accept(...)`。

---

## D. CREATED → IN_PROGRESS 如何实现

**① 状态机加一条边**（`core/task.py`）：

```python
TaskStatus.CREATED: frozenset({
    TaskStatus.OFFERED,
    TaskStatus.IN_PROGRESS,     # ← 新增
    TaskStatus.CANCELLED,
}),
```

理由：Root Task 不是 Commerce。`CREATED → OFFERED → ACCEPTED → IN_PROGRESS` 的前提是「要报价、谈价、成交」；Human Demand → Agent 建 Root Task → 直接进入生产，中间没有这些。要求它先走 OFFERED/ACCEPTED 就是**为了复用交易状态而污染生产生命周期**。

**② 不绕过校验 —— 仍然走执行服务**：

```python
ALLOWED_STATES[ExecutionEvent.START] = (TaskStatus.ACCEPTED, TaskStatus.CREATED)
```

`validate_role` 为 `CREATED` 开工走一条**单独规则** `_validate_start_from_created`：

- 发送者必须是 **Task Participant**（creator / contractor / participants）—— 不能让路过的人认领别人的任务；
- 若已有 contractor，只有他能开工。

**③ 承接方在这一刻确定**（领域方法，不在应用层写字段）：

```python
# core/task.py
def claim_producer(self, agent_id) -> "Task":
    # 只在 CREATED / ACCEPTED 可承接；不能换人；**只设 contractor，不改状态**
```

```python
# services/task_execution_service.py
def apply_start(self, task, incoming):
    if task.status == TaskStatus.CREATED:
        task.claim_producer(incoming.from_agent)     # ← 发送者成为承接方
    return self._apply_transition(..., transition=task.start, ...)
```

**为什么必须有人成为 contractor**：它是后续 SUBMIT 的依据，也是**「生产者不能自验」**的依据。

**演示证据**：
```
② START（走协议）  status=CREATED → IN_PROGRESS  contractor=novel_author
```

**顺带更新了 1 个既有测试**：`tests/test_task.py::TestIllegalTransitions` 原本把 `IN_PROGRESS` 列为「CREATED 不能跳到的状态」—— 那正是本规格要求改变的规则。我把它从列表移除，并**补了 2 条正向测试**（`test_created_can_start_directly` / `test_created_cannot_reach_submitted_directly`）钉住新语义，**没有弱化**任何断言。

---

## E. claims_done 为什么之前不可达，现在如何修复

### E1. 根因（静态证据）

```python
# production.py:820（旧行号 510）
turn["claims_done"] = True          # ← 每轮都写

# production.py:671
s_log = {..., "agents_claim_done": False}    # ← 初始化

# production.py:260（旧行号 235）
if s_log.get("agents_claim_done") and chars_now >= 9000:    # ← 读
    exit_reason = "COMPLETED"
```

🔴 **全仓 `grep agents_claim_done` 只有「初始化」与「读取」两处 —— 中间没有任何写入点。**

所以 `s_log["agents_claim_done"]` **恒为 `False`** ⇒ COMPLETED 分支**不可达** ⇒ 会话永远靠 `TOTAL_WALL_LIMIT_REACHED` 退出。

**第二个问题**：`turn["claims_done"]` 的判据本身也错 ——

```python
if "完成" in intent["assessment"] and "未" not in intent["assessment"]:
```

纯字符串启发式。说「定稿」「收工」「已交付」会漏；句子里没有「未」就算完成，会误。

### E2. 修复（**不是把一个布尔值改成 True**）

规格 §6 明确要求「不要只修一个布尔值」。现在分三层：

**第一层：session 级聚合（补上缺失的写入点）**

```python
# _run_session 收尾
claims = [t for t in s_log["turns"] if t.get("claims_done")]
s_log["agents_claim_done"] = bool(claims)
s_log["claiming_agents"] = sorted({t["agent_id"] for t in claims})
s_log["claiming_turns"] = len(claims)
```

🔒 聚出来的只是「有 Agent **自称**完成」这一个**事实**，不是完成本身。

**第二层：真正的完成判定是六条，不是一个布尔**

```python
# main() 外层循环
outcome = _try_complete_task(rt, gw, log, s_log)
if outcome == "COMPLETED":
    exit_reason = "COMPLETED"
    break
```

`_try_complete_task()` 依次要求：

| 规格 §6 | 检查点 |
|---|---|
| ① Task 存在合法 Definition of Done | `task_execution.definition_of_done(task)` |
| ② Agent 提交 Completion Proposal | `latest_completion_proposal(task)` + SUBMIT 事件成功 |
| ③ Acceptance Responsibility 存在 | `acceptors_of(task)`，且 **PRODUCER ∉ acceptors** |
| ④ Acceptance 通过 | `VERIFY(passed=True)` 被接受 → status 到 VERIFIED |
| ⑤ Deliverable / evidence 满足现有验证 | `validate_result()` + `validate_completion_proposal()` |
| ⑥ Task 状态最终进入 COMPLETED | `COMPLETE` 被接受，**再读回 `task.status`** |

**第三层：证据是读回来的，不是假设的**

```python
task = rt.tasks.get(TASK_ID)                  # 从库里重读
if task.status == TaskStatus.COMPLETED:
    _close_stage(rt, log)
    return "COMPLETED"
```

**回归测试**（`TestCompletionBugRegression` 4 项）：

- ⑭ `turn["claims_done"]` 仍被赋值；
- ⑮ **聚合真的有写入点**（断言 `s_log["agents_claim_done"] = bool(claims)` 存在）；
- ⑯ Completion 分支**可达**（真的走到 `"COMPLETED"`）；
- ⑰ 旧的「布尔 + 字数」判据在**可执行代码**里已不存在，且 `_try_complete_task` 被调用。
  ⚠️ 这条测试第一版**假红**了 —— 我的注释里引用了那行旧代码，纯文本匹配把自己绊倒（AGENTS.md §12 的「子串匹配误报」）。改成只扫非注释行。

---

## F. Completion 完整调用链

全部走**既有**协议，没有一条捷径：

```
Agent 认知（prompt 里的「完成标准与验收状态」段）
      │  来源：Shared Context.acceptance_criteria + assignments + Task Core.status
      ↓
turn["claims_done"] = True
      ↓  _run_session 聚合
s_log["agents_claim_done"] = True
      ↓  _try_complete_task（外层 session 循环）
─── 前置 ①：Definition of Done ────────────── SharedContext.acceptance_criteria
─── 前置 ②：Acceptance Responsibility ──────── SharedContext.assignments
─── 前置 ③：PRODUCER ∉ acceptors ─────────────「生产者不能自验」的提前检查
      ↓
PRODUCER 发 SUBMIT（payload 带 completion_proposal）
      ↓  TaskService.handle_message
      ↓  SubmitHandler.parse → parse_submit（task_id/proposed_by 以消息为权威）
      ↓  validate_role（必须是 CONTRACTOR）
      ↓  validate_result（必须带 result_ref）
      ↓  validate_completion_proposal（Producer 是 Participant + DoD 存在）
      ↓  apply_submit → result.metadata["completion_proposal"] 落库
      ↓  Task Core: IN_PROGRESS → SUBMITTED
ACCEPTOR 发 VERIFY(passed=True)
      ↓  validate_role（INITIATOR 或 ACCEPTOR，**且不能是 CONTRACTOR**）
      ↓  Task Core: SUBMITTED → VERIFIED
ACCEPTOR 发 COMPLETE
      ↓  validate_role + validate_state
      ↓  Task Core: VERIFIED → COMPLETED
      ↓
读回 task.status == COMPLETED  ← 证据
      ↓
_close_stage()  → Stage COMPLETED
      ↓
exit_reason = "COMPLETED"  → Runner 正常退出
```

**实测（SQLite 硬证据）**：

```
② START      status=CREATED → IN_PROGRESS  contractor=novel_author
③ SUBMIT     ok=True  status=SUBMITTED   （Proposal 读回: MET, evidence=1 条）
⑤ VERIFY     ok=True  status=VERIFIED
⑥ COMPLETE   ok=True  status=COMPLETED
⑦ tasks.status = COMPLETED
   task_executions 事件序 = ['START', 'SUBMIT', 'VERIFY', 'COMPLETE']
⑧ _try_complete_task → 'COMPLETED'
```

---

## G. Producer 自验如何被阻止

**三道，而且顺序是关键**：

**① `REQUIRED_ROLE` 里没有 CONTRACTOR**

```python
REQUIRED_ROLE = {
    START:    (CONTRACTOR,),
    SUBMIT:   (CONTRACTOR,),
    VERIFY:   (INITIATOR, ACCEPTOR),     # ← 不含 CONTRACTOR
    COMPLETE: (INITIATOR, ACCEPTOR),
}
```

**② `actor_role` 里 contractor **优先于** acceptor**

```python
if task.contractor and actor == task.contractor:
    return ExecutionRole.CONTRACTOR          # ← 先匹配
if actor in self.acceptors_of(task):
    return ExecutionRole.ACCEPTOR
```

🔴 顺序就是规则：一个 Agent 完全可以**同时**是承包商和「自己给自己派的验收责任人」。若 acceptor 先匹配，他就会以 ACCEPTOR 身份通过 VERIFY —— 那就是自验。让 contractor 先匹配，等于让「生产者不能自验」**优先于任何分配记录**（规格 §4 的最后一条要求）。

**③ 一条独立的显式拦截**（优先于集合判断）

```python
if actual == ExecutionRole.CONTRACTOR and event_type in (VERIFY, COMPLETE):
    return [ ... 明确告诉他：就算你给自己派了验收责任，这条规则依然成立 ... ]
```

单独写出来而不是只靠「集合里没有 CONTRACTOR」，是因为必须给出一条**说得清**的错误 —— 否则调用方会以为是自己少了某个 assignment。

**实测**（生产者给自己派了验收责任之后仍然被拒）：

```
④ 生产者试图自验 → ok=False
   "VERIFY 不能由承接方 novel_author 发送。
    干活的不能既当运动员又当裁判 —— 生产者不能验收自己的成果。
    VERIFY 必须由**发起方**或**验收责任人**发送。
    ⚠️ 就算 novel_author 在 Shared Context 里被指派了验收责任，
       这条规则依然成立（生产者身份优先）。"
```

另外 `_try_complete_task` 还提前检查 `PRODUCER in acceptors → "producer-cannot-be-acceptor"`，让 runner 层面也说清原因。

测试：`test_04`（有 assignment 时）、`test_19`（无 assignment 时）。

---

## H. Acceptance FAIL → Rework 如何实现

**完全复用既有语义，一行新代码都没写**：

```python
# core/task.py::verify
def verify(self, passed: bool = True) -> "Task":
    if passed:
        return self.transition_to(TaskStatus.VERIFIED)
    return self.transition_to(TaskStatus.IN_PROGRESS)   # ← 返工，不是判死
```

```python
# TASK EXECUTION SERVICE::apply_verify
action=HandlerAction.VERIFIED if verification.passed else HandlerAction.REWORK
```

`TaskVerification` 的既有约束也继续生效：`passed` 必须是真 bool；`passed=False` 时 `feedback` **必填**（只说「不通过」等于让承接方盲改）。

**为什么失败不是判死**：交付不合格通常可以修。直接判 FAILED 会让一次小错误毁掉整个合同 —— 而合同可能已经签了。

**返工 → 再提交 → 再验收 → COMPLETED** 全链测试：`test_08`–`test_13`，实测：
- `IN_PROGRESS`（不是终态）；
- `latest_verification()` 能查到 `passed=False` + `feedback="结尾太仓促"`（**落库**，不只存消息）；
- `attempt_count() == 2`（轮次是**数出来的**，不是字段）；
- 第二次 `VERIFY(passed=True)` → `VERIFIED` → `COMPLETE` → `COMPLETED`。

返工**只写一条 `VERIFY` 事件（passed=0）**，`task_executions.event_type` 仍然只有 START/SUBMIT/VERIFY/COMPLETE 四种 —— 没有新增事件类型。

---

## I. Production Runner 正常退出证据

**① `_try_complete_task()` 返回 `'COMPLETED'`**，外层循环把它映射成 `exit_reason = "COMPLETED"` 并 `break` —— **不再依赖 `TOTAL_WALL_LIMIT_REACHED`**：

```python
outcome = _try_complete_task(rt, gw, log, s_log)
if outcome == "COMPLETED":
    exit_reason = "COMPLETED"
    break
```

**② Hard Limit / Wall Limit 全部保留**（规格 §8 要求）：`TOTAL_WALL_LIMIT`（7200s）、`SESSION_LIMIT`（1800s）、`MAX_ROUNDS_PER_SESSION`（60）、`NO_PRODUCTIVE_PROGRESS` 判据都原样还在 —— 它们现在是**安全边界**，不再是完成机制。

**③ Stage 正确结束**（以前永远停在 ACTIVE，没人调 `complete()`）：新增 `_close_stage()`，任务 COMPLETED 时调 `StageStore.complete(stage_id)`，并把 `stage_completed` 写进 log。

**④ Runner 不直接改 Task 状态**（规格 §10 第 22 项）—— AST 守卫 `test_22` 扫 `production.py`：
- 不许对 `status` / `_status` 赋值；
- 不许直接调 `task.transition_to() / claim_producer() / submit() / verify() / complete()`。

**⑤ 真实时间的 `main()` 全跑（120 分钟）没有执行** —— 我**没有**启动实验（规格 §12 明确禁止），所以「整个 `main()` 因 COMPLETED 退出」这一条是**单元级**证据（`_try_complete_task → "COMPLETED"` + Task 真的 COMPLETED + exit_reason 分支绑定），**不是**一次 120 分钟实跑的观测。这一点必须说清楚。

---

## J. 完整测试结果

```
$ ./dev.sh test
4169 passed, 2 skipped, 30 deselected, 8 warnings in 107.55s (0:01:47)
```

| 指标 | 值 |
|---|---|
| **passed** | **4169** |
| **failed** | **0** |
| skipped | 2（既有，未新增） |
| deselected | 30（`-m "not real_api"`，既有） |
| 上一轮基线 | 4140 |
| 净增 | **+29**（新文件 28 + `test_task.py` 净 +1） |

**无 skip / 无 xfail / 无删除旧测试 / 未弱化断言。**

新增测试 `tests/test_task_completion_acceptance.py`（**28 项**）覆盖规格 §10 的 23 项：

| 规格项 | 测试 |
|---|---|
| 1–7 Positive | `test_01`–`test_07` |
| 8–13 Rework | `test_08`–`test_13` |
| 14–17 bug 回归 | `test_14`–`test_17` |
| 18–23 Negative/守卫 | `test_18`–`test_23` |
| 附加 | `test_20b`（缺 Proposal）/ `test_21b`（跳步 VERIFY）/ `test_24`（无新状态）/ `test_25`（无新表） |
| §11 完整链 | `TestFullRealBehaviourChain::test_full_chain_proposal_submit_verify_complete` |

**唯一改动的既有测试**：`tests/test_task.py::TestIllegalTransitions` —— `IN_PROGRESS` 从「非法跳步」列表移除（那正是规格 §5 要求改变的规则），并**补 2 条正向测试**。这是**规则变更**，不是「让错误路径通过」。

---

## K. 是否还有已知问题

有 6 条，都不阻塞：

**1. 🔴 `main()` 的 120 分钟真实退出未被观测。** 规格 §12 禁止启动实验，所以「Runner 因 COMPLETED 正常退出」只有单元级证据。要拿到端到端证据需要真跑一次（而且需要真实 LLM）。

**2. `CognitiveContext` 结构化字段没有承载完成事实。** 规格 §9 的五行我渲染进了**实验 runner 的 prompt**（那确实是该实验里 Agent 的认知输入），但没有加进 `cognition/context.py` 的 `CognitiveContext` / `CognitiveContextBuilder`。原因：`build()` 的签名里 `task` 是**字符串**、`stage` 根本没有，`main.py` 也没注入 task/context 取值器 —— 真实生产路径下 `task` / `stage` **恒为 None**。改它属于「重新设计 cognition 取值链」，会超出本轮范围。**这是一个真实的缺口**：`_completion_facts()` 现在只有实验 runner 在用。

**3. `creator="human_demand"` 与 ADR-0024 冲突**（「Human ≠ Task Creator，Creator 始终是 Agent」）。这是**既有**问题（审计已记为 G 项），本轮没碰。它的直接后果：`INITIATOR` 角色对这个任务**永远匹配不到任何真实 Agent** —— 所以这条链**必须**靠 Acceptance Responsibility 才能走通。这恰好验证了 §4「Acceptance Responsibility 必须明确存在，但不固定角色」的必要性。

**4. `CompletionProposal` 没有一等列。** 它存在 `task_executions.result_metadata`（JSON）里。按 `criteria_status` 全局查询（「列出所有声称 MET 的任务」）需要解 JSON。当前没有这种需求，所以没加列（加列要动 `COLUMN_MIGRATIONS`）。如果以后要做统计，应该提列。

**5. `_manuscript_ref()` 用文件名包含 `"manuscript"` 来定位手稿 artifact。** 这是一个**实验级的启发式**（不是领域规则），因为 runner 需要给 Proposal 一个 `TaskResultRef`。它不检查内容 —— `result_ref` 的语义本来就只是「逻辑名字」，没有 resolver。

**6. 验收强度仍然是「人工」的**（`passed` 由 ACCEPTOR 显式给出），没有自动跑测试/判定。这是既定设计（`TaskVerification` 的 docstring 明确写了），不是本轮遗留。

**另外两条与配置无关的提醒**：`experiments/` 下仍有 2 个被修改的实验 DB 与大量未跟踪产物（来自更早的 run 2 实验），本轮**没有**碰它们；按你的要求本轮**没有 commit**。
