# Task Completion / Acceptance —— AUDIT + DESIGN

**状态**：`AUDIT + DESIGN ONLY` · 未改任何代码 · 未跑真实 LLM · 未启动实验 · 未 commit
**方法**：3 个只读子代理分头审计（Task / Stage+Session / Demand+Shared Context）+ 本人逐条 `file:line` 复核

---

## 0. 一句话结论

> 你要的 **Definition of Done / Completion Proposal / Acceptance Responsibility / 状态转移**
> **大约 85% 已经在代码里了** —— `Task` 状态机 + `TaskExecutionService` + `TaskSharedContext`
> 三件套构成了一套**完整、有守卫、可返工**的验收协议，只是**从未被生产 runner 使用过**。
>
> 真正缺的只有 **1 个数据类 + 1 个常量 + 3 处接线**。**不要新建状态、不要新建状态机、不要新建表。**

---

## A. 当前架构中已有的 Completion / Acceptance 机制

### A1. Task 生命周期 —— **完整的状态机（这是唯一的权威）**

`core/task.py:93-106` 的 12 个状态，`core/task.py:162-218` 的 `TRANSITIONS` 表：

```
CREATED → OFFERED → NEGOTIATING → ACCEPTED → IN_PROGRESS → SUBMITTED → VERIFIED → COMPLETED
                                                ↑__________________________|
                                                      verify(passed=False) 打回
异常终态：REJECTED · CANCELLED · EXPIRED · FAILED
```

| 方法 | 转移 | 证据 |
|---|---|---|
| `accept(price, contractor)` | → ACCEPTED（**同时记录成交价与承接方**） | `core/task.py:699` |
| `start()` | ACCEPTED → IN_PROGRESS | `core/task.py:748` |
| **`submit()`** | IN_PROGRESS → **SUBMITTED** | `core/task.py:752` |
| **`verify(passed=True)`** | SUBMITTED → **VERIFIED** | `core/task.py:756-764` |
| **`verify(passed=False)`** | SUBMITTED → **IN_PROGRESS（返工）** | `core/task.py:765` |
| **`complete()`** | VERIFIED → **COMPLETED** | `core/task.py:767` |
| `fail(reason)` | ACCEPTED/IN_PROGRESS/SUBMITTED/VERIFIED → FAILED | `core/task.py:780` |

守卫齐全：终态不可逆（`core/task.py:661`）、非法规避转移抛 `InvalidTaskTransition`（`:656-672`）、
乐观锁 `version`（`:497-511`）、`verify(False)` 的注释明确写了「**这比直接把任务判死更符合实际**」（`:760-761`）。

### A2. 执行协议与角色边界 —— **`TaskExecutionService`**

`services/task_execution_service.py`：

| 机制 | 内容 | 证据 |
|---|---|---|
| `ExecutionRole` | `CONTRACTOR` / `INITIATOR` 两个角色 | `:104-119` |
| **`REQUIRED_ROLE`** | START/SUBMIT→承接方；**VERIFY/COMPLETE→发起方** | `:123-131` |
| **为什么** | 注释原文：「**承接方不能自己宣布「我验收自己通过」—— 那会直接破坏角色边界：干活的既当运动员又当裁判**」 | `:126-128` |
| `ALLOWED_STATES` | VERIFY 只能在 SUBMITTED；COMPLETE 只能在 VERIFIED | `:134-139` |
| `EXPECTED_STATE` | ⚠️ **死常量 —— 定义了但全项目零引用**（`grep` 只有 `:142` 定义处）。它的 docstring 自称「用于校验 Task Core 真的照做了」，但**没有任何代码使用它** | `:141-147` |
| `actor_role()` | **只从任务字段推导角色**（contractor/creator），无任何硬编码 Agent 名，有守卫 | `:172-188` |
| `validate_state()` | 状态必须 ∈ ALLOWED_STATES，且**不重新实现状态机**（注释明说与 TRANSITIONS 有漂移守卫） | `:239-272` |
| `validate_role()` | 角色不足时给出**能读懂**的报错 | `:190-237` |
| **`validate_result()`** | SUBMIT **必须**带 `result_ref` —— 「只发『我做好了』是不够的」 | `:274-291` |
| **`validate_verification()`** | VERIFY 必须带**布尔** `passed`；**不通过必须带 feedback** —— 「只说『不通过』等于让它盲改」 | `:293-319` |
| `apply_submit/verify/complete` | 三个落地方法 | `:369 / :397 / :437` |
| 幂等 | `already_recorded()`，主键 = `message_id`（DB 层还有 `ON CONFLICT DO NOTHING` 兜底） | `:342-352` |

#### 🔴 一条必须知道的边界：**角色校验只在应用服务层，领域方法不带 actor**

- `Task.submit()` / `verify()` / `complete()` **没有 actor / player 参数**（`core/task.py:752-769`）。
- `apply_submit` / `apply_verify` / `apply_complete` **也没有 actor 参数**（`:369-457`）。
- 「谁有权」**只在 handler 调用 `validate()` 时成立**（`services/task_handlers.py:533-538`）；
  直接调 `apply_*` **不会做角色检查**（既有测试就是这么直接调的：`tests/test_task_execution.py:371-383`）。
- 全项目**没有 `player` 概念**。

> **对设计的影响（E3）**：如果 runner 直接调 `Task` 领域方法而不经过校验器，
> 那么「承接方不能自验」这条边界**在结构上不会被强制**。
> ⇒ **E3 必须让 runner 复用 `validate_state()` + `validate_role()`**，不能只调领域方法。

### A3. 验收结论与成果引用 —— 已经是**类型化 + 有校验**的

