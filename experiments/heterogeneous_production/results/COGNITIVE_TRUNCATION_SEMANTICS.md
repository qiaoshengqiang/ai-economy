# finish_reason=length 语义闭环 —— 报告

**commit**：`08326bc fix: model cognitive output truncation semantics`
**测试**：**4259 passed, 2 skipped, 30 deselected, 0 failed**

---

## A. Current Output Path

```
Provider Adapter（llm/openai_compatible.py）
   ↓ 把 API 的 finish_reason 原样放进 LLMResponse
LLMResponse.finish_reason                      ← 原始技术事实
   ↓
LLMResponse.output_status                      ← 语法契约（派生属性）
LLMResponse.cognitive_status   ★新增           ← 语义完成度（派生属性）
   ↓
actions/run.py::run_cognition()
   ├─ 读 cognitive_status / finish_reason（鸭子类型，不 import llm/）
   ├─ TRUNCATED → **不派发 Action** + WARNING 日志
   └─ 写进 CognitiveRunResult（output_status / cognitive_status /
      finish_reason）
   ↓
agents/base_agent.py::act()
   └─ is_truncated → ExperienceStore.record(source="observation", …)
   ↓
experience 表（复用既有表，**未新增**）
   ↓
下一轮 CognitiveContext.relevant_experiences
   ↓
cognition/context.py::to_text() 渲染给 Agent
```

**两个维度正交**（§11）—— 这是本轮最重要的结构决定：

| 维度 | 回答 | 取值 |
|---|---|---|
| `output_status` | 解析器能不能拿到**结构**？ | `VALID_CONTENT` / `EMPTY_CONTENT` |
| `cognitive_status` | 这一轮认知**跑完了**吗？ | `COMPLETE` / `TRUNCATED` / `INCOMPLETE` / `UNKNOWN` |

`output_status` 的**语义没有改动**（判据仍然只是 content 是否为空），所以没有破坏任何既有测试。新维度是**独立增加**的。

---

## B. finish_reason Mapping

| `finish_reason` | → `cognitive_status` | 理由 |
|---|---|---|
| `stop` | `COMPLETE` | 模型自然结束 |
| `length` | **`TRUNCATED`** | 撞到 token 上限被截断 |
| `content_filter` | `TRUNCATED` | 输出被过滤，没有正常完成 |
| `tool_calls` | `INCOMPLETE` | 模型转去调工具，正文没写完 |
| `function_call` | `INCOMPLETE` | 同上 |
| 其它非空值 | `INCOMPLETE` | 认不出来 —— 如实说「没正常跑完」，**不**谎称截断 |
| 缺失 / 空 | `UNKNOWN` | provider **没有上报** → 不假装 `COMPLETE`，也不假装 `TRUNCATED` |

§3 要求「不要机械地把所有非-stop 都归类」—— `INCOMPLETE` 与 `UNKNOWN` 就是为此存在的两个诚实档位。

**`UNKNOWN` 不阻断 Action，只有 `TRUNCATED` 阻断** —— 这样既修正了 `length`，又不会因为某个 provider 不上报 `finish_reason` 而改变既有行为。

---

## C. Action Boundary

**最终选择：保留 ActionIntent，但不执行。**

依据现有 Action 执行架构（`decision.is_action` + `dispatcher.dispatch(intent)`）：

| | |
|---|---|
| **不执行** | `finish_reason=length` 说明模型**还没输出完**。截断点之后可能还有内容（更完整的 action 参数、本该跟着的 `reflections` 段）。「JSON 恰好能解析」**不能**证明「模型完成了这一轮认知」。 |
| **保留 intent** | ActionIntent 是**真实发生过的事实**（模型确实输出了它）。丢掉它等于篡改观测。所以 `run.action_intent` 仍然有值，只是 `run.action_result is None`。 |
| **不发明失败行动** | §6：没有 `ActionFailure` / `RETRY` / `ABORT` / `RECOVER`，**没有**引入新的 `ActionResult` 状态。 |

实现上是一条显式的双分支，并有 AST 守卫钉住「`dispatch(` 必须被截断判定保护」。

---

## D. Persistence

