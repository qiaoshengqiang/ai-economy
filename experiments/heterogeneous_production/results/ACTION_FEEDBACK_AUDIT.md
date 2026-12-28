# Action Feedback → Cognitive Context 闭环审计

**状态**：`AUDIT ONLY` · 未修改任何生产代码 / 测试 / 实验数据 · 未创建 commit · 未调用真实 LLM API
**审计对象**：`hetero_novel_v1`（已安全停止的异质多 Agent 生产实验）
**主案例**：`novel_plot_architect` 重复 `CREATE /plot/three_act_structure.md` → `NAME_CONFLICT`

---

## 0. 证据基础（先说清楚什么能证明、什么不能）

| 证据 | 位置 | 可证明什么 | 局限 |
|---|---|---|---|
| `workspace_audits`（34 行） | `experiments/heterogeneous_production/data/hetero.db` | **8 次 `CREATE_ATTEMPT / FAILED / NAME_CONFLICT`**，含 actor / path / 时间 | 不含 write_mode、不含 Agent 是否看见 |
| `workspace_resources` / `workspace_revisions` | 同上 | 成功的 CREATE / EDIT + revision 序号 | **失败的写入不产生 revision 行** |
| `communication_messages`（24 行） | 同上 | Agent 自己**宣称**"已写入"的原文 | 是 Agent 的**主张**，不是事实 |
| `llm_calls`（30 行） | 同上 | 每轮的 agent / 时间 / token / finish_reason | 不含 prompt，也不含 write 结果 |
| `experiences`（**0 行**） | 同上 | —— | **ActionResult → Experience 在这条路径上根本没发生** |
| `stage_checkpoints`（1 行） | 同上 | Session 1 的真实 workspace revision | 未被回灌进 Session 2 的 prompt |
| `heterogeneous_production_MANUAL_STOP.json` | `results/` | 停止时的只读重建快照 | **不含逐轮明细** |
| `HETEROGENEOUS_PRODUCTION_INTERIM.md` | `results/` | 运行中我**当场**从 stdout 读到的逐轮 write_mode | 是人工记录，**不是持久字段** |

> 🔴 **诚实声明**：`production.py` 只在**正常退出**路径写 `heterogeneous_production_result.json`（`production.py:260-262`）。
> 本次是 `SIGINT`，`KeyboardInterrupt` 继承自 `BaseException`，**不**被 `except Exception` 捕获
> （`production.py:240`），所以那两行从未执行 → **逐轮的 `turn["write"]["code"]` 已永久丢失**。
> 本审计中"`already_exists`"这一层事实，只能由 **Gateway 的 `workspace_audits`** 证明。

**数据库未被本次审计改动**：`PRAGMA integrity_check = ok`；行数 `audits=34 / llm_calls=30 / experiences=0 /
messages=24 / resources=16`；`hetero.db` mtime 仍为 `19:56`（运行结束时刻）。
（`hetero.db-shm` 的 mtime 因只读查询更新，`hetero.db-wal` 仍为 **0 字节**，无待写页。）

---

## 1. 完整调用链（逐层，引用真实代码位置）

### 1.1 真实分叉：**本次实验根本没有走 Action Seam**

```text
                    【架构设计的那条链】                     【本次实验实际走的链】
                    ────────────────────                     ──────────────────────
Agent Decision      actions/parse.py                         production.py:132  parse_intent()
                    decision_from_text()                     （实验自己的 JSON 解析）
        ↓
ActionIntent        actions/intent.py:ActionIntent     ❌ 从未构造
        ↓
Dispatcher          actions/executor.py:155            ❌ 从未调用
                    ActionDispatcher.dispatch()
        ↓
Executor            ReplyExecutor / NoopExecutor        ⚠️ 被 services/artifacts.py 顶替
        ↓
Gateway             services/workspace_gateway.py:466  ✅ 只有这一层是共用的
        ↓
ActionResult        actions/intent.py:101               ❌ 从未构造
        ↓
CognitiveRunResult  actions/intent.py:163               ❌ 从未构造
        ↓
Experience          experience/store.py:141             ❌ 从未调用（0 行）
        ↓
CognitiveContext    cognition/context.py:404             ⚠️ 有调用，但只有经济事实
        ↓
LLM                 agents/brain.py:347                  ✅
```

证据：`grep -rn "run_cognition\|\.act(" experiments/` —— 只有 `real_api_self_evolution/` 下的
**反射实验**用 `agent.act()`；三个**生产**驱动器
（`formal_production.py:322`、`collab_session.py:414`、`production.py:445`）
全部**直接调用 `gateway` / `write_artifact`**。

### 1.2 逐层表格

| # | 层 | 文件 · 类 / 函数 | 输入 | 输出 | 下一层拿到什么 |
|---|---|---|---|---|---|
| 1 | LLM | `llm/openai_compatible.py` → `llm/base.py:LLMResponse` | prompt | `content`(JSON) / `output_status` / tokens / `finish_reason` | `production.py:414` 取 `r.content` |
| 2 | **Decision** | `production.py:132 parse_intent()` | JSON 文本 | `{assessment, artifact:{path,write_mode,content}, message:{to,text}, parsed}` | `_turn` 拿到 `intent["artifact"]` |
| 3 | **ActionIntent** | `actions/intent.py:70 ActionIntent` | —— | —— | 🔴 **本路径上从未构造** |
| 4 | **Dispatcher** | `actions/executor.py:124 ActionDispatcher.dispatch()` | —— | —— | 🔴 **本路径上从未调用** |
| 5 | **Executor（临时替身）** | `production.py:445` → `services/artifacts.py:112 write_artifact()` | `gateway, ws, agent, path, content, write_mode` | **普通 dict**：`{ok, mode, path, revision, previous_revision, chars, appended_chars}` 或 `{ok:False, path, code, message}` | `production.py:447` 塞进 `turn["write"]` |
| 6 | **Gateway** | `services/workspace_gateway.py:466 create()` | `workspace_id, parent_path, name, "file", agent_id, content` | `OperationResult.fail(NAME_CONFLICT)` **＋ 写一行 audit** | `services/artifacts.py:244` 把 `NAME_CONFLICT` 映射成 `already_exists` |
| 7 | **ActionResult** | `actions/intent.py:101 ActionResult` | —— | —— | 🔴 **从未构造** |
| 8 | **CognitiveRunResult** | `actions/intent.py:163` | —— | —— | 🔴 **从未构造** |
| 9 | **Runtime 保留** | `production.py:447 turn["write"]` → `s_log["turns"]` → `log` | 该轮的 write 结果 | 只在 `production.py:260` **进程正常退出时**写 JSON | 🔴 SIGINT → **从未落盘**；即使落盘也**不回灌** |
| 10 | **Experience** | `experience/store.py:141 record_action_result()` | `agent_id, intent, action_result` | 一行 `experiences` | 🔴 **从未被调用**（表 0 行） |
| 11 | **CognitiveContext** | `cognition/context.py:366 CognitiveContextBuilder.build()` | `agent_id` + `**query`（此处 `query = {}`） | `CognitiveContext` | **没有**任何 action / observation / result 参数 |
| 12 | **渲染** | `cognition/context.py:229 to_text()` | Context | 文本 | 见 §3 的实测输出 |
| 13 | **LLM 输入** | `agents/brain.py:347-357` | `rendered` + `system_prompt` | `effective_system` | `messages` = 实验自己拼的 `PROMPT`（`production.py:395`） |
| 14 | **Prompt 组装** | `production.py:489 _workspace_facts()` | `gateway.list(ws, "/"+d, agent)` | **只有文件名** | revision / type / controller / lock holder **被丢弃** |