`core/task_execution.py`：

| 类型 | 字段 | 关键校验 |
|---|---|---|
| **`TaskVerification`** (`:219`) | `passed: bool`, `feedback: str` | `passed` 必须**真的是 bool**（拒 1/0，`:246-251`）；**`passed=False` 必须有 feedback**（`:258-263`） |
| **`TaskResultRef`** (`:160`) | `result_type`, `result_ref`, `summary`, `metadata` | 显式声明 **不是路径 / 不是 URL / 不是权限**（`:201-208`） |
| **`TaskExecutionRecord`** (`:289`) | append-only，**主键=message_id** | 有 **`REWORK`** action；返工历史**不丢**（`:297-309`） |

`apply_verify` 的 `extra_details` 已经写了 `outcome: "verified"|"rework"` 与 `rework: bool`（`:429-434`）。

### A4. Shared Context —— **"由 Agent 在协作过程中自主确定"的现成载体**

`core/task_shared_context.py::TaskSharedContext`（`:702-728`）：

```python
objective: str                                    # ← Goal
constraints: Tuple[str, ...]                      # ← Constraints
acceptance_criteria: Tuple[str, ...]              # ← ★ 已经是结构化字段
decisions / assumptions / open_questions          # ← 共同确认 / 假设 / 未决
assignments: Tuple[AssignmentRecord, ...]         # ← ★ 谁负责什么
facts: Tuple[SharedFact, ...]
terminology: Mapping[str, str] / artifact_refs
```

**`AssignmentRecord`（`:562-583`）**：

| 字段 | 语义 |
|---|---|
| `agent_id` | 谁 |
| **`responsibility: str`** | **负责什么（自由文本）** ← ★ 验收责任放这里 |
| `status` | `ACTIVE` / `DONE` / `RELEASED` / `BLOCKED`（`:296-308`） |
| `assigned_by` / `assigned_at` | **谁指派的**（可追责） |
| `revision` / `notes` | 版本锚点 / 备注 |

**变更类型（`ContextChangeType`，`:202-256`）—— 关键：对齐强度已经分好了**

```python
SET_OBJECTIVE / ADD_CONSTRAINT / ADD_ACCEPTANCE_CRITERION   # 标量类
DECIDE                                                      # ★ 需他人确认
ASSUME / QUESTION / ASSIGN / FACT                           # 声明类（可自批）
RESOLVE_QUESTION / CONFIRM_ASSUMPTION                       # 修正类
# requires_other_aligner() == (DECIDE,)   ← 已经建模了「什么必须别人点头」
```

配套机制：**乐观锁 revision**（`:709`）、`parent_revision`（`:728`）、
`TaskAlignmentService.propose/accept/reject`（`services/task_alignment_service.py:177/247/318`）、
`_domain_state()` **引用而非复制** Task Core（`:472-496`）。

### A4b. 🔴 **四套并存的"验收"表示 —— 其中只有一套真正生效**

| # | 表示 | 形状 | 谁在消费它 |
|---|---|---|---|
| ① | **`Task.acceptance`** | `Mapping[str, Any]`，自由形状 | **没有任何人** —— 只被存储（`core/task_store.py:318`）、协议透传（`services/task_message_mapper.py:272`）、打印（`main.py:2370`）。Demo 里的 `{"type": "tests"}` **从未被读取或判断** |
| ② | **`TaskStatus.VERIFIED` + `TaskVerification(passed, feedback)`** | 严格 bool + 必填 feedback | ✅ **唯一真正生效的验收机制** —— 驱动 `SUBMITTED → VERIFIED / IN_PROGRESS`，落库 `task_executions` |
| ③ | **`SharedContext.acceptance_criteria`** | `Tuple[str, ...]`（**纯字符串条款**） | **没有任何评估器** —— 可被 `ADD_ACCEPTANCE_CRITERION` 追加，但没人比对它 |
| ④ | **`Stage.deliverables` + `_default_validate`** | `list[dict]`，只读 `name` | 只做**交付物名字集合**比对（`stage/control.py:148-166`），注释明确「业务口径属于 World / Acceptance，不属于 Stage 系统」 |

🔴 **这是本次审计最重要的结构性发现之一**：四套表示**互相之间没有任何代码连接**
（`grep` 确认：`TaskAlignmentService` 不 import 任何执行/验收模块；`DecisionRecord` 与 `Task.verify()` 零交集）。
所以任何设计都必须**先指定唯一权威**，否则就是再造一套 —— 会直接违反 §6.2
「Task Shared Context 不能成为第二套 Task Core」。

**附带发现**：Shared Context 里**没有** `verification feedback` 字段，也**没有** `deliverables` 字段。
`AGENTS.md:292` 与 `ARCHITECTURE_CONSTITUTION.md:678` 提到过「Latest verification feedback」，
但它只存在于 Constitution 的 Snapshot **设计示例**里，**Step 4F 从未实现**。
Shared Context 里与"交付物"最接近的只有 `artifact_refs`（逻辑引用名字元组）。

### A4c. 🔴 Demand 从未被结构化 —— 这正是规格 §2 要解决的问题

`experiments/heterogeneous_production/production.py` 的 `DEMAND`（`:86-95`）说「约 10000 字」，
但它走了三条路，**没有一条产生结构化字段**：

| 路径 | 结果 |
|---|---|
| 每轮 prompt 的 `{demand}` 占位（`production.py:471-475`） | 原样自然语言 |
| `Task.create(description=...)`（`:283-288`） | **自由文本**，且被改写压缩（原文「在一个由 AI Agent 参与运行的数字世界里」→ 摘成「AI Agent 世界中」）。**没有 `acceptance=`、没有 `budget=`** |
| `st.create_stage(goal=..., deliverables=[{"name": "complete manuscript"}])`（`:300-308`） | goal 是**自由文本**且有英文改写；deliverables 是**硬编码的单个名字**，不是从 Demand 推导 |

