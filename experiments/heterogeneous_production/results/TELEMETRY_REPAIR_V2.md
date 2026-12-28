# Production Cognition Telemetry Repair V2 —— 报告

**commit**：`b619a68 fix: correlate cognitive calls with production turn telemetry`
**HEAD 起点**：`9f4a674`
**测试**：**4322 passed, 2 skipped, 30 deselected, 0 failed**（基线 4292，净增 **+30**）

---

## A. Call-site Audit

### `llm_calls` 的写入路径（全仓唯一）

```
llm/recorder.py::LLMCallRecorder.record()      ← 唯一 INSERT 入口
      ↑ 由 agents/brain.py::Brain.generate() 的 try/except 两个互斥分支调用
```

### 调用来源表（**来自实际代码**，不是抄示例）

| 实际调用路径 | 调用 Provider？ | 属于 Cognition？ | 现在的记录方式 | 证据 |
|---|---|---|---|---|
| `production.py::_turn` → `a.generate` | **是** | **是** | `purpose="cognition"` + `cognition_turn_id` + `experiment_run_id` | 全仓唯一的 `a.generate(` 调用点（`production.py:928`） |
| `BaseAgent.generate` → `Brain.generate` | 是 | 由 `call_purpose` 决定 | 透传 purpose / turn_id / run_id | `base_agent.py:347` |
| `Brain.think` → `self.generate` | 是 | **未使用** | —— | 全仓 `.think(` 只有 `brain.py:141` docstring 示例 |
| `run_cognition` → `agent.generate` | 是 | **未使用** | —— | 只被 `BaseAgent.act()` 调用；`production.py` 无 `.act(` |
| `BaseAgent.act` → `run_cognition` | 间接 | 未使用（生产） | 测试里用 | 同上 |
| `Credential preflight` | **否** | 否 | **不伪造 LLM Call** | `brain.py:266-300`：只有 `requires_api_key` / `describe()` / `raise`，**零** generate 调用 |
| `WorkspaceWriteExecutor` | **否** | 否 | —— | `actions/workspace_write.py` 只调 `write_fn` |

**purpose 取值（最小、有限、来自真实路径）**：

| 常量 | 值 | 谁用 |
|---|---|---|
| `PURPOSE_COGNITION` | `"cognition"` | 生产 `_turn` **显式**声明 |
| `PURPOSE_UTILITY` | `"utility"` | 为「确实存在的非认知调用」准备（当前生产**没有**已证实的） |
| `PURPOSE_UNSPECIFIED` | `"unspecified"` | 调用方没声明 → **遥测错误标记**，可被审计查询暴露 |

🔒 **绝不允许**从 `finish_reason` / token 数 / 返回内容反推 purpose（§5.3）。
有测试钉住：`test_purpose_is_not_inferred_from_finish_reason`。

---

## B. Result File Audit

### 结论：**已证明** —— 两次读取不同，真实原因是**两个实验进程在并行运行**

**已证明的事实（硬证据）**：

**① `stage_checkpoints` 里有 **4** 条 session checkpoint（单进程应只有 2 条）**
```
session1 @08:24:46 rounds=8
session1 @08:27:10 rounds=8     ← 重复的 session 1
session2 @08:54:13 rounds=8
session2 @08:57:45 rounds=9     ← 重复的 session 2
```

**② 同一个 Agent 在同一秒出现两条调用**
```
('2026-10-08T08:26:05', 2, 'novel_editor,novel_editor')
```
顺序轮次循环（`for aid in AGENTS: _turn(...)`）**不可能**让一个 Agent 同一秒调两次。

**③ 数量恰好翻倍**
```
per-agent llm_calls: 33,33,33,32,32
per-agent turns    : 17 每个
单 run 应约 17/agent → 2 run = 34 ✅
```

**④ 代码排除法**：全仓只有 1 个 INSERT 入口、1 个 `Brain.generate` 记录点（try/except **互斥**）、1 个生产 `a.generate(` 调用点，且 `preflight_credential` / 写执行器 / `think` / `run_cognition` 都**不**产生调用。

**起因（我的操作失误）**：我先用 `nohup` 启动了一个进程（日志 0 字节），
沙箱里 `ps` 被拒绝（`Operation not permitted`），**无法确认它是否存活**，
于是又启动了第二个托管作业。两者共用同一份 `hetero.db` 与同一个结果文件。

### 未证明的部分

`state`/`run_id` 是**本轮才加的**，所以无法回溯那两次运行的 run id。
我**不声称**能逐条把 163 条调用分给两次运行 —— 我只证明「是两次运行」。

### 关于「是否只是增量更新」

**不是。** `out.write_text(...)` 在 `main()` 里位于 `finally` **之后**、只执行一次，
且 `main()` 只被调用一次。所以单进程的 JSON **不可能**在运行中变化。
两次读取不同 ⇒ 必然有第二个写入者。

