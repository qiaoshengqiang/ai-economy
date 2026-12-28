# Critical Observation Visibility —— 报告

**commit**：`5052ae3 feat: guarantee critical cognitive observations visibility`
**测试**：**4290 passed, 2 skipped, 30 deselected, 0 failed**

---

## A. Audit

**当前路径**（本轮之前）：

```
ExperienceStore.record()                       ← 唯一持久化入口
   ↑ agents/base_agent.py::act()
        · source="observation"     （截断事实，08326bc 加的）
        · source="action_result"   （Action Feedback）

ExperienceStore.retrieve_relevant(agent_id, world/domain/situation, limit=5)
   ↓ 排序：relevance(e) 降序（scope 匹配计数）→ created_at 降序
   ↓ 然后 items[:limit]         ← 🔴 关键事实在这里可能被淘汰
CognitiveContextBuilder.build()  ← 唯一决定「哪些 Experience 进 Context」的地方
   ↓ experiences = retrieve_relevant(..., limit=self.max_experiences)
CognitiveContext.relevant_experiences
   ↓
to_text()  →  Agent 看到
```

| 问题 | 答案 |
|---|---|
| **A. 唯一持久化来源** | `ExperienceStore.record()`；写入方是 `BaseAgent.act()`（观察 + Action 结果） |
| **B. `retrieve_relevant()` 如何排序** | `relevance(e)`（scope 命中数）降序 → `created_at` 降序 → 取 `[:limit]` |
| **C. 谁决定哪些进 Context** | `CognitiveContextBuilder.build()`，`limit=self.max_experiences`（默认 5） |
| **D. 有没有现成的 priority/critical 语义** | **没有**。只有 `ContextSource.priority: float`，那是 `other` 来源的**渲染排序**，与 Experience 无关。`Experience` 只有 `source` / `result` / `scope` / `metadata`（后三者是 JSON） |
| **E. 在哪一层加最小机制** | **三处，都不动检索算法**：① `store.retrieve_critical()` 新方法 ② `CognitiveContext.critical_observations` 新字段 ③ `builder.build()` 取两条通道 |

**关键结论**：`Experience.result` 已经是 JSON 列 → 关键标记可以**零 schema 变更**地表达（§6 的建议成立）。

---

## B. Critical Observation Semantics

### 是什么

> **对下一轮 Agent 决策具有直接运行时意义、且如果丢失会造成行为错误的事实。**

本轮唯一的 Critical Observation：

```
cognitive_output_truncated
    observed_state = "cognitive_output_truncated"
    finish_reason  = "length"
```

**为什么它是 critical**：截断这件事如果丢了，Agent 会以为上一轮「正常结束了」，于是基于一个**不完整的认知**继续往下走 —— 那是**行为错误**，不只是信息缺失。

### 不是什么

| 不是 | 理由 |
|---|---|
| 普通小说素材（「某角色可能叫张三」） | 丢了不影响下一步判断（§22） |
| 所有 error / feedback / experience | §4 明确禁止一次性全部定义成 critical |
| 「重要经验」 | §4：**Critical Observation ≠ Important Experience**。重要只是排序偏好，关键是不可丢失 |
| **分级**（CRITICAL/HIGH/MEDIUM/LOW） | §5 禁止。本轮只有**二值** `critical_observation: true/false` |
| `importance_score` / `salience_score` / `retrieval_weight` | §5 禁止。没有引入任何评分框架 |
| Action 失败 | §12 说可选、不强制。**没有为凑第二类而扩展 Action Feedback** |

**实现上「是什么」的判据只有一个**（`Experience.is_critical_observation`）：

```python
return bool((self.result or {}).get("critical_observation"))
```

不 source、不看 feedback、不看失败与否 —— **不许拿别的信号来猜**。

---

## C. Implementation

| 文件 | 改动 |
|---|---|
| `experience/models.py` | `CRITICAL_OBSERVATION_KEY` + `DEFAULT_MAX_CRITICAL_OBSERVATIONS = 1` + `Experience.is_critical_observation` 属性 |
| `experience/store.py` | **新增** `retrieve_critical(agent_id, *, limit)` —— 独立方法，只按 `created_at DESC`；`retrieve_relevant()` **一行未改** |
| `cognition/context.py` | `CognitiveContext.critical_observations` 新字段；`_critical_observation_block()` 渲染器；`to_text()` 关键观察段；`sources()` / `stats()`；`CognitiveContextBuilder(max_critical_observations=...)`；`build()` 取两条通道并去重 |
| `agents/base_agent.py` | 截断观察的 `result` 加 `critical_observation: True` |
| `experiments/heterogeneous_production/production.py` | `TOTAL_WALL_LIMIT` 7200 → **3600**（§17） |
| `tests/test_critical_observation_visibility.py` | **新增 31 项** |

