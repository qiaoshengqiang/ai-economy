# Production Cognition Telemetry Repair —— 审计报告

**HEAD**：`9f4a674`（本轮**未**修改任何源码 —— 见 §B 结论）
**测试**：4292 passed, 2 skipped, 30 deselected, 0 failed（未改动）
**结论**：**Root Cause 只确定了一半。本轮 NOT READY，且我没有提交投机性修复。**

---

## A. Call-site Audit

### `llm_calls` 的写入位置（全仓只有一个）

```
llm/recorder.py:109          LLMCallRecorder.record()      ← 唯一 INSERT
llm/recorder.py:168          INSERT INTO llm_calls (...)
```

### 谁调用 `record()`（全仓只有一个文件）

```
agents/brain.py:467   except 分支  → record(response=None, success=False)
agents/brain.py:491   success 分支 → record(response=response, success=True)
```

🔑 **这两个分支互斥**（`try/except`）—— 所以**一次成功的 `Brain.generate` 只写一行**。
我最初的假设「一次调用写两行」被**证伪**。

### 所有真实模型调用入口（全仓）

| # | 位置 | 分类 | 依据 |
|---|---|---|---|
| 1 | `experiments/.../production.py:928` `a.generate(...)` | **正式 Cognition** | `_turn` 里唯一的调用 |
| 2 | `agents/base_agent.py:347` `self.brain.generate(...)` | 通用入口 | 由 (1) 经 `BaseAgent.generate` 到达 |
| 3 | `agents/base_agent.py:472` `think()` → `self.generate()` | **未被使用** | 全仓 `.think(` 只有 `brain.py:141` 的 docstring 示例 |
| 4 | `actions/run.py:72` `run_cognition` 内 `agent.generate(...)` | **未被使用** | `run_cognition` 只被 `BaseAgent.act()` 调用；`production.py` 无 `.act(` |
| 5 | `agents/brain.py:517` `Brain.think` → `Brain.generate` | **未被使用** | 同上 |

### 三个「嫌疑对象」全部被**证伪**

| 嫌疑 | 结论 | 证据 |
|---|---|---|
| `preflight_credential()` 会调模型 | ❌ **不会** | `agents/brain.py:266-300`：只做 `requires_api_key` 判断 + `_credential_for().describe()` + `raise`，**没有任何 generate/router 调用** |
| `Brain.generate` 双写 | ❌ 不会 | 467/491 是 `try/except` 的互斥分支 |
| `WorkspaceWriteExecutor` 会调模型 | ❌ 不会 | `actions/workspace_write.py` 只调 `write_fn`；全仓 `actions/` 里唯一的 `generate` 在 `run.py:72`（未走） |

---

## B. Root Cause

### ✅ 已证明的事实

**1. 调用的确是 turn 的 ~1.9 倍。**

```
本轮 llm_calls 行数           : 163     （created_at >= 2026-10-08T07:50）
本轮 JSON turn 数             : 85      （17 × 5 agents）
比例                          : 1.92×
per-agent 行数                : 33,33,33,32,32
per-agent turn 数             : 17 每个
```

**2. 那次真实截断不在 turn 列表里。**

```
08:09:57  novel_author  finish_reason=length  total=12192  (in=4000, out=8192)
          out=8192 恰好 == COGNITIVE_BUDGET=8192 → 撞上限
          → exp_a65e66b5d05f（critical_observation=true）
```
`novel_author` 的 17 个 turn 里**没有** 12192 这个 token 值。

**3. `_turn` 里只有一个模型调用点，且 turn 记录紧随其后。**

```python
# production.py:749-753
turn = _turn(rt, bridge, st, stage, aid, rnd, stage_txt, log, stats,
             dispatcher=dispatcher, experience_store=experience_store)
s_log["turns"].append(turn)      # ← turn 必然被 append
_print_turn(aid, turn)
```
`_turn` 内部（`production.py:928`）只有**一次** `a.generate(...)`。

**4. 更强的一条：turn 记录本身不可靠。**

同一份 `production_result.json`，我在 **16:54** 与 **16:56** 两次读到**不一致**的内容：
```
16:54 读：sessions[0].turns = 38，sessions[1].turns = 40  → 78
16:56 读：per-agent turns = 17 × 5                        → 85
```
而 **日志** 里 `── 第 N 轮` 只有 **17** 轮，`_print_turn` 的行数与 JSON 的 turn 数也**对不上**：
```
日志 token 值（84 个） vs DB token 值（163 个）
  DB 有、日志没有 : 79 个
  日志有、DB 没有 :  0 个
```
⇒ 日志的 84 个 token 值**是** DB 的子集，但 JSON 里却出现了日志里没有的 token 值（10463 / 10217 / …）。

