# Runtime ← ResolvedConfig 收口 —— 最终报告

**commit**：`c8ac126 refactor: complete resolved config runtime cutover`
**测试**：**4225 passed, 2 skipped, 30 deselected, 0 failed**
**结论**：**Configuration V1 = CLOSED**

---

## A. Current Runtime Config Path

```
config/config.yaml  +  .env（只有 secret）
            ↓
    load_resolved_config(GLOBAL_CONFIG_FILE, adapter_specs=adapter_specs)
            ↓   ← **唯一一次配置解释**（fail loud）
      ResolvedConfig
            ↓
    Runtime(resolved_config=resolved, …)
            ↓
  ┌─────────┴──────────┬──────────────┬────────────────┐
  Brain              Cost          journal          Router
  (from_resolved_    (from_       (message_claim_   (providers.<n>
   agent)             resolved)     lease_seconds)    .adapter)
```

**`build_runtime` 里那一次 `load_resolved_config()` 之后，Runtime 及其子系统不再自己解释配置。**

### 还有没有旧路径

| 事实 | 现在从哪来 | 旧路径 |
|---|---|---|
| `log_level` | `resolved.log_level` | ❌ 已断（`system.log_level` 不存在） |
| `database_path` | `resolved.database_path`（+ CLI `--db` / `RUNTIME_OVERRIDES`） | ❌ 已断（`storage` 段已删） |
| `message_claim_lease_seconds` | `resolved.message_claim_lease_seconds` | ❌ 已断（`system.reliability` 已删） |
| `default_provider` | `resolved.default_provider` | ❌ 已断（`llm.default_provider` 已删） |
| Agent provider | `resolved.agent(id).provider.name` ← `models.<p>.provider` | ❌ 已断 |
| Agent model | `resolved.agent(id).model_id` | ❌ 已断（不再回退 `provider.default_model`） |
| Agent credential | `resolved.agent(id).credential.env` | ❌ 已断（不再回退 provider 全局 key） |
| Provider base_url / timeout / request | `resolved.provider(name)` → `LLMRouter.provider_config` 读 canonical | ✅ 上一轮已切 |
| Cost | `resolved.cost` | ❌ 本轮才断（见 D） |

**残留（明示、非阻塞）**：`core/config.py::_project_canonical_agent()` 仍然把 canonical `agents.<id>` 投影成 Agent 形状的 dict，其中包含 `brain.provider` / `brain.model` / `brain.credential`。这是 §5 允许的「**resolver-internal representation**」—— Runtime **不再**读它做配置事实（Guard 1 有守卫），但 `tests/conftest.py` 的测试基线与 `tests/test_brain.py` 仍在用 `BrainSettings.from_agent_config`（已标 `DEPRECATED`）。

---

## B. Removed Legacy Reads

| 删除/切断的旧路径 | 位置 | 处理 |
|---|---|---|
| **`BrainSettings.from_agent_config(agent.config)`** 作为生产路径 | `main.py` | → `from_resolved_agent(resolved.agent(agent_id))`；旧方法标 `DEPRECATED` |
| **`credential_config=agent.config.credential`** | `main.py` | → `{"api_key_env": resolved_agent.credential.env}` |
| **`CostCalculator.from_config(config)`**（读已删除的 `llm.cost.*`） | `main.py:686` | → `CostCalculator.from_resolved(resolved.cost)`；旧方法标 `DEPRECATED` |
| **`config.get("runtime.log_level")`** | `main.py:666` | → `resolved.log_level` |
| **`config.get("runtime.message_claim_lease_seconds")`** | `main.py:750` | → `resolved.message_claim_lease_seconds` |
| `.env` 的 3 个 **B 类 fallback key** | `.env` | **已删除**（Runtime 不再依赖全局凭据回退） |
| `.env.example` 里同样的 3 个 | `.env.example` | 已删除；与 `.env` 变量名集合一致 |
| 函数内重复的 `from core.paths import GLOBAL_CONFIG_FILE` | `main.py` | 提到模块级 |

**`RETIRED_KEYS` 守卫保留且仍然生效**（§10）：`system.log_level` / `system.reliability` / `storage` 一旦回归就报错 —— 有 3 项参数化测试钉住。

---

## C. Provider / Model / Credential

**最终解析链**（每一段都只走一次）：

```
Agent
  ↓ agents.<id>.brain.model = <model profile>
Model Profile
  ↓ models.<profile>.model_id  → 真实 model id
Provider
  ↓ models.<profile>.provider
Endpoint
  ↓ providers.<name>.base_url / timeout_seconds / request
adapter
  ↓ providers.<name>.adapter
ProviderRegistry（adapter_classes() 唯一映射表）
  ↓
Provider 实例

Agent
  ↓ agents.<id>.brain.credential = <credential profile>
Credential Profile
  ↓ credentials.<profile>.env
环境变量名
  ↓ os.environ（.env 或真实环境变量）
Secret
```

