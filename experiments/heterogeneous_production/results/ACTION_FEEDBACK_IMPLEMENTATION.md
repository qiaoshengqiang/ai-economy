# Action Feedback 闭环实现报告

**状态**：`IMPLEMENTED` · **未 commit** · 未启动任何生产实验 · 未调用真实 LLM API
**前置审计**：[`ACTION_FEEDBACK_AUDIT.md`](ACTION_FEEDBACK_AUDIT.md)

---

## 1. 修改了哪些文件

| # | 文件 | 状态 | 行数变化 |
|---|---|---|---|
| 1 | [`actions/workspace_write.py`](../../../actions/workspace_write.py) | **新增** | +168 |
| 2 | [`tests/test_action_feedback_loop.py`](../../../tests/test_action_feedback_loop.py) | **新增** | +624 |
| 3 | [`cognition/context.py`](../../../cognition/context.py) | 修改 | +77 / −3 |
| 4 | [`experience/store.py`](../../../experience/store.py) | 修改 | +20 / −7 |
| 5 | [`actions/__init__.py`](../../../actions/__init__.py) | 修改 | +14 / −3 |
| 6 | [`production.py`](../production.py) | 修改 | +157 / −16 |

**一个文件都没多改**：

```text
 M actions/__init__.py
 M cognition/context.py
 M experience/store.py
 M experiments/heterogeneous_production/production.py
?? actions/workspace_write.py
?? tests/test_action_feedback_loop.py
```

下列文件**逐字节未动**（已用 `git status` 在对应路径上验证为空）：
`services/`（含 `workspace_gateway.py` / `artifacts.py`）· `agents/` · `main.py` ·
`config/` 与 `config/config.yaml` · `stage/` · `communication/` · `delegation/` ·
`budget/` · `selfmodel/` · `reflection/` · `core/` · `storage/` · `experiments/novel_production/`。

> 🔴 **Workspace Gateway 一行都没改** —— Core v1 是冻结的（ADR-0029/0030/0031）。
> 见 §8「已知未解决问题 ①」。

---

## 2. 每个修改的目的

### M1 · `cognition/context.py::_experience_detail()` —— 让 Context 渲染出「对什么做了什么」

**问题**：`record_action_result()` 一直把 `parameters`（path / write_mode）和
`output`（revision）存进数据库，旧渲染器却只输出 `feedback → error → action_type`。

**改动**：按 AST 语义逐字段渲染**真实存在**的键，缺哪个就少渲染哪一段。

```text
旧： [action_result] failed: error=…
     [action_result] succeeded: action=workspace_write          ← 连文件都没有

新： [action_result] failed: action=workspace_write target=plot/three_act_structure.md
       write_mode=create code=already_exists error=…已存在 —— CREATE 不会覆盖它…
     [action_result] succeeded: action=workspace_write target=plot/outline.md
       write_mode=create revision=1 chars=18
```

**纪律**：只渲染库里真实存在的字段（`revision` / `previous_revision` / `mode` /
`previous_chars` / `appended_chars` / `chars` / `changed` / `observed_state` 有则渲染，
无则跳过）—— **不推断、不补默认值、不创造 Gateway 没给出的事实**。
新增 `_render_value()` 用 JSON 而非 Python `repr` 渲染 dict/list。

### M1b · `experience/store.py::record_action_result()` —— 把 Executor 给的错误码带上

**问题**：`ActionResult.metadata["code"]`（机器可读的失败码）只活在内存里。

**改动**：`code` 非空时写入 `result["code"]`；为空时**不写这个键** ——
没有 code 的旧记录形状**一个字节都不变**（向后兼容）。

### M2 · `actions/workspace_write.py`（新增）—— `WorkspaceWriteExecutor`

- 接受**注入的** `write_fn`（鸭子类型），**不 import `services/`**；
- `gateway` / `workspace_id` 由组合根**构造注入**（与 `StageControlExecutor(store)` 同手法），
  所以 `ActionIntent.parameters` 里只有 `path` / `content` / `write_mode`；
- **不改写 write_mode、不自动重试、不改路径** —— 失败就是失败；
- SUCCESS / FAILED **都**返回结构化 `ActionResult`（失败时 `output=None`，
  事实放在 `error` 与 `metadata`）。

`actions/__init__.py` 导出 `WorkspaceWriteExecutor` / `ACTION_WORKSPACE_WRITE`，
并补导出 `new_intent_id`（供 runner 造 intent）。