### 修复（§3）

| 要求 | 实现 |
|---|---|
| 唯一 `experiment_run_id` | `main()` 生成 `run_<uuid12>`，写进结果与**每一条** llm_call |
| 区分 RUNNING / FINALIZED | 结果带 `state`（本函数只在真正结束时写 `FINALIZED`） |
| 不产生半写入文件 | 先写 `.json.tmp` → `os.replace()` **原子替换** |
| 分析不能只看「文件存在」 | `validate_result_file()` 校验 `state` / `run_id` / `total_wall_limit` / mtime |
| 不加新持久化系统 | 只加了一个 `O_EXCL` 锁文件 `results/.hetero_run.lock` |
| **并发防护** | `_acquire_run_lock()`：活进程持锁 → **拒绝启动**；陈旧锁 → 接管并告知 |

**实测**：分析脚本对历史结果文件现在会**拒绝**：
```
🔴 结果文件不可用，拒绝分析：
   · state=None —— 只有 FINALIZED 才是最终结果
   · 结果文件没有 run_id —— 无法归属到某一次运行
```

---

## C. Telemetry Design

```
production._turn()
   │  cognition_turn_id = f"turn_{RUN_ID}_{agent}_r{round}"
   │  experiment_run_id = EXPERIMENT_RUN_ID
   ↓
BaseAgent.generate(call_purpose=, cognition_turn_id=, experiment_run_id=)
   ↓
Brain.generate(...)
   ├─ 构造 CognitiveContext          → built_ctx
   ├─ _capture_request_evidence(...)  → self.last_request_evidence
   │      （在**最终交给 router 的** messages + effective_system 上取证）
   ├─ recorder.record(...)            → self.last_call_id  ← recorder 返回
   ↓
BaseAgent.generate 回填 self.last_call_id / last_request_evidence
   ↓
_turn 写入 turn JSON：llm_call_id / cognition_turn_id /
                      request_evidence / context.context_snapshot_id
   ↓
llm_calls 表：call_purpose / cognition_turn_id / experiment_run_id
```

| 字段 | 来源 | 传递路径 |
|---|---|---|
| `llm_call_id` | **复用既有** `llm_calls.call_id`（`record()` 已返回） | recorder → `Brain.last_call_id` → `BaseAgent.last_call_id` → `turn["llm_call_id"]` |
| `cognition_turn_id` | 生产 `_turn()` **唯一生成** | 参数透传 → `recorder.record` → DB 列 |
| `call_purpose` | **调用方显式声明** | 同上 |
| `experiment_run_id` | `main()` 生成 | 同上 |
| `context_snapshot_id` | 由**实际渲染文本** sha256 前 16 位派生 | `_RecordingContextBuilder` → `turn["context"]` |

🔒 **没有新增数据库表。** `llm_calls` 只加了 **3 列**（`call_purpose` / `cognition_turn_id` / `experiment_run_id`），
走既有 `COLUMN_MIGRATIONS` 机制；老数据一律 `NULL` —— 「当时没记」就是不知道，**不回填猜测**。

---

## D. Call / Turn Reconciliation

用**隔离的临时 DB** 验证（`tests/test_telemetry_correlation.py`）：

| 要求 | 测试 | 结果 |
|---|---|---|
| 所有 Call 已归类 | `TestA_CallClassification`（5 项） | ✅ cognition / utility / unspecified 三态都有，且 `unspecified` 可被暴露 |
| 「未分类」不被隐藏 | `test_undeclared_purpose_is_flagged_not_hidden` | ✅ 落库为 `unspecified`，**不等于** cognition |
| 所有 Cognition Call 可关联 Turn | `TestC_TurnAssociation::test_turn_id_associates_call_to_turn` | ✅ `call_id == agent.last_call_id`，且 `cognition_turn_id` 匹配 |
| **多对一**能表达 | `test_multi_call_turn_is_expressible` | ✅ 同一 turn 3 条调用都按 turn id 查到，**不报 orphan** |
| Utility Call 不被要求有 Turn | `test_audit_query_separates_cognition_from_utility` | ✅ cognition 全有 turn id；utility 全为 `None` |
| **失败调用**也留痕 | `TestB::test_failed_call_is_traceable` | ✅ `success=0` + error + `last_call_id == row["call_id"]` |
| call_id 唯一 | `TestB::test_call_id_is_unique_and_returned` | ✅ 5 次调用 5 个唯一 id，返回值与 DB 一致 |

### ⚠️ 关于历史的 163 vs 85

