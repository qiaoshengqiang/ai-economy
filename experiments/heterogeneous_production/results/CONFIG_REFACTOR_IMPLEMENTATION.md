# CONFIGURATION SYSTEM REFACTOR —— 实现报告

**状态**：已实现，**未 commit**（HEAD 仍是 `a16dca6`）
**测试**：**4135 passed, 2 skipped, 30 deselected, 0 failed**（`./dev.sh test`，112 秒）
**行为**：10/10 Agent 与迁移前快照**逐项一致**（§H 有机械证据）
**依据**：`CONFIGURATION_SYSTEM_AUDIT.md` + `配置系统重构.rtf`

---

## A. 最终配置源

### A1. 现在只有 **2 个** 来源

| # | 文件 | 内容 | git |
|---|---|---|---|
| 1 | **`config/config.yaml`** | **全部非秘密配置**（provider / model / credential 引用 / agent / economy / task / runtime / cost / system） | ✅ 跟踪 |
| 2 | **`.env`（+ 真实环境变量）** | **只有 secret**（API Key / Token） | ❌ gitignored |

### A2. 已删除的来源

| 来源 | 处理 | 证据 |
|---|---|---|
| `agents/<id>/config.yaml` × **10** | **删除**（内容已迁入 `config.yaml :: agents.<id>`） | `git diff --diff-filter=D` 列出 10 个 |
| `config.yaml :: llm.providers`（含 `model` / `base_url` / `api_key_env` / `model_env` / `base_url_env` / `timeout_seconds` / `enabled`） | **删除整个 `llm:` 段**（170 行） | 顶层键从 13 个降到 12 个，`llm` 不再存在 |
| `llm.providers.grok` 整块 | **删除**；grok 改为「**代码层**已知但未实现」无条件登记 | `llm/router.py::_register_unimplemented` |
| `llm.providers.mock.simulated_input_tokens` / `simulated_output_tokens` | 随 `llm:` 段一起删除（原本 0 读取者） | —— |
| `.env` 的 `*_MODEL` / `*_BASE_URL` 的**配置角色** | 代码不再依赖；值已 materialize 进 `models:` / `providers:` | §F |
| `AgentConfig.model` 的隐式回退（读 `llm.providers.<p>.model`） | **删除**，改为一律只读 `brain.model` | `core/config.py` |
| `Config.get` 里两条硬编码 env `if` | 收敛为 **`RUNTIME_OVERRIDES` 显式清单**（4 项，2 个变量） | `core/config.py` |

### A3. 仍是「声明式默认值」（**不是**静默兜底）

| 项 | 位置 | 说明 |
|---|---|---|
| `llm.default_provider` 的 `"mock"` | `config.yaml :: runtime.default_provider` | **显式写在配置里**；代码里只是最后一级字符串默认 |
| `MockProvider.default_model = "mock-model-v1"` | `llm/mock.py` | 类默认（Provider 自己的知识） |
| `providers.<n>.default_model` | `config.yaml` | **显式**说明「不选模型时用哪个 profile」，而不是靠「哪一项非空」 |
| 未声明的 Agent（`agent_poor` 等）→ 全局配置 + `default_provider` | `core/config.py::load_agent_config` 第 ④ 档 | **有意保留**（测试用临时 Agent）；**声明在 canonical 里的 Agent 引用悬空会直接报错** |

---

## B. 最终优先级

### B1. 唯一的解析链

```text
Agent → Model Profile → model_id
                         ↓
                      Provider → Adapter
                         ↓
                   base_url / timeout / request

Agent → Credential Profile → 环境变量名 → Secret（只在 .env）
```

### B2. 逐字段的真实优先级（现在每一条都只有**一个**来源）

| 字段 | 取值 | 是否还有第二来源 |
|---|---|---|
| `provider` | `agents.<id>.brain.model` → `models.<profile>.provider` | ❌ 无（Agent 里禁止写 provider） |
| `model_id` | `agents.<id>.brain.model` → `models.<profile>.model_id` | ❌ 无（provider 段不再给模型） |
| `base_url` | `providers.<n>.base_url` | ❌ 无 |
| `timeout_seconds` | `providers.<n>.timeout_seconds` | ❌ 无 |
| `request`（`max_tokens_field` / `extra_body`） | `providers.<n>.request.*` | ❌ 无 |
| **credential（env 变量名）** | `agents.<id>.brain.credential` → `credentials.<profile>.env` | ❌ 无（**不再回退 provider 全局 key**） |
| `api_key` | `credentials.<profile>.env` → `os.environ` | ❌ 无（密文只在 `.env`） |
| `temperature` / `max_tokens` | `agents.<id>.brain.*` | ❌ 无 |
| `system_prompt` | `agents.<id>.brain.system_prompt`（`.strip()`，与旧行为逐字节一致） | ❌ 无 |
| `log_level` / `database_path` | `runtime.*`（旧 `system.*` / `storage.*` 是过渡镜像，Guard 1 强制两者一致） | ⚠️ 过渡期成对存在，已由 Guard 1 锁住 |