**没有新增数据库表、没有新增列、没有 `CognitiveTurnStore`、没有向量/embedding。**

---

## D. Context Structure

```
CognitiveContext
├── critical_observations   ← 🔴 独立通道：固定进入，不参与 ranking
└── relevant_experiences    ← 继续走原 relevance ranking（top-N）
```

两条通道**不共享池子**（§9 情况 B）：

```
Context 容量 = max_critical_observations(1) + max_experiences(5)
```

### 去重（实现中的一个真实发现）

第一版写完后 `test_channels_do_not_overlap` **失败**：那条关键观察**同时**出现在两个通道里 → **被渲染两次**。

修法在**组合点**而不是检索层：

```python
want = self.max_experiences + len(critical)      # 多取 len(critical) 条
candidates = self.experience_store.retrieve_relevant(..., limit=want)
critical_ids = {e.experience_id for e in critical}
experiences = [e for e in candidates if e.experience_id not in critical_ids
               ][:self.max_experiences]
```

🔒 **为什么多取**：如果不多取，当关键观察恰好排在普通 top-N 里时，普通通道会变成 N-1 个 —— 等于关键观察**偷偷占了普通名额**，违反 §9。
🔒 **`retrieve_relevant()` 的排序算法一行未改**（§16），只是多要几条再自己裁剪。

### 渲染（§11 的一个加强）

关键观察默认渲染在普通经历**之前**，并且**额外呈现结构化事实**：

```
Critical observations from the runtime (facts about what just happened; not instructions):
- Experience ID: exp_xxx
  [observation] succeeded: 上一轮认知输出未完整完成：…
  structured facts:
    observed_state: cognitive_output_truncated
    cognitive_output: TRUNCATED
    finish_reason: length
    output_status: VALID_CONTENT
    action_skipped: True
```

**为什么加结构化事实**：只写在 `feedback` 的散文里不算「事实可见」，那是「线索可见」—— Agent 和实验分析都得靠读文本。§11 要求 Context 里能直接看到 `finish_reason = length`。

**只呈现事实**（§11/§13）：没有 retry、没有增大 `max_tokens`、没有换 provider/model。键名**原样呈现**（不做「action executed = True」这种会误导的改写）。

---

## E. Retrieval Guarantee

### 证明方式（不是「现在做得到」，是「即使排名最差也一定进」）

`TestB_CriticalAlwaysVisible::test_low_relevance_critical_still_enters`：

```
① 先造 1 条关键观察（scope 不匹配、**最早**创建）
② 再造 19 条普通经历（scope 全匹配、**更晚**创建）
③ 先断言前提成立：
     这条关键观察在 retrieve_relevant() 里**确实落选**
     （否则本测试证明不了任何事）
④ 再走真实 builder：
     assert ctx.critical_observations == [crit.experience_id]   ✅
     assert len(ctx.relevant_experiences) == 5                  ✅
```

也就是说：**relevance = 0 且最旧的那一条，仍然 100% 进入下一轮 Context，同时普通通道一个名额都没少。**

`test_survives_a_flood_of_ordinary_experiences`：截断之后又积累 **30 条**普通经历 → Turn N+1 的 `to_text()` 里 `TRUNCATED` 仍在。

---

## F. Tests

```
$ ./dev.sh test
4290 passed, 2 skipped, 30 deselected, 0 failed   (117s)
```

| 指标 | 值 |
|---|---|
| **passed** | **4290** |
| **failed** | **0** |
| skipped | **2**（既有，未新增） |
| deselected | **30**（既有） |
| 本轮基线 | 4259 |
| 本轮净增 | **+31**（全部来自新测试文件） |