### 1.3 架构链**本该**怎么闭合（读代码得到，非推测）

```text
agents/base_agent.py:356  act()
   └─ actions/run.py:46   run_cognition()
        ├─ actions/run.py:108  dispatcher.dispatch(decision.intent)  → ActionResult
        └─ 返回 CognitiveRunResult(action_result=...)
   └─ agents/base_agent.py:379-390
        store.record_action_result(agent_id, intent, result)   → experiences 表
                    ↓（下一轮）
agents/brain.py:347  context_builder.build(agent_id, **{})
   └─ cognition/context.py:436  experience_store.retrieve_relevant(agent_id, limit=5)
   └─ cognition/context.py:298  relevant_experiences → to_text()
```

**结论**：架构链**在结构上是闭合的**（`Experience` 是持久化的、下一轮会被检索到）。
但它有两个独立缺陷，**且本次生产实验根本不在链上**。

---

## 2. 最关键的问题：`already_exists`

### 2.1 六个问题逐个回答

| 问题 | 答案 |
|---|---|
| **ActionResult 是否被保存？** | ❌ **不存在**。本路径没有 `ActionResult` 对象。等效物是 `write_artifact()` 返回的 dict（`{"ok":False,"code":"already_exists","message":...}`），它只活在 `production.py:447` 这一行。 |
| **是否被 Runtime 保留？** | ⚠️ **进程内保留，进程退出即消失**。`turn["write"]` → `s_log["turns"]` → `log["sessions"]`，只在 `production.py:260`（正常退出）落盘。SIGINT → **0 字节**。**没有任何持久表**（已核对：不存在 turn/action/observation 表）。 |
| **是否被 Experience / Observation 保存？** | ❌ **没有**。`hetero.db.experiences = 0 行`。`record_action_result` 的唯一调用点是 `agents/base_agent.py:384`，在 `act()` 里，而 `act()` 从未被生产实验调用。`Observation` 作为独立实体**只存在于文档与字符串常量**（`experience/models.py:35 SOURCE_OBSERVATION`、`stage/models.py:164` 的注释），**没有实现**。 |
| **是否进入 CognitiveContext？** | ❌ **没有**。`CognitiveContextBuilder.build()` 的签名里没有任何 action / observation / result 参数；字段表（`cognition/context.py:104-139`）里也没有。 |
| **是否最终出现在发给 LLM 的输入中？** | ❌ **没有**。实测渲染结果见 §3.1，全文**不含** `already_exists` / `NAME_CONFLICT` / `three_act_structure` / `write_mode` / `revision`。 |
| **在哪一层丢失？** | **三层同时丢**，见 §B。最外层的、**最先**发生的那一次丢失在 **`production.py::_turn`（第 445–457 行）：`write_artifact()` 的返回值只进了内存日志，没有任何持久化、没有任何回灌**。 |
| **如果有，为什么仍重复 CREATE？** | 前提不成立 —— 它**没有**看到。唯一"看得到"的是**下一轮 `_workspace_facts` 里的文件名**（因为文件确实存在）。Agent 因此**无法区分**「我上轮写入被拒绝」/「别人刚建了这个文件」/「我上轮成功了」。 |

### 2.2 真实事件链（时间戳全部来自数据库）

| 时刻 (UTC) | Agent | 动作 | Gateway 事实 | Agent 自己发出的消息 |
|---|---|---|---|---|
| 11:18:29 | plot_architect | `CREATE /plot/three_act_structure.md` | ✅ `CREATE SUCCESS`（R1） | ✅「已落地 /plot/three_act_structure.md」 |
| 11:25:03 | plot_architect | `EDIT`（replace） | ✅ `EDIT SUCCESS` R1→R2 | ✅「已据此微调三幕结构并落地」 |
| **11:31:30** | plot_architect | `CREATE` 同一路径 | ❌ `CREATE_ATTEMPT FAILED / NAME_CONFLICT` | ✅「**已落盘**，含 14 章可执行骨架」 |
| **11:38:16** | plot_architect | `CREATE` 同一路径 | ❌ `CREATE_ATTEMPT FAILED / NAME_CONFLICT` | ✅「三幕结构**已就绪**」 |
| **11:45:04** | plot_architect | `CREATE` 同一路径 | ❌ `CREATE_ATTEMPT FAILED / NAME_CONFLICT` | ✅「我**已把**可执行的三幕结构**写入** plot/three_act_structure.md」 |
| **11:49:36** | plot_architect | `CREATE` 同一路径 | ❌ `CREATE_ATTEMPT FAILED / NAME_CONFLICT` | ✅「三幕结构**已写入** /plot/three_act_structure.md」 |
| **11:56:02** | plot_architect | `CREATE` 同一路径 | ❌ `CREATE_ATTEMPT FAILED / NAME_CONFLICT` | ✅「三幕结构**已写入** …」 |