### B3. 环境变量的角色（**缩小了**）

| 用途 | 机制 |
|---|---|
| **Secret** | `.env` → `os.environ` → `credentials.<profile>.env` 指定的变量名 |
| **运行时覆盖（仅 2 个变量）** | `core/config.py :: RUNTIME_OVERRIDES`：`AI_ECONOMY_LOG_LEVEL` / `AI_ECONOMY_DB_PATH` |
| **环境 vs `.env` 的方向** | 真实进程环境变量 **优先**（`load_dotenv(override=False)` + 退化路径 `setdefault`） |
| **不再有** | 任何 `*_MODEL` / `*_BASE_URL` / `provider` 的环境变量配置角色 |

### B4. 🔴 修掉的「Model 优先级倒置」（§B1 of AUDIT）

**重构前**：`AgentConfig.model` 回退到 `llm.providers.<p>.model`，非空时变成**显式**参数，**静默屏蔽** `.env`；只在一部分 provider 上发生。

**重构后**：
- `AgentConfig.model` **只有** `brain.model` 一个来源（那个回退已删）。
- provider 的默认模型改为**显式声明** `providers.<n>.default_model: <model profile>`。
- **可观察证据**：`./dev.sh providers` 以前同一屏里 `deepseek model=deepseek-chat` 而 `agent_a model=deepseek-flash`；现在 provider 行与 agent 行语义分离且各自正确。

---

## C. 最终配置结构

`config/config.yaml`（**484 行**，13 → 12 个顶层键）：

```yaml
system:      {name, version, log_level, reliability:{message_claim_lease_seconds}}
storage:     {database_path}
economy:     {currency, currency_name, tokens_per_ai_coin, initial_balance,
              amount_precision, insolvency_threshold}
task:        {default_timeout_seconds}
future:      {enable_network_transport, enable_blockchain_ledger, enable_p2p_discovery}

# ── 以下为 Canonical V1（新增）─────────────────────────────
version: 1
runtime:     {log_level, database_path, default_provider}
providers:   mock / deepseek / doubao / bailian          ← 4 个端点
models:      deepseek_chat / deepseek_flash / doubao_novel /
             qwen_fast / qwen_max / mock_model            ← 6 个 model profile
credentials: deepseek_key_a / deepseek_key_c / doubao_key /
             bailian_key_d / bailian_key_e                 ← 5 个凭据引用
cost:        {ai_per_1k_tokens, unknown_token_policy, model_rates}
agents:      agent_a…agent_e + novel_world_builder…novel_reader  ← 10 个（完整）
```

**实际片段（providers / models / credentials）**：

```yaml
providers:
  mock:     {adapter: mock,     timeout_seconds: 300, default_model: mock_model}
  deepseek: {adapter: deepseek, base_url: https://api.deepseek.com,
             timeout_seconds: 300, default_model: deepseek_chat}
  doubao:   {adapter: doubao,   base_url: https://ark.cn-beijing.volces.com/api/v3,
             timeout_seconds: 300, default_model: doubao_novel,
             request: {max_tokens_field: max_completion_tokens,
                       extra_body: {thinking: {type: disabled}}}}
  bailian:  {adapter: bailian,  base_url: https://dashscope.aliyuncs.com/compatible-mode/v1,
             timeout_seconds: 300}
             # ⚠️ 故意不给 default_model：两个模型，没有天然的默认

models:
  deepseek_chat:  {provider: deepseek, model_id: deepseek-chat}
  deepseek_flash: {provider: deepseek, model_id: deepseek-flash}
  doubao_novel:   {provider: doubao,   model_id: ep-20261004151436-sgwpt}
  qwen_fast:      {provider: bailian,  model_id: qwen3.8-flash}
  qwen_max:       {provider: bailian,  model_id: qwen3.8-max}
  mock_model:     {provider: mock,     model_id: mock-model-v1}

credentials:
  deepseek_key_a: {env: DEEPSEEK_KEY_AGENT_A}    # agent_a + novel_world_builder 共用
  deepseek_key_c: {env: DEEPSEEK_KEY_AGENT_C}    # agent_c + novel_plot_architect 共用
  doubao_key:     {env: DOUBAO_API_KEY}          # agent_b + novel_author 共用
  bailian_key_d:  {env: BAILIAN_KEY_AGENT_D}     # agent_d + novel_editor 共用
  bailian_key_e:  {env: BAILIAN_KEY_AGENT_E}     # agent_e + novel_reader 共用
```

**Agent 段（以 `novel_author` 为例，**注意没有任何 provider / URL / env 变量名**）**：