| 组 | 项数 | 覆盖 |
|---|---|---|
| **Test A** 普通仍正常 | 3 | 20 条按原 relevance 排序；limit 生效；critical 不占普通名额 |
| **Test B** 关键必达 | 3 | 低 relevance 仍进入（先证前提）；渲染可见；30 条洪泛后仍在 |
| **Test C** 两通道分离 | 4 | 都非空；**不重叠**；渲染顺序；stats 双报 |
| **Test D** 数量受控 | 5 | 10 条只留 1；保留最近；可配置；0 可关闭；默认值小 |
| **Test E** TRUNCATED 必达（§15 真实 pipeline） | 4 | `BaseAgent.act(length)` → `ExperienceStore` → `CognitiveContextBuilder` → `to_text()`；洪泛后仍在；正常 stop 不产生；标记正确 |
| **Test F** 普通检索不漂移 | 3 | 带/不带 critical 选中集合**完全相同**；AST 守卫（`retrieve_relevant` 里不许有 critical）；无 critical 时行为一致 |
| **Test G** 事实非策略 | 3 | 无 retry/max_tokens 等词；事实在；`BANNED_RULE_WORDS` 仍成立 |
| **Guards** | 6 | 见下 |

**未删除任何旧测试 / 未 skip / 未 xfail / 未弱化断言。**

### §14 反向注入（**已实际验证，不是只看断言存在**）

| 注入 | 结果 |
|---|---|
| **Guard 1**：`critical = []`（关键观察不再保证可见） | **5 项变红** ✅（Test B / Test E ×2 / guard1 / guard3） |
| **Guard 2**：`critical_observations=[]`（取了却不放进 Context） | **3 项变红** ✅（Test B / Test E / guard2） |

两者均已还原，之后 31 项全绿。

⚠️ 我第一次注入 Guard 1 时写成了 `[] or list(...)` —— 那**恒等于** `list(...)`，是个 no-op，测试照绿。**差点把「守卫没生效」误报成「守卫通过」。** 重写成直接清空才看到正确的 5 项变红。

---

## G. Real Experiment

### ❌ **本轮没有执行真实 heterogeneous production run。**

我**没有**调用真实 API，**没有**启动生产实验，TOTAL_WALL_LIMIT / SESSION_LIMIT 的数值**已按 §17 固定**（3600 / 1800），但没有用它跑过任何一次。

| §25 G 要求 | 状态 |
|---|---|
| TOTAL_WALL_LIMIT | **3600** ✅（已改，§17） |
| SESSION_LIMIT | **1800**（本来就是） |
| 实际 wall time | **NOT RECORDED** —— 未运行 |
| turns / tokens / AIC / latency | **NOT RECORDED** —— 未运行 |
| critical observations | 未运行（单元级证据见下） |
| next-turn visibility | 未运行（单元级证据见 E） |

**本轮的可见性证据是单元 / 集成级的**（`TestE_TruncatedReachesNextContext` 走完了 `BaseAgent.act` → `ExperienceStore` → `CognitiveContextBuilder` → `to_text()` 的**真实 pipeline**，只是 provider 是 mock、turn 是构造出来的）。

**为什么没有跑**：§21 的成本纪律 + 本轮 §18 明确「不是统计显著性实验」；而且我没有把握在剩余预算内既启动一次 60 分钟真实实验、又保证它跑到有意义的结论 —— **启动一个我无法观察完的实验比不启动更糟**（会留下一个半截的 run 和不完整的结论）。所以我选择不启动，并如实说明。

**这意味着**：「真实 cognitive turn 里关键观察持续可见」这一条**没有真实数据支撑**，只有构造的 turn。如果你要我跑，请明确说一声 —— 我会用 3600/1800 跑一次最大 2 session 的最小实验。

---

## H. Cost

**本轮没有真实 API 调用** → tokens / AIC / latency 全部 **NOT RECORDED**。

**成本语义未改**：`cost.py` 一行未动，没有退款、没有重算、没有改 ledger。

---

## I. Known Issues

**1. 🔴 retention = 1 意味着「更早的关键事实会被覆盖」**

`DEFAULT_MAX_CRITICAL_OBSERVATIONS = 1`（§10 的「latest critical observation」）。如果连续两轮都截断，Context 里只有最近那一条 —— 更早那条**不再必然可见**（它可能仍通过普通 relevance 通道进来，但那不保证）。

这是刻意的：§10 要求「不设一个大数」，而且每条关键观察都是**必然进入 Context** 的文本，直接吃 token。但要让 Agent 知道「连续 N 轮都被截断」，需要另一种表达（例如累计计数），本轮没做。

**2. Critical Channel 的 token 开销没有测量**

`max_critical_observations = 1` → 最多 1 条观察 + 其结构化事实（实测约 5 行）。我给不出准确的 token 数，因为**没有测量**。如果要上调 retention，应该先测这个开销。

**3. `retrieve_relevant()` 的调用参数变了（limit 变大）**