| Demand 里的信息 | 变成结构化字段了吗 |
|---|---|
| 「约 10000 字」 | ❌ 三处都只是**自由文本子串**；没有任何代码读它、比对它 |
| 「原创中文科幻悬疑小说」 | ❌ 无 `genre` / `language` 字段 |
| 主题方向 | ❌ 无 `topic` 字段 |
| **验收标准** | ❌ `Task.acceptance = None`（实验没传） |
| 预算 | ⚠️ 走的是**另一套**机制（`budget/` 包 + `rt.budget_service.set_budget`，`production.py:204`），所以 **`Task.budget = None`** |
| 需求来源 | ❌ 只有一个普通字符串 `creator="human_demand"`（它**不是**被启动的 Agent，见 `production.py:70` 的 `AGENTS`） |

> **结论：Demand 的「可执行化」完全发生在 Agent 的 prompt 里（自然语言），不发生在领域模型里。**
> 规格 §2 要求「**由 Agent 根据 Human Demand 自主结构化**」—— 这意味着需要一个**写入路径**，
> 而这条路径今天**不存在**（见 C0）。

### A5. `Task.acceptance` —— 一个**存在但从未被使用**的验收槽位

| 事实 | 证据 |
|---|---|
| `Task.acceptance: Optional[Mapping[str, Any]]`，任意 dict | `core/task.py:452, 529` |
| 持久化到 `tasks.acceptance TEXT`（JSON） | `storage/models.py:504`、`core/task_store.py:298,318-319,664` |
| 能经协议携带（`task_offer_payload(acceptance=...)`） | `services/task_message_mapper.py:86,272`、`services/task_negotiation_service.py:397,418` |
| 有测试保证它被保存/复制 | `tests/test_task.py:922-942`、`tests/test_task_store.py:470-473` |
| **它从未被校验、从未被用作任何门禁** | 全项目 grep：只有读写与传输，**没有任何 `if task.acceptance`** |
| **异构实验根本没传它** | `experiments/heterogeneous_production/production.py:284-288` 的 `Task.create(...)` 里**没有** `acceptance=` → `task.acceptance is None` |

### A6. Stage / RuntimeSession —— **存在，但没接入运行时**

| 事实 | 证据 |
|---|---|
| Stage 6 个状态（PENDING/ACTIVE/WAITING/COMPLETED/FAILED/CANCELLED） | `stage/models.py:44-49` |
| `is_open` = PENDING/ACTIVE/WAITING | `stage/models.py:114-116` |
| `WAITING` + `waiting_for`（含 `feedback`/`human_input`/`agent_decision`） | `stage/models.py:54-61` |
| `StageControlExecutor` 支持 `submit_stage` + 可注入 `validate_deliverables` | `stage/control.py:36-42, 53-62` |
| 默认校验器**只查结构**（artifacts 非空 + deliverable 的 `name` 齐不齐） | `stage/control.py:148-166` |
| `Checkpoint` **只引用** `workspace_id + revision`，不存内容 | `stage/models.py:129-146` |
| 🔴 **`main.py` 完全没引用 `stage/`** —— 不构造 `StageStore`、不注册 `StageControlExecutor`、不创建 `RuntimeSession` | grep `main.py` 全部为空（本人复核） |
| 🔴 **`CognitiveContext.current_stage` 在生产里从未被赋值** | `cognition/context.py:114` 只有声明；全项目无赋值点（本人复核） |
| 🔴 **`StageStore.set_status()` 没有任何状态机守卫** —— 任意状态→任意状态都能成功；`complete()` 无前置条件 | `stage/store.py:171-212` |
| 🔴 **`submit_stage` 校验失败只返回 `success=False`，Stage 状态不变，没有"打回"** | `stage/control.py:132-143` |
| 🔴 `add_feedback()` / `validate_deliverables` 注入点 **生产调用方 = 0** | `stage/store.py:260`、`stage/control.py:55-62` |

### A7. 已有接线（消息 → 领域）

`main.py:348-357` 把 `MessageType.START/SUBMIT/VERIFY/COMPLETE` 接到 `task_service.handle_*`；
`main.py:940,955-959` 组装 `TaskExecutionService` → `TaskService`；
`Runtime` 暴露 `task_execution` / `contexts` / `alignment`（`main.py:1012-1016`）。

> **所以协议是通的、状态机是通的、角色守卫是通的、返工是有历史的 —— 只是没人用。**

---

## B. 当前 `claims_done → COMPLETED` 断点

### B1. 逐环追踪

```text
Agent cognition
   │
   ├─ experiments/heterogeneous_production/production.py:510
   │     if "完成" in intent["assessment"] and "未" not in intent["assessment"]:
   │         turn["claims_done"] = True
   │     ⚠️ 判据是**关键词匹配** —— 违反 actions/parse.py 的「不要从自然语言里猜」
   │
   ▼
session aggregation
   │
   ├─ production.py:385   s_log = {..., "agents_claim_done": False}   ← 只有初始化
   │
   ├─ ❌ 全文件只有两处 `claims_done`：:510 写 turn、:235 读 s_log
   │     **没有任何一行把 turn["claims_done"] 汇总到 s_log**
   │                                                    ← 🔴 断点 ①
   ▼
completion detection
   │
   ├─ production.py:235   if s_log.get("agents_claim_done") and chars_now >= 9000:
   │                          exit_reason = "COMPLETED"
   │     恒为 False ⇒ 分支**不可达**
   ▼
task / stage / session status
   │
   ├─ ❌ 即使触发，也只有 `exit_reason = "COMPLETED"` 这一行
   │     Task 仍停在 CREATED、Stage 仍停在 ACTIVE          ← 🔴 断点 ②
   ▼
production.py exit
   └─ 只在正常退出路径写 heterogeneous_production_result.json；
      实际退出原因只能是 TOTAL_WALL_LIMIT_REACHED /
      NO_PRODUCTIVE_PROGRESS / INFRASTRUCTURE_FAILURE
```