```yaml
agents:
  novel_author:
    name: Novel Author
    brain:
      model: doubao_novel          # ← 引用（profile 名，不是 model id）
      credential: doubao_key       # ← 引用（profile 名，不是环境变量名）
      temperature: 0.7
      max_tokens: 16384
      system_prompt: |
        你是 Novel Author，…
    economy: {initial_balance: 100, min_acceptable_price: 25, risk_appetite: 0.5}
    capabilities: {skills: [...], estimated_tokens_per_task: 30000}
    negotiation: {accept_price: 50, opening_ask: 60, walk_away_price: 25, max_rounds: 2}
    behavior: {allow_outsourcing: false, allow_bidding: true}
```

**5 个共享事实一目了然**：5 个 credential 被 10 个 Agent 两两共用 —— 这是**重构前的真实情况**（那些过期注释一直没说清），现在写明白了。

### C1. 新增的模块与数据类

`core/config_resolver.py`（**新文件**，约 800 行）：

```text
ConfigLoader      ← 读 YAML，分离 canonical / legacy 段
ConfigValidator   ← 4 条永久守卫
ConfigResolver    ← 引用 → 具体值
ResolvedConfig
  ├── ResolvedProvider    (name, adapter, base_url, timeout_seconds,
  │                        request, default_model_profile, default_model_id)
  ├── ResolvedModel       (profile, model_id, provider)
  ├── ResolvedCredential  (profile, env, present)     🔒 无 material
  ├── ResolvedAgent       (agent_id, name, model_profile, model_id, provider,
  │                        credential_profile, credential, temperature,
  │                        max_tokens, system_prompt, raw)
  └── ResolvedRuntimeConfig（含 sources: 每个值来自哪里）
```

**入口只有一个**：`core/config_resolver.py::load_resolved_config(...)` → 任何一步失败抛 `ConfigurationError`，**绝不返回降级配置**。

### C2. 4 条永久守卫（§15）

| # | 守卫 | 实现 | 违反时 |
|---|---|---|---|
| 1 | **同一事实多处定义 → 值不同必须报错** | `check_no_conflicting_definition` | `ConfigurationError`（列出两处值） |
| 2 | **引用完整性 + fail-loud** | `check_reference_integrity` | 报出「哪个字段 / 哪个值 / 已知有哪些」 |
| 3 | **配置文件里不许出现 secret** | `check_no_secret_in_config` | 报出可疑字段与原因 |
| 4 | **绝不静默退回 mock** | `check_no_silent_mock_fallback` + `ConfigLoader.from_file` 文件不存在即报错 | `ConfigurationError` |

**每一条都有反向测试**（真的注入违规 → 确认变红）：见 §G。

---

## D. 5 个异构 Agent 最终解析结果

`./dev.sh config` 的实际输出（**只显示环境变量名，无 key**）：

| Agent | Model Profile | Model ID | Provider | Adapter | Credential | 环境变量名 |
|---|---|---|---|---|---|---|
| `novel_world_builder` | `deepseek_chat` | `deepseek-chat` | `deepseek` | `deepseek` | `deepseek_key_a` | `DEEPSEEK_KEY_AGENT_A` |
| `novel_plot_architect` | `deepseek_chat` | `deepseek-chat` | `deepseek` | `deepseek` | `deepseek_key_c` | `DEEPSEEK_KEY_AGENT_C` |
| `novel_author` | `doubao_novel` | `ep-20261004151436-sgwpt` | `doubao` | `doubao` | `doubao_key` | `DOUBAO_API_KEY` |
| `novel_editor` | `qwen_fast` | `qwen3.8-flash` | `bailian` | `bailian` | `bailian_key_d` | `BAILIAN_KEY_AGENT_D` |
| `novel_reader` | `qwen_max` | `qwen3.8-max` | `bailian` | `bailian` | `bailian_key_e` | `BAILIAN_KEY_AGENT_E` |

**其余 5 个（也一并迁移，行为不变）**：

| Agent | Model Profile | Model ID | Provider | Credential | 环境变量名 |
|---|---|---|---|---|---|
| `agent_a` | `deepseek_flash` | `deepseek-flash` | `deepseek` | `deepseek_key_a` | `DEEPSEEK_KEY_AGENT_A` |
| `agent_b` | `doubao_novel` | `ep-20261004151436-sgwpt` | `doubao` | `doubao_key` | `DOUBAO_API_KEY` ⚠️ 见下 |
| `agent_c` | `deepseek_flash` | `deepseek-flash` | `deepseek` | `deepseek_key_c` | `DEEPSEEK_KEY_AGENT_C` |
| `agent_d` | `qwen_fast` | `qwen3.8-flash` | `bailian` | `bailian_key_d` | `BAILIAN_KEY_AGENT_D` |
| `agent_e` | `qwen_max` | `qwen3.8-max` | `bailian` | `bailian_key_e` | `BAILIAN_KEY_AGENT_E` |

**完整解析链示例**（`./dev.sh config --agent novel_author` 输出）：