`build()` 现在请求 `max_experiences + len(critical)` 条，然后自己裁到 `max_experiences`。
🔒 **排序算法未改**，直接调用 store 的调用方看到的结果**完全相同**（`TestF` 用「带/不带 critical 前后选中集合相同」证明）。
但**如果**有别的调用方依赖「`retrieve_relevant(limit=N)` 就是 Context 里那 N 条」，需要知道 builder 现在多取了几条。

**4. `stats()` 加了 `critical_observations` 键**

它进了 `stats()` 的返回字典。如果有测试对 `stats()` 做**精确键集合**断言，会受影响 —— 本轮全量测试通过，说明当前没有这种断言。

**5. 实验墙钟改了默认值，但没有跑过**

`TOTAL_WALL_LIMIT` 7200 → 3600 是一个**未经验证**的改动：我不知道 2 个 session × 30 分钟对这个任务是否够（前一个 120 分钟的 run 是靠 `TOTAL_WALL_LIMIT_REACHED` 退出的，说明 120 分钟都不一定够）。

**这可能是本轮最需要你判断的一点**：如果 60 分钟会让实验因为墙钟而不是因为「完成」退出，那么它验证不了 completion 路径 —— 但**不影响**它验证 visibility 路径（visibility 在第一个截断 turn 之后就能观察到）。

---

## J. Conclusion

### Critical Observation Visibility **成立** —— 在单元 / 集成层面

| 命题 | 结论 | 证据 |
|---|---|---|
| 关键事实有自己的通道，不参与 relevance 排名 | ✅ 成立 | `retrieve_critical()` 独立方法；`TestF` AST 守卫禁止 `retrieve_relevant` 出现 critical 逻辑 |
| relevance = 0 且最旧的关键观察仍 100% 进入 Context | ✅ 成立 | `TestB`（先证它在普通 ranking 里落选，再证它仍在 Context） |
| 关键观察不挤占普通 top-N 名额 | ✅ 成立 | `TestA` / `TestC`（1 + 5，不是 1 + 4） |
| 两条通道不重复渲染 | ✅ 成立 | `TestC::test_channels_do_not_overlap`（**第一版是失败的，这是真 bug**） |
| 数量受控，不会无限膨胀 | ✅ 成立 | `TestD`（10 条只留 1）+ 默认值 ≤ 3 的守卫 |
| 普通检索行为零漂移 | ✅ 成立 | `TestF`（带/不带 critical 选中集合**完全相同**） |
| TRUNCATED 走真实 pipeline 必达 Turn N+1 | ✅ 成立 | `TestE`（`act()` → store → builder → `to_text()`） |
| 只呈现事实、不写策略 | ✅ 成立 | `TestG` + 文件级 `BANNED_RULE_WORDS` 守卫 |
| 守卫真的会变红 | ✅ 成立 | 反向注入 → 5 项 / 3 项变红 |
| **真实 cognitive turn 里持续可见** | ⚠️ **NOT VERIFIED** | 未跑真实实验 |

### 下一步是否值得进入 Pre-Decision / Cognitive Resource Allocation

**我的判断：值得，但要先补两件事，而不是直接进。**

理由：

1. **visibility 这一层已经闭合**（机制 + 守卫 + 反向测试都在），Pre-Decision 需要的事实基础已经有了。
2. 但 **retention = 1** 意味着「连续截断」这类**模式**无法被表达 —— 而 Pre-Decision 恰恰要基于「最近 N 轮都在截断」来决定是否调整认知预算。**直接进 Pre-Decision 会立刻撞上这个限制。**
3. 而且 **Critical Channel 的 token 开销没测过** —— Pre-Decision 要分配 token budget，却不知道关键观察自己吃多少。

**建议的顺序**：

```
① 跑一次 60 分钟真实实验（验证真实 turn 里的 visibility）
      ↓ 如果能观察到 TRUNCATED → next context 可见
② 给关键观察加「模式」表达能力（例如连续截断计数）
      ↓
③ 再进 Pre-Decision / Cognitive Resource Allocation
```

**不建议**在 ① 和 ② 之前进 Pre-Decision —— 那会是在一个**没有真实数据**、且**关键事实表达力不足**的基础上做策略层设计。

**另外必须重申**（§20 的因果边界）：本轮的测试**只能**说明「Critical Observation Visibility 是可观察到的事实通道」。它**不能**说明「关键观察改善了 Agent 的任务成功率」—— 那需要独立的行为实验，而本轮连真实实验都没跑。
