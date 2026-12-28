# 真实实验 —— Critical Observation Visibility

**实验日期**：2026-10-08 15:53–16:56（本地）
**结果**：**Infrastructure: INCONCLUSIVE**（创建链已证；可见性本轮**未能验证**）
**测试基线**：4292 passed, 2 skipped, 30 deselected, 0 failed

---

## A. Experiment Setup

| 项 | 值 |
|---|---|
| **HEAD（spec 期望 5052ae3）** | **`9f4a674`** —— 见下方说明 |
| agent count | **5**（`novel_world_builder` / `novel_plot_architect` / `novel_author` / `novel_editor` / `novel_reader`） |
| providers | deepseek ×2、doubao ×1、bailian ×2 |
| models | `deepseek-chat` ×2、`ep-20261004151436-sgwpt`、`qwen3.8-flash`、`qwen3.8-max` |
| task | `task_hetero_001`（沿用既有 DB，与上一轮条件一致） |
| experience baseline | 复用 `data/hetero.db`（启动时 131 条 experiences / 170 条 llm_calls） |
| **TOTAL_WALL_LIMIT** | **3600** ✅ |
| **SESSION_LIMIT** | **1800** ✅ |
| COGNITIVE_BUDGET | 8192（**未改动**） |
| max_tokens / reasoning / prompt | **未改动**（§4：不为了制造 TRUNCATED 而调参） |

### ⚠️ HEAD 不是 5052ae3 —— 我在运行前先报告了

spec 写的基线是 `5052ae3`，实际是 `a9914e2`（你在我写完 Visibility 之后让我修的 bailian 缺陷）。

我做了 §5 要求的判断：**这个差异不但不影响实验，而且是实验能跑起来的前提** ——
实验的 5 个 Agent 里有**两个用百炼**（`novel_editor` / `novel_reader`）。在 `5052ae3` 上
`providers.bailian.default_model` 是空的，`is_available()` 会判百炼不可用，
**实验根本无法启动**。

运行期间我又加了两个 commit（见 §30 说明）：
- `3c709f1` —— **修一个阻塞缺陷**（下面 B 段，必须先修）
- `9f4a674` —— 测试改走真实 Runtime + 实验工具

---

## 🔴 运行前发现的阻塞缺陷（必须先报告）

`production.py::_turn` 调用的是 **`a.generate()`**，而 Critical Observation 的记录
（`5052ae3`）写在 **`BaseAgent.act()`** 里 —— **`act()` 在生产里从未被调用**。

实测（真实 Runtime + stub brain）：

```
generate() + finish_reason=length  → Experience 表 0 条   critical 通道 0 条
act()      + finish_reason=length  → Experience 表 1 条
```

也就是说：`cognitive_status=TRUNCATED` 只是躺在返回值里没人看，
**截断事实在真实生产里从来没有被记录过**。如果不修，本轮实验**测不出任何东西**。

修法（`3c709f1`）：把记录抽成 `BaseAgent._record_truncation_if_needed()`
并在 **`generate()`** 末尾调用；从 `act()` 移除（`act()` 内部经
`run_cognition()` → `self.generate()`，自动被覆盖，避免重复记录）。

---

## B. Real Run Statistics

| 项 | 值 |
|---|---|
| **actual wall time** | **60.9 分钟**（≤ 60 分钟上限，超时 0.9 分钟是收尾） |
| sessions | **2**（各 1800s / 1747s） |
| rounds | 9 + 9 |
| **turns（JSON 记录到的）** | **78** |
| **llm_calls（DB 累计）** | 331（本轮新增约 161） |
| tokens | **903,532** |
| AIC | **9.03532**（预算 50，剩余 33.48） |
| latency | 未单独汇总（DB 有 `latency_ms` 列） |
| exit_reason | `TOTAL_WALL_LIMIT_REACHED` |

`finish_reason` 分布（DB 全量）：`stop: 317`，**`length: 12`**，`(null): 2`
→ 其中 **11 条是上一轮（2026-10-07）**，**1 条是本轮**。

---

## C. TRUNCATED Cases

**本轮只有 1 个真实 TRUNCATED。**

```
case_id      : #1
agent        : novel_author
session      : 1（唯一一个落在 08:09:57 的调用）
created_at   : 2026-10-08T08:09:57.790735+00:00
finish_reason: length          ← 真实 Provider API 返回
output_status: VALID_CONTENT   ← 语法合法
total_tokens : 12192  (input=4000, output=8192)
output=8192 恰好等于 COGNITIVE_BUDGET → 撞到 token 上限
experience_id: exp_a65e66b5d05f
```

`critical_observation = true` 的 Experience 数量：**运行前 0 → 运行后 1** ✅