```text
Agent          novel_author（Novel Author）
  ↓ config/config.yaml :: agents.novel_author
Model Profile  doubao_novel
  ↓ config/config.yaml :: models.doubao_novel
model_id       ep-20261004151436-sgwpt
  ↓ 由 models.doubao_novel.provider 解析
Provider       doubao  (adapter=doubao)
  ↓ config/config.yaml :: providers.doubao
base_url       https://ark.cn-beijing.volces.com/api/v3
timeout        300s
Credential     doubao_key
  ↓ config/config.yaml :: credentials.doubao_key
env 变量名     DOUBAO_API_KEY   ✅ 已配
temperature    0.7
max_tokens     16384
🔒 上面没有任何 API Key —— 只有环境变量名。
```

### D1. ⚠️ 一处**必须说明**的行为细节：`agent_b` 的凭据

- **迁移前**：`agent_b/config.yaml` **没有** `credential` 块 → 落到 `CredentialResolver` 的 ③ `SOURCE_GLOBAL_ENV` → 用 provider 全局 `DOUBAO_API_KEY`。
- **迁移后**：显式写成 `credential: doubao_key`（`env: DOUBAO_API_KEY`）。
- **环境变量同一个、值同一个** ⇒ **行为不变** ✅。
- 但**类别变了**：从「隐式回退」变成「显式引用」。这正是 §8 要的（`SOURCE_GLOBAL_ENV` 那条回退对 canonical 路径已经不再生效）。已在 `test_12` 里用 `GLOBAL_FALLBACK_ENV` 显式记录下来。

---

## E. Provider Registry

### E1. 现在怎么建

```python
def build_default_registry(config=None) -> ProviderRegistry:
    # ① canonical：providers.<name>.adapter → adapter_classes()[adapter]
    # ② 过渡：旧 provider 名（llm.providers 段还在时）
    # ③ 「代码里已知但没 adapter」→ 无条件登记（grok），与配置无关
```

`adapter_classes()` 是**唯一**把 `adapter:` 字符串映射到 Python 类的地方：

| adapter | 类 | `requires_base_url` | 为什么单独一个 adapter |
|---|---|---|---|
| `openai_compatible` | `OpenAICompatibleProvider` | ✅ | **通用**：任何标准 OpenAI 兼容端点 |
| `deepseek` | `DeepSeekProvider` | ✅ | 402「去充值」提示 |
| `doubao` | `DoubaoProvider` | ✅ | 404/429/401 提示 + `model_kind` |
| `bailian` | `BailianProvider` | ✅ | 401/404/429 提示（**新**：成为唯一的百炼 adapter） |
| `mock` | `MockProvider` | ❌ | 不发 HTTP |

> **关于 §6 的 `adapter: openai_compatible`**：规格示例里 deepseek 也用 `openai_compatible`。
> 我**偏离**了这一点，因为 deepseek / doubao / bailian 各自有厂商专属**错误提示**，
> 而 §18 要求「保持当前真实 API 行为」。把它们硬塞进通用 adapter 会丢掉那些提示。
> 通用 `openai_compatible` 仍然存在，并且**新增 provider 用它零 Python 改动**（§E2 已证明）。

### E2. 🔴 新增一个用已有 adapter 的 Provider —— **真的不用改 Python**

`tests/test_config_resolver.py::test_10_new_provider_needs_no_python_change` **机械证明**：

```python
# 只加配置：
cfg["providers"]["brand_new"] = {"adapter": "openai_compatible",
                                 "base_url": "https://brand-new.example.com/v1",
                                 "timeout_seconds": 45,
                                 "default_model": "brand_new_model"}
cfg["models"]["brand_new_model"]  = {"provider": "brand_new", "model_id": "brand-new-1"}
cfg["credentials"]["brand_new_key"] = {"env": "BRAND_NEW_KEY"}
cfg["agents"]["brand_new_agent"]    = {"brain": {"model": "brand_new_model",
                                                 "credential": "brand_new_key"}}
# 断言：
#   ① 校验通过  ② 解析出正确 provider/adapter/base_url/timeout/model_id/env
#   ③ LLMRouter({"providers": cfg["providers"]}) 的 registry.implemented 里**有** brand_new
#   ④ get_provider("brand_new").base_url == 配置里的值（不是类默认）
```

**结论：是。** provider 名不再需要出现在 Python 里。

### E3. 兼容性

`build_default_registry(config=None)` **保留了默认参数** —— 这一点很关键：仓库里有 **16 个调用点**（`tests/test_llm_provider.py` 11 个、`test_deepseek_provider.py` 2 个、`test_doubao_provider.py` 3 个）都是**无参**调用，
所以它们**一个都不用改**，也仍然看到重构前的 5 名 `implemented` 列表（`test_llm_provider.py:826` / `test_doubao_provider.py:310` 的精确清单断言照样通过）。

### E4. `bailian`：两个 provider 变一个