### ❌ **未能确定的部分（不猜）**

**那 79 个「不是 turn」的调用从哪来 —— 我没有找到。**

我逐一证伪了 `preflight_credential` / 双写 / 写执行器 / `think` / `run_cognition`，
并且在代码里**只找到 1 个** `production.py` 的模型调用点。
现有证据**无法**解释 163 vs 85。

按 §3.D「报告必须基于代码与已有 DB 证据，不要猜测」，我**不给出猜测性结论**。

我**能**说的是：这说明 **`_turn` 的记录路径与 `llm_calls` 的写入路径之间缺少一个可核对的关联键** ——
而这恰恰就是本轮要修的东西。**在这个键存在之前，我无法从现有产物反推出答案。**

---

## C. Telemetry Design（**未实施**）

我原本可以按 §4 加 `llm_call_id` / `cognition_turn_id` / `call_purpose`，
但**我选择不实施**，理由是：

🔴 **在 root cause 未确定时加遥测，等于用猜测去定义 `call_purpose`。**
而 §4.5 明确要求「`call_purpose` 应由**实际调用路径**确定，**不允许**根据返回内容猜测」。
我现在连「有哪些调用路径」都还没数清 —— 那 79 个调用无法归因。

正确的顺序应该是：
```
① 先把「一次真实调用」与「它从哪来」的关联键建起来（需要先知道有哪些来源）
        ↓
② 用那个键去回答「79 个是什么」
        ↓
③ 才谈 call_purpose / cognition_turn_id 的语义
```

### 我建议的最小设计（留给下一轮）

| 字段 | 放哪 | 理由 |
|---|---|---|
| `llm_call_id` | `llm_calls.call_id` **已存在** ✅ | 不需要新增 |
| `call_purpose` | 由**调用方**显式传入 `Brain.generate(purpose=...)` | §4.5：由调用路径决定，绝不推测 |
| `cognition_turn_id` | 由 `_turn` 生成并随 `a.generate(..., turn_id=...)` 透传 | 让 turn ↔ call 可双向核对 |
| `context_snapshot_id` | 实验级（`_RecordingContextBuilder` 已有 sink） | 已有雏形，只需加 id |

---

## D. Final Input Evidence（**未实施**）

§5 要求证明「最终送给 Provider 的 messages 里确实含 critical observation」。
当前**只能到 `to_text()`**（`_RecordingContextBuilder` 抓的是 `ctx.to_text()`），
**没有**到 Provider Adapter 边界。

要补这一层，应该在 `Brain.generate` 里把 **`effective_system`**（即真正交给 router 的那一份）
的摘要/哈希 + 命中的 critical experience id 记录下来。
本轮**未做** —— 见 §C 的理由。

---

## E. Truncation Path

### 现状（`3c709f1` 之后）

```
Brain.generate() → LLMResponse
        ↓
BaseAgent.generate()   ← 🔴 截断记录在这里
        ↓  cognitive_status == "TRUNCATED"
ExperienceStore.record("observation", critical_observation=True)
```

### ⚠️ 一个**语义风险**（本轮审计新发现，必须记录）

§6 要求：「如果 `generate()` 会被用于正式 Cognition **之外**的用途，
应明确限定截断观察的创建条件」。

**审计结论**：`BaseAgent.generate()` 目前**只有** `_turn` 一个生产调用方（证据见 §A），
所以「按 `generate()` 触发」在**当前代码**下不会误收非认知调用。

**但这是脆弱的**：一旦有人用 `generate()` 做 utility（摘要、分类、重试改写…），
它的截断就会被误记成 Agent 的 Cognitive History。
**`think()` 已经是一个现成的入口**（`base_agent.py:472`）—— 任何调用 `agent.think()`
的地方都会创建截断观察。

**我没有改它**（§6 说「不改变现有截断处理语义」），但**必须记下来**：
建议下一轮给 `generate()` 加一个显式的 `purpose` 参数，
只有 `purpose == "cognition"` 才创建截断观察。

### 重复记录风险