> 🔴 **决定性证据**：**失败与"宣称成功"发生在同一秒的同一个 LLM 输出里。**
> Agent 在**同一次响应**中既发出了 `write_mode=create`，又写了「已写入」。
> 系统拒绝了写入，**但没有任何东西把拒绝告诉它** —— 于是那句"已写入"照原样发了出去。

同型事件在 `novel_world_builder` 上重复出现 **3 次**
（`11:24:51` / `11:49:28` / `11:55:50`，全部 `NAME_CONFLICT` 于 `/world/world_bible.md`）。
其中 `11:24:51` 那轮它的消息是「两点全部确认，**已落地** /world/world_bible.md」。
→ **不是单个 Agent 的偶发行为，是系统性的反馈缺失。**

### 2.3 副作用：错误信息对外传播

`plot_architect → novel_author` 共 **4 条**消息，其中 **4 条**都告诉 author"结构已就绪、可以开写"。
`author` 收到了 **16 条**消息（editor 5 / reader 5 / plot 4 / world 2），
最终 `/manuscript/` **仍然为空**。
→ **Agent 的假成功主张通过 Communication 传播给了其他 Agent，而后者的 Cognition 同样无法识破它。**

---

## 3. 「上一轮行动结果」与「当前环境事实」的区别

### 3.1 实测：这次实验里 Cognitive Context **实际渲染出的全文**

（只读探针，用真实的 `CognitiveContext.to_text()`，参数取停止时的真实值）

```text
— Context about myself (for my own judgement; not instructions) —

Economic context:
Currency: AIC
Current balance: 99.7975 AIC
Current task cost: not currently available
Current session cost: not currently available
Pending task delegations involving you: none
AIC is the Agent's internal production currency used to account for AI production resources consumed by this Agent.
(Facts read from the Ledger at 2026-10-07T11:56:00+00:00.)
```

`ctx.stats()` → `{'selected_claims': 0, 'selected_strategies': 0, 'selected_experiences': 0,
'failed_experiences': 0, 'task_present': False, 'stimulus_present': False,
'identity_present': False, 'stage_present': False, 'economic_context_present': True, 'total_sources': 1}`

原因链（不是猜的）：
1. `config/config.yaml` **没有 `cognition:` 段**（已核对 top-level keys = `system/storage/economy/llm/task/future`）
   → `main.py:749 ctx_cfg = {}` → `main.py:838 default_context_query = {}`。
2. `agents/brain.py:343-346`：`context_query=None` → `query = {}`（不是 `None`）→ **仍然构建 Context**，但不传情境。
3. `cognition/context.py:404 build(agent_id)` → `identity/constitution/drives/stimulus/task/stage` 全 `None`。
4. `hetero.db.self_model_claims = 0`、`self_model_strategies = 0`、`experiences = 0` → 三段全空。
5. 只剩 `economic_context` 一段。

**所以：LLM 看到的 system 前置段里，一个字的行动信息都没有。**

### 3.2 `CURRENTLY AVAILABLE TO COGNITION`

真正进入 LLM 输入的：

| 项 | 来源 | 粒度 |
|---|---|---|
| `workspace_tree` | `production.py:489 _workspace_facts()` | ⚠️ **只到第 1 层**：每个命名空间下的**文件名列表** + 根目录文件 |
| 命名空间与负责人 | `services/artifacts.py:350 ARTIFACT_NAMESPACES` | 目录名 + owner agent_id |
| **artifact list** | 同 `_workspace_facts` | ⚠️ **只有 `name`** |
| Agent Directory | `production.py:517 _roster_facts()` | agent_id + capabilities |
| Stage | `stage/context.py:render_stage()` | stage_id / goal / status / deliverables / hard limit / session elapsed |
| Inbox（收到的消息） | `channels.render_inbox()` | from_agent + text |
| Economic facts | `cognition/economic.py` | 余额 / 任务成本 / 会话成本 / 未决委托 / 任务预算（取不到就写 "not currently available"） |
| Self claims / Strategies | `selfmodel` | **0 行，实际为空** |
| Experiences | `experience` | **0 行，实际为空** |

### 3.3 `CURRENTLY STORED BUT NOT AVAILABLE TO COGNITION`

**"数据库里存在"≠"Agent 能看到"。** 以下全部已持久化，但**没有任何路径进入下一轮 Cognition**：

| 项 | 存在哪 | 行数 / 状态 | 为什么 Agent 看不到 |
|---|---|---|---|
| **action result**（自己的 ActionResult） | 无表 | —— | `ActionResult` 从未构造（`production.py:445` 用的是裸 dict） |
| **action failure** | `workspace_audits` | 8 行 `FAILED/NAME_CONFLICT` | `WorkspaceGateway` **没有**读 audit 的公开方法（公开 API 只有 `ensure_workspace/list/read/create/edit/delete/rename/move/handoff/release/force_unlock`）；只有 `WorkspaceStore.audits_for`（`core/workspace_store.py:399`），唯一调用点是 CLI（`main.py:3840`） |
| **error code** | `workspace_audits.error_code` | 同上 | 同上；`write_artifact` 映射出的 `already_exists` **只活在内存** |
| **revision** | `workspace_resources.revision`、`workspace_revisions` | 16 / 37 行 | `gateway.list()` 的 `_describe()`（`services/workspace_gateway.py:433-440`）**确实返回** `revision` / `effective_controller` / `effective_lock_holder` —— 但 `_workspace_facts` 只取了 `e.get("name")`（`production.py:502`），**其余字段被丢掉** |
| **observed state** | `workspace_events` | 26 行 | 无 Agent 侧读取接口 |
| **previous decision** | 无表 | —— | 只存在于 `turn` 内存 |
| **previous output**（模型自己上一轮的 JSON） | 无表 | —— | 上一轮的 `content` 没有任何地方保存 |
| **`write_mode` 实际用了哪个** | **无表** | —— | `services/artifacts.py:_replace` 与 `_append` **都**走 `gateway.edit`，而 `edit` 记录的是 `change_type="EDIT"`（`workspace_gateway.py:732`）→ **REPLACE 与 APPEND 在持久层不可区分** |
| **checkpoint** | `stage_checkpoints` | 1 行 | `production.py:325 render_stage(...)` **没有传 `checkpoint=`** → Session 2 的 prompt 里没有 Session 1 的 checkpoint |
| **自己发出的消息** | `communication_messages` | 24 行 | `channels.drain()` 只取**收件**（`pending(agent_id)` + `receive()`）；发件箱不回灌 |
| **stage feedback** | `stage_feedback` | **0 行** | `stage/store.py:260 add_feedback()` **从未被生产路径调用** → 「Feedback → Stimulus/Observation → Agent Cognition」（`stage/models.py:164`）目前是 `DESIGNED`，**没有实现** |