🔒 **Credential 不从 Provider 推导** —— 有专门测试 `test_E2_credential_is_independent_of_provider`：把 `agent_a` 的 credential 换成百炼那把，provider 保持 deepseek 不变。

🔒 **Provider Registry 不再硬编码配置事实**：`build_default_registry(config)` 按 `providers.<name>.adapter` 动态注册。unknown adapter → `ConfigurationError`（**不退回 mock**，错误信息明确写出来）。

---

## D. Cost

**修掉一个真实缺陷。** `main.py:686` 原来读 `llm.cost.*` 点号路径 —— 而那一段在 Configuration V1 里**已经不存在**（canonical 是顶层 `cost:`）。

后果：`CostRule.from_config()` 的每个字段都读不到 → **静默退化成 Python 默认值**（`0.01 AIC/1k`、`"zero"`、`{}`）。也就是说 `config.yaml` 里的 `cost:` 段**写了但完全不生效**。

现在：

```python
cost_calculator=CostCalculator.from_resolved(resolved.cost),
```

`CostRule.from_resolved(mapping)` 直接读已经解析好的 `resolved.cost`。**只改配置来源，没有改任何费率语义，也没有改 AIC 结算逻辑。**

`from_config` 保留（标 `DEPRECATED`），因为测试用 `CostCalculator.from_config({})` 拿一份「纯默认值」规则。

---

## E. Guards

新增 `tests/test_resolved_config_runtime.py`（**36 项**）：

| Guard | 内容 |
|---|---|
| **Guard 1** | `main.py` 不读 `storage.database_path` / `system.log_level` / `system.reliability` / `llm.*`；不用 `BrainSettings.from_agent_config(agent.config)`；Cost 走 `from_resolved` |
| **Guard 2** | **`build_runtime` 函数体内零环境变量直读**（按 AST 定位函数体，不靠行号）；只有 `core/config.py` 解析 `.env` |
| **Guard 3** | `Runtime` 持有 `resolved_config` 且**无默认值**（必填）；两个旧构造器必须标 `DEPRECATED` |
| **Guard 4** | 四个 runtime 事实**缺一即 fail loud**（参数化 ×4）；`main.py` 里这三件事没有第二个 `config.get` fallback |
| **§10** | `RETIRED_KEYS` 守卫仍存在且仍生效（参数化 ×3） |

**全部是 AST / 结构级守卫**，不是字符串匹配；`_code_only()` 去掉注释行，避免自引用假红。

**保留的既有守卫**：`production.py` 的 `test_22`（不直接改 Task 状态）、`test_23`（无 WorkflowEngine/Coordinator）、`TestNoSecondCompletionCriterion`（只有一套完成判据）、Completion/Acceptance 的 48 项。

---

## F. Tests

```
$ ./dev.sh test
4225 passed, 2 skipped, 30 deselected, 0 failed   (117s)
```

| 指标 | 值 |
|---|---|
| **passed** | **4225** |
| **failed** | **0** |
| skipped | **2**（既有，未新增） |
| deselected | **30**（`-m "not real_api"`，既有） |
| 本轮基线 | 4189 |
| 本轮净增 | **+36** |

### Test A–G（§14）逐条

| | 内容 | 测试 |
|---|---|---|
| **A** | 改 `runtime.log_level` → Runtime 得到新值 | `test_A_log_level` |
| **B** | 改 `runtime.database_path` → 使用新值 | `test_B_database_path` |
| **C** | 改 `agents.<id>.model` → 新 model + 新 provider | `test_C_agent_model` |
| **D** | 改 `agents.<id>.credential` → 新 credential env | `test_D_agent_credential` |
| **E** | 改 `models.<id>.provider` → provider 解析变化 | `test_E_model_provider` + `test_E2_credential_is_independent_of_provider` |
| **F** | unknown model/provider/credential/adapter → **fail loudly** | `TestF_FailLoud`（参数化 ×4 + 不发 mock + 缺 credential） |
| **G** | 删除 `.env` fallback key → canonical 凭据仍正常 | `TestG_CredentialStillResolves`（4 项） |

### 修改的既有测试（2 个，都是**规则变更**，不是弱化）

| 测试 | 改动 | 理由 |
|---|---|---|
| `tests/test_config_resolver.py::base_canonical` | 夹具补齐 `message_claim_lease_seconds` + `default_provider` | `runtime` 段现在要求四个事实；夹具是**输入数据**不是断言 |
| `tests/test_deepseek_provider.py::test_env_example_has_empty_key` | 从「查 `DEEPSEEK_API_KEY=`」改为「查**全部 5 个** canonical secret 存在且为空 + example 无多余变量」 | 那个 fallback key 按 §9 **已按规格删除**。新断言**覆盖面更宽**（5 把而非 1 把） |

**未删除任何负向测试 / 未 skip / 未 xfail / 未弱化断言。**

---

## G. ./dev.sh config