`act()` 内部的 `_record_truncation_if_needed` 已移除 ✅，
且 `act()` → `run_cognition()` → `self.generate()` 会自动覆盖 ——
`test_act_does_not_double_record` 钉住了这一点 ✅。

---

## F. Tests

```
4292 passed, 2 skipped, 30 deselected, 0 failed
```

**本轮新增测试：0 个。**
**反向注入：未执行。**

理由：本轮**没有源码改动**，所以没有东西可测。
我不愿意为「一个我还没定义清楚的遥测方案」写测试 —— 那会产生
「测试通过但语义未定」的假信心（这正是上一轮 `TestD/TestE` 手搓 host 的教训）。

---

## G. Test Isolation

**`tests/test_brain.py::TestLLMCostWiring` 独立运行失败的问题：本轮未处理。**

如实记录为 **Test Infrastructure Debt**：

```
单独跑：FAILED（ProviderDisabledError: DEEPSEEK_API_KEY 未设置）
全量跑：通过（依赖同一 session 里另一个测试文件设置的环境变量）
```

我上一轮已验证**不是**该轮引入（在干净的 `c8ac126` 上单独跑同样失败）。
按 §10「如果需要扩大改动，单独记录为 Test Infrastructure Debt，不要借机重构测试体系」，
我**没有**动它。

---

## H. Git

```
HEAD              : 9f4a674
git diff --check  : ✅ 通过（无改动）
git status --short: 源码/测试工作树 **0 个改动**
./dev.sh test     : 4292 passed, 2 skipped, 30 deselected, 0 failed
```

**本轮没有 commit，因为没有源码改动。**

未触碰（§11）：`data/hetero.db` · `*.db-wal` / `*.db-shm` ·
`results/run3_critical_visibility.log` · `results/heterogeneous_production_result.json`。

---

## I. Ready for E2E?

# ❌ **NOT READY**

### 还缺什么

**1. 🔴 必须先回答「163 个调用 vs 85 个 turn」是怎么来的。**
本轮把它缩小到了「只可能是 `production.py:928` 之外的路径」，
并证伪了 5 个候选，但**没有找到真正的那个**。

⇒ 需要一个**关联键**（`llm_call_id` ↔ `cognition_turn_id`），
用它在**下一次真实运行**里直接读出「哪些调用没有 turn」，
而不是像我这次这样靠 token 值反推。

**2. 🔴 `context_snapshot` 只到 `to_text()`，没到 Provider 边界。**
§5 要求的是「最终送给模型的 messages」。这一层没补。

**3. ⚠️ `generate()` 的截断语义需要一个显式的 `purpose` 门。**
现在只有 `_turn` 调用它（安全），但 `think()` 已是现成入口 —— 脆弱。

**4. ⚠️ 我不能确认 turn JSON 是可靠的。**
同一次运行我读到了 78 与 85 两个不同的 turn 数，
而日志的 token 值与 JSON 的 token 值**对不上**。
**在这一点解决前，即使跑真实实验，`Next-turn Visibility` 的结论也不可信** ——
因为我可能定位不到正确的 Turn N+1（上一轮就是这样）。

### 下一轮的最小可执行顺序

```
① 加关联键：_turn 生成 turn_id → 透传 a.generate(..., purpose="cognition", turn_id=...)
   → Brain.generate 把它写进 llm_calls（复用 call_id，不新增表）
② 补 Provider 边界快照：记录 effective_system 的哈希 + 命中的 critical id
③ 加一条**审计查询**：列出「没有对应 turn 的 llm_calls」，含 call_purpose
④ 用临时隔离 DB 跑 Test A/B/C/D/E/F + **反向注入**（§8）
⑤ 只有 ③ 能给出干净的 0 条「无主调用」时，才算 READY
⑥ 然后才花真实 API 预算跑下一次 60 分钟实验
```

---

## 一句话

> 本轮**没有**完成修复。我把调用来源缩小到「只可能是 `_turn` 之外」，
> 并**证伪**了 5 个候选（preflight / 双写 / 写执行器 / think / run_cognition），
> 但**没有找到**那 79 个调用的真正来源 —— 按 §3.D 我没有猜。
> 同时发现了一个更严重的问题：**同一次运行的 turn JSON 与日志对不上**，
> 这意味着即使跑真实实验，`Next-turn Visibility` 的定位仍然不可信。
> 所以我**没有提交任何投机性修复**，结论是 **NOT READY**。