- **删除** `bailian_qwen` / `bailian_glm` 作为 canonical provider 名（它们存在的唯一理由是「旧结构一个 provider 只能有一个模型」）。
- 差异改由 `models.qwen_fast` / `models.qwen_max` 表达。
- **过渡**：`_register_legacy_names()` 仍会在「旧段还在 / 无参调用」时注册这两个名字，所以既有测试与旧脚本不炸。
- `BailianProvider` 现在有了 `name = "bailian"`（以前继承 `"openai_compatible"`）。
- **`./dev.sh providers` 现在列 4 个**（`bailian` / `deepseek` / `doubao` / `mock`）+ grok 未实现。

---

## F. 死配置

### F1. 已删除

| 项 | 原位置 | 为什么删 |
|---|---|---|
| `llm.providers.grok.*`（整块） | `config.yaml` | 无 `llm/grok.py`；**看着能用实际不可用**。改为**代码层**登记「已知但未实现」并给出接入指引 |
| `llm.providers.mock.simulated_input_tokens` / `simulated_output_tokens` | `config.yaml` | 0 个读取者 |
| `task.default_timeout_seconds` | 保留在 `task:`（**未删**） | 见 F2 |
| `AgentConfig.model` 的隐式回退 | `core/config.py` | 就是 B1 那个 bug 本身 |
| `Config.get` 的两条 env 硬编码 `if` | `core/config.py` | 收敛成 `RUNTIME_OVERRIDES` |
| `agents/<id>/config.yaml` × 10 | `agents/` | 内容已迁入 canonical |
| `DEEPSEEK_MODEL` / `DOUBAO_MODEL` / `BAILIAN_QWEN_MODEL` / `BAILIAN_GLM_MODEL` 的**配置角色** | `.env` | 值已 materialize 进 `models:` |
| `DEEPSEEK_BASE_URL` / `DOUBAO_BASE_URL` / `BAILIAN_BASE_URL` 的**配置角色** | `.env` | 值已在 `providers:` |
| `_LEGACY_PROVIDER_ALIASES` 常量 | `llm/router.py` | 删完旧段后成为死代码（删了别名注册后无人引用） |
| `experiments/heterogeneous_production/results/config_migration_baseline.json` | —— | **不是死配置**：它是迁移前快照，`test_12` 用它做回归证据，**保留** |

### F2. 暂时保留 + 原因

| 项 | 保留原因 | 什么时候能删 |
|---|---|---|
| `system.*` / `storage.*`（旧位置） | `main.py` 与 `storage/database.py` 仍读 `system.log_level` / `storage.database_path`；`runtime.*` 是 canonical 新位置。**Guard 1 强制两者值一致**，不会漂移 | 把组合根改为读 `runtime.*` 之后 |
| `task.default_timeout_seconds` | 0 个 `.py` 读取者，但它是**已文档化的对外配置项**，删除属于「改功能面」而非「改配置系统」 | 需要单独确认 |
| `future.*`（3 个开关） | 同上（`FORBIDDEN NOW` 的占位接口，有文档意义） | 不要删 |
| `_register_legacy_names()` | 让 16 个无参 `build_default_registry()` 调用点与旧 provider 名继续工作 | canonical 稳定后 |
| `cost:` 段 | 以前**不存在**（`llm/cost.py` 全走代码默认）。现在显式写进配置，**这是新增不是保留** | —— |

### F3. `.env` 里现在可以删的变量（**我没有动你的 `.env`**，按 §11 只列出）

**A 类｜纯配置，已进 `config.yaml` —— 建议删除（9 个）**

```
DEEPSEEK_BASE_URL   DEEPSEEK_MODEL
DOUBAO_BASE_URL     DOUBAO_MODEL
BAILIAN_BASE_URL    BAILIAN_QWEN_MODEL   BAILIAN_GLM_MODEL
GROK_BASE_URL       GROK_MODEL
```

**B 类｜provider 级回退 secret —— 可留可删（3 个）**

```
DEEPSEEK_API_KEY    BAILIAN_API_KEY    GROK_API_KEY
```
> 现在**没有任何 canonical credential 指向它们**（5 个 credential 用的都是 Agent 专属变量名）。
> `OpenAICompatibleProvider.DEFAULT_API_KEY_ENV` 仍会把它们当**兜底**读，所以留着无害。
> `GROK_API_KEY` 建议留着 —— 等 grok 实现时会用到。

**C 类｜运行时覆盖 —— 保留或另议（2 个）**

```
AI_ECONOMY_LOG_LEVEL   AI_ECONOMY_DB_PATH
```
> ✅ **已核实：这两个值当前与 `config.yaml` 完全相同**（都是 `INFO` / `data/economy.db`），
> 所以**删掉它们零行为变化**。它们是 `RUNTIME_OVERRIDES` 里仅有的两个逃生口（给测试 / CI 换日志级别与测试库）。
> 即使保留也不违反「一个事实一个来源」—— 它们是**进程环境变量**，不是 `.env` 里的配置。

**D 类｜仍在使用，必须保留（5 个）**

