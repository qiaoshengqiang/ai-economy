# Action Feedback → **Behavior** 验证报告

**状态**：`VERIFIED (offline)` · **未 commit** · 未启动 heterogeneous production · 未调用真实 LLM API
**本轮只新增一个测试文件 —— 生产代码 / Action Feedback 实现一行未改**

---

## 0. 一句话结论

> ✅ **「Action Feedback → Behavior」在离线可控条件下已经成立** ——
> 反馈（`ActionResult → Experience → Context → system`）**足以**让一个读自己输入的
> 决策程序选择**不同的**行动；把反馈拿掉，**同一个**决策程序会**重复**同一个失败的 CREATE。
>
> ❌ 但它**不**证明**真实 LLM** 会改变行为 —— 那只能由真实实验回答。

---

## 1. 新增 / 修改文件

| 文件 | 状态 | 行数 |
|---|---|---|
| [`tests/test_action_feedback_behavior.py`](../../../tests/test_action_feedback_behavior.py) | **新增** | 417 |

**修改：无。**

```text
$ git status --short -- actions/ cognition/ experience/ tests/ services/ agents/ main.py \
                      config/ stage/ communication/ delegation/ budget/ selfmodel/ \
                      reflection/ core/ storage/
?? tests/test_action_feedback_behavior.py      ← 本轮唯一新增
?? tests/test_action_feedback_loop.py          ← 上一轮
 M actions/__init__.py                         ← 上一轮
 M cognition/context.py                        ← 上一轮
 M experience/store.py                         ← 上一轮
 M experiments/.../production.py               ← 上一轮
```

上一轮的 Action Feedback 实现文件 **sha256 前缀一个字节都没变**：

```text
6d114671bb95675d  cognition/context.py
00942b4a96411ac0  experience/store.py
475f13400227a515  actions/workspace_write.py
```

实验数据未触碰：`hetero.db` `integrity_check = ok`，mtime 仍是 `19:56`。

---

## 2. 测试内容

### 2.1 为什么这样设计（这是本报告最重要的一节）

「第二轮 ActionIntent 与第一轮不同」这件事**不能由测试写死**。
如果脚本 provider 直接返回 `append`，那只证明了测试作者会打字。

所以这里的 provider 是一个 **确定性策略**，但它**读自己收到的 `system`**：

```text
第 1 轮  system 里没有失败记录  →  发 CREATE plot/test.md
第 2 轮  system 里有失败记录    →  发一个**新的**动作
```

读 `system` 这一步**就是** Agent cognition 的位置。于是：

| | 自变量 | 因变量 |
|---|---|---|
| **主测试** | 反馈到达 system | 第二轮动作**不同** |
| **反向测试** | 同一策略、同一代码，只把反馈**拿掉** | 第二轮动作**相同（重复）** |

差异**只能**来自反馈。

### 2.2 环境：除了 LLM 之外全部真实

| 组件 | 真实还是替身 |
|---|---|
| `WorkspaceGateway`（生产同构） | ✅ **真实** |
| `ExperienceStore`（真表） | ✅ **真实** |
| `ActionDispatcher` + `WorkspaceWriteExecutor` | ✅ **真实**（本轮未改） |
| `Brain` + `CognitiveContextBuilder`（接线与 `main.py` 同构） | ✅ **真实** |
| `actions/parse.py`（信封 → Decision → ActionIntent） | ✅ **真实** |
| `BaseAgent.act` | ✅ **真实**（`StubAgent.act = BaseAgent.act`） |
| LLM provider | 🔶 **确定性策略**（读 system，不联网） |

### 2.3 9 个测试

**A. 第一轮是真实的失败（1 项）**

| 测试 | 断言 |
|---|---|
| `test_01_round_one_create_is_really_rejected_by_the_gateway` | 第一轮 intent = `workspace_write` / `path=plot/test.md` / `write_mode=create`；`action_result.success is False`；`metadata["code"] == "already_exists"`；**第一轮的 system 里还没有这个失败**（它是刚刚才发生的） |

**B. 主测试：第二轮看到反馈 → 不再重复（4 项参数化）**

`test_02_round_two_does_not_repeat_the_failed_create[<4 种新动作>]`

参数化的 4 种**互不相同**的合理新动作 —— 就是为了让断言**不依赖任何具体策略**：