### M3 · `production.py` —— 写操作改走 ActionDispatcher，结果落成 Experience

- 新增 `_action_seam(rt)`：装配 `ActionDispatcher([WorkspaceWriteExecutor(write_artifact, …)])`
  + `ExperienceStore(rt.economy.db)`（与 `main.py` 给 `CognitiveContextBuilder` 的**同一个库**）；
- 新增 `_record_action_experience()`：`ActionResult → Experience`，**原样记录，不做解读**；
- `_turn` 的写分支由 `write_artifact(gw, …)` 改为
  `ActionIntent → dispatcher.dispatch(...) → ActionResult → turn["write"] + turn["experience"]`；
- **成功与失败都记录**；`dispatcher is None` 时**直接抛错**，不静默绕过 Seam。

**未触碰**：`try/except/finally`、退出条件、Session 硬限、成本记账、
`_print_turn`、`log` 结构 —— `git diff` 逐行确认过（§7）。

### M4 · `production.py::_workspace_facts()` —— 环境事实带上 revision

`gateway.list()` **本来就返回** `type` / `revision` / `effective_controller` /
`effective_lock_holder`（`services/workspace_gateway.py:433-440`），旧实现只取 `name`。
新增 `_describe_entry()` 把它们渲染出来，**全部来自 Gateway 已有字段**，不新增事实。

```text
旧： /plot/  负责人=novel_plot_architect（你的命名空间）  内容: three_act_structure.md
新： /plot/  负责人=novel_plot_architect（你的命名空间）  内容: three_act_structure.md（file, R2, controller=novel_plot_architect, lock=novel_plot_architect）
```

### M5 · 两处「零痕迹」

| 缺口 | 修法 | 位置 |
|---|---|---|
| **`write_mode` 过 Gateway 即丢** | 现在 `write_mode` 作为 `intent.parameters` 进入 `Experience`，并由 M1 渲染进下一轮 Context | `production.py::_turn` + `cognition/context.py` |
| **checkpoint / workspace observation 不回灌** | `_run_session` 把 `st.latest_checkpoint(stage.stage_id)` 传给 `render_stage(checkpoint=…)`，并把 `checkpoint_in_context` 记进 session log 作为证据 | `production.py::_run_session` |

> ⚠️ `workspace_revisions.change_type` 仍然是 `CREATE` / `EDIT`，
> **APPEND 与 REPLACE 在持久层依然不可区分** —— 那是 Gateway 的资源级语义，
> **没有改**（Core v1 冻结）。现在可区分的地方在 **action 层**（`experiences`）。

---

## 3. `ActionResult` 从哪里进入 `Experience`

**唯一入口**（生产路径）：

```text
experiments/heterogeneous_production/production.py
  _turn()                                          第 539 行
    ├─ action_intent = ActionIntent(action_type=ACTION_WORKSPACE_WRITE, …)
    ├─ action_result = dispatcher.dispatch(action_intent)          ← ActionResult
    └─ turn["experience"] = _record_action_experience(
             experience_store, aid, action_intent, action_result)  ← 第 561 行
                                     │
                                     ▼
  _record_action_experience()                      第 351 行
    └─ store.record_action_result(agent_id, intent, result)
                                     │
                                     ▼
  experience/store.py::ExperienceStore.record_action_result()   第 141 行
    └─ result = {success, output, error, action_type, parameters[, code]}
       → self.record(agent_id, SOURCE_ACTION_RESULT, …)  → INSERT INTO experiences
```

**第二条（既有的、架构路径）入口**：`agents/base_agent.py:384`
（在 `BaseAgent.act()` 里）—— 本次**未改动**，两条入口现在写同一张表。

**关键性质**：**成功与失败都记**。`empty_content` / `bad_path` / `bad_mode`
这类**根本没到 Gateway** 的失败（Artifact 层就 return 了，`workspace_audits` 里没有任何一行）
现在也有痕迹了 —— 这是审计 §4「EMPTY_CONTENT 零持久痕迹」的补法。

---

## 4. `Experience` 如何进入 `CognitiveContext`

**没有任何新接线** —— 闭环靠 `main.py` **既有**的组装自动成立：