```
DEEPSEEK_KEY_AGENT_A   DEEPSEEK_KEY_AGENT_C   DOUBAO_API_KEY
BAILIAN_KEY_AGENT_D    BAILIAN_KEY_AGENT_E
```

### F4. `.env.example` 已重写

- **只留 secret**，并写清「base_url / model / provider / timeout / log level / database path 已经搬到 `config/config.yaml`」。
- 补齐了原来缺失的 8 个变量名（`BAILIAN_*` 与 `*_KEY_AGENT_*`）—— 修掉审计 §B5-8。
- **保留 `DEEPSEEK_API_KEY=`（空值）**，因为有测试断言它在（`test_deepseek_provider.py:846-858`）。

---

## G. 测试

```text
$ ./dev.sh test
4135 passed, 2 skipped, 30 deselected, 8 warnings in 111.58s (0:01:51)
```

| 指标 | 值 |
|---|---|
| **passed** | **4135** |
| **failed** | **0** |
| **skipped** | **2**（既有，非本次引入） |
| **deselected** | **30**（`-m "not real_api"`，既有） |
| 迁移前基线 | 4092 passed |
| 净增 | **+43**（`tests/test_config_resolver.py` 35 项 + `tests/test_cli.py` 8 项） |

### G1. 新增的 30 项测试（规格 §16 的 12 项 → 展开为 30 项）

| §16 | 测试 | 类型 |
|---|---|---|
| 1 | `test_01_provider_registry_matches_config` | 正向 + 反向（未知 adapter 不入 registry） |
| 2 | `test_02_five_agents_resolve_to_expected_profiles` | 正向（期望值**手写**，不从代码算） |
| 3 | `test_03_unknown_model_is_an_error` | **反向**（注入 → 变红 → 改回 → 通过） |
| 4 | `test_04_unknown_credential_is_an_error` / `test_04b_missing_credential_is_an_error` | **反向** ×2 |
| 5 | `test_05_unknown_provider_is_an_error` | **反向** + 「删掉 provider 段」 |
| 6 | `test_06_unknown_adapter_is_an_error` / `test_06b_missing_adapter` / `test_06c_default_model_belongs_to_own_provider` | **反向** ×3 |
| 7 | `test_07_agent_may_not_declare_provider` | **反向** |
| 8 | `test_08_agent_may_not_declare_api_key_env` / `test_08b_..._base_url` | **反向** ×2 |
| 9 | `test_09_same_model_two_credentials` | 正向 |
| 10 | `test_10_new_provider_needs_no_python_change` | 正向（§E2） |
| 11 | `test_11_literal_secret_in_config_is_an_error` | **反向** ×3 形状 + **误报防护** ×7 |
| 12 | `test_12_migration_preserves_behavior` | **回归**（对照迁移前快照 JSON） |
| 守卫 1 | `TestMigrationConflictDetection` ×5 | **反向**（值不同 / 相等 / log_level / db_path / model 消失 / 一 provider 多 model） |
| 其他 | `TestResolvedConfigBehaviour` ×5 / `TestRealConfigIsValid` ×4 | 正向 |

### G2. 🔴 测试真的抓到过 **2 个** 真 bug（不是形式主义）

#### ① system prompt 多一个字符（`test_12` 抓到）

`test_12` 第一次跑就红了：

```text
AssertionError: agent_a: system_prompt 长度变了
assert 92 == 91
```

**原因**：YAML 块标量（`|`）必然带一个尾换行，而旧的 `AgentConfig.system_prompt` 做了 `.strip()`。
不修就会让送进 LLM 的 system prompt **多一个字符**。
已在 `ResolvedAgent` 上补 `.strip()` 并注释说明来源。

#### ② `./dev.sh config` 自称「只读」，实际会**改数据库**（`TestConfigCommand` 抓到）

`test_json_output_is_machine_readable` 第一次跑就红了：

```text
json.decoder.JSONDecodeError: Expecting ',' delimiter: line 1 column 4 (char 3)
```

第 1 行第 4 列是 `[11:06:29]` 里那个冒号 —— 也就是说 **stdout 被日志污染了**。
根因不是日志，而是：`main()` 无条件先 `build_runtime(...)` 再 `args.func(runtime, args)`，
而 `build_runtime` 会

- 跑 `Economy.bootstrap`（**建库 / 迁移**）
- 对每个 Agent `create_agent`（**写一行 + 创世铸币**）

⇒ 一个「看配置」的命令**建了数据库、写了 Agent、铸了币**，并且这些操作的日志混进了 `--json`。

**修法**：`config` 是**纯配置检查**命令，在 `main()` 里**提前返回**，根本不装配 runtime。

```python
if getattr(args, "command", None) == "config":
    return cmd_config(None, args)          # ← 不建 runtime
```

**验证**（两个新守卫）：

```text
$ python main.py --agents agent_a,agent_b --db /tmp/purity.db config --json
{"agents": {...}}                    ← 纯 JSON ✅
数据库是否被创建: ✅ 没建（真的是只读）
```