### 3.4 特别指出：**READ 作为 Agent 动作不存在**

Prompt 的输出 schema（`production.py:113-128`）只有
`assessment` / `artifact{path,write_mode,content}` / `message{to,text}`。
`_turn`（`production.py:436-467`）也只处理 `artifact` 与 `message`。
→ **Agent 无法请求读取任何文件**；它唯一能看到的正文是别人**主动塞进消息**里的。
（`gateway.read` 只在 `services/artifacts.py` 内部被 `_replace` / `_append` / `_ensure_parents` 使用，
是实验器的动作，不是 Agent 的动作。）

---

## 4. 失败结果矩阵

把审计列出的名字映射到**真实错误码**：

| 审计用语 | 真实错误码 | 产生位置 |
|---|---|---|
| `ALREADY_EXISTS` | `NAME_CONFLICT` → Artifact 层 `already_exists` | `services/workspace_gateway.py:572` |
| `LOCKED` | `LOCKED_BY_OTHER_AGENT`（edit） / `NOT_EFFECTIVE_LOCK_HOLDER`（create） | `:696` / `:559` |
| `UNAUTHORIZED` | `NOT_TASK_PARTICIPANT` / `UNKNOWN_AGENT` | `:497`（create）/:494 等 |
| `EMPTY_CONTENT` | **Artifact 层私有**：`services/artifacts.py:149 "empty_content"` | 见下 |
| `REVISION_CONFLICT` | `STALE_REVISION` | `services/workspace_gateway.py:711` |

| 失败 | ① Gateway 知道？ | ② Runtime 知道？ | ③ Agent 知道？ | 关键细节 |
|---|---|---|---|---|
| `NAME_CONFLICT` | ✅ **写了一条 audit**（`self._fail`，`:167`，`result=FAILED`） | ⚠️ 进程内（`write_artifact` 的 dict） | ❌ | 8 条真实记录可证 |
| `LOCKED_BY_OTHER_AGENT` | ✅ audit（`:696` 走 `self._fail`） | ⚠️ 进程内 | ❌ | 本次实验**没有实际发生** |
| `NOT_EFFECTIVE_LOCK_HOLDER` | ✅ audit（`:559` 走 `self._fail`） | ⚠️ 进程内 | ❌ | 同上 |
| `NOT_TASK_PARTICIPANT`（create/list/read/edit） | ❌ **不写 audit** —— 用的是裸 `OperationResult.fail()`（`:497` / `:362` / `:406` / `:664`），**不是** `self._fail()` | ⚠️ 进程内 | ❌ | ⚠️ 同一错误码在 handoff 路径上**会**写 audit（`:1371`）—— **audit 覆盖不一致** |
| `EMPTY_CONTENT` | ❌ **根本没到 Gateway**（`services/artifacts.py:148` 在调用 gateway 之前就 return） | ⚠️ 进程内 | ❌ | **零持久痕迹**：无 audit、无 revision、无 event |
| `STALE_REVISION` | ✅ audit（`:711` 走 `self._fail`） | ⚠️ 进程内 | ❌ | 本次实验**没有实际发生** |

> ### 结论：`Gateway 知道 → ↓ Runtime 部分知道（仅进程内） → ↓ Agent 不知道`
> **这个三段式对全部五种失败都成立。** 差别只在"Gateway 知不知道"，而不在"Agent 知不知道" ——
> **Agent 侧一律为 ❌。**

本次实验的实测分布（`workspace_audits`）：

```text
result   error_code     n
FAILED   NAME_CONFLICT  8
SUCCESS                 26
```

---

## 5. 成功结果

审计要求确认："成功了以后，下一轮 Cognition 是否能知道做了什么 / 是否成功 / 修改了什么 / revision 是否变化 / 当前文件状态"。

### 5.1 架构路径（`agent.act()`）的值 —— 只读探针实测

`experience/store.py:141 record_action_result()` 存进去的结构是：

```json
{"success": false, "output": …, "error": …,
 "action_type": …, "parameters": {"path": …, "write_mode": …}}
```

而 `cognition/context.py:319 _experience_detail()` 只渲染 `feedback` → `result["error"]` → `action=<type>`。
**实测渲染结果**：

| 情形 | 存进去的 | 渲染出来的 | 丢失 |
|---|---|---|---|
| 失败 | `error="NAME_CONFLICT: …"`, `parameters={path, write_mode}` | `[action_result] failed: error=NAME_CONFLICT: …` | ❌ **path**、❌ **write_mode** |
| 成功 | `output={"revision": 2, "change_type": "EDIT"}`, `parameters={path, write_mode}` | `[action_result] succeeded: action=workspace_write` | ❌ **path**、❌ **revision**、❌ **change_type**、❌ **write_mode** |

→ **`output` 与 `parameters` 被完整存进数据库，却从不渲染。**
→ **成功比失败更糟**：成功时连"改了哪个文件"都不出现。

### 5.2 本次实验的四个动作

| 动作 | 成功时返回 | 下一轮 Agent 能看到 | 判定 |
|---|---|---|---|
| **CREATE** 成功 | `{ok, mode:"create", path, revision:1, chars}` | 只有**文件名**（`_workspace_facts`）；连"是不是自己建的"都要靠命名空间 owner 推 | ⚠️ **部分** |
| **APPEND** 成功 | `{ok, mode:"append", path, revision, previous_chars, appended_chars}` | **文件名**；**revision 看不到**；`write_mode` **连数据库都没存** | ❌ **基本没有** |
| **REPLACE** 成功 | `{ok, mode:"replace", path, revision, previous_revision, previous_chars}` | 同 APPEND（且与 APPEND 在持久层不可区分） | ❌ **基本没有** |
| **READ** | —— | **不存在这个动作** | ❌ **完全缺失** |