**我不声称**「已经用 ID 关联逐条解释了历史那 163 条」——
那时候**还没有** `run_id` / `turn_id`，无法回溯归属。
我证明的是根因（**两次并发运行**，见 §B 的四条硬证据），
以及**从现在起**每个 Call 都能归类、每个 Cognition Call 都能关联 Turn。

---

## E. Final Provider Input

**证据取自最终交给 router 的那两个值**：`messages` + `effective_system`
（`Brain.generate` 里 `self.router.generate(...)` 之前一行）。

```
context_snapshot_id
critical_observation_ids_selected                    ← ctx 关键通道
critical_observation_ids_rendered                    ← 渲染文本里确实出现的
critical_observation_ids_found_in_final_request      ← 🔑 最终请求文本里找到的
final_request_contains_expected_critical_observation
request_sha256_16                                    ← 规范化请求摘要
request_chars
```

🔒 **规范化范围已明确记录**：`_text_of(messages) + "\n" + _text_of(system)`，
其中 `messages` 支持 str / list / Mapping 递归展开。

**测试证据（`TestF_FinalProviderInput`，4 项）**：

| 测试 | 断言 |
|---|---|
| `test_evidence_finds_critical_observation_in_final_request` | `exp_id ∈ found_in_final_request` ✅ 且 `contains_expected is True` |
| `test_evidence_records_snapshot_id_and_hash` | 有 `context_snapshot_id`、16 位摘要、`request_chars > 0`；**不含** `Authorization`/`api_key`/`sk-`/`Bearer` |
| `test_evidence_is_honest_when_nothing_expected` | 没有期望时列表为空、`contains_expected` 仍为 True（没被丢掉） |
| `test_evidence_detects_a_missing_observation` | 🔴 **反向能力**：把 id 从渲染里剥掉 → `found_in_final_request == []` 且 `contains_expected is False` |

**没有修改实际发送给模型的内容**（§7 末条）—— `_capture_request_evidence` 是纯只读函数。

---

## F. Truncation Boundary

```
Brain.generate → LLMResponse
        ↓
BaseAgent.generate
        ↓  cognitive_status == "TRUNCATED"
        ↓  **且 call_purpose == PURPOSE_COGNITION**   ← §8 新增的边界
ExperienceStore.record("observation", critical_observation=True)
```

**实测四态**：

| 场景 | Critical Observation |
|---|---|
| `cognition` + `length` | **1** ✅ |
| `utility` + `length` | **0** ✅（截断仍留在 `llm_calls`，技术事实不变） |
| `unspecified` + `length` | **0** ✅ |
| `cognition` + `stop` | **0** ✅（阴性对照） |

**重复记录**：`act()` 里已无记录代码；`act()` → `run_cognition()` → `self.generate()` 自动覆盖。
`test_act_does_not_double_record` 钉住 ✅。

**未改动**：`finish_reason=length` 原样保留为技术事实；`cognitive_status=TRUNCATED` 仍是语义事实；
ActionIntent 保留但不执行的规则不变；AIC / token cost 语义不变。

---

## G. Tests

```
4322 passed, 2 skipped, 30 deselected, 0 failed
```

| 指标 | 值 |
|---|---|
| passed | **4322** |
| failed | **0** |
| skipped | **2**（既有） |
| deselected | **30**（既有） |
| 基线 | 4292 |
| **新增测试** | **+30**（`tests/test_telemetry_correlation.py`，Test A–H） |

### 反向注入（§10.I，**已实际执行**）

| 注入 | 结果 |
|---|---|
| 生产 `_turn` **不传** `cognition_turn_id` | `TestA::test_production_turn_declares_purpose` **变红** ✅ |
| 最终 Provider 输入**剥掉**关键观察 id | `TestF::test_evidence_finds_critical_observation_in_final_request` **变红** ✅ |

两者均已还原，之后 30 项全绿。

### 修改的既有测试（2 个，都是**规则变更**）

`tests/test_critical_observation_visibility.py` / `tests/test_cognitive_output_truncation.py`
里调 `generate()` 的地方补上 `call_purpose="cognition"`。

**理由**：§8 之后「截断是否写进 Cognitive History」由 **声明的 purpose** 决定。
这些测试模拟的是**生产认知调用**，所以必须像生产一样声明 purpose。
**断言没有弱化** —— 只是让测试走正确的入口；另有新测试覆盖「不声明就不记录」。

---

## H. Test Isolation

**`tests/test_brain.py::TestLLMCostWiring` —— 本轮未修复，如实记为既有债务。**

```
单独跑：FAILED（ProviderDisabledError: DEEPSEEK_API_KEY 未设置）
全量跑：通过（依赖同一 session 内其他测试文件设置的环境变量）
```

我**没有**把它报成「已通过的独立测试」；也**没有**为它改生产认证行为（§11 禁止）。
按 §11「或保留为既有 Test Infrastructure Debt」，保留。