> 两个 bug 都是**测试先红、然后才去查**，不是「先写完再补测试」。

### G3. 修改的既有测试（**只有 1 个文件、1 个方法**）

| 文件:位置 | 改了什么 | 为什么这是**迁移**而不是「改测试让它过」 |
|---|---|---|
| `tests/test_llm_credentials.py::test_no_real_api_key_env_is_read` | 真实 key 环境变量名的读取位置从 `llm.providers.<p>.api_key_env` 改为 `credentials.<profile>.env` | 该测试的**目的**是「从真实配置读出真实 key 变量名，再断言本文件不出现它们」。那个配置位置**已被删除**（§A2），所以必须改读新位置。**断言强度不变**（仍要求 `real_names` 非空 + 本文件不含它们），而且守卫的覆盖面**更贴切**了（现在覆盖的是实际在用的 5 个变量名） |

**除这 1 处外，`tests/` 下没有任何文件被修改** —— 包括：

- `tests/conftest.py` 的两个 autouse fixture **一个字都没改**（因为 `load_agent_config` 的名字、签名、返回类型都保留了）
- 两个精确 provider 名单断言（`test_llm_provider.py:826` / `test_doubao_provider.py:310`）**没改**
- 16 个无参 `build_default_registry()` 调用点**没改**
- `test_deepseek_provider.py` / `test_provider_contract.py` 里关于 `*_MODEL` / `*_BASE_URL` env 覆盖的断言**没改**（Provider 类层面的 env 读取**保留了**，只是 canonical 路径不再依赖它）

> 因此本报告**没有**用 skip / xfail / 改 fixture / 削弱断言来掩盖任何问题。

---

## H. 行为回归

### H1. 机械证据（不是人工核对）

**迁移前**（重构开始时，用**旧配置系统**跑真实的 `build_runtime` + `preflight_credential`）
→ 快照存进 `experiments/heterogeneous_production/results/config_migration_baseline.json`
（10 个 Agent × 17 个字段）。

**迁移后**（用新的 `load_agent_config`）逐项对照：

| Agent | model_id | base_url | timeout | temperature | max_tokens | credential env | system_prompt |
|---|---|---|---|---|---|---|---|
| `agent_a` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `agent_b` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅（同一个变量） | ✅ |
| `agent_c` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `agent_d` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `agent_e` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `novel_world_builder` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `novel_plot_architect` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `novel_author` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `novel_editor` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `novel_reader` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |

**10/10 一致**（实际输出：`❌ 无 —— 10/10 一致`）。

`test_12_migration_preserves_behavior` 把这个对照**固化进测试**，以后每次 `./dev.sh test` 都会重新验一遍。

### H2. 其它未变的东西

| 项 | 结论 |
|---|---|
| `system_prompt` 内容 | 逐字节一致（`.strip()` 后长度全部相同） |
| `economy` / `capabilities` / `negotiation` / `behavior` 各段 | 逐字段一致（`test_12` 逐项断言） |
| provider 的 `base_url` / `timeout` / `request` | 一致（`providers:` 的值取自旧 `llm.providers`） |
| `temperature` / `max_tokens` | 一致（取自旧 agent config） |
| LLM 请求**体** | 未改任何 HTTP / payload 代码（`openai_compatible.py` 只加了 `requires_base_url` 声明） |
| `Provider` 的 env 读取行为 | **保留**（`api_key_env` / `base_url_env` / `model_env` 的读取逻辑一字未改），所以 provider 层面的既有测试全绿 |
| 数据库 | 未改 schema、未改任何表 |

---

## I. 未解决问题

### I1. 明确的遗留（**不是**隐藏的）

