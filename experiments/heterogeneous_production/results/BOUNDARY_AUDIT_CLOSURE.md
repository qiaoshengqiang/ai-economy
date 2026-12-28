# Completion / Acceptance 边界审计与收口 —— 报告

**commit**：`51af6d5 fix: close completion acceptance boundary semantics`
**测试**：**4189 passed, 2 skipped, 30 deselected, 0 failed**
**原则**：只修边界，不扩系统。Completion / Acceptance 闭环本身未被重新设计。

---

## A. CREATED → IN_PROGRESS 审计

### A1. 静态审计结果

| 检查项 | 结论 | 证据 |
|---|---|---|
| Task 的 Root / Child / Parent 关系字段 | **不存在** | `grep parent_task\|root_task\|child_task\|is_root\|origin core/task.py storage/models.py` → **0 命中** |
| `Task.create()` 的 lineage 参数 | **不存在** | 参数只有 `creator/description/budget/workspace_id/acceptance/required_capabilities/expires_at/task_id/trace_id/participants/note` |
| Task 创建来源 | 只有 `creator` + `participants` | `core/task.py::create` |
| Task delegation / assignment | `AssignmentRecord` 在 **Shared Context**（不是 Task 字段） | `core/task_shared_context.py` |
| Commerce / Offer / Accept | `budget` / `agreed_price` / `offers` | `core/task.py:538/539/751` |

**架构依据**：Task Lineage（`parent_task_id` / `root_task_id` / child task / task graph）在 AGENTS.md §7 里是 **`FORBIDDEN NOW`**，`TASK_ORIGIN_LINEAGE.md` 标 `FUTURE`。

### 🔴 `Root/Commerce differentiation: UNAVAILABLE`

**V1 无法从结构上区分 Root Task 与被委派/商业任务。** 没有字段可以回答「这个任务是不是 Root Task」。

### A2. 审计发现的问题（真实存在，已修）

原实现里 `_validate_start_from_created()` 只用 **Task Participant** 作为「可以 CREATED 直接开工」的依据：

```python
if not task.is_participant(actor):
    return [...]
return []
```

🔴 **这把 Commerce 边界放宽了**：一个声明了预算的商业任务，只要开工的人是参与方，就能跳过 `OFFERED → ACCEPTED` 直接进入生产 —— 且 `agreed_price` 永远不会被设置。

规格点名的三个概念确实被混在了一起：`Participant ≠ Contractor ≠ Commerce Acceptor`。

### A3. 最终规则（最小收窄，**未新增任何字段**）

新增 `TaskExecutionService.looks_like_commerce(task)`，只用**既有事实**判定商业意图：

| 事实 | 含义 |
|---|---|
| `agreed_price is not None` | 已经谈成过价 |
| `task.offers` 非空 | 已经进入过报价流程 |
| `task.budget is not None` | 发起方声明了「愿意付的上限」= 商业委托 |

**最终规则**（`_validate_start_from_created`，三道检查）：

```
CREATED → IN_PROGRESS 允许 ⟺
    ① 该任务**没有**商业意图（looks_like_commerce() is None）
    ② 发送者是 Task Participant
    ③ 若已有 contractor，只有他能开工
```

商业任务被拒时的错误信息明确说出：
```
这是**商业任务**，必须走 CREATED → OFFERED → ACCEPTED → IN_PROGRESS。
🔒 参与方身份 ≠ 商业承接方 ——「能参与」不表示「这个任务不需要谈价」。
```

**安全性验证**：仓库里所有带 `budget` 的 Task 都走 `offer() → accept()`（正常商业路径），没有一个从 CREATED 开工；实验的 Root Task `budget=None` ✅。所以收窄**不影响任何既有合法路径**。

### A4. 为什么本轮不新增字段

- 规格 §4 明确禁止：不要为了本轮强行新增 `is_root` / `is_direct` / `created_by_human` / `skip_commerce`；
- Task Lineage 是 `FORBIDDEN NOW` —— 新增它属于**改变架构**，不是「只修边界」；
- 行为事实（budget/offers/agreed_price）已经覆盖了**可判定的那一部分**。

**已知残余限制**（用测试 `test_root_task_creation_has_no_lineage_field` 钉住）：一个**刚创建、既没报价也没预算**的商业任务，在结构上仍与 Root Task 不可区分。若哪天加了 lineage 字段，那条测试会红 —— 那时应把 `looks_like_commerce` 换成读该字段。

---

## B. Stage Completion 审计

### B1. 实际关系：**1 Task : N Stages**（不是 1:1）

```python
# stage/models.py:104
class Stage:
    task_id: str          # ← Stage 属于哪个 Task

# stage/store.py:158
def list_stages(self, task_id) -> List[Stage]:    # ← 返回**全部**
```

⇒ **「Task COMPLETED → 这个 Task 的所有 Stage 都 COMPLETED」不成立**：别的 Stage 可能属于同一 Task 但尚未开始 / 已取消 / 已失败。