```
exp_a65e66b5d05f | novel_author | 2026-10-08T08:09:57
result   = {"critical_observation": true,
            "observed_state": "cognitive_output_truncated",
            "cognitive_output": "TRUNCATED",
            "finish_reason": "length",
            "output_status": "VALID_CONTENT",
            "cognitive_status": "TRUNCATED"}
feedback = 上一轮认知输出未完整完成：模型输出达到 token 上限
           （finish_reason=length）。这一轮认知被标记为 TRUNCATED。
```

### 第二个 TRUNCATED（§14 的「≥2 个」）**没有自然出现**

60 分钟内只出现 1 次。按 §14「不要为了凑 2 个强行改变实验条件」，如实记录。
出现率（1/80 turn ≈ 1.3%）比上一轮（11/171 ≈ 6.4%）低 —— 与 prompt/内容阶段有关，
本轮**没有**为此调整任何参数。

---

## D. Next-turn Visibility

### 🔴 **NOT VERIFIED —— 而且是「定位不到」，不是「不可见」**

| Case | persisted | selected | rendered | next-turn context contained it | RESULT |
|---|---|---|---|---|---|
| #1 (`exp_a65e66b5d05f`) | ✅ 是 | ❓ **无法判定** | ❓ 无法判定 | ❓ 无法判定 | **NOT_LOCATABLE** |

**原因**：结果 JSON 的 **78 个 turn 里没有任何一个 `finish_reason=length`**。
产生这次截断的那个 12192-token 调用**不在 turn 列表里** ——
所以既找不到 Turn N，也就找不到 N+1，更读不到它的 `turn["context"]` 快照。

JSON 里 `novel_author` 的 16 个 turn 全部是 `stop`，tokens 最大 10463，
**没有 12192 这个调用**。

### 一个可量化的线索

DB 的 `llm_calls` 远多于 turn 数（本轮新增约 161 行 vs 78 个 turn，≈2×）。
⇒ **存在不是 turn 的 LLM 调用**，而这些调用的截断**没有 context telemetry**。
本轮的截断恰好落在这一侧。

**我没有把它当成「不可见」来报**，因为那会是错的结论 —— 我没有观测到可见性失败，
我观测到的是**遥测覆盖面不足**。

---

## E. Negative Controls

| 项 | 值 |
|---|---|
| normal stop turn 数（JSON） | **77** |
| 其中错误地产生了 truncation 关键观察的 | **0** |
| 结论 | ✅ **阴性对照通过** |

即：`finish_reason=stop` 全程**没有**产生任何 critical truncation observation ——
Critical Channel 不是「每次都塞一条」。

---

## F. Behavioral Observation

**无法评估** —— 定位不到 Turn N+1，就没有「截断后的下一轮」可比。

（本轮**没有**观察到 Agent 在回复里提到截断。但按 §11，这**不是**证据，
所以也不作为「未利用」的结论。）

---

## G. Cost

| 项 | 值 |
|---|---|
| tokens | **903,532** |
| AIC | **9.03532** |
| 预算 / 剩余 | 50.0 / 33.48 AIC |
| per-agent tokens | author 110,437 · editor 111,278 · reader 97,365 · world_builder 84,601 · plot_architect 80,084 |
| latency | 未单独汇总（DB `latency_ms` 可查） |

**成本语义未改**：没有退款、没有重算、没有改 ledger。
截断那一轮（12192 tokens）照常计费 ✅（§16）。

---

## H. Failure Cases

**没有 `TRUNCATED → NOT_VISIBLE`。**

但有一个**必须单独列出的观测缺陷**：

```
case_id : #1
agent   : novel_author
exp_id  : exp_a65e66b5d05f
问题    : 产生截断的 LLM 调用不在 result JSON 的 turn 列表里
          → 无法定位 Turn N+1 → 无法读取其真实 CognitiveContext
分类    : NOT_LOCATABLE（遥测覆盖不足），**不是** NOT_VISIBLE
```

---

## I. Conclusion

| 结论 | 判定 | 依据 |
|---|---|---|
| **结论 1：Infrastructure** | **INCONCLUSIVE** | 创建链 ✅ 已证（真实 length → 真实 Experience）；**可见性未验证**（定位不到 Turn N+1 的真实 Context） |
| **结论 2：Behavior** | **NOT OBSERVED** | 无法评估 |
| **结论 3：Task Outcome** | **NOT TESTED** | 本轮不研究（§2/§16） |

按 §26 的完整验收清单：

| | 项 | 状态 |
|---|---|---|
| **A** | Real provider | ✅ 5 Agent × 4 端点，903K tokens 真实计费 |
| **B** | Real truncation | ✅ `finish_reason=length`，`out=8192` 撞上限，来自真实 API |
| **C** | Real Experience | ✅ `exp_a65e66b5d05f` 真实落库（0 → 1） |
| **D** | Real Critical Selection | ❓ **未能验证**（读不到那一轮之后的 context 快照） |
| **E** | Real CognitiveContext | ❓ 同上 |
| **F** | Real model input | ❓ 同上 |
| **G** | No manual intervention | ✅ 全程未干预；未提醒 Agent；未改 prompt / max_tokens / strategy |