| # | 问题 | 现状 | 建议 |
|---|---|---|---|
| 1 | **`system.*` / `storage.*` 与 `runtime.*` 并存** | ⚠️ 同一事实两处（`log_level` / `database_path`）。**Guard 1 强制两者一致**，值不同会启动失败，所以不会静默漂移 | 把 `main.py:666` 与 `storage/database.py:819` 改为读 `runtime.*`，然后删旧键 |
| 2 | **`AgentConfig` 仍然是运行期对象** | `ResolvedRuntimeConfig` 已存在且 `./dev.sh config` 在用，但 `BrainSettings` 仍从 `AgentConfig` 取 | 下一步让 `BrainSettings.from_resolved_agent(rc.agent(id))`；会触及 9 个测试（见审计 §不确定项 3） |
| 3 | **`agent_config_file()` 仍在 `core/paths.py`** | 已无人调用（`load_agent_config` 只在旧路径用到它），但函数还在 | 确认后删 |
| 4 | **`grok` 的处置** | 现在只在**代码层**登记为未实现。配置文件里**没有** grok 条目 —— 这是有意的（避免「配了却没实现」的误导） | 若要「配置里也能声明未实现」，需要在 `providers:` 支持「无 adapter」的合法条目（会与 Guard 2 冲突，需明确规则） |
| 5 | **`bailian` 没有 `default_model`** | `./dev.sh providers` 显示 `model=(未配置模型)` | **有意**：两个模型没有天然默认。若觉得难读，可改为显示「(有多个 model，见 models:)」 |
| 6 | **`.env` 未清理** | 按 §11 我**没有动**真实 `.env` | 按 §F3 的 A/B/C 类清单人工删除（A 类 9 个建议删；C 类已核实零行为变化） |
| 7 | **`task.default_timeout_seconds` / `future.*` 仍是死配置** | 保留 | 属于功能面而非配置面，单独决策 |
| 8 | ~~`AI_ECONOMY_*` 两个运行时覆盖没有守卫测试~~ **✅ 已补** | `TestRuntimeOverridesAreAnAllowlist`（5 项）：正向覆盖 / 反向不许越界 / 空串不算覆盖 / 清单不许变大 / `AgentConfig.get` 不吃覆盖（记录已知不一致） | 无 |
| 9 | **`docs/architecture/` 与 `AGENTS.md` 未更新** | AGENTS.md §2 的测试基线仍写 **3642**（实际 4135），§3 的依赖图没提 `core/config_resolver.py` | 我**没有**改文档（避免与文档守卫测试冲突）。建议单独一轮更新 + 写 ADR |
| 10 | ~~没有 `./dev.sh config` 的测试~~ **✅ 已补** | `TestConfigCommand`（8 项）：人类可读输出 / `--json` 可解析 / **不泄漏 secret 值**（哨兵注入）/ `--agent` 完整解析链 / 未知 agent 明确失败 / **真是只读（不建库）** / **stdout 是纯 JSON** | 无 |
| 11 | **`Config.get` 与 `AgentConfig.get` 的覆盖语义仍不一致** | `Config.get` 吃 `RUNTIME_OVERRIDES`，`AgentConfig.get` 不吃（审计 §A8b 指出过） | 目前无实际影响（被覆盖的两个键不走 `AgentConfig`），但值得统一 |
| 12 | **`resolved` 没有进 `Runtime`** | `cmd_config` 每次现读现解析（零缓存）；`Runtime` dataclass 里没有 `resolved` 字段 | 想让运行期「只用 resolved_config」，需要把它装进 `Runtime`（属于 I2 的一部分） |

### I2. 距离规格「最终目标」还差的一步

规格 §20 的最终目标是：

> Runtime 尽量只使用 `resolved_config`；不再到处 `config.get(...)` / `os.environ.get(...)` / `AgentConfig.model` / `provider.default_model`。

**当前进度**：

| 目标 | 状态 |
|---|---|
| 单一权威配置文件 | ✅ 完成 |
| 统一 `ResolvedConfig` | ✅ 数据结构 + 加载器 + 校验器 + 解析器完成 |
| Provider Registry 配置驱动 | ✅ 完成（新增 provider 零 Python 改动，已测试） |
| **删除** Model 优先级倒置 | ✅ 完成 |
| Agent 不再保存 provider 重复信息 | ✅ 完成（Guard 2 会拒绝） |
| 配置失败 fail-loud | ✅ 完成（4 条守卫） |
| 单一 `config.yaml` 让用户看懂 | ✅ 完成（`./dev.sh config` 摊开解析链） |
| **Runtime 只读 `resolved_config`** | ⚠️ **部分** —— `Runtime` 仍经 `AgentConfig`；`main.py:666` 与 `storage/database.py:819` 仍读旧键。这是 I1-1 / I1-2 |

---

## 附：本轮 diff 摘要（§21）

**修改（12 个文件）**

```
config/config.yaml                          +555 / -?   （删 llm: 段，加 canonical 段）
core/config.py                              +198        （canonical 投影 + 删隐藏回退 + RUNTIME_OVERRIDES）
core/config_resolver.py                     +859        （新文件）
llm/router.py                               +296        （adapter registry + config 驱动 + canonical-first 读取）
main.py                                     +~185       （./dev.sh config + 「config 不建 runtime」）
llm/bailian.py                              +19 / -?    （name="bailian"，成为唯一百炼 adapter）
llm/openai_compatible.py                    +7          （requires_base_url 声明）
llm/mock.py                                 +4          （requires_base_url = False）
.env.example                                重写        （只留 secret）
tests/test_llm_credentials.py               +17 / -?    （读新位置）
tests/test_cli.py                           +~120       （TestConfigCommand 8 项）
tests/test_config_resolver.py               +~800       （新文件，35 项测试）
```

**删除（10 个文件）**：`agents/<id>/config.yaml` × 10

**未包含**：`experiments/**`（除快照 JSON 与两份报告）、`docs/`、`AGENTS.md`、`storage/`、`services/`、`core/task*`、`.env`

**未 commit** —— `git log -1` 仍是 `a16dca6`，暂存区为空。