```
10/10 agents resolve                       ✅
runtime: {log_level: INFO, database_path: data/economy.db,
          message_claim_lease_seconds: 300, default_provider: mock}
database unchanged                          ✅（指向不存在的临时路径，命令结束后仍不存在）
working tree unchanged                      ✅（config/ 无改动；./dev.sh config 不写任何文件）
```

---

## H. .env

**最终变量名集合（5 个，与 `.env.example` 完全一致）：**

```
DEEPSEEK_KEY_AGENT_A
DEEPSEEK_KEY_AGENT_C
DOUBAO_API_KEY
BAILIAN_KEY_AGENT_D
BAILIAN_KEY_AGENT_E
```

**本轮删除（3 个，B 类 fallback）：**

```
DEEPSEEK_API_KEY
BAILIAN_API_KEY
GROK_API_KEY
```

**没有任何 secret value 出现在本报告或任何输出里。**

守卫确认：`.env` 里没有 `*_MODEL` / `*_BASE_URL` / `LOG_LEVEL` / `DB_PATH` 之类的非 secret 配置项（`test_dotenv_holds_only_the_canonical_secrets`）。

**关于 B 类的删除时机**：规格 §9 要求「只有在确认 Runtime 已完全切换后才允许清理」—— 本轮的切换与删除**在同一个 commit 里**，并且 `TestG_CredentialStillResolves::test_no_agent_relies_on_a_global_fallback_key` 机械证明没有任何 Agent 的 credential 指向那 3 个名字。

---

## I. Git

```
$ git diff --check
（无输出）✅

$ git status --short -- . ':!experiments'
 M .env.example
 M agents/brain.py
 M core/config_resolver.py
 M llm/cost.py
 M main.py
 M tests/test_config_resolver.py
 M tests/test_deepseek_provider.py
?? tests/test_resolved_config_runtime.py

$ git diff --stat
 7 files changed, 206 insertions(+), 56 deletions(-)      （+ 新测试文件 36 项）
```

**暂存区只加入 8 个明确文件** —— 已确认其中没有 `*.db` / `*.db-wal` / `*.db-shm` / `.env` / `results/` / `*.log`。

**提交后**

```
$ git log --oneline -4
c8ac126 refactor: complete resolved config runtime cutover
51af6d5 fix: close completion acceptance boundary semantics
b7489a1 refactor: finalize canonical configuration
fe22a21 refactor: consolidate configuration into canonical config
```

`b7489a1` / `51af6d5` **未被 squash、未被修改**。

---

## J. Known Issues

只列**真正剩余**的：

**1. 🔴 「Runtime 完全切换」仍有两条未走 resolved 的路径（都不是配置事实，但要知道）**

- **CLI `--db`**：仍然直接决定数据库路径（`--db` > `AI_ECONOMY_DB_PATH` > `resolved.database_path`）。这是**刻意的**：CLI 参数是运行时选择，不是配置事实。但它意味着 `resolved.database_path` 不是数据库路径的**唯一**来源。
- **`storage/database.py::create_database()`** 在 `db_path=None` 时仍调 `load_global_config()` 自己读 —— 这条路径**不经过** `ResolvedConfig`。`Economy.bootstrap` 在 main 路径上总是收到显式的 `db_path`，所以生产路径走不到；但库函数本身仍然是旧式读取。**没有改它**：改它要动 `Economy.bootstrap` 的签名，超出「只完成 Runtime 的配置事实切换」。

**2. `AgentConfig` 的 LLM 字段仍是「已弃用的镜像」**

`core/config.py::_project_canonical_agent()` 仍会投影出 `brain.provider` / `brain.model` / `brain.credential`。Runtime 不再读它们（有 Guard 1），但 `tests/conftest.py` 的测试基线与 `tests/test_brain.py` 仍在用。彻底删除需要把测试基线一起改到 ResolvedAgent —— 那是**测试基建的改法**，不是 Runtime 的配置事实问题。

**3. `task.default_timeout_seconds` / `future.*` 仍是 0 读取者**

按 §17 **刻意没有删除、也没有本轮给它们加功能**，只是记录为 `unused / future configuration`。

**4. `main()` 的 120 分钟真实退出仍未观测**

这是上一轮的遗留（§19 本轮同样禁止跑实验），与本轮配置切换无关。

**5. `CostRule.from_config` / `BrainSettings.from_agent_config` 仍存在**

标了 `DEPRECATED`、有 Guard 3 钉住「生产路径不用」，但**类型本身没有删除** —— 因为测试依赖它们。删掉需要先改测试基建。

---

## 一句话结论

> `ConfigurationResolver` 负责解释配置，`ResolvedConfig` 负责表达事实，`Runtime` 负责消费事实 ——
> **Runtime 不再解释配置**。四个 runtime 事实、Agent 的 provider/model/credential、以及 Cost
> 全部来自 `resolved`；旧读取路径已断，`.env` 只剩 5 个 canonical secret，
> `RETIRED_KEYS` 守卫仍然生效，10 Agent baseline **0 drift**。