**复用 Experience，没有新增表、没有新建 `CognitiveTurnStore`**（§8）。

`BaseAgent.act()` 在 `run.is_truncated` 时调用既有的
`ExperienceStore.record(agent_id, "observation", …)`：

```python
result = {
    "observed_state": "cognitive_output_truncated",   # 结构化，可机械读出
    "cognitive_output": "TRUNCATED",
    "finish_reason": "length",
    "output_status": "VALID_CONTENT",
    "cognitive_status": "TRUNCATED",
    "action_skipped": True,
    "action_kind": "...",
}
feedback = "上一轮认知输出未完整完成：模型输出达到 token 上限
            （finish_reason=length）。这一轮认知被标记为 TRUNCATED。"
```

§9 要求的 `finish_reason` / `output_status` 都在；`action_skipped` 是额外的一条事实（截断导致 Action 被跳过）。**没有新增 schema 字段** —— `result` 本来就是 JSON 列。

记录失败**不会**破坏主要 Cognition（`try/except` + WARNING）。

---

## E. Next-turn Visibility

测试 `TestD_NextTurnVisibility::test_experience_renders_into_next_context` 证明：

```python
ctx = CognitiveContext(relevant_experiences=[<截断 Experience>], other=[...])
text = ctx.to_text()
assert "TRUNCATED" in text      # ✅ 看得见
assert "length" in text         # ✅ 看得见
```

同一测试**反向断言不写策略**：

```python
for banned in ("你必须要", "你必须", "must retry", "应该重试"):
    assert banned not in text
```

即：Context 只呈现**事实**（「上一轮输出被截断」），由 Agent 自己决定下一步 —— 符合「规则限制结构，策略决定行为」。

⚠️ 诚实说明：这条测试证明的是「**一条截断 Experience 能被 Context 渲染出来**」，也就是**通道是通的**。它**没有**证明「`CognitiveContextBuilder` 在真实检索时一定会把这条 Experience 选进来」—— 那取决于既有的 `retrieve_relevant()` 相关性排序，本轮没有改它（改了就是扩张检索策略，超出范围）。

---

## F. Guards

`tests/test_cognitive_output_truncation.py` 里的 6 项守卫，**全部是 AST / 语义级**：

| 守卫 | 防的是什么 |
|---|---|
| `test_output_status_is_not_derived_from_finish_reason` | `output_status` 的判据**只能**是 `content`。若它开始看 `finish_reason`，两个维度就退化了 —— 那正是本 Bug 的成因 |
| `test_cognitive_status_is_not_written_from_output_status` | 反向：`cognitive_status` 只看 `finish_reason`，不看 `content` |
| `test_no_code_forces_valid_content_on_length` | 全仓 AST 扫「`finish_reason` 与 `VALID_CONTENT` 出现在同一个 `if` / 赋值里」 |
| `test_action_dispatch_is_gated_on_truncation` | `actions/run.py` 的 `dispatch(` 必须位于受截断保护的分支里 |
| `test_no_retry_engine_introduced` | 不许出现 `RetryEngine` / `RetryPolicy` / `AutoRetry` / `CognitiveRetry` / `RetryScheduler` |
| `test_truncation_does_not_raise` | 截断是**正常返回值**，不是异常（§4） |

**前两条守卫我第一版写错了**：`ast.unparse(func)` 把 **docstring** 也算进去了，而我的 docstring 里正好写了「与 `output_status` 正交」—— 于是守卫**假红**，被自己绊倒（AGENTS.md §12 点名的「子串匹配误报」）。已改为**先剥掉 docstring 再看可执行代码**。

---

## G. Tests

```
$ ./dev.sh test
4259 passed, 2 skipped, 30 deselected, 0 failed   (116s)
```

| 指标 | 值 |
|---|---|
| **passed** | **4259** |
| **failed** | **0** |
| skipped | **2**（既有，未新增） |
| deselected | **30**（既有） |
| 本轮基线 | 4225 |
| 本轮净增 | **+34**（全部来自新测试文件） |

**§12 四类测试全部覆盖**：