### B2. 实测证据（上一轮 run 2，170 turn / 120 分钟）

```text
turn 级 claims_done=True        : 42
session 级 agents_claim_done    : [False, False, False, False]
最终 exit_reason                : TOTAL_WALL_LIMIT_REACHED
```

### B3. 三个断点（为什么 `turn["claims_done"]=True` 到不了 `COMPLETED`）

| # | 断点 | 性质 |
|---|---|---|
| **①** | **聚合缺失**：`turn["claims_done"]` 从未汇总到 `s_log["agents_claim_done"]` | 一行 bug |
| **②** | **无状态落地**：`COMPLETED` 只改 runner 的退出码，**完全不驱动 Task / Stage** | 设计缺口 |
| **③** | **入口不可达**：`Task.create()` 硬编码 `status=CREATED`（`core/task.py:582`，并有注释解释为什么不允许指定初始状态），而 runner 从不 `offer/accept/start` ⇒ **`SUBMITTED/VERIFIED/COMPLETED` 在状态机上不可达** | 设计缺口 |

**另外两个附带问题**：

- **判据本身是错的**：`"完成" in assessment` 既会漏（Agent 说「定稿」「收工」「已交付」）又会误（靠 `"未" not in` 排除「未完成」，只要句子里没有「未」就算完成）。
  实测 run 2 里作者反复说「R2 作为最终定稿交付…正式收工」，但 `assessment` 字段未必含「完成」。
- **`creator="human_demand"` 与 ADR-0024 冲突**（「Human ≠ Task Creator，Creator 始终是 Agent」）。
  这是**既有**问题，不在本轮修，但要记在 G。

### B4. 三个必须在设计里处理的既有缺口（审计发现，非我推断）

| # | 缺口 | 证据 | 对设计的影响 |
|---|---|---|---|
| ① | **VERIFY 与「哪一次 SUBMIT」没有绑定**：`reply_to` 只被记录、**从不校验**它是否指向某个 SUBMIT（对比 ACCEPT 会强制校验 `reply_to` 在报价历史里） | 验收路径 `reply_to` 只有写入（`services/task_execution_service.py:530,551,610`）；对比 `services/task_handlers.py:340-355` | **Completion Proposal 必须自带 `workspace_revision` 锚点**，否则"针对哪一版交付验收的"无法回答（见 C2） |
| ② | **`result_ref` 没有 resolver** —— 只保证"不是路径、不是 URL"，**不检查成果是否真的存在** | `services/task_execution_service.py:378-382`、`AGENTS.md §11` 第 5 条 | Evidence 只到"可引用的逻辑名字"；**不要**在 Completion 里假装它能验证存在性 |
| ③ | **`experiments/` 完全不使用 `TaskStore` / `TaskService`** —— runner 只读 `StageStore` | grep `TaskStore\|task_service` 于 `experiments/`：仅一处注释 + 一份 md | 断点③ 的直接原因：Task 被创建后再也没被碰过 |

**可用的既有约束（复用，不要新造）**：`TaskResultRef.result_type` 有白名单
`artifact / document / code / data / patch / tests / answer`（`core/task_execution.py:110-118`），
`result_ref` 走 `validate_logical_ref`（`core/logical_ref.py:78-155`，拒路径/URL/`..`/空字节）。
**任何新的"交付物引用"都应复用这两个校验。**

---

## C. 最小新增数据结构

> **结论：只需要 1 个新数据类 + 1 个新字符串常量 + 1 处"指定权威"的决定。其余全部复用。**

### C0. 🔴 先指定权威 —— 这是设计的第一条，不是最后一条

面对 A4b 的**四套并存**，必须先回答「**哪一套算数**」。我的建议：

| 表示 | 定位 | 动作 |
|---|---|---|
| **② `TaskVerification` + `TaskStatus`** | ✅ **唯一的验收裁决** | **就是它**。不再造第二个裁决机制 |
| **③ `SharedContext.acceptance_criteria` + `assignments`** | ✅ **唯一的 Definition of Done + 验收责任** | **就是它**。因为规格要求"在协作过程中由 Agent 确定"⇒ 必须可演化 ⇒ 只有它带 revision/对齐/乐观锁 |
| ① `Task.acceptance` | ⚠️ **契约级快照，不作门禁** | **不要让它成为第二个 gate**。它今天无人消费；让 Shared Context 承担 DoD。若将来要收拢，再单独一轮（G10） |
| ④ `Stage.deliverables` | ⚠️ **结构清单** | 保留其"只有名字"的现状，**不要**往它塞 acceptance criteria（否则又是第二套） |

**推论（很重要）**：`Task.acceptance` 里**不要**新增 `criteria`、`accepted_by` 之类的键。
一旦这么做，就会同时存在两处"验收标准"，正是 §6.2 明令禁止的形态。

### C0b. 规格 §2「由 Agent 根据 Human Demand 自主结构化」的落地 —— **零新结构**

A4c 证明 Demand 从未被结构化。但**写入路径已经存在**，只是没人用：