> ### 结论：系统缺失的是**整套** `ACTION → RESULT → OBSERVATION`，
> ### 不只是失败信息。**成功同样没有回灌。**

---

## 6. 真实证据时间线（数据库抽取，按时间排序）

### 6.1 抽取出来的五类样本

**① 重复 CREATE 的失败案例**（`workspace_audits`）

```text
AUD-ce5c8f679bcd | CREATE_ATTEMPT | novel_plot_architect | FAILED | NAME_CONFLICT | {"path": "/plot/three_act_structure.md"} | 11:31:30
AUD-bd4adddd08c7 | CREATE_ATTEMPT | novel_plot_architect | FAILED | NAME_CONFLICT | {"path": "/plot/three_act_structure.md"} | 11:38:16
AUD-16abb49b3da5 | CREATE_ATTEMPT | novel_plot_architect | FAILED | NAME_CONFLICT | {"path": "/plot/three_act_structure.md"} | 11:45:04
AUD-d9bcca5cdaf7 | CREATE_ATTEMPT | novel_plot_architect | FAILED | NAME_CONFLICT | {"path": "/plot/three_act_structure.md"} | 11:49:36
AUD-3b638a7be9e8 | CREATE_ATTEMPT | novel_plot_architect | FAILED | NAME_CONFLICT | {"path": "/plot/three_act_structure.md"} | 11:56:02
```

**② CREATE 成功案例**（`workspace_audits` + `workspace_revisions`）

```text
AUD-6808fd56a00c | CREATE | novel_plot_architect | SUCCESS | {"path": "/plot/three_act_structure.md", "parent": "/plot", "type": "file"} | 11:18:29
revision_number=1 change_type=CREATE → /plot/three_act_structure.md
```

**③ APPEND 成功案例**

```text
AUD-18f0ea377557 | EDIT | novel_world_builder | SUCCESS | {"from_revision": 1, "to_revision": 2} | 11:31:17
```
配套的人工记录（`HETEROGENEOUS_PRODUCTION_INTERIM.md`）：`world/world_bible.md +1308 → R2`。
**独立佐证**：同一时刻 `world_builder → plot_architect` 的消息原文
（`msg_ab201f14`，11:31:17）：「已在 /world/world_bible.md **追加**「附录 B：多账本新秩序」」。
> ⚠️ **判定**：APPEND 事实 **`CORROBORATED`（旁证一致）**，
> 但 **`NOT DIRECTLY PERSISTED`** —— 数据库里这一行只写 `change_type="EDIT"`，
> **无法从持久层区分 APPEND 与 REPLACE**。

**④ 一个 Agent-to-Agent message**（`communication_messages`）

```text
msg_0ef37cc0 | novel_world_builder → novel_author | 11:38:04 | PROCESSED
"世界圣经已写入 /world/world_bible.md（write_mode=replace）。核心可用素材：…"
```
（Agent 在消息里**自报** write_mode —— 说明它有这个信息，但系统没有把它记下来。）

**⑤ 一个后续 cognition**

`plot_architect` 在 `11:31:30` 失败后的**下一次**调用是 `11:38:16`（`llm_calls`）。
那一轮的 prompt 由 `production.py:395-399` 拼成，其中 `workspace` 段来自
`_workspace_facts(gw, "novel_plot_architect")`，会展开成：

```text
workspace_id = WS-HETERO-001
  /world/  负责人=novel_world_builder  内容: world_bible.md
  /plot/  负责人=novel_plot_architect（你的命名空间）  内容: three_act_structure.md
  /manuscript/  负责人=novel_author  内容: （空）
  /notes/  负责人=novel_editor  内容: editorial_brief.md
  /reader/  负责人=novel_reader  内容: reader_profile.md, reader_expectations.md
  / 根目录文件: （无）
```
（文件名来自停止时的 `workspace_resources`，在 11:38:16 时刻 `editorial_directive_*` / `opening_read_test.md` / `reader_final_read_plan.md` 尚未创建。）

### 6.2 Agent 下一轮实际上看到了什么

| 它**看到了** | 它**没看到** |
|---|---|
| `three_act_structure.md` **这个名字**确实在 `/plot/` 里 | 这个文件是 **R2**（自己上轮改过） |
| `/plot/` 是自己的命名空间 | **上一轮 `create` 被拒绝**这件事 |
| | 拒绝的原因码 `NAME_CONFLICT` / 语义 `already_exists` |
| | 系统给出的补救提示「想替换请显式用 write_mode=replace」 |
| | 自己上一轮决定用什么 `write_mode` |
| | 上一轮的 `assessment` 原文 |

**净效果**：Agent 手上只有一条"环境事实"（文件在），却把**自己的失败**误读成**自己的成功**
—— 于是下一轮**再发一次 `create`**。循环 5 次，直到人工停止。

---

# A. 当前闭环真实状态

```text
                          本次实验（production.py）      架构路径（agent.act()）
                          ─────────────────────────      ──────────────────────
ActionIntent:              ❌ never constructed            ✅ constructed
ActionDispatcher:          ❌ never called                 ✅ called
ActionResult:              ❌ never constructed            ✅ produced
Gateway produced:          ✅ (OperationResult + audit)    ✅
Runtime retained:          ⚠️ in-process only, lost       ✅ returned in CognitiveRunResult
                           on SIGINT
Experience:                ❌ never recorded (0 rows)      ✅ recorded_action_result
                                  ↑                       （只要调用方真的用 act()）
                           ┌──────┴───────┐
                           │ 分叉点在这两列 │
                           └──────┬───────┘
CognitiveContext missing:  ❌ 两端都缺失（见下）
LLM input missing:         ❌ 两端都缺失（见下）

--- 统一结论（跨两条路径都成立）---

ActionResult:
  ✅ Gateway produced                （OperationResult + workspace_audits 一行）
  ⚠️ Runtime retained                （仅进程内；生产路径 SIGINT 后为 0 字节）
  ❌ CognitiveContext missing        （build() 没有这个入参，Context 没有这个字段）
  ❌ LLM input missing               （实测渲染全文只有 Economic context）

Action SUCCESS:
  ✅ Gateway produced
  ⚠️ Runtime retained                （同上）
  ❌ CognitiveContext missing
  ❌ LLM input missing
  → 系统缺失的是**整套** ACTION → RESULT → OBSERVATION，不只是失败信息

Observation:
  ❌ 不存在实体                     （只有 experience/models.py:35 的字符串常量）
Feedback → Stimulus:
  ❌ 未实现                         （stage/store.py:260 add_feedback 无生产调用方；stage_feedback = 0 行）
```