---

## I. Git

```
$ git diff --check
（无输出）✅

$ git status --short   （本轮变更）
 M agents/base_agent.py
 M agents/brain.py
 M llm/recorder.py
 M storage/models.py
 M experiments/heterogeneous_production/production.py
 M experiments/heterogeneous_production/analyze_critical.py
 M tests/test_critical_observation_visibility.py
 M tests/test_cognitive_output_truncation.py
 A tests/test_telemetry_correlation.py

$ git diff --stat
 9 files changed, 393 insertions(+), 50 deletions(-)
```

**历史实验产物未被修改** —— 三个受保护文件的 mtime 都仍是上一轮结束时刻：
```
10-08 16:57:45  hetero.db
10-08 16:57:45  run3_critical_visibility.log
10-08 16:57:45  heterogeneous_production_result.json
```
（本轮**只读**它们。`hetero.db` 在 `git status` 里显示为 `M` 是**上一轮**造成的，不是本轮。）

**commit**：
```
b619a68 fix: correlate cognitive calls with production turn telemetry
9f4a674 test: route truncation tests through the real runtime and add experiment tooling
```
历史 commit 未修改、未 squash。未使用 `git add -A`。

---

## J. Ready for E2E

# ✅ **遥测结构：READY** ／ ⚠️ **真实生产可见性：未证明**

按 §12 的 9 条逐项：

| # | 条件 | 状态 |
|---|---|---|
| 1 | 所有生产 LLM Calls 都有明确 `call_purpose` | ✅ 生产 `_turn` 显式声明 `cognition`；未声明会落 `unspecified` |
| 2 | 不存在未分类调用 | ✅ `unspecified` 是**可审计暴露**的标记，不静默 |
| 3 | 所有 `cognition` 调用关联有效 `cognition_turn_id` | ✅ 有测试；生产 `_turn` 透传（结构守卫钉住） |
| 4 | 每个 Cognitive Turn 的所有调用可按关联键查询 | ✅ 多对一可表达，不报 orphan |
| 5 | 每个截断认知调用能定位其 Critical Observation | ✅ `finish_reason` + `cognitive_status` + `critical_experience_id` 可追踪 |
| 6 | 下一轮认知的最终 Provider Request 可验证预期关键观察 | ✅ `found_in_final_request` + `contains_expected`，且**有反向能力测试** |
| 7 | 结果文件能区分 RUNNING / FINALIZED | ✅ `state` + `run_id` + 原子写 |
| 8 | 反向注入能让对应测试变红 | ✅ 两项注入均已执行并变红 |
| 9 | 完整测试通过 | ✅ 4322 passed / 0 failed |

### 但必须分清两件事

> **遥测结构 READY ≠ 真实生产可见性已证明。**

本轮**没有调用真实 API**、**没有启动实验**。所以：
- 「真实模型截断后，下一个真实认知请求确实带上了那条关键观察」—— **仍未证明**（上一轮 INCONCLUSIVE）。
- 我没有、也不能声称它通过。

### 下一次 E2E 之前还缺什么

**唯一实质缺口：一次干净的真实运行。**

现在有了 run id + 排他锁，两个进程并行这种事**不可能再静默发生**
（第二个进程会被锁直接拒绝）。所以下一次运行的数据会是**可归因的**。

建议：
```
① 用 run_natural.py 启动（它会加载 .env）
② 确认日志首行出现 experiment_run_id，且没有「拒绝并发启动」
③ 跑满 60 分钟（3600 / 1800）
④ 结束后跑 analyze_critical.py —— 它现在会先校验 state=FINALIZED + run_id
⑤ 只看 validate 通过的结果；按 turn↔call 关联读每条截断的下一轮 Context
```

**一个仍未消除的风险**：本轮没能在 60 分钟内自然复现 ≥2 次截断
（上一轮只有 1 次，1.3%）。若下一次仍只出现 0–1 次，
`Infrastructure` 仍可能是 INCONCLUSIVE —— 那是**样本问题**，不是遥测问题。
是否延长墙钟（与 §3 的 60 分钟硬限制冲突）需要你决定。

---

## 附：本轮我犯的两个错误（已修）

**① 我第一版测试读的是 `resolved_config.database_path`** —— 那是 canonical 配置里的
`data/economy.db`（**项目自己的库**），而不是测试的临时库。写进临时库、断言读项目库，
全部对不上。改为 fixture 显式暴露临时库路径。

**② 我的「剥掉关键观察」注入剥错了对象** —— 我剥的是散文标记
`cognitive_output_truncated`，但证据的判据是 **experience_id**。
结果反向测试**假绿**（它以为还能找到）。改成剥 id 后才真正变红。

这两次都是同一类错误：**验证手段与判据不一致**。