```text
main.py:744   experience_store = ExperienceStore(economy.db)          ← 同一个库
main.py:824   context_builder = CognitiveContextBuilder(
                  self_model,
                  experience_store=experience_store,        ← 已接
                  economic_builder=economic_builder, …)
main.py:854   brain = Brain(…, context_builder=context_builder,
                                default_context_query=default_context_query)
                  其中 main.py:838  default_context_query = {}   ← 键：{} 不是 None
                                     │
   ── 下一轮 ────────────────────────┘
agents/brain.py:347   if self.context_builder is not None and query is not None:
agents/brain.py:349       ctx = self.context_builder.build(self.settings.agent_id, **{})
cognition/context.py:438  experiences = self.experience_store.retrieve_relevant(
                              agent_id, world=None, domain=None, situation=None, limit=5)
cognition/context.py:298  relevant_experiences → to_text() → _experience_block()
agents/brain.py:354       effective_system = f"{rendered}\n\n{effective_system}"
                          → router.generate(..., system=effective_system, …)
```

**为什么不用改 `CognitiveContextBuilder`**：

- `retrieve_relevant()` 已存在，且 `default_context_query = {}` 时
  `world/domain/situation` 全 `None` → **不过滤**，按 `(-relevance, -created_at)` 取**最新 5 条**；
- `relevant_experiences` 已经是 `CognitiveContext` 的字段，`to_text()` 已经渲染它；
- 所以**只要 Experience 落了库，下一轮必然被取到**。
  这也意味着修复是**增量**的：新记录立刻生效，老记录格式不变。

---

## 5. 最终 LLM 输入在哪里验证

**不是** `assert context.action_result is not None`。测试把一个 RecordingProvider
接到**真实的 `Brain`** 上，把 `router.generate(system=…)` 收到的字符串**抓回来**：

```text
tests/test_action_feedback_loop.py::RecordingProvider.generate(messages, system, **kw)
tests/test_action_feedback_loop.py::RecordingRouter.generate(...)
tests/test_action_feedback_loop.py::llm_input(rig, agent) → (system, brain.last_context_stats)
```

`llm_input()` 的接线与 `main.py` 同构（`CognitiveContextBuilder(None, experience_store=…)`
+ `default_context_query={}`），**全程不联网**。

实测输出（复刻真实事件：`plot_architect` 的 CREATE 成功 → CREATE 撞车）：

```text
— Context about myself (for my own judgement; not instructions) —

Relevant experiences I currently have access to:
- Experience ID: exp_85435ef39c23
  [action_result] failed: action=workspace_write target=plot/three_act_structure.md write_mode=create code=already_exists error=plot/three_act_structure.md 已存在 —— CREATE 不会覆盖它。想替换请显式用 write_mode=replace。
- Experience ID: exp_8233460ce5a2
  [action_result] succeeded: action=workspace_write target=plot/three_act_structure.md write_mode=create revision=1 chars=18
```

被验证的完整链路：

```text
WorkspaceWriteExecutor → write_artifact → WorkspaceGateway
  → ActionResult → ExperienceStore.record_action_result → SQLite
  → CognitiveContextBuilder.retrieve_relevant → to_text()
  → Brain.generate → **RecordingProvider 收到的 system**   ✅ 断言在这里
```

---

## 6. 测试结果

### 新增文件：`tests/test_action_feedback_loop.py`（**17 项**）

**正向 7 项**（`TestResultReachesNextLlmInput` / `TestRepeatedCreateEvidence`）

| 测试 | 场景 | 断言（下一轮 LLM 输入里必须出现） |
|---|---|---|
| `test_01` | CREATE 已存在文件 | `[action_result] failed` + path + `write_mode=create` + `code=already_exists` + `已存在`；且 `selected_experiences ≥ 1`、`failed_experiences ≥ 1` |
| `test_02` | 锁在别人手里 | `code=locked_by_other` + 文件名 |
| `test_03` | 空内容被拒 | `code=empty_content` + 文件名 + `内容为空`（**Gateway 里零痕迹**的那一种） |
| `test_04` | CREATE 成功 | `[action_result] succeeded` + path + `revision=1` |
| `test_05` | APPEND 成功 | `write_mode=append` + `revision=2` + `previous_revision=1` + `appended_chars` |
| `test_06` | 重复 CREATE（§六） | 事实在，**且没有**任何指令化措辞（扫 `BANNED_RULE_WORDS`）；**不要求** Agent 改用任何策略 |
| `test_07` | 第二轮再撞 | 两次失败事实**同时**可见（旧的没被挤掉） |

**反向 10 项**（`TestReverseTheMechanismIsReal`）