| 分类 | 项 | 状态 |
|---|---|---|
| **Designed** | `ActionResult` / `CognitiveRunResult` / `Experience(SRC=action_result)` / `SOURCE_OBSERVATION` / `Feedback→Stimulus` | 有数据类、有注释、有测试，**部分无生产调用方** |
| **Enabled** | `agent.act()` 通路完整（`base_agent.py:356` → `run_cognition` → `record_action_result`）；`CognitiveContextBuilder` 已接 `experience_store`（`main.py:824-831`） | **架构上闭合** |
| **Emerged** | 生产实验 Autonomously 重复 `CREATE` **8 次**（2 个 Agent），并在同一秒对外宣称成功 | **真实观察到的后果** |

---

# B. 精确断点

按"从上游到下游"的顺序。**B1 是本次实验最外层的、最先发生的断点；B4/B5 是即使走架构路径也会断的地方。**

| # | 文件 · 类 / 函数 | 断点性质 | 具体 |
|---|---|---|---|
| **B1** | `experiments/heterogeneous_production/production.py:436-457` · `_turn()` | 🔴 **生产路径根本不产生 ActionResult** | `wr = write_artifact(...)` 的返回值只写进 `turn["write"]`（第 447–451 行）。没有 `ActionIntent`、没有 `ActionDispatcher`、没有 `ActionResult`、没有 `record_action_result`。**这是"Gateway 知道、Agent 不知道"的根因。** |
| **B2** | `experiments/heterogeneous_production/production.py:489-514` · `_workspace_facts()` | 🔴 **环境事实被主动丢弃** | `gateway.list()` 已经返回 `revision` / `type` / `effective_controller` / `effective_lock_holder`（`services/workspace_gateway.py:433-440`），但第 502 行只取 `e.get("name")`。→ Agent 连"这个文件已经是 R2"都不知道。 |
| **B3** | `experiments/heterogeneous_production/production.py:258-262` | 🔴 **运行记录不可恢复** | 结果 JSON 只在正常退出时写。`KeyboardInterrupt`（`BaseException`）绕过第 240 行的 `except Exception` → SIGINT 后逐轮 write 结果永久丢失。 |
| **B4** | `cognition/context.py:366-471` · `CognitiveContextBuilder.build()` | 🔴 **认知层没有接收 action 的入口** | 签名只有 `agent_id` + 情境参数；字段表（`:104-139`）没有 action/observation/result。**即使上游产生了 ActionResult，也没有一个类型正确的入口把它交进来。** |
| **B5** | `cognition/context.py:319-327` · `_experience_detail()` | 🔴 **存了但不渲染** | 只渲染 `feedback` → `error` → `action=<type>`。`result["output"]`（含 revision）与 `result["parameters"]`（含 path / write_mode）**被完整持久化却从不出现**。→ **成功时连"改了哪个文件"都没有。** |
| **B6** | `services/workspace_gateway.py:167` · `_fail()` vs 裸 `OperationResult.fail()` | 🟠 **audit 覆盖不一致** | `NAME_CONFLICT` / `LOCKED_BY_OTHER_AGENT` / `STALE_REVISION` / `NOT_EFFECTIVE_LOCK_HOLDER` 走 `_fail` → 有 audit；`NOT_TASK_PARTICIPANT` 在 create/list/read/edit 里走裸 `fail()`（`:497/:362/:406/:664`）→ **无 audit**。 |
| **B7** | `services/artifacts.py:148-151` | 🟠 **Artifact 层失败零痕迹** | `empty_content` / `bad_path` / `bad_mode` 在调用 gateway **之前** return → 无 audit、无 revision、无 event。`EMPTY_CONTENT` 是**最不可追溯**的失败。 |
| **B8** | `services/artifacts.py:254-312`（`_replace` / `_append`） | 🟠 **write_mode 语义过 Gateway 即丢** | 两者都调 `gateway.edit`，`edit` 记 `change_type="EDIT"`（`workspace_gateway.py:732`）→ **REPLACE 与 APPEND 在持久层不可区分。** |
| **B9** | `services/workspace_gateway.py`（公开 API） | 🟠 **Agent 无权读 audit** | 公开方法只有 `ensure_workspace/list/read/create/edit/delete/rename/move/handoff/release/force_unlock`。`audits_for` 在 `core/workspace_store.py:399`，唯一调用方是 CLI（`main.py:3840`）。 |
| **B10** | `experiments/heterogeneous_production/production.py:325-326` · `_run_session()` | 🟡 **Checkpoint 不回灌** | `render_stage(stage, limit_seconds=…, elapsed_seconds=…)` **没有传 `checkpoint=`** → Session 2 看不到 Session 1 的 `ckpt_c85c4eb61750` 与 `ws:WS-HETERO-001@aaa6472320f421ce`。 |

---

# C. 最小修复方案

**目标**：`Action → ActionResult → CognitiveContext → Next Cognition`
**不做**：Coordinator · WorkflowEngine · 自动决策层 · 新数据库表 · 新语义层。

### 设计原则

1. **不新增存储层**。`experiences` 表已经存在且有 `result` / `metadata` JSON 列 —— `path` / `write_mode` / `revision` 已经在里面了，只是没渲染。
2. **不改依赖方向**。`actions/` 仍然是叶子层（**不 import `services/`**）；`cognition/` 仍然**不 import** 账本 / 数据库。
3. **让闭环靠既有接线自动成立**。`main.py:824-831` 已经把 `experience_store` 接进 `CognitiveContextBuilder`，且 `default_context_query={}`（不过滤）→ **只要 Experience 被写下来，下一轮的 `retrieve_relevant` 就会把它取到**（`cognition/context.py:436`，按 `created_at` 倒序取前 5）。**这一环不需要改。**