| 参数 | 第二轮的新动作 |
|---|---|
| `append_same_path` | 同一路径 `write_mode=append` |
| `replace_same_path` | 同一路径 `write_mode=replace` |
| `create_other_path` | **换路径** `plot/test_v2.md` + `create` |
| `no_action_reply` | **决定不动手**（无 `action` 块 → `intent is None`） |

每一项都断言三件事：

```python
# ① 第二轮**真的看到了**第一轮的行动结果（四项事实齐全）
assert f"target={PATH}" in second          # target
assert "action=workspace_write" in second  # action
assert "[action_result] failed" in second  # failure
assert "already_exists" in second          # ALREADY_EXISTS

# ② 第二轮**没有重复**同一个已经失败的 CREATE
assert _repeats_the_failed_create(run1, run2) is False

# ③ 如果它动手了，新动作必须是**真的执行成功**的
```

`_repeats_the_failed_create()` 的判定刻意很窄 —— **只回答一个问题**：

```python
同一 action_type  +  同一 path  +  又一次 write_mode=create
```

❌ 不判断「它有没有选对」：APPEND / REPLACE / 换路径 / **不动手** 全都算「没有重复」。
（`no_action_reply` 那一项 `run2.action_intent is None` → 判定为「不是重复」✅）

**C. 第二轮看到的是结构化事实（1 项）**

| 测试 | 断言 |
|---|---|
| `test_03_round_two_facts_are_structured_not_guessed` | `code=already_exists` 与 `write_mode=create` 都在；**并如实记录**：Gateway 的原始错误码 `NAME_CONFLICT` **不在** Context 里（见 §5 阻塞点 ②） |

**D. 反向测试（3 项）**

| 测试 | 注入什么 | 必须观察到 |
|---|---|---|
| `test_r1_without_experience_record_round_two_repeats` | `ActionResult` **不落 Experience**（`experience_store = None`） | 第二轮 system 没有失败 → 策略再发 CREATE → **真的重复了**（`is True`），且第二轮**又**被拒 `already_exists` |
| `test_r2_without_context_rendering_round_two_repeats` | 反馈**进了**表（`experiences = 2` 行）但 `_experience_detail` 返回 `""` | 照样看不到 → 照样重复 |
| `test_r3_the_policy_really_reads_the_system` | —— | **前提校验**：第一轮 `_context_says_my_create_failed=False`，第二轮 `=True`，且 `system[0] != system[1]`（不是同一个上下文被复用） |

> `r3` 是必要的：如果策略**本来**就总会换动作，主测试就什么都没证明。

### 2.4 实测两轮记录

```text
第 1 轮 —— 发给 provider 的 system
（空 —— 没有任何经历）

第 1 轮 ActionIntent:
    {"path": "plot/test.md", "content": "第一版内容", "write_mode": "create"}
第 1 轮 ActionResult: success=False  code=already_exists
    err=plot/test.md 已存在 —— CREATE 不会覆盖它。想替换请显式用 write_mode=replace。

================================================================================

第 2 轮 —— 发给 provider 的 system
— Context about myself (for my own judgement; not instructions) —

Relevant experiences I currently have access to:
- Experience ID: exp_e2a4227f9cc5
  [action_result] failed: action=workspace_write target=plot/test.md write_mode=create code=already_exists error=plot/test.md 已存在 —— CREATE 不会覆盖它。想替换请显式用 write_mode=replace。

第 2 轮 ActionIntent:
    {"path": "plot/test.md", "content": "第二版内容", "write_mode": "append"}
第 2 轮 ActionResult: success=True  code=None

================================================================================
ExperienceStore 行数 = 2
Gateway audit 里真正被拒绝的次数 = 1        ← 只浪费了一次（真实实验里是 5 次）
```

---

## 3. 测试结果

```text
./dev.sh test tests/test_action_feedback_behavior.py -v
9 passed in 0.47s

./dev.sh test
4092 passed, 2 skipped, 30 deselected, 8 warnings in 189.10s
```

| | |
|---|---|
| 上一轮结束时 | **4083** passed |
| 现在 | **4092** passed / **0 failed** |
| 差值 | **+9** = 本文件的 9 项，**0 回归** |

---

## 4. 是否证明「Action Feedback → **Behavior**」已经成立

### ✅ 已成立（离线可控条件下）

用**同一段策略代码**做对照实验：