| 测试 | 注入什么 | 必须观察到 |
|---|---|---|
| `r1` | 不调 `record_action_result` | 失败事实消失（成功那次仍在） |
| `r2` | 退回**旧** `_experience_detail` | `code` 与 `write_mode=create` 消失（如实保留：`error` 文本仍在） |
| `r3` | 退回**旧** `_experience_detail` | **成功**时 path 与 revision 消失 |
| `r4` | 退回旧「只取 name」的 `_describe_entry` | 环境事实里的 `R2` / `controller=` 消失 |
| `r5` | 注入 `gw.create/edit/delete` 源码 | AST 守卫报出 3 处违规 |
| `r5b` | 注入 `Task.create(...)`（classmethod） | 守卫**不**误报（真踩到过的假阳性） |
| `r6` | 注入 `"replace"` / `"append"` 兜底字面量 | `actions/workspace_write.py` 不许出现写入模式字面量；注入后 ≥2 处命中 |
| `r7` | 从 `_turn` 挖掉 `dispatcher.dispatch(` / `_record_action_experience(` | 源码守卫报出缺失标记 |
| `r7b` | 同上（分开注入） | 同上 |

**真实注入验证（不是只跑反向测试）**：

把 `cognition/context.py` 的 `_experience_detail` **真的换回旧实现**后运行正向测试：

```text
7 failed, 10 deselected in 0.62s
  FAILED test_01_create_existing_file_is_visible_next_round
  FAILED test_02_locked_write_is_visible_next_round
  FAILED test_03_empty_content_is_visible_next_round
  FAILED test_04_create_success_is_visible_next_round
  FAILED test_05_append_success_shows_the_new_revision
  FAILED test_06_feedback_is_available_but_not_prescriptive
  FAILED test_07_second_round_feedback_is_the_same_kind_of_fact
```

→ 恢复后 `sha256` 与注入前**逐字节一致**（`6d114671bb95…`），注入代码 0 残留。

### 全量测试

```text
./dev.sh test
4083 passed, 2 skipped, 30 deselected, 8 warnings in 182.83s
```

| | |
|---|---|
| 基线（本轮改动前，仓库文档值） | **4066 passed / 2 skipped / 30 deselected** |
| 现在 | **4083 passed / 2 skipped / 30 deselected / 0 failed** |
| 差值 | **+17** = 本次新增的 17 项，**0 回归** |

### 定向 + 架构守卫

```text
./dev.sh test tests/test_action_seam.py tests/test_collaborative_production.py \
  tests/test_experience_reflection.py tests/test_reflection_production.py \
  tests/test_cognition_context.py tests/test_economy_awareness.py \
  tests/test_artifact_write_modes.py tests/test_write_semantics.py \
  tests/test_v1_scope_guards.py tests/test_service_layer_guards.py \
  tests/test_design_simplification_guards.py tests/test_workspace_composition_guards.py \
  tests/test_llm_output_contract.py
482 passed, 2 warnings in 8.58s
```

### SQLite integrity

```text
experiments/heterogeneous_production/data/hetero.db   ok
experiments/novel_production/data/novel.db            ok
```

停止时快照的行数与 mtime **完全未变**：
`audits=34 · llm_calls=30 · experiences=0 · messages=24 · resources=16`，`hetero.db` mtime 仍为 `19:56`。

### 未做的事（§七）

✅ 未启动 heterogeneous production ✅ 未调用真实 LLM API ✅ 未 commit

---

## 7. `git diff` 复核（`production.py` 是否被字符串替换搞坏）

`git diff` 逐行确认：**`try` / `except Exception` / `finally` / 退出原因 /
Session 硬限 / 成本记账 / `log` 结构 全部未变**。改动集中在 6 个 hunk：

```text
@@  -47,6 +47,10   仅新增 4 行 import，原有 import 未动
@@ +308,66        仅新增 _action_seam() / _record_action_experience() 两个函数
@@ -313,6 +377,8  新增 1 行调用 + 1 行注释
@@ -322,14 +388,23  render_stage 增加 checkpoint= 参数；s_log 增加一条证据键
@@ -378,7 +453,8  _turn 签名追加两个 keyword-only 参数（默认 None，向后兼容）
@@ -442,19 +518,49 写分支：write_artifact 直调 → Dispatcher + Experience
@@ -486,6 +592,34 新增 _describe_entry()；_workspace_facts 改用之
```