| | 测试 | 覆盖 |
|---|---|---|
| **A** | `TestA_NormalStop`（3 项） | `stop` → `COMPLETE`；**Action 照常执行**；`output_status` 语义不变 |
| **B** | `TestB_LengthTruncated`（4 项） | `length` → `TRUNCATED`；与 `VALID_CONTENT` **同时成立**；不是 Provider Error；事实带得出去 |
| **C** | `TestC_LengthWithParseableAction`（5 项） | 可解析 Action **不执行**；intent 保留；不发明失败行动；空内容也判截断 |
| **D** | `TestD_NextTurnVisibility`（3 项） | 持久化成 observation Experience；正常 stop **不**产生；下一轮 Context 看得见 |
| 映射 | `TestFinishReasonMapping`（12 项） | 全表 + 大小写 + 未上报 + 未知值 |
| Cost | `TestCostSemanticsUnchanged`（2 项） | 截断不退款；`cognitive_status` 不进入计费输入 |
| Guards | `TestGuardsAgainstRegression`（6 项） | 见 F |

**未删除任何旧测试 / 未 skip / 未 xfail / 未弱化断言。**

---

## H. Cost

**AIC / token 语义完全未改。**

- 没有改 `llm/cost.py` 的任何费率逻辑；
- 没有退款、没有重算、没有改 ledger；
- 实测（`test_truncated_is_not_a_refund`）：截断响应**照常消耗 token 并计费**（`tokens > 0`、`known is True`、`cost > 0`）；
- 实测（`test_cognitive_status_does_not_enter_cost_input`）：`stop` 与 `length` 两个响应的 `cost_of()` 结果**相同** —— 成本只由 token 决定，`cognitive_status` 不参与。

---

## I. Production

- ❌ **本轮没有调用真实 API**
- ❌ **本轮没有启动 heterogeneous production experiment**
- ❌ 没有修改 `experiments/` 下的历史 DB / log / 产物
- ❌ 没有修改 Completion / Acceptance、Task / Commerce / Stage、Configuration V1、Action Taxonomy
- ❌ 没有新增自动 retry / RetryEngine，没有让 Runtime 替 Agent 决定重试

---

## J. Known Issues

**1. 🔴 检索不保证：截断 Experience 可能选不进下一轮 Context**

`retrieve_relevant()` 用既有的相关性排序（`max_experiences` 默认 5）。如果同一 Agent 已有更多「更相关」的经验，截断那条可能落选 —— 那样 Agent 就**看不到**了。

本轮**没有改检索策略**（那属于扩张，超出范围）。已用测试证明**渲染通道是通的**，但没有证明**一定被选中**。若要让「截断必定可见」，需要给它一个保留位（例如「最近一条 observation 必进」）—— 那是独立的一轮。

**2. `CognitiveContextBuilder` 不会自动把截断事实放进 Context**

本轮走的是 **Experience 通道**（§8 明确要求优先复用）。因此可见性依赖检索，而不是一个专门的字段。如果以后要求「必定可见」，应加一个显式的 context 字段而不是加强检索启发式。

**3. `test_brain.py::TestLLMCostWiring` 有测试顺序依赖（既有问题，本轮未引入）**

这两个测试**单独跑会失败**（`ProviderDisabledError: DEEPSEEK_API_KEY 未设置`），但在全量套件里通过 —— 说明它们依赖另一个测试文件在会话里设置的某个环境变量。

我**验证过这不是本轮引入的**：把本轮所有改动 `git stash` 掉、在完全干净的 `c8ac126` 上单独跑，**同样失败**。也没有把它算作「已验证通过」。

**4. `INCOMPLETE` / `UNKNOWN` 目前没有下游消费者**

它们被正确地**建模并记录**了（`run.cognitive_status`），但除了日志和 Experience，没有别的代码分支区分它们。这是刻意的：§15 明确本轮只做「识别 + 记录 + 可见」，不做策略。

**5. `action_skipped` 只是事实标记，没有对应的 ActionResult**

截断导致 Action 没执行，所以 `action_result is None`（不是 `ActionResult(success=False)`）。这是 §6 的要求（不发明失败行动），但调用方要区分「没执行」和「执行了但没结果」需要看 `cognitive_status`。