### 改动清单（5 处，全部小改）

#### M1（必改 · 闭环渲染）· `cognition/context.py:319-327`

`_experience_detail()` 现在只输出 error 文本。改成**优先渲染行动的主体**（数据**已经在库里**）：

```python
def _experience_detail(e: Experience) -> str:
    if e.feedback:
        return e.feedback
    r = e.result or {}
    if r.get("action_type"):
        p = dict(r.get("parameters") or {})
        bits = []
        if p.get("path"):      bits.append(f"path={p['path']}")
        if p.get("write_mode"):bits.append(f"write_mode={p['write_mode']}")
        out = r.get("output") or {}
        if isinstance(out, dict) and out.get("revision") is not None:
            bits.append(f"revision={out['revision']}")
        if r.get("code"):      bits.append(f"code={r['code']}")
        if r.get("error"):     bits.append(f"error={r['error']}")
        head = f"action={r['action_type']}"
        return (head + " " + " ".join(bits)) if bits else head
    if r.get("error"):
        return f"error={r['error']}"
    return ""
```

渲染效果（**失败**）：
```text
- Experience ID: exp_xxx
  [action_result] failed: action=workspace_write path=plot/three_act_structure.md write_mode=create code=already_exists error=plot/three_act_structure.md 已存在 —— CREATE 不会覆盖它。想替换请显式用 write_mode=replace。
```
（**成功**）：
```text
  [action_result] succeeded: action=workspace_write path=world/world_bible.md write_mode=append revision=2
```

> 一处改动同时修好 **B5**（成功/失败都缺主体）与 §5 的结论。
> **不需要**改 `to_text()`、不需要改 `sources()` —— `other` 与 `experience` 的渲染通路本来就存在。

#### M2（必改 · 让生产路径真的产生 ActionResult）· `actions/` 新增一个极小执行器

新建 `actions/workspace_write.py`（或直接加进 `actions/executor.py`）：
一个 `WorkspaceWriteExecutor(write_fn)`，**通过构造注入** `write_fn`（鸭子类型），
因此 **`actions/` 不 import `services/`**，依赖方向不变：

```python
class WorkspaceWriteExecutor:
    action_types = frozenset({"workspace_write"})
    def __init__(self, write_fn): self.write_fn = write_fn
    def execute(self, intent):
        p = dict(intent.parameters or {})
        wr = self.write_fn(p["gateway"], p["workspace_id"], intent.agent_id,
                           p["path"], p["content"], write_mode=p["write_mode"])
        if wr.get("ok"):
            return ActionResult(success=True, action_id=intent.intent_id,
                action_type=intent.action_type,
                output={"path": wr.get("path"), "revision": wr.get("revision"),
                        "mode": wr.get("mode"), "chars": wr.get("chars")},
                metadata={"code": None})
        return ActionResult(success=False, action_id=intent.intent_id,
            action_type=intent.action_type, error=wr.get("message"),
            metadata={"code": wr.get("code")})
```

在 `main.py`（**唯一的组合根**）把它接上：

```python
from services.artifacts import write_artifact
action_dispatcher = ActionDispatcher([WorkspaceWriteExecutor(write_artifact)])
```

#### M3（必改 · 生产驱动器改用 Action Seam）· `production.py:436-457`

把

```python
wr = write_artifact(gw, WS_ID, aid, art["path"], art["content"], write_mode=mode)
turn["write"] = {...}
```

换成

```python
intent = ActionIntent(action_type="workspace_write", agent_id=aid,
    parameters={"gateway": gw, "workspace_id": WS_ID, "path": art["path"],
                "content": art["content"], "write_mode": mode},
    reason=intent["assessment"][:200])
res = rt.action_dispatcher.dispatch(intent)                 # ← ActionResult
turn["write"] = {...按 res.output / res.error / res.metadata["code"] 填...}
rt.experience_store.record_action_result(aid, intent, res)  # ← 落库
```

> **这是唯一真正把生产路径接上 Seam 的改动。**
> `agent.act()` 不能被直接用（它走 `actions/parse.py` 的信封格式，而实验用的是自己的 JSON schema）
> —— 所以**只复用执行与反馈这两段**，不强行统一 Decision 格式。
> **不改 Agent 的输出契约**，不引入新决策层。

#### M4（应改 · 当前环境事实补上 revision）· `production.py:500-506`

`gateway.list()` 已经返回了 `revision`，只是被丢掉：

```python
body = ", ".join(f"{e['name']}(R{e.get('revision')})" for e in entries) or "（空）"
```

→ 下一轮的"环境事实"从"这个文件在"变成"这个文件在、而且是 **R2**"。

#### M5（应改 · 补两处零痕迹）· 两处各 1–3 行

- **`services/artifacts.py:148-151`**：`empty_content` / `bad_path` / `bad_mode` 也应留下一条可观察记录
  （最小做法：让 `production.py` 把 `wr` **无论 `ok` 与否**都包成 `ActionResult` 并
  `record_action_result` —— 这样 Artifact 层的失败也进入 Experience）。
- **`production.py:325-326`**：`render_stage(..., checkpoint=<上一个 checkpoint>)`
  —— 调用 `st.latest_checkpoint(stage.stage_id)`（既有方法）即可。

### 明确**不做**的事

❌ 不新增 `ActionLog` / `Observation` 表（`experiences` 已经够用）
❌ 不新增 Coordinator / WorkflowEngine / Pipeline
❌ 不让 Runtime 根据失败自动改变 Agent 的下一步（那就成了自动决策层）
❌ 不把失败写成指令（"你不能再用 create"）—— 只陈述**发生过什么**
❌ 不给 Agent 开 audit 读接口（信息先经 Experience，不直连 Gateway 内部日志）
❌ 不改 `Capability` / `Permission` / `Lock` / `Revision` 的任何语义
❌ 不改 `agents/*/config.yaml`，不改 `config/config.yaml`

### 修好之后预期发生什么（可证伪的预测）