### B2. 审计发现的问题（真实存在，已修）

原 `_close_stage()`：

```python
stage = next((s for s in st.list_stages(TASK_ID) if s.is_open), None)
```

🔴 「**第一个** is_open 的」是**顺序依赖**的：如果同一 Task 下有多个 open Stage，关掉哪一个取决于数据库返回顺序 —— 可能误关一个还没完成的阶段。

### B3. 最终语义

```python
ROOT_STAGE_ID = "stage_hetero_root"       # 新增常量（Runner 自己创建的那个）

stage = next((s for s in st.list_stages(TASK_ID) if s.stage_id == ROOT_STAGE_ID), None)
```

`Task COMPLETED → Stage COMPLETED` **只对 Runner 自己驱动的那个 Stage 成立**，并且：

1. **只关 `ROOT_STAGE_ID`** —— 不是「第一个 is_open」；
2. **归属校验** —— `stage.task_id != TASK_ID` 就不关（防御性：防止以后有人改成全局查 stage_id 时忘记校验）；
3. **幂等** —— 已经不在 open 就不重复关；
4. **找不到时如实记录** —— `stage_completed = None` + `stage_note`，**不假装完成**。

**本轮没有重新设计 Stage 模型**：没有 deliverable→artifact 映射可用（`StageControlExecutor` 从未接线），所以只表达「Runner 驱动的那一个 Stage 结束了」，**不**去推断「Task 完成是否意味着每个 Stage 都该完成」。

---

## C. Proposal Identity

### 结论：**message envelope 拥有权威性**

`services/task_message_mapper.py::parse_submit` —— 对 `completion_proposal` 里的身份字段**覆盖**（不是 `setdefault`）：

```python
data["task_id"]     = task_id or ""               # ← 来自消息
data["proposed_by"] = message.from_agent or ""    # ← 来自消息
data["proposal_id"] = raw.get("proposal_id") or message.message_id or ""
data["submitted_at"] = raw.get("submitted_at") or getattr(message, "created_at", "") or ""
```

理由（写在代码注释里）：`proposed_by` 决定「谁声称完成了」，`task_id` 决定「针对哪个任务」。若允许 payload 自述，一个 Agent 就能替另一个 Agent 声称完成 —— 而验收链最需要的就是「谁说的」可追溯。

### 测试名称

| 测试 | 覆盖 |
|---|---|
| `TestProposalIdentityAuthority::test_payload_identity_is_overridden_by_message` | 解析层：payload 写 `FAKE_TASK`/`FAKE_AGENT` → `intent.proposal` 用的是真实值 |
| `TestProposalIdentityAuthority::test_forged_proposal_is_persisted_with_real_identity` | 落库层：`latest_completion_proposal()` 读回真实身份；**整条 SUBMIT 记录的 metadata JSON 里不含 `FAKE_*`** |
| `TestProposalIdentityAuthority::test_forged_identity_cannot_authorize_verification` | 权限层：payload 冒充承接方、但消息真的来自别人 → SUBMIT 被拒、不落库、状态不变 |

---

## D. Completion 判据

### `claims_done` **只是 Agent self-claim**

- `production.py` 里它只有三处：写入（每轮）、session 级聚合、`_try_complete_task` 的**入口闸**（`if not s_log.get("agents_claim_done"): return ""`）；
- 它**不再**出现在任何「完成判定」里；
- 全仓守卫 `TestNoSecondCompletionCriterion` 4 项：不许 `if claims_done` / `if agents_claim_done:`、不许按字数判完成、**「Task 真的完成了」全仓只允许断定一次**（注入违规已确认变红）。

### 真正的 completion 仍由七项构成

```
Definition of Done（SharedContext.acceptance_criteria）
      + Completion Proposal（随 SUBMIT 落 task_executions.result_metadata）
      + Acceptance Responsibility（SharedContext.assignments）
      + VERIFY(passed=True)
      + Evidence（TaskResultRef，非空）
      + COMPLETE
      + persisted Task.status == COMPLETED      ← 最终事实（从库里重读）
```

`TestNoSecondCompletionCriterion::test_runner_reads_status_back_from_store` 钉住最后一条：断定完成前必须 `rt.tasks.get(TASK_ID)` 重读。

---

## E. Runner Boundary

`production.py` **没有**直接修改 Task 状态。AST 守卫 `test_22_runner_does_not_mutate_task_status_directly` 扫两件事：

1. 不许对 `status` / `_status` 赋值（含 `Assign` 与 `AugAssign`）；
2. 不许直接调 `task.transition_to() / claim_producer() / submit() / verify() / complete()`。

状态变化只能经由：

```
Runner → MessageType.START/SUBMIT/VERIFY/COMPLETE
      → TaskService.handle_message
      → Handler → TaskExecutionService（角色/状态/内容校验）
      → Task Core 状态机 → TaskStore.save
```