```python
# services/task_alignment_service.py:117-150
TaskAlignmentService.create_context(
    task_id, *,
    by,                                  # 必须是 Task Participant（:137 校验，复用 Task.is_participant）
    objective="", constraints=None,
    acceptance_criteria=None,            # ← ★ DoD 的落点
    artifact_refs=None, terminology=None)   # → 产生 Revision 1

# 之后任意参与方可以继续追加（不需要他人确认，是"声明类"）
propose(task_id, proposed_by=…, change_type=ADD_ACCEPTANCE_CRITERION,
        new_value="约 10000 字", expected_revision=ctx.revision, reason=…)
```

- **谁创建**：任一 Task Participant（`Task.is_participant()`，`core/task.py:876-892`）—— 于是「由 Agent 自主结构化」成立，**不是**系统预设。
- **不是 Workflow**：`create_context` / `propose` 都是**动作**，不规定谁先谁后、不规定几步。
- **可演化**：每次追加产生新 Revision（`task_shared_context.py:1432-1439`），历史可追溯。
- **不需要 Alignment 才能追加**：`ADD_ACCEPTANCE_CRITERION` 属"标量类"，**自批即可**（`:247-250` 只有 `DECIDE` 需要非提案人）。

> ✅ 所以规格 §2 的「Definition of Done」**不需要任何新代码**，只需要 runner 给 Agent 一个
> 表达 `acceptance_criteria` 的输出位（E5），并在 prompt 里说明**格式**（不说该写什么）。

**而且这条路径已经被证明能跑通**（不是纸面可行）：`main.py:6047-6083` 的 context-demo
真的调了 `runtime.alignment.create_context(...)` 并打印 `context.acceptance_criteria`
（`main.py:6083`、`:6096`），另有一批 `propose` / `accept` / `reject` 的演示调用（`:6171`、`:6249`、`:6269`）。
⇒ 写入口存在且可用，只是**生产 runner 从未调用过**。

### C1. Definition of Done —— **零新增**

| 需要 | 复用什么 | 位置 |
|---|---|---|
| **Goal** | `Task.description` + `Stage.goal` + `SharedContext.objective` | `core/task.py:459`、`stage/models.py:104`、`core/task_shared_context.py:710` |
| **Deliverables** | `Stage.deliverables`（`list[dict]`，约定 key = `name`）+ `TaskResultRef` | `stage/models.py:106`、`core/task_execution.py:160` |
| **Acceptance Criteria** | **`SharedContext.acceptance_criteria`（可变、带 revision）** + `Task.acceptance`（契约级） | `core/task_shared_context.py:713`、`core/task.py:529` |
| **Evidence** | `TaskResultRef.result_ref` + `Checkpoint(workspace_id, revision)` | `core/task_execution.py:160`、`stage/models.py:141-142` |

只需要**给 `Task.acceptance` 一个约定 schema**（不新增字段、不加迁移）：

```python
Task.acceptance = {
    "criteria_ref": "shared_context",          # 或直接内联 ["criterion 1", ...]
    "evidence_required": ["artifact_ref", "workspace_revision"],
}
```

**为什么不再造一个 `DefinitionOfDone` 类**：`SharedContext` 已经提供了
「结构化 + 可变 + 有 revision + 有对齐强度 + 有乐观锁」的全部能力，
再造一个只会成为**第二个可独立修改的事实源**（违反 §6.2「不是第二套 Task Core」）。

### C2. Completion Proposal —— **1 个新数据类**

**载体复用**：`ExecutionEvent.SUBMIT` + `TaskResultRef` 已经存在。
**新增**：`CompletionProposal` dataclass，放在 `core/task_execution.py`（与 `TaskVerification` 并列），
挂在既有的 SUBMIT 事件上 —— **不新增事件类型、不新增表**。

```python
@dataclass(frozen=True)
class CompletionProposal:
    """Agent 主张「当前结果已满足 Definition of Done」。Proposal ≠ Completed。"""

    proposed_by: str                      # 谁提的（= SUBMIT 的 actor）
    task_id: str
    criteria_status: Tuple[Dict[str, Any], ...]   # 逐条：{criterion, met, evidence}
    evidence: Tuple[TaskResultRef, ...] = ()      # 支撑证据（逻辑引用，不是路径）
    outstanding_gaps: Tuple[str, ...] = ()        # 自己承认还差什么
    proposed_at: str = ""
    #: 锚定"针对哪一版交付物" —— 复用既有手法，引用而非复制
    workspace_id: str = ""
    workspace_revision: str = ""

    def __post_init__(self): ...          # 见下
```

**`__post_init__` 里必须有的校验**（这是它值得存在的理由 —— 否则放进 `metadata` 就够了）：

1. `proposed_by` / `task_id` 非空
2. `criteria_status` **非空**
3. **`outstanding_gaps` 非空时，不得声明全部达标** —— 即不允许「我承认还差 A，但我宣布完成」
4. 每个 `criterion` 非空；`met=False` 的条目**必须**有说明（与 `TaskVerification` 的 feedback 同一条纪律）
5. `evidence` 里的 ref 必须是**逻辑引用**（复用 `validate_logical_ref`，不得是路径/URL）

**落库**：`TaskResultRef.metadata["completion_proposal"] = proposal.to_dict()` → 进 `task_executions`（既有 append-only 表）。

### C3. Acceptance Responsibility —— **零新增字段**

**唯一新增**：一个字符串常量 + 一个只读 helper。

```python
# core/task_shared_context.py
RESPONSIBILITY_ACCEPTANCE = "acceptance"       # ← 唯一的"新结构"

# TaskSharedContext 上的只读视图（纯派生，不落库、不是第二个事实源）
def acceptors(self) -> Tuple[str, ...]:
    """当前**有效**的验收责任人 = ACTIVE assignment 且 responsibility == ACCEPTANCE。"""
```