`_turn` 里现在**没有任何**对 `gateway.create/edit/...` 的直接调用
（`grep` + AST 守卫 `r5` 双重确认）；`write_artifact` 只剩一处出现，
即**作为注入的 `write_fn`**（`_action_seam`），不是直接调用。

---

## 8. 已知未解决问题

### ① `STALE_REVISION` 的 `current_revision` / `LOCKED` 的 `lock_holder` 仍然到不了 Agent

`services/artifacts.py::_fail()` 只保留了 `code` / `message` / `gateway_code`，
把 Gateway 已经给出的结构化字段（`current_revision` / `provided_revision` /
`lock_holder` / `parent_effective_lock`）**丢掉了**。

- **没修**：这需要动 `services/artifacts.py`（甚至 Gateway），
  超出「只补反馈闭环」的范围 → 我没有静默扩大 scope。
- **影响**：Agent 现在知道「锁在别人手里」，但**不知道是谁**；
  知道「版本过期」，但**不知道当前是 R 几**（只能重新 `read()`——可它**没有 READ 动作**）。
- **建议**：作为下一步单独批准。

### ② APPEND / REPLACE 在 `workspace_revisions` 里仍不可区分

`_replace` 与 `_append` 都走 `gateway.edit` → `change_type="EDIT"`。
action 层的 `write_mode` 现在有痕迹了（在 `experiences` 里），
但**资源级**历史仍分不出来。Gateway Core v1 冻结，**未改**。

### ③ 生产 runner 仍然把 `write_mode` 缺省成 `replace`

`production.py` 保留着原有的 `mode = art["write_mode"] or MODE_REPLACE`。
`services/artifacts.py` 的模块 docstring 明确写「**不猜 Agent 的意图：
write_mode 必须由 Agent 显式给出**」，而这行恰好就是在猜。

- **没改**：不在 M1–M5 清单里，且改它会改变 Agent 可观察的行为 →
  **请你决定**。现在的补偿是：Experience 里记的是**实际生效的** mode，
  所以这个「悄悄降级」在下一轮 Context 里**看得见**。

### ④ `BANNED_INTERNAL_TOKENS` 从未被执行

`cognition/context.py:70` 定义了它并导出，但**没有任何测试使用**它。
这意味着「渲染文本里不许出现 `agent_id` / `.db` / `SELECT`」这条纪律目前**只是注释**。
本次没有引入新的泄漏（`test_experience_id_is_business_id_not_storage_detail` 仍然通过），
但建议补一个真正执行它的守卫。

### ⑤ `Observation` 仍然是**概念**，不是实体

`experience/models.py:35 SOURCE_OBSERVATION` 与 `stage/models.py:164`
的注释描述了 `Feedback → Stimulus/Observation → Agent Cognition`，
但 `stage/store.py:260 add_feedback()` **没有任何生产调用方**（`stage_feedback = 0 行`）。

- 本次目标就是「**先做最小闭环**」，所以没有实现它；
- 现在 `ACTION → RESULT → EXPERIENCE → CONTEXT → LLM` 通了，
  `FEEDBACK → OBSERVATION` 那条链是**下一个独立缺口**。

### ⑥ 闭环的**效果**尚未在真实实验中验证

链路已通、测试已证，但「Agent 到底会不会因此少撞几次 `CREATE`」**只能靠真实实验回答**。
按你的要求**没有启动**。

> 🔒 边界重申：系统现在**让 Agent 知道发生了什么**，
> **不规定**它下一步必须做什么 —— `r6` 把这条钉住了
> （Executor 不许出现 `create` / `replace` / `append` 字面量）。

---

## 附：改动未覆盖的边界（明确声明）

| 项 | 状态 |
|---|---|
| Self Model / Reflection | **未改**（`reflection/`、`selfmodel/` 零改动） |
| Economy / Ledger / Wallet | **未改** |
| Delegation | **未改** |
| Stage / Checkpoint 语义 | **未改**（只**读取** `latest_checkpoint()` 并交给既有的 `render_stage`） |
| Communication / Mailbox | **未改** |
| Agent State | **未改** |
| 实验任务定义（Demand / AGENTS / 预算 / Stage Goal） | **未改** |
| 模型配置（`agents/*/config.yaml`、`config/config.yaml`） | **未改** |
| Workspace 权限 / Lock / Revision 语义 | **未改**（Gateway 零 diff） |
| Coordinator / WorkflowEngine / DecisionEngine | **未新增**（`actions/` 的两个既有 AST 守卫生效） |