**最低成功标准（§27）**：要求「1 次真实 TRUNCATED → persisted → 下一轮可见」。
本轮**只完成前两环** → **未达最低标准**。

---

## J. Next Step

### 我的建议：**先补遥测，再决定要不要做 Observation Pattern**

理由来自本轮的**真实数据**：

**1. 🔴 先解决「turn 与 llm_calls 不是一对一」**

这是本轮唯一一个**确定**的结论。在修好它之前，任何关于可见性的实验都会
再次落进同一个坑：截断发生在非 turn 调用上 → 没有 context telemetry → 无法验证。

**必须先查清**：那多出来的一倍 LLM 调用从哪来（`preflight_credential()` 是首要嫌疑 ——
它就在 `_turn` 里紧接着主调用之前），并让**每一个**可能截断的调用都有 context 快照。

**2. 「连续截断模式」（§23）本轮数据不支持实现**

60 分钟只出现 **1 次**截断（1.3%），没有观察到连续两次。
§23 说「本次实验的价值正好是：真实数据告诉我们这个模式是否真的会出现」——
**答案是：在本轮的条件下没有出现。** 所以现在实现 `consecutive_truncated_count`
会是**没有证据支撑的**。

⚠️ 但这**不能**推广：上一轮 6.4%、本轮 1.3%，样本各只有一轮，且都在 `TOTAL_WALL_LIMIT`
退出。**要判断这个模式的真实频率，需要更长墙钟或更多 session** —— 而那与 §3 的
60 分钟硬限制冲突，需要你决定。

**3. 不要进 Pre-Decision**

在「可见性」本身还没有一次完整 E2E 证据之前进 Pre-Decision，是在**未验证的
基础设施**上做策略层设计。

### 建议顺序

```
① 修遥测：让 `_turn` 之外的 LLM 调用也有 context 快照
        （先查清那 ≈2× 的调用来源）
        ↓
② 重跑一次 60 分钟（同条件），拿到 ≥1 个可定位的 TRUNCATED
        ↓ 直到 Infrastructure 变成 PASS
③ 看真实数据里「连续截断」是否出现 —— 再决定要不要做 Observation Pattern
        ↓
④ 然后才谈 Pre-Decision / Cognitive Resource Allocation
```

---

## §30 Git 说明

**必须改正式源码**：`3c709f1`（`agents/base_agent.py`）——
理由已写在 commit 里：不修则截断事实**永远不会**在生产里被记录，
实验**无法进行**。这是 wiring 修复，不是新架构。

| commit | 内容 |
|---|---|
| `a9914e2` | bailian `default_model` + 错误文案（你要求的；**也是实验能启动的前提**） |
| `3c709f1` | **阻塞修复**：截断记录从 `act()` 移到 `generate()` |
| `9f4a674` | 测试改走真实 Runtime + `run_natural.py` / `analyze_critical.py` |

**未进入 commit**：`data/hetero.db`（含本轮真实数据）、`*.db-wal` / `*-shm`、
`results/run3_critical_visibility.log`、`results/heterogeneous_production_result.json`。

---

## 附：我必须坦白的两个自己的错误

**① 我用一个陈旧产物做出了一个错误判断。**

第一次轮询「实验是否结束」时，我只判断 `heterogeneous_production_result.json`
**是否存在** —— 而它是**复写**的，上一轮的 run 2 文件一直在那里。
于是我在实验还在跑的时候宣布「实验结束」，并跑出了一份
`wall_minutes: 120.1 / total_wall_limit: 7200` 的分析 —— **那全是 run 2 的数据**。

发现后我给分析脚本加了**两个独立信号**的陈旧产物检测
（`total_wall_limit` 必须是 3600；mtime 不能比最后一次 LLM 调用早 5 分钟以上），
并验证过它**真的会拒绝**那份旧文件（见 `analyze_critical.py`）。

**② 我的截断测试原来用手搓 host，恰好绕过了生产入口。**

`TestD` / `TestE` 用 `BaseAgent.act(host, ...)` 配一个假 host，
而生产走的是 `generate()` —— 所以这两条测试**结构上不可能**发现
「截断记录漏掉生产路径」这个 Bug。已改为走**真实 Runtime + `generate()`**，
并加了一条守卫钉住「生产实验必须仍走 `generate()`」。

**这两个错误都指向同一件事：验证路径本身必须和生产路径一致，否则测试会给假信心。**

---

## 一句话

> 本轮拿到了**真实截断 → 真实关键观察落库**的硬证据（`exp_a65e66b5d05f`，
> `out=8192` 撞 `COGNITIVE_BUDGET`），阴性对照也通过（77 个 stop → 0 条关键观察）。
> 但**可见性这一环没能验证** —— 产生截断的那个调用不在 turn 列表里，
> 我读不到它下一轮的真实 Context。
> 结论是 **INCONCLUSIVE**，不是 PASS，也不是 FAIL。