数据是这样产生的（**全部用既有 Change 类型**）：

```python
ContextChange(change_type=ASSIGN,
              payload={"agent_id": "novel_editor",
                       "responsibility": "acceptance",
                       "notes": "负责文学与结构验收"})
# → AssignmentRecord(agent_id=..., responsibility="acceptance",
#                    assigned_by=<提案人>, status=ACTIVE, revision=<ctx rev>)
#   core/task_shared_context.py:1355-1363 已实现 ASSIGN 的落地
```

**这为什么正好满足 §7**：

| §7 的要求 | 现成能力 |
|---|---|
| Task 必须存在 Acceptance Responsibility | `acceptors()` 为空 ⇒ 门禁不成立（见 D 的 `validate_role`） |
| 由 Agent 在协作过程中自主确定 | `ASSIGN` 是**声明类可自批**，任何参与方都能提（`:1355`、`:229-243`） |
| 不固定一个 Acceptance Agent | `acceptors()` 返回 **tuple**，天然支持 N 个 |
| 多个 Agent 分别承担不同验收职责 | 多条 `ASSIGN`，`responsibility` 可用 `"acceptance:<scope>"` 细分（**约定，不新增字段**） |
| 不引入 Coordinator | Shared Context 只回答「谁负责什么」，**明确不是 Scheduler**（`:567-573`） |

**替代方案（更轻但不可演化，不推荐）**：把验收人塞进 `Task.acceptance["accepted_by"]`。
`Task.acceptance` 在创建时确定、**没有任何领域方法能改它**，而 §7 要求"在协作过程中"确定 ⇒ 不适合。

---

## D. 最小状态转移

> **结论：Task 侧零新增状态、零新增边（除了 CREATED→IN_PROGRESS，见 D3）；Stage 侧零新增。**

### D1. 规格里的状态 ↔ 既有状态的映射

| 规格提议 | **复用** | 证据 |
|---|---|---|
| `ACTIVE` | `Task.IN_PROGRESS` | `core/task.py:97` |
| `READY_FOR_ACCEPTANCE` | **`Task.SUBMITTED`** | `core/task.py:98` |
| `ACCEPTED` | **`Task.VERIFIED`** | `core/task.py:99` |
| `COMPLETED` | `Task.COMPLETED` | `core/task.py:100` |
| `REJECTED` / `NEEDS_REWORK` → 回到 ACTIVE | **`Task.IN_PROGRESS`**（`verify(passed=False)`） | `core/task.py:756-765`、`TRANSITIONS` `:194-198` |

**→ Task 状态机已经就是你要的那个生命周期。零新增。**

### D2. 完整转移（每一步都有既有方法）

```
CREATED ──(D3)──▶ IN_PROGRESS                    ← 唯一需要决定的一步
IN_PROGRESS ──submit() + CompletionProposal──▶ SUBMITTED      [READY_FOR_ACCEPTANCE]
SUBMITTED ──verify(True)  by 验收责任人──────▶ VERIFIED       [ACCEPTED]
SUBMITTED ──verify(False) by 验收责任人──────▶ IN_PROGRESS    [NEEDS_REWORK]
VERIFIED  ──complete()───────────────────────▶ COMPLETED
```

**Stage 侧**（若要一并收尾）：`ACTIVE → WAITING(waiting_for="feedback") → COMPLETED`，
`stage/control.py:125-143` 已有对应 decision。⚠️ 但见 A6：stage 未接入运行时，
且 `complete()` 无前置校验 —— 若要复用，**验收判断必须在调用它之前做**。

### D3. 唯一需要决定的一步：`CREATED → ?`

`Task.create()` 硬编码 CREATED（`core/task.py:582`，注释解释了为什么）。三个选项：

| 选项 | 做法 | 改动 | 代价 |
|---|---|---|---|
| **(i) 加一条边** | `TRANSITIONS[CREATED] += IN_PROGRESS` + 一个语义方法（如 `task.begin()`） | 动状态机（2 行 + 守卫） | 直接但绕过了 offer/accept 语义 |
| **(ii) 复用三步** | `offer()` → `accept(price, contractor)` → `start()` | **零状态机改动** | 会产生 `contractor` / `agreed_price` —— 对「作者承接正文」其实**语义正确** |
| **(iii) 只做 Stage** | 验收只发生在 Stage 层 | 不改 Task | ❌ **到不了 Task.COMPLETED**，不满足目标 |

**我倾向 (ii)**：零改动、语义站得住、并且**顺带把 `contractor` 填上** ——
而 `contractor` 正是 `validate_role` 判定「谁不能自验」的依据，缺了它角色守卫就无从谈起。
**(i) 是 (ii) 的退化版**，只有在 (ii) 的 `agreed_price` 被认为是负担时才选它。

> ⚠️ 需要你定：**是否接受 `Task.accept(price, contractor)` 带来的经济语义**
> （`agreed_price` 会被写上一个数）。注意它**不产生任何账本记录**（`apply_complete` 的注释明确：不付款不结算）。

**可行性已核实（不是推测）**：

- `accept()` 的预算校验是 `if self.budget is not None:`（`core/task.py:718`），
  而实验的 `Task.create` **没传 `budget`** ⇒ `budget = None` ⇒ **校验被跳过**，任何价格都能过。
- 但它**要求 `price` 是 `Money` 实例**（裸数字抛 `TaskValidationError`，`:709-715`）——
  所以 (ii) 需要构造一个 `Money`，不能传 `0`。