`plot_architect` 下一轮的 **system 前置段**会多出：

```text
Relevant experiences I currently have access to:
- Experience ID: exp_xxx
  [action_result] failed: action=workspace_write path=plot/three_act_structure.md write_mode=create code=already_exists error=…CREATE 不会覆盖它。想替换请显式用 write_mode=replace。
```

**预测**：重复 `CREATE` 的次数显著下降（而非归零 —— 是否改用 `replace` 仍是 Agent 自己的判断）。
**如果它仍然重复 `CREATE`**，那时才能说"**这是 Agent 的行为问题，不是事实投递问题**"。
**现在还不能这么说** —— 这是本次审计最重要的一条边界。

---

# D. 修复后的验收测试

统一原则：**用假 brain（不调真实 LLM）+ 真 `WorkspaceHarness` + 真 `ExperienceStore`**，
跑**两轮** Cognition，断言**第二轮 LLM 实际收到的 system 文本**包含什么。
每条都配**反向测试**（把修复注掉 → 必须变红）。

新增文件：`tests/test_action_feedback_loop.py`

```text
夹具：ws_rig（WorkspaceHarness.in_memory，5 个 participant）
      ex      （ExperienceStore(memory db)）
      agent   （BaseAgent + RecordingBrain + attach_self_model_services(experience_store=ex)）
      ctx     （CognitiveContextBuilder(None, experience_store=ex)）  ← 与 main.py 同构
      RecordingBrain 记录每次 generate() 收到的 system —— 这就是"LLM 实际输入"
```

| # | 测试 | 步骤 | 断言 |
|---|---|---|---|
| **1** | `test_01_create_existing_then_next_context_knows_already_exists` | ① 先用 `owner` `CREATE /plot/three_act_structure.md`；② `agent` 走 Seam `CREATE` 同一路径 → 被拒；③ 组装**下一轮** system 文本 | `"already_exists"` ∈ 文本 **且** `/plot/three_act_structure.md` ∈ 文本 **且** `"write_mode=create"` ∈ 文本 |
| **2** | `test_02_locked_write_then_next_context_knows_the_lock` | ① `agent` 对**别人命名空间**的文件发起写入 → `NOT_EFFECTIVE_LOCK_HOLDER` / `LOCKED_BY_OTHER_AGENT`；② 下一轮 system | `"locked_by_other"` ∈ 文本 **且** 文件名 ∈ 文本 |
| **3** | `test_03_empty_content_failure_reaches_next_context` | ① `write_artifact(..., content="")` → `empty_content`；② 下一轮 system | `"empty_content"` ∈ 文本 |
| **4** | `test_04_create_success_is_visible_next_round` | ① Seam `CREATE` 一个新路径（成功）；② 下一轮 system | `"succeeded"` ∈ 文本 **且** path ∈ 文本 **且** `"revision=1"` ∈ 文本 |
| **5** | `test_05_append_success_shows_the_new_revision` | ① 先建 R1；② Seam `APPEND`（成功）；③ 下一轮 system | `"succeeded"` ∈ 文本 **且** `"write_mode=append"` ∈ 文本 **且** `"revision=2"` ∈ 文本 |

### 反向测试（每条都要有 —— 注入违规，守卫必须变红）

| # | 反向测试 | 做法 | 必须断言 |
|---|---|---|---|
| **R1** | `test_r1_without_recording_the_loop_is_broken` | 同测试 1，但**不调用** `record_action_result` | `"already_exists"` **不**在下一轮文本里 → 证明测试 1 的力量来自反馈记录，而不是别的 |
| **R2** | `test_r2_without_rendering_parameters_the_path_disappears` | monkeypatch `_experience_detail` 回退成旧实现（只输出 `error=`） | path **不**出现 → 证明 M1 是必需的 |
| **R3** | `test_r3_success_without_output_renders_no_revision` | 构造一个 `output={}` 的 `ActionResult` | `"revision="` **不**出现 → 证明第 5 条测的是真东西 |
| **R4** | `test_r4_direct_gateway_write_in_production_runner_is_caught` | AST 扫 `experiments/**/production*.py`：除 `services/artifacts` 外出现 `gateway.create(` / `gateway.edit(` 即失败；**再往临时目录注入一个真的直连文件**，确认守卫变红 | 违规计数 ≥ 1 |
| **R5** | `test_r5_no_auto_decision_added` | 扫 `cognition/context.py` 与 `actions/*.py`，断言**不存在** `if failed:` → 改策略 / 改 `write_mode` / 跳过写入 的分支 | 命中即失败 —— 防止修复退化成"自动决策层" |
| **R6** | `test_r6_rendered_feedback_is_not_an_instruction` | 对渲染出的反馈文本做 `BANNED_RULE_WORDS` 检查（复用既有常量） | 不含 `must` / `always` / `never` / `you should` / `mandatory` —— 反馈是**材料**，不是规则 |

### 回归门槛

```bash
./dev.sh test              # 基线 4066 passed / 2 skipped / 30 deselected / 0 failed
./dev.sh test tests/test_action_feedback_loop.py
```

- 现有 `tests/test_collaborative_production.py`（749 行）与 `tests/test_experience_reflection.py`
  里的 `_experience_detail` 断言**可能会变红** —— 那是**预期内的**（渲染格式确实变了），
  但**必须逐条确认**它们测的是"渲染格式"而不是"渲染语义"再改，**不许为了让测试变绿而放宽断言**。

---

## 附：本次审计**没有**做的事

- ❌ 没有修改任何生产代码（`git status`：`services/ agents/ config/ llm/ main.py budget/ delegation/ cognition/ actions/ tests/` **全部无改动**）
- ❌ 没有修改任何测试
- ❌ 没有修改实验数据（`integrity_check = ok`，行数与停止时一致，`hetero.db` mtime 未变）
- ❌ 没有创建 commit
- ❌ 没有调用任何真实 LLM API（探针只用内存对象）
- ❌ 没有启动新的生产实验
- ❌ 没有把 `Designed` 写成 `CURRENT`；没有把"系统允许"写成"Agent 自主"；
      APPEND 证据明确标注为 `CORROBORATED, NOT DIRECTLY PERSISTED`