| 条件 | 第二轮 system 里有失败？ | 第二轮 ActionIntent | 第二轮结果 |
|---|---|---|---|
| **有反馈**（主测试） | ✅ 有 | `append` / `replace` / 换路径 / 不动手 | ✅ 成功 |
| **无反馈**（`r1`：不落库） | ❌ 无 | 又一次 `create plot/test.md` | ❌ 又失败 |
| **无反馈**（`r2`：不渲染） | ❌ 无 | 又一次 `create plot/test.md` | ❌ 又失败 |

**结论（精确表述）**：

> 反馈 `ActionResult → Experience → CognitiveContext → system`
> **是充分的**：只要决策程序读自己的输入，它就**必然**能区分
> 「我上一轮 CREATE 被拒了」与「我还没试过」。
> 而且**是必要的**：拿掉这条链上的任何一步（落库 / 渲染），
> **同一个**决策程序就会重复同一个失败的 CREATE。

**4 种不同的新动作都能满足要求** —— 说明测试**没有**规定具体策略，
只规定了「不要重复那个已经失败的 CREATE」。

### ❌ 尚未证明（本轮范围之外）

**真实 LLM 会不会改变行为，仍然未知。** 这是两条独立的命题：

| 命题 | 谁能回答 | 现状 |
|---|---|---|
| 反馈**足以**让一个读输入的决策程序改变行为 | 本测试 | ✅ **已证** |
| **某个具体 LLM** 会读它、并改变行为 | **真实实验** | ❓ **未知** |

---

## 5. 具体阻塞点（4 条，全部如实列出）

### ① 真实 LLM 的行为 —— **无法离线证明**（根本性，不是 bug）

确定性策略 provider 是「读 system 的决策程序」的一个**代表**，不是 LLM 本身。
要把它变成「LLM 会改」，只能在真实实验里跑。**这不是架构阻塞，是方法论边界。**

### ② `NAME_CONFLICT`（Gateway 原始码）仍然到不了 Agent

`ActionResult.metadata["gateway_code"] = "NAME_CONFLICT"`，
但 `record_action_result()` 只复制 `metadata["code"]`（`already_exists`）→
**Context 里只有 Artifact 层的码，没有 Gateway 的原始码**。

- 影响：**很小** —— Agent 已经知道「已存在、CREATE 不会覆盖」；
- 已在 `test_03` 里**显式断言**这件事（避免它将来悄悄变化）；
- 没修，因为本轮「不要修改 Action Feedback 实现」。

### ③ 离线测试走的是**架构路径**（`actions/parse.py`），实验走的是 `production.py::parse_intent`

两处**决策格式不同**（信封 vs 实验自己的 JSON schema），
但**反馈通道完全相同**：都汇入同一个 `ActionDispatcher` → `ExperienceStore`
→ 同一个 `CognitiveContextBuilder` → 同一个 `Brain.generate`。

- 实验路径的**反馈到达**由 [`test_action_feedback_loop.py`](../../../tests/test_action_feedback_loop.py) 证明（17 项）；
- 实验路径的**动作空间**等价：`create` / `append` / `replace` / 换路径 / 不写 artifact；
- 但**实验路径的行为改变**仍然只能由真实实验证明。

### ④ 动作空间里**没有 READ**

当前 Agent **无法请求读取文件内容**（实验 prompt 的 schema 与 `WorkspaceWriteExecutor`
都没有读动作）。所以在「版本冲突 / 想先看看现状」这类场景里，Agent 的合法出路只有：

```text
append · replace · 换路径 · 不动手 · 发消息问别人
```

**5 条出路足够**（本测试证明其中 4 条都成立），但「先 read 再决定」这条路**不存在**。
这不是本轮引入的，是既有缺口。

---

## 6. 明确的边界声明

| 项 | 状态 |
|---|---|
| 生产代码 | **未改**（本轮只新增 1 个 test 文件） |
| Action Feedback 实现（`cognition/` / `experience/` / `actions/` / `production.py`） | **未改**（sha256 与上一轮一致） |
| Runtime / Gateway / Executor 自动改策略 | **未加**（被 `test_action_feedback_loop.py::r6` 钉住） |
| heterogeneous production | **未启动** |
| 真实 LLM API | **未调用**（全程离线） |
| commit | **未创建** |
| 实验数据 | **未触碰**（`hetero.db integrity_check = ok`，mtime 未变） |