- 附带事实：`accept()` 会写 `contractor`（`:739-740`），而 `contractor` 正是
  `validate_role` 判定「谁不能自验」的依据 —— **没有它，角色守卫无从谈起**。
  这是选 (ii) 而不是 (i) 的主要理由。

---

## E. 最小代码修改范围

| # | 文件 | 改什么 | 为什么 |
|---|---|---|---|
| **E1** | `core/task_execution.py` | 新增 `CompletionProposal` dataclass（~60 行，含 5 条校验） | C2 |
| **E2** | `core/task_shared_context.py` | 新增常量 `RESPONSIBILITY_ACCEPTANCE` + 只读 `acceptors()` | C3 |
| **E3** | `services/task_execution_service.py` | ① `actor_role()` 增加**动态验收人**分支（从 Shared Context 读，**不硬编码名字**）；② `REQUIRED_ROLE[VERIFY/COMPLETE]` 放宽为「INITIATOR **或** 验收责任人」；③ **`contractor` 仍然不能自验**（保留既有边界） | §4 / §7 |

> ⚠️ **E3 的必要性来自 A 的一条实测边界**：`apply_*` 与 `Task` 领域方法**都不带 actor 参数**，
> 角色校验**只在 `validate()` 里**。所以 runner 一旦绕过校验器直接调领域方法，
> 「承接方不能自验」就**在结构上不会生效**。⇒ **E4 必须复用 `validate_state()` + `validate_role()`**。
| **E4** | `experiments/heterogeneous_production/production.py` | ① **把 Demand 结构化**：首个参与的 Agent 用 `alignment.create_context(by=<agent>, objective=…, acceptance_criteria=[…])` 建立 DoD（C0b，**复用既有 API**）；② 用 `CompletionProposal` 替换 `"完成" in assessment` 的关键词匹配；③ `s_log["agents_claim_done"] \|= turn.get("claims_done")`（修断点①）；④ 验收通过后**驱动 Task/Stage** 再 `exit_reason="COMPLETED"`（修断点②）；⑤ 用 (i)/(ii) 打通 `CREATED→IN_PROGRESS`（修断点③） | A→B、C0b |
| **E5** | `production.py` 的 `PROMPT` | 给 Agent 三个**输出位**：`acceptance_criteria`（结构化 DoD）、`acceptance_assignment`（谁验收）、`completion_proposal`（我认为已完成）。**只给格式与字段名，不说该写什么、不说何时提交** | §2 / §3 / §7 |
| **E6** | **不加** | ❌ 新表 ❌ 新状态 ❌ 新枚举 ❌ Coordinator ❌ WorkflowEngine ❌ 自动验收器 | |

**调用方式建议**：runner **不要**去构造 `Message` 对象（那是 impersonation）。
最小做法 = 复用 `TaskExecutionService` 的**校验函数**（`validate_state` / `validate_role` 只吃 `task+actor`，
不要求 `Message`），然后直接调 `Task` 的领域方法。这样**复用规则、不伪造协议消息**。

---

## F. 测试计划

### 正向

| # | 测试 | 断言 |
|---|---|---|
| F1 | Completion Proposal → SUBMITTED | `task.status == SUBMITTED`；`task_executions` 有 1 条 SUBMIT；`metadata["completion_proposal"]["criteria_status"]` 完整 |
| F2 | **验收 PASS → 真的 COMPLETED** | `verify(True)` → VERIFIED → `complete()` → COMPLETED；**且 DB 里 `tasks.status == "COMPLETED"`**（不只查 runner 的退出码） |
| F3 | **runner 正常退出** | `exit_reason == "COMPLETED"` 且**不依赖** hard limit；结果 JSON 落盘 |
| F4 | 验收 FAIL → 返工 | `task.status == IN_PROGRESS`；`feedback` 进了 `task_executions`；返工后**再 SUBMIT** → 该任务有 **2 条 SUBMIT** 记录 |
| F5 | 动态验收责任 | 任务进行中 `ASSIGN` 一个验收人 → 该人能 VERIFY，**其他人不能** |
| F6 | **承接方不能自验** | `contractor` 发 VERIFY → `validate_role` 报错（既有边界不退化） |
| F7 | 无验收责任人时不能验收 | `acceptors()` 为空 → VERIFY 被拒（"Task 必须存在 Acceptance Responsibility"） |
| F8 | 多验收人 | 2 个 ACTIVE 验收人；**全部 PASS 才 VERIFIED**，任一 FAIL 立刻返工 |
| F9 | Plan的 5 条校验 | 空 `criteria_status` / `outstanding_gaps` 非空却宣称全达标 / `met=False` 无说明 / ref 是宿主路径 → 各自抛错 |

### 反向（**必须真的注入违规、确认变红**）

| # | 注入什么 | 必须观察到 |
|---|---|---|
| R1 | 删掉 `s_log[...] |= turn.get("claims_done")` | F3 变红（断点① 复现） |
| R2 | 删掉「验收通过后驱动 Task」那一段 | F2 变红（Task 停在 CREATED） |
| R3 | 删掉 `CompletionProposal` 的 `outstanding_gaps` 校验 | F9 变红 |
| R4 | 把 `validate_role` 的 contractor 自验检查去掉 | F6 变红 |
| R5 | 在 `services/` 里硬编码一个 Agent 名当验收人 | 既有「不许硬编码 Agent 名」守卫变红 |
| R6 | 给 `TaskStatus` 加一个新状态 | `TRANSITIONS` 不漂移守卫变红（扩展 `tests/test_reliability_guards.py:506-515`） |
| R7 | 让 Hard Limit 也产出 `COMPLETED` | 新守卫：**安全边界不得冒充正常完成** |
| R8 | 把 `_experience_detail` 式的"存了不渲染"再犯一次 | 完成提议的事实必须出现在**下一轮 LLM 的 system 文本**里（复用上一阶段的验证手法） |