`test_23_no_workflow_engine_or_coordinator` / `test_24_no_new_task_status`（仍 12 个）/ `test_25_no_new_database_table` 同时生效。

---

## F. Tests

```
$ ./dev.sh test
4189 passed, 2 skipped, 30 deselected, 0 failed   (108s)
```

| 指标 | 值 |
|---|---|
| **passed** | **4189** |
| **failed** | **0** |
| **skipped** | **2**（既有，未新增） |
| **deselected** | **30**（`-m "not real_api"`，既有） |
| 本轮 start 基线 | 4169 |
| 本轮净增 | **+20** |

**本轮新增测试 20 项**（全在 `tests/test_task_completion_acceptance.py`）：

| 组 | 项数 | 内容 |
|---|---|---|
| `TestCreatedToInProgressBoundary` | 7 | Root 直接开工 / **有 budget 的商业任务被拒** / 三种商业事实都判得出 / Root 不被判成商业 / 已有 contractor / 非参与方 / **记录 V1 无 lineage 字段** |
| `TestStageCompletionBoundary` | 5 | 1 Task : N Stages / **只关 Runner 自己那个** / 别的任务的 Stage 不动 / 幂等 / 找不到时如实记录 |
| `TestProposalIdentityAuthority` | 3 | 解析层 / 落库层 / 权限层 |
| `TestNoSecondCompletionCriterion` | 4 | 无自称完成推断 / 无字数判据 / **只允许一处断定完成** / 必须从库里重读 |

**修改的既有测试**：0 个（本轮）。

**反向测试已实际注入验证**（不是只看断言存在）：
- 注入 `if agents_claim_done: return "COMPLETED"` → `test_no_module_infers_completion_from_a_claim` **变红** ✅
- 注入第二处 `task.status == TaskStatus.COMPLETED` 判定 → `test_completion_is_authoritative_only_in_one_place` **变红** ✅
- 二者均已还原，之后 48 项全绿。

**未删除任何负向测试 / 未 skip / 未 xfail / 未弱化断言。**

---

## G. Production Experiment

- ❌ **本轮没有调用真实 API**（整条链不经过 Brain）；
- ❌ **本轮没有启动 heterogeneous production experiment**；
- ❌ 没有修改 `finish_reason=length` 行为；
- ❌ 没有修改 Runtime → ResolvedConfig；
- ❌ 没有修改 CognitiveContext / Agent Action System / Commerce 模型。

仍然存在的那条**已知限制**（上一轮报告已记）：`main()` 的 120 分钟真实退出**未被观测** —— 本轮同样没有跑。Runner 正常退出目前是**单元级**证据（`_try_complete_task → "COMPLETED"` + Task 真 COMPLETED + `exit_reason` 分支绑定）。

---

## H. Git

**提交前检查**

```
$ git diff --check
（无输出）✅ 无空白错误

$ git status --short          # 源码/测试范围
 M core/task.py
 M core/task_execution.py
 M core/task_shared_context.py
 M experiments/heterogeneous_production/production.py
 M main.py
 M services/task_execution_service.py
 M services/task_handlers.py
 M services/task_message_mapper.py
 M tests/test_task.py
?? tests/test_task_completion_acceptance.py

$ git diff --stat
 11 files changed, 1347 insertions(+), 40 deletions(-)
```

**暂存区只加入明确文件**（10 个）—— 已确认其中**没有** `*.db` / `*.db-wal` / `*.db-shm` / `.env` / `results/` / `*.log`：

```
M core/task.py                              M services/task_handlers.py
M core/task_execution.py                    M services/task_message_mapper.py
M core/task_shared_context.py               M main.py
M experiments/.../production.py             M tests/test_task.py
M services/task_execution_service.py        A tests/test_task_completion_acceptance.py
```

**`experiments/` 历史产物**：`hetero.db` / `novel.db` / `*-wal` / `*-shm` / `results/*.md|json|log` **全部未加入**，也**未删除、未修改**。

**提交后**

```
$ git log --oneline -3
51af6d5 fix: close completion acceptance boundary semantics
b7489a1 refactor: finalize canonical configuration
fe22a21 refactor: consolidate configuration into canonical config

$ git status --short -- . ':!experiments'
（空）✅ 源码/测试工作树干净
```

`b7489a1` **未被 squash、未被修改** —— 是新增一个独立 commit。

---

## 一句话结论

> **`CREATED → IN_PROGRESS` 现在只对「没有商业意图」的任务成立**（`budget` / `offers` / `agreed_price` 三者皆无），
> 而 `Root/Commerce` 的**结构性**区分在 V1 仍是 `UNAVAILABLE` —— 这一点已用测试记录，没有靠新增字段掩盖。
> **Stage 收尾只影响 Runner 自己驱动的那个 Stage**（1 Task : N Stages），
> **Proposal 身份以消息信封为权威**，而**完成判据全仓只有一套**（读回持久化的 `Task.status`）。