### 守卫（新增）

- `COMPLETION` 相关：`Task.COMPLETED` **只能**经 `VERIFIED` 到达（`TRANSITIONS` 不变量）
- `acceptors()` 的 `responsibility` 常量**只在一处定义**（防拼写漂移）
- runner 的 `exit_reason == "COMPLETED"` **必须**同时满足 `task.status == COMPLETED`（一条断言把 ② 钉死）
- **安全边界与正常完成必须可区分**：`TOTAL_WALL_LIMIT_REACHED` / `NO_PRODUCTIVE_PROGRESS` 永不等于 COMPLETED

---

## G. 应保持 OPEN / FUTURE 的设计（**现在不要实现**）

| # | 项 | 为什么现在不做 |
|---|---|---|
| G1 | **Human 最终验收** | `Task.creator` 目前可以是 `human_demand` 这类非 Agent；Human 验收需要一个入口/UI。V1 先让 **Agent** 承担验收（正是 §7 的意思） |
| G2 | **自动验收**（跑测试 / lint / 调模型判定） | `TaskVerification` 的 docstring 已明确：「未来的自动验收会是**另一个可选组件**，而不是把这个类型的语义改掉」（`core/task_execution.py:227-230`） |
| G3 | **多验收人按 criteria 分工** | 数据结构已能表达（多条 `ASSIGN` + `responsibility="acceptance:<scope>"`），**先只用"全部 PASS"的最简策略** |
| G4 | **Acceptance → Settlement（付款/结算）** | 明确 **FORBIDDEN NOW**（AGENTS.md §7）；`apply_complete` 的注释也写了「不付款、不转账、不释放托管」 |
| G5 | **Completion Proposal 的超时 / 撤回** | 需要 TTL / 过期扫描器 —— `AGENTS.md §7` 禁止 GC / TTL / Scheduler |
| G6 | **争议仲裁 / Guardian / 自动判死** | FORBIDDEN NOW |
| G7 | **声誉 / 信任加权验收** | FORBIDDEN NOW |
| G8 | **Stage 状态机守卫** | A6 发现 `set_status` 无守卫、`stage/` 未接入运行时。**先不要顺手加** —— 那是独立的一块（要么接入、要么保持在实验层） |
| G9 | **`creator="human_demand"` 与 ADR-0024 的冲突** | 既有问题，改了会影响所有历史数据与协议；单独一轮处理。规格 §4 要求"Human 最终验收"也依赖这一条 |
| G10 | **收拢四套验收表示**（A4b） | 本轮只做「**指定权威** + 不新增第二套」（C0）。**不要**顺手删 `Task.acceptance` 或给 Stage 加字段 —— 那是独立的迁移轮次 |
| G11 | **Shared Context 里补 `verification feedback` 字段** | 它在 Constitution 的 Snapshot 设计里存在、实现里不存在（A4b）。**先不做** —— `task_executions` 已经承载了 feedback，再补一个字段就是第二处 |
| G12 | **Stage.goal / deliverables 的不可变性**（创建后无 update API，Agent 也无入口） | 这是 A6 的既成事实。**本轮不要给 Stage 加更新 API** —— 先让 DoD 走 Shared Context |
| G13 | **`deliverables` 的 schema 化**（现在只读 `name`） | 一旦 schema 化就会与 `SharedContext.acceptance_criteria` 争权威。**先不做** |
| G14 | **Shared Context 的 `constraints` 结构化** | 现在是 `Tuple[str, ...]`，与 `TASK_SHARED_CONTEXT.md:154` 设计的 `tuple[Constraint]` 不一致 —— 属于既有漂移，单独处理 |
| G10 | **`claims_done` 关键词匹配** | E4 会把它替换成结构化提议；**不要**再去扩充关键词表 |

---

## 附：本次审计的取证边界

- 3 个只读子代理分别审计 Task / Stage+Session / Demand+Shared Context；本人对 **A1–A7、B1–B3、C1–C3、D1–D3** 的关键结论逐条 `file:line` 复核。
- 未做：任何代码修改、任何写库命令、任何真实 LLM 调用、任何实验启动。
- 未核实（如实标注）：`docs/architecture/ARCHITECTURE_CONSTITUTION.md` 的 §编号与本文引用的代码是否逐条对应（本文所有结论**以代码为准**）；`SharedContext` 在**真实**运行中是否已有 `assignments` 数据（上一轮实验从未调用 `alignment.propose`）。
- 一处**推翻了自己先前判断**：上一轮 run 2 报告里我把「无终止协议」列为阻塞点②。
  本轮审计确认它不是"缺少协议"，而是**协议完整存在、但从未接线**（断点①②③）。
- **一处自我更正（由 Task 子代理交叉核对抓出）**：本文初稿把 `EXPECTED_STATE`
  （`services/task_execution_service.py:141-147`）列为「用于校验 Task Core 真的照做了」——
  我采信了它的 docstring 自述。**核对后确认它是死常量，全项目零引用**（`grep` 只有定义处）。
  已在 A2 更正。**这类「把注释当实现」正是本项目最容易犯的错**，记在这里作为取证纪律的提醒。
- 另一处分歧已解决：Shared Context 子代理说 `main.py` 用过 `alignment.create_context`，
  Task 子代理说零引用。**核对后前者正确**（`main.py:6047-6083`，context-demo），已写入 C0b。
