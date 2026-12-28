# Configuration System —— AUDIT ONLY

**状态**：`AUDIT ONLY` · 未改任何代码 / 测试 / 配置 / `.env` / 实验数据 · 未启动实验 · 未调 LLM API · 未 commit
**方法**：3 个只读子代理分头取证（`llm/` 层 · 加载与 CLI · Agent+实验+测试）+ 本人对全部关键结论逐条 `file:line` 复核
**取证边界**：**全文不含任何 API key 的值**；只出现变量名。

---

## 0. 一句话结论

> 当前系统**没有"一份主配置"**，而是 **4 层来源 + 1 个硬编码注册表**：
> Python 类默认值 · `config/config.yaml` · `agents/<id>/config.yaml` · `.env`（+ 真实环境变量）。
>
> 同一个事实（`base_url` / `model` / `api_key_env`）**最多在 4 个地方各写一遍**，
> 而且**优先级在不同 provider 上不一样** —— 这是本次审计最重要的发现（§B-1）。
>
> **最严重的一条**：`deepseek` 的 `model` 在 `.env` 里**是死配置**，
> 被 `config.yaml` 通过一条隐藏回退**悄悄屏蔽**；而 `doubao` / `bailian` 的同名变量**生效**。
> **同一份配置形状，在不同 provider 上行为不同。**

---

## A. 当前配置系统全景

### A1. 四层来源（实测）

| 层 | 文件 | 规模 | 内容 | git 跟踪 | 谁读 |
|---|---|---|---|---|---|
| **L1** | `llm/*.py` 类属性 | 4 个 provider 类 | `DEFAULT_BASE_URL` / `DEFAULT_MODEL` / `DEFAULT_API_KEY_ENV` / `DEFAULT_MODEL_ENV` / `DEFAULT_BASE_URL_ENV` / `DEFAULT_TIMEOUT` / `DEFAULT_CHAT_PATH` | ✅ 代码 | 类的 `__init__` |
| **L2** | `config/config.yaml` | **57** 个叶子 | `system` / `storage` / `economy` / `llm.providers`×**6** / `task` / `future` | ✅ | `load_global_config()` |
| **L3** | `agents/<id>/config.yaml` | **10** 个文件 × **21** 个叶子 | `identity` / `economy` / `brain` / `capabilities` / `negotiation` / `behavior` | ✅ | `load_agent_config()` |
| **L4** | `.env`（gitignored） | **19** 个变量 | secret + `base_url` + **model 名** + log level + db path | ❌ | `load_env_file()` → `os.environ` |
| **L5** | 真实进程环境变量 | — | 同 L4 的名字，**优先级高于 L4** | — | `os.environ` 直读 |

### A2. 加载链（真实函数与行号）

```text
启动
 │
 ├─ core/config.py:34  load_env_file(ENV_FILE)
 │     └─ python-dotenv load_dotenv(override=False)   ← 真实环境变量**优先**，.env 不覆盖
 │        退化路径：core/config.py:63-64  `if key not in os.environ`（setdefault，同方向）
 │
 ├─ core/config.py:254 load_global_config()  →  Config 对象
 │     └─ 读 config/config.yaml
 │     └─ Config.get() 有 **2 条硬编码的环境变量覆盖分支**（见 A4）
 │
 ├─ core/config.py:436 load_agent_config(agent_id, global_config)
 │     └─ load_yaml(agents/<id>/config.yaml)
 │     └─ deep_merge(global.to_dict(), agent_specific)     ← core/config.py:191
 │     └─ identity.agent_id/name 缺失时用目录名兜底         ← core/config.py:452-455
 │     → AgentConfig（**30 个 typed property**）
 │
 ├─ main.py:840  Economy.create_agent(agent_id) → 读 AgentConfig
 │
 └─ main.py:846  Brain(router, BrainSettings.from_agent_config(agent.config), …)
       ├─ BrainSettings.from_agent_config  ← agents/brain.py:80
       │     provider / model / system_prompt / temperature / max_tokens / credential_ref
       └─ credential_resolver ← main.py:851（注入）
```

### A3. 运行时最终从哪拿值（**这是"定义在哪里"与"运行时从哪拿"必须分开回答的地方**）

| 字段 | 最终取值链（从高到低） | 真实代码 |
|---|---|---|
| **provider** | `agents/<id>/config.yaml :: brain.provider` → 否则 `config.yaml :: llm.default_provider` → 否则 `"mock"` | `core/config.py:330-337` |
| **model** | ① `brain.model`（显式）→ ② **`config.yaml :: llm.providers.<provider>.model`**（隐藏回退，**会屏蔽 .env**）→ ③ 否则空 → ④ 进入 provider 后 `resolve_model` → `env(self.model_env)` → `default_model` → `DEFAULT_MODEL` | `core/config.py:339-347`、`llm/base.py:674`、`llm/openai_compatible.py:282-288` |
| **base_url** | ① `env(self.base_url_env)` → ② `cfg["base_url"]`（`config.yaml`）→ ③ `DEFAULT_BASE_URL`（类） | `llm/openai_compatible.py:275-280` |
| **api_key** | ① `agent.credential.api_key_env`（env）→ ② `agent.credential.api_key`（内联）→ ③ `config.yaml :: llm.providers.<p>.api_key_env`（全局回退）→ ④ 不可用 | `llm/credential.py:187-213` |
| **timeout** | `cfg["timeout_seconds"]`（`config.yaml`）→ `DEFAULT_TIMEOUT = 60.0` | `llm/openai_compatible.py:294`（`:234`） |
| **chat_path** | `cfg["chat_path"]` → `DEFAULT_CHAT_PATH = "/chat/completions"` | `llm/openai_compatible.py:293`（`:233`） |
| **temperature / max_tokens** | `BrainSettings` ← `brain.temperature` / `brain.max_tokens`；`Brain.generate` 若调用方传了就用调用方的 | `core/config.py:356-364`、`agents/brain.py:399-406` |
| **credential_ref** | `brain.credential_ref` → 否则自动 `f"{agent_id}_{provider}"` | `core/config.py:384-387`、`llm/credential.py:_default_ref` |

### A4. 环境变量覆盖 YAML 的真实实现：**只有 2 条硬编码 if**

```python
# core/config.py:225-237
def get(self, dotted_key, default=None):
    value = get_nested(self._data, dotted_key, default)
    if dotted_key == "system.log_level":            # ← 硬编码
        env_value = os.environ.get("AI_ECONOMY_LOG_LEVEL")
        if env_value: return env_value
    if dotted_key == "storage.database_path":       # ← 硬编码
        env_value = os.environ.get("AI_ECONOMY_DB_PATH")
        if env_value: return env_value
    return value
```

⇒ **"环境变量覆盖 YAML"不是一个通用规则，而是两条特判。**
其余字段的环境变量覆盖发生在**别处**（provider 的 `__init__` 里），优先级也不同。

### A5. Provider Registry：**硬编码清单**（`llm/router.py`）

```python
# llm/router.py:300-304
from llm.bailian import BailianGLMProvider, BailianQwenProvider
registry.register("bailian_qwen", BailianQwenProvider)
registry.register("bailian_glm", BailianGLMProvider)
# 另有 deepseek / doubao / mock 的 register（同文件上方）
# grok 走 register_unimplemented
```

- `registry.create(key, configured, default_model, **extra)` ← `llm/router.py:486`
- `configured = self.provider_config(key)` → `config.yaml :: llm.providers.<key>` ← `:477`（`:387-390`）
- `default_model = configured.get("model")` ← `:478`

⇒ **provider 名必须在两个地方同时存在**：Python 注册表 + `config.yaml`。

### A6. Agent ↔ Provider 的解耦现状（好的部分）

`agents/novel_world_builder/config.yaml` 的 `brain:` 段只有：

```yaml
brain:
  provider: "deepseek"
  model: ""
  credential_ref: "novel_world_builder_deepseek"
  credential:
    api_key_env: "DEEPSEEK_KEY_AGENT_A"
  system_prompt: |...
  temperature: 0.7
  max_tokens: 16384
  fallback_provider: ""
```

✅ **Agent 配置里没有任何 URL**（`grep base_url|api_url|endpoint agents/*/config.yaml` = 0 命中）
✅ **Agent identity 不依赖 provider**（`identity.agent_id`，`core/config.py:285-289`）

### A7. 全部环境变量读取点（非测试，全项目）

| 文件:行 | 变量 | 用途 | 默认值 |
|---|---|---|---|
| `llm/openai_compatible.py:272` | `self.api_key_env`（动态） | API key | `""` |
| `llm/openai_compatible.py:278` | `self.base_url_env` | base_url | `""` |
| `llm/openai_compatible.py:284` | `self.model_env` | model | `""` |
| `llm/credential.py:165` | 整个 `os.environ`（**可注入**，测试可替身） | 凭据解析 | — |
| `core/config.py:229` | `AI_ECONOMY_LOG_LEVEL` | 覆盖 `system.log_level` | 无 |
| `core/config.py:233` | `AI_ECONOMY_DB_PATH` | 覆盖 `storage.database_path` | 无 |
| `main.py:4105` | 动态 `key_env`（demo 探测） | 挑一个"有 key"的 provider | — |
| `experiments/…/production.py:75,77,79` | `HETERO_TOTAL_LIMIT` / `HETERO_SESSION_LIMIT` / `HETERO_MAX_ROUNDS` | 上限 | 7200 / 1800 / 60 |
| `experiments/novel_production/formal_production.py:65,66` | `PROD_LIMIT` / `PROD_BUDGET` | 上限/预算 | 3600 / 50 |
| `experiments/novel_production/session.py:42`、`collab_session.py:54` | `SMOKE_LIMIT` | 会话上限 | 600 |
| `decision-lab/smoke.py:3` | `HF_ENDPOINT`（**import 时 setdefault**） | 第三方镜像 | `https://hf-mirror.com` |

⚠️ 最后一条是**import 副作用**：`os.environ.setdefault(...)` 在模块导入时执行，会**全局篡改进程环境**。

### A8. CLI 覆盖面：**只有 3 个全局参数，且没有一个能改 provider/model**

```python
# main.py:6622-6639  shared parent parser（add_help=False）
--agents   default=argparse.SUPPRESS   # 覆盖 DEFAULT_AGENTS（main.py:103，5 个）
--db       default=argparse.SUPPRESS   # 覆盖数据库路径
--quiet    default=argparse.SUPPRESS   # 只影响输出
```

- `--agents` 是**覆盖 `DEFAULT_AGENTS` 的唯一 CLI 入口**（`main.py:7031-7033 → build_runtime(agent_ids=…) → :840`）。
- `--db` 的真实优先链：`--db` > `AI_ECONOMY_DB_PATH`（env）> `config.yaml :: storage.database_path` > `"data/economy.db"`。
- `--provider` **只出现在 demo 子命令**里（`ask:6763` / `demo:6786` / `hello-demo:6940` / `snake-demo:6979` / `credential-demo:6949`），**不是全局覆盖**，且**不写回任何配置**（`resolve_provider_option`，`main.py:1538-1569`）。
- **明确不存在**：`--config`、`--model`、`--env-file`、`--log-level`（全仓 grep 0 命中）。
- ⇒ **`config/config.yaml` 与 `agents/*/config.yaml` 的路径没有任何 CLI 入口**。`ENV_FILE` / `GLOBAL_CONFIG_FILE` 只能靠改 `core.config` 的模块属性来替换 —— `tests/conftest.py:86` 就是这么做的。
- `dev.sh` **不 export 任何环境变量**（只有 `set -euo pipefail`，那是 shell 选项）；`./dev.sh test` 与 `run` 都直接 exec `.venv/bin/python`，参数全量透传。
- ⚠️ `main.py` 有 3 处 `subprocess`，**都没有传 `env=`** ⇒ 子进程**继承完整进程环境**（含由 `.env` 注入的 provider key）。

### A8b. 三套访问风格的**覆盖语义不一致**

| 访问方式 | 位置 | 是否吃环境变量覆盖 |
|---|---|---|
| `Config.get(dotted_key)` | `core/config.py:225-236` | ✅ **只有** `system.log_level` / `storage.database_path` 两个键 |
| `Config[dotted_key]` | `core/config.py:238-239` | ❌ **不吃**（直取 `_data`，缺键抛 `KeyError`） |
| `AgentConfig.get(...)` | `core/config.py:277-278` | ❌ **不吃**（也没有那两个特判） |
| `Config.as_agent_config()` | `core/config.py:247-248` | ❌ 不合并 agent 私有 YAML；返回的 `AgentConfig.get` 无 env 覆盖 |

⇒ 同一份数据有 **3 种读法、2 种覆盖行为**。当前没暴露问题只是因为
被 env 覆盖的两个键**恰好没有被任何 `AgentConfig` property 读取**。
**这是"侥幸一致"，不是"设计一致"。**

### A8c. 加载器**没有缓存**、配置**只读**

| 事实 | 证据 |
|---|---|
| `load_global_config()` **每次都重新读盘 + 重新解析 YAML** | `core/config.py:254-258`；**无 `lru_cache`、无模块级单例**（grep `cache` 于 `core/config.py` = 0） |
| `load_env_file()` 在**每次** `load_global_config()` 里都会跑一次 | `core/config.py:256`；启动至少 2 次（`main.py:665` + `storage/database.py:818`） |
| `deep_merge` **不合并 list**（整体替换）；base 是浅拷贝 | `core/config.py:191-209` |
| `agent_config_file(id)` **直接拼路径**，无白名单 / 无 `..` 校验 | `core/paths.py:34-41` |
| **全仓没有任何代码写回 YAML 配置或 `.env`** | `yaml.dump` / `safe_dump` / `ruamel` 全仓 **0 命中**；对 `.env` 只 `read_text`（`:55`）。仅有的 `write_text` 目标是 worktree / 临时目录 / demo pid / 实验 JSON |
| `.env` **绝不覆盖**已存在的环境变量 | `override=False`（`:49`）+ 退化路径 `setdefault`（`:63-64`）；子代理用哨兵值**实测确认** |
| 手写 `.env` 解析器（无 python-dotenv 时）有 3 个缺口 | 不支持 `export K=v`、不剥离行内注释、不支持多行值 —— `core/config.py:55-64`（本机已装 python-dotenv，实际不走这条） |

### A10. 规格 §1 点名的每一项 —— 覆盖表

| 规格点名的内容 | 结论 | 位置 |
|---|---|---|
| `provider` | 字符串，在 `agents/*/config.yaml :: brain.provider`；**同时是 Python 注册键与 YAML key** | `core/config.py:330-337`、`llm/router.py:300-304` |
| `model` | **4 个来源**（见 §B1/B2） | `core/config.py:339-347`、`llm/deepseek.py:64`、`config/config.yaml`、`.env` |
| `api_key` | 只允许出现在 agent config 的 `credential.api_key`（内联，优先级②）；**Provider 从不读配置里的 `api_key` 键** | `llm/credential.py:197-200`、`llm/openai_compatible.py:269-273` |
| `api_key_env` | **2 处定义**（类 `DEFAULT_API_KEY_ENV` + `config.yaml`）+ **1 处引用**（agent `credential.api_key_env`） | `llm/deepseek.py:65`、`config/config.yaml:120`、`agents/*/config.yaml:38/41` |
| `credential`（段） | 只在 agent config 里；`core/config.py:366-381` 读它 | `agents/brain.py:151,199` |
| `credential_ref` | 逻辑标识；**不选 env 变量**；用途只有 3 个（缓存键一半 / 审计展示 / 兜底命名） | `core/config.py:384-386`、`llm/credential.py:101-102,131,247-250` |
| `base_url` | **3 处定义**（类 / `config.yaml` / `.env`） | `llm/openai_compatible.py:275-280` |
| `api_url` / `endpoint` | **不存在**这两个键名；等价物是 `base_url` + `DEFAULT_CHAT_PATH` | `llm/openai_compatible.py:233,293` |
| `temperature` | `brain.temperature`（10/10 都是 `0.7`）；默认链见 B4 | `core/config.py:356-361` |
| `max_tokens` | `brain.max_tokens`（**2048 vs 16384 两档**） | `core/config.py:362-365` |
| `reasoning` / `thinking` / `reasoning_effort` | ⚠️ 只有只读识别；`REASONING_FIELDS` 硬编码；唯一通道是 `extra_body` | `llm/openai_compatible.py:80,309-312` |
| `timeout` | `llm.providers.<p>.timeout_seconds`（300；grok 60）+ `DEFAULT_TIMEOUT = 60.0` | `llm/openai_compatible.py:234,294` |
| `retry` | ❌ **不存在** | `grep -i retry llm/` = 0 |
| provider registry | **硬编码**：5 实现 + 1 未实现 | `llm/router.py:261-330` |
| model registry | ❌ **不存在**（model 散在 4 处） | —— |
| agent LLM configuration | `agents/<id>/config.yaml :: brain` | `agents/brain.py:80-96` |
| environment variables | **23 个读取点**（见 A7） | 见 A7 |
| YAML / JSON / TOML / dotenv | YAML ×**3 个文件**（含根目录遗留的）、dotenv ×1；**无 TOML / JSON 配置** | A1 / B6 |
| hardcoded defaults | **约 45 条**（见 B4） | 见 B4 |
| CLI / environment overrides | CLI 只有 `--agents` / `--db`；env 覆盖见 A4 | `main.py:6622-6631` |

**结论：规格列的 18 项里，有 3 项在本项目中不存在**（`api_url`/`endpoint` 作为独立键、`retry`、`model registry`），
**1 项几乎不存在**（`reasoning` 配置化），**其余全部散落在 4 层来源里。**

### A11. 配置文件清单（含**不该在**的）

| 文件 | 状态 | 读取者 |
|---|---|---|
| `config/config.yaml` | ✅ 权威全局配置 | `load_global_config()` |
| `agents/<id>/config.yaml` × **10** | ✅ 权威的每 Agent 配置 | `load_agent_config()` |
| `.env`（gitignored） | ✅ secret + 部分非秘密 | `load_env_file()` |
| `.env.example` | ⚠️ **缺 8 个变量名** | 无人（文档） |
| **`config.yaml`（项目根）** | ❌ **遗留 / 死文件**：agent 形状（`identity/economy/brain/capabilities/negotiation/behavior`），**0 个读取者** | 无人 |
| `examples/agent-credentials.example.yaml` | 文档示例 | 无人 |



| agent | `brain.provider`（L3） | `brain.model`（L3） | 实际 model | model 真实来源 | `credential_ref`（L3） | `api_key_env`（L3） | credential 来源 | API URL |
|---|---|---|---|---|---|---|---|---|
| `novel_world_builder` | `deepseek` | `""` | `deepseek-chat` | **`config.yaml :: llm.providers.deepseek.model`** | `novel_world_builder_deepseek` | `DEEPSEEK_KEY_AGENT_A` | `agent_env` | `https://api.deepseek.com` |
| `novel_plot_architect` | `deepseek` | `""` | `deepseek-chat` | **同上** | `novel_plot_architect_deepseek` | `DEEPSEEK_KEY_AGENT_C` | `agent_env` | 同上 |
| `novel_author` | `doubao` | `""` | `ep-20261004151436-sgwpt` | **`.env :: DOUBAO_MODEL`** | `novel_author_doubao` | `DOUBAO_API_KEY` | `agent_env` | `https://ark.cn-beijing.volces.com/api/v3` |
| `novel_editor` | `bailian_qwen` | `""` | `qwen3.8-flash` | **`.env :: BAILIAN_QWEN_MODEL`** | `novel_editor_bailian_qwen` | `BAILIAN_KEY_AGENT_D` | `agent_env` | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `novel_reader` | `bailian_glm` | `""` | `qwen3.8-max` | **`.env :: BAILIAN_GLM_MODEL`** | `novel_reader_bailian_glm` | `BAILIAN_KEY_AGENT_E` | `agent_env` | 同上 |

**"为什么 5 个 Agent 能用不同 provider / model / credential？"**

✅ **通过统一机制，不是靠特殊写法拼起来的**：

- `brain.provider` 只是一个字符串 → `router.get_provider(name)` 查**同一张**注册表；
- `brain.credential.api_key_env` 走**同一条**优先级链（`llm/credential.py` ①→④），
  **没有任何一处按 provider 名或 agent 名分支**（有守卫禁止）；
- 5 个 Agent 都命中 `SOURCE_AGENT_ENV`（同一优先级位置），只是变量名不同。

⚠️ **但 model 的来源不统一**：deepseek 那两个走 `config.yaml`，另三个走 `.env`（见 §B-1）。
这不是"特殊写法"，而是**同一回退逻辑在不同 provider 数据上产生了不同结果**。

---

## B. 配置分散问题

### B1. 🔴🔴 **优先级倒置**（本次最严重发现）

`core/config.py:339-347`：

```python
@property
def model(self) -> str:
    explicit = self.get("brain.model")
    if explicit:
        return str(explicit)
    return str(self.get(f"llm.providers.{self.provider}.model", "") or "")   # ← 隐藏回退
```

**这条回退只查 `config.yaml`，从不查环境变量。** 而它返回的值会被当作**显式 model 参数**一路传下去：

```text
AgentConfig.model  →  BrainSettings.model  →  Brain.generate: effective_model
                   →  router.generate(model=…)  →  provider.resolve_model(model)
resolve_model(model) = str(model or self.default_model)     # llm/base.py:674
                                 ↑ 显式参数赢
```

**于是 `.env` 的 model 变量被屏蔽**（因为 `default_model` 才是 env 的落点）：

| provider | `config.yaml :: llm.providers.<p>.model` | 实际生效者 | `.env` 的 `<P>_MODEL` 是否有效 |
|---|---|---|---|
| **deepseek** | `'deepseek-chat'`（**非空**） | **config.yaml** | ❌ **被屏蔽** |
| **grok** | `'grok-2-latest'`（**非空**） | **config.yaml** | ❌ 被屏蔽（且 provider 未实现） |
| doubao | `''` | **.env** | ✅ |
| bailian_qwen | `''` | **.env** | ✅ |
| bailian_glm | `''` | **.env** | ✅ |
| mock | `'mock-model-v1'` | config.yaml | （无 model_env） |

**证据（实测）**：

```text
novel_world_builder   settings.model='deepseek-chat'   ← 来自 config.yaml（brain.model 是 ""）
novel_author          settings.model=''                ← 空 ⇒ 走 env
```

**而代码注释宣称的是相反的顺序**：
- `llm/openai_compatible.py:282`：`# --- model：环境变量 > 配置 > 构造参数 > 类默认值 ---`
- `config/config.yaml` bailian 段：`# 留空 = 用 .env 的 BAILIAN_QWEN_MODEL。`

⇒ 这两条注释对 **bailian/doubao 成立**，对 **deepseek/grok 不成立**。
**规则不是统一的，而是取决于某个 provider 的 `model:` 恰好是不是空字符串。**

#### B1-a. 🔴 **代码库自己已经记录了这个坑，但只靠"约定"绕开**

`config/config.yaml:186-189`（doubao 段的注释，原文）：

```yaml
#   为什么留空才对：`BrainSettings.model` 留空时会回退到
#   这里的值，于是**盖住了** .env 的 DOUBAO_MODEL。
#   本段的注释本来就写着「一般填在 .env 的 DOUBAO_MODEL 里，
#   不用改这里」—— 现在恢复成那个设计。
model: ""
```

⇒ 开发者**知道**这个机制，采用的规避方式是「**provider 级 `model` 必须留空**」。
但这是一条**口头约定**，不是机制；而且 **deepseek 段违反了它**：

| provider | `config.yaml :: llm.providers.<p>.model` | 是否符合"留空"约定 | 后果 |
|---|---|---|---|
| doubao | `""` | ✅ | `.env :: DOUBAO_MODEL` 生效 |
| bailian_qwen | `""` | ✅ | `.env :: BAILIAN_QWEN_MODEL` 生效 |
| bailian_glm | `""` | ✅ | `.env :: BAILIAN_GLM_MODEL` 生效 |
| **deepseek** | **`'deepseek-chat'`** | ❌ **违反** | **`.env :: DEEPSEEK_MODEL` 变成死配置** |
| grok | `'grok-2-latest'` | ❌ 违反 | （provider 未实现） |

#### B1-b. 🔴 **可见症状：`./dev.sh providers` 的同一份输出里，同一 provider 两个 model**

```text
  可直接使用
    deepseek   启用   model=deepseek-chat          ← provider 实例的 default_model（来自 .env / config）
  ...
  每个 Agent 当前用的大脑：
    agent_a    provider=deepseek   model=deepseek-flash   ← Agent **实际会发出去**的 model
```

**同一个 provider，同一屏，两个值** —— 因为 `cmd_providers` 读的是
`router.get_provider(name).default_model`（`main.py:1277`），
而 Agent 走的是 `AgentConfig.model → BrainSettings.model → 显式 model 参数`。
**这个命令会误导人。** （`main.py:1273-1275` 的注释还特意解释了"要问实例而不是读 config" —— 但那条解释只对 env-vs-config 有效，对 agent 级覆盖无效。）

#### B1-c. 文档与代码在这条上**明确矛盾**

| 文档位置 | 文档说法 | 代码事实 |
|---|---|---|
| `README.md:439-441` | 「你 `.env` 里写了 `DEEPSEEK_MODEL=...`，**环境变量优先级高于配置文件**」 | ❌ **对 `*_MODEL` 不成立**（当 provider 级 `model` 非空，或 agent 级 `model` 非空时） |
| `.env.example:27-28` | `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`「可以覆盖 `config/config.yaml` 里的同名设置」 | `base_url` ✅；`model` ⚠️ 有条件 |
| `COMMANDS.md:355` | 「Key 只放在 `.env` 里」 | ⚠️ 不完整：`brain.credential.api_key` 允许把明文写进 **git 跟踪的** `agents/*/config.yaml`（`core/config.py:365-381` + `llm/credential.py:196-200` 会用它） |

#### B1-d. 独立复现（子代理的只读哨兵实验）

把 `DEEPSEEK_MODEL` 设为哨兵值后：
- `agent_a` 的 `AgentConfig.model` **仍然是 `'deepseek-flash'`**（来自 `agents/agent_a/config.yaml:37`）→ **env 被完全屏蔽**
- 而 provider **实例**的 `default_model` **确实取到哨兵值** → 证明"两个 model"确实存在于同一进程里

> 注意 `agent_a` / `agent_c` 的 `brain.model` **不是空的**（都是 `deepseek-flash`）。
> 所以对这两个 Agent，`.env :: DEEPSEEK_MODEL` 从来就没生效过；
> 而对 5 个 novel_*（`brain.model: ""`），生效与否**取决于 provider 段**（见 B1-a 表）。

### B2. 同一事实的多重定义（实测三方比对）

| provider | 字段 | L1 类默认值 | L2 `config.yaml` | L4 `.env` | 重复数 |
|---|---|---|---|---|---|
| deepseek | `base_url` | `https://api.deepseek.com` | 同 | `DEEPSEEK_BASE_URL` = 同 | **3** |
| deepseek | `model` | `deepseek-chat` | 同 | `DEEPSEEK_MODEL` = 同 | **3** |
| deepseek | `api_key_env`（变量名） | `DEEPSEEK_API_KEY` | 同 | — | **2** |
| deepseek | `model_env`（变量名） | `DEEPSEEK_MODEL` | 同 | — | **2** |
| doubao | `base_url` | `https://ark.cn-beijing.volces.com/api/v3` | 同 | 同 | **3** |
| doubao | `model` | `''` | `''` | `ep-20261004151436-sgwpt` | 1（唯一真值） |
| bailian_qwen/glm | `base_url` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 同 | 同 | **3**（两个 provider 还用**同一个** URL） |
| bailian_qwen | `model` | `''` | `''` | `qwen3.8-flash` | 1 |
| bailian_glm | `model` | `''` | `''` | `qwen3.8-max` | 1 |
| grok | 全部 | （无类） | 有完整块 | 有变量名 | **死配置** |
| 所有 | `timeout` | `DEFAULT_TIMEOUT = 60.0` | `300`（grok 是 `60`） | — | **2（且不一致）** |

### B2b. 🔴 **文档 vs 代码：配置相关文档有 8 处与实现不符**

| # | 文档位置 | 文档说法 | 代码事实 | 性质 |
|---|---|---|---|---|
| 1 | `README.md:439-441` | 「`.env` 里写了 `DEEPSEEK_MODEL=…`，**环境变量优先级高于配置文件**」 | ❌ **对 `*_MODEL` 不成立**（B1） | **实质矛盾** |
| 2 | `.env.example:27-28` | `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`「可以覆盖 `config/config.yaml` 里的同名设置」 | `base_url` ✅；`model` ⚠️ 有条件 | 部分不符 |
| 3 | `COMMANDS.md:355` | 「Key 只放在 `.env` 里」 | ⚠️ `brain.credential.api_key` 允许明文写进 **git 跟踪的** `agents/*/config.yaml`，且 `llm/credential.py:196-200` 会用它 | 不完整 |
| 4 | `COMMANDS.md` 全文 | **`AI_ECONOMY_LOG_LEVEL` / `AI_ECONOMY_DB_PATH` 零命中** | `core/config.py:227-235` 实现了这两个覆盖 | 文档缺失 |
| 5 | `COMMANDS.md:1166` | `--db`「默认 `data/economy.db`」 | 真实链有 4 层（`--db` > env > config.yaml > 代码默认），`main.py:6632` 的 help 也只提 config.yaml | 不完整 |
| 6 | `COMMANDS.md:1162-1168` | 「全局参数」只有 `--db`/`--quiet`/`-h` | 还有 `--agents`（覆盖 `DEFAULT_AGENTS` 的唯一入口） | 落后 |
| 7 | `COMMANDS.md:297-299` | providers 示例把 doubao 的 model 印成具体值 | `config.yaml:190` 是空串，值实际来自 `.env`；且**同一屏里 agent 行会显示另一个 model**（B1-b） | 示例失真 |
| 8 | `COMMANDS.md:1089` | 测试基线「120 passed」 | `AGENTS.md` §2 写 **3642**（本轮只读未运行） | 过期 |

**另有两处「配置了但没人读」的 env 名**：
- `BAILIAN_MODEL`（`llm/bailian.py:52` 的基类 `DEFAULT_MODEL_ENV`）**永不被读** —— 两个子类各覆盖成
  `BAILIAN_QWEN_MODEL` / `BAILIAN_GLM_MODEL`，而 `config.yaml` 的 `model_env` 又覆盖类默认。它也不在 `.env` / `.env.example` 里。
- `GROK_API_KEY` / `GROK_BASE_URL` / `GROK_MODEL` —— grok 未实现，**无 provider 会读它们**。

### B3. `llm.providers.<p>.model` 被 **3 条独立代码路径**读取
| # | 读取点 | 用途 |
|---|---|---|
| ① | `core/config.py:346` `AgentConfig.model` | → `BrainSettings.model` → **显式 model 参数** |
| ② | `llm/router.py:395` `provider_model(name)` | 公开 helper（供 `cmd_providers` 等） |
| ③ | `llm/router.py:478` `get_provider()` | → 传给 provider 的 `default_model` 参数 |

**①和③会互相打架**：③ 把 config 的 model 塞进 `default_model`，而 provider `__init__` 里 **env 会盖掉 `default_model`**；
但 ① 把它变成**显式参数**，又盖掉了 env。同一个值走两条路，胜负相反。

### B4. 隐式默认值总表（"默认值本身也是配置"）

| 字段 | 隐式默认值 | 定义位置 | 可否覆盖 | 覆盖者（高→低） |
|---|---|---|---|---|
| `provider` | `"mock"` | `core/config.py:336` | ✅ | agent config → `llm.default_provider` → 此默认 |
| `default_provider` | `"mock"` | `config/config.yaml` | ✅ | `Config`。**注意：默认是 mock，即"不配置就用假模型"** |
| `model` | `""` → 各级回退 | `core/config.py:346`、`openai_compatible.py:287` | ✅ | 见 B1 |
| `DEFAULT_MODEL` | deepseek `deepseek-chat` / doubao `""` / bailian `""` / grok — | `llm/deepseek.py:64`、`doubao.py:83`、`bailian.py:56` | ✅ | config → env → 类默认 |
| `temperature` | `0.7` | `core/config.py:358-361`、`BrainSettings`、`Brain.generate` 默认 | ✅ | agent config / 调用方 |
| `max_tokens` | `2048` | `core/config.py:362-365`、`BrainSettings.max_tokens=2048`、`Brain.generate` | ✅ | agent config / 调用方 |
| `DEFAULT_TIMEOUT` | `60.0` | `llm/openai_compatible.py:234` | ✅ | `config.yaml :: timeout_seconds` |
| `DEFAULT_CHAT_PATH` | `/chat/completions` | `llm/openai_compatible.py:233` | ✅ | `config.yaml :: chat_path`（**无任何 provider 配置它**） |
| `max_tokens_field` | `"max_tokens"` | `llm/openai_compatible.py:304-306` | ✅ | `config.yaml`（只有 doubao 设成 `max_completion_tokens`） |
| `enabled` | `True`（**缺省即开**） | `llm/router.py:437-440` | ✅ | `config.yaml :: enabled` |
| `requires_api_key` | 各类 `True`；mock `False` | 各 provider 类 | ❌ 代码 | — |
| `requires_explicit_model` | deepseek `False`；doubao/bailian `True` | 各 provider 类 | ❌ 代码 | — |
| `initial_balance` | `100` | `config/config.yaml :: economy.initial_balance` | ✅ | agent config |
| `tokens_per_ai_coin` | `10000` | `config/config.yaml` | ✅ | agent config |
| `amount_precision` | `4` | `config/config.yaml` | ✅ | agent config |
| `timeout_seconds`（task） | `300` | `config/config.yaml :: task.default_timeout_seconds` | ✅ | — |
| `message_claim_lease_seconds` | `300` | `config/config.yaml :: system.reliability` | ✅ | — |
| `fallback_provider` | `None` | `core/config.py:349-352` | ✅ | agent config（**但从未被使用**，见 B6） |
| `credential_ref` | `f"{agent_id}_{provider}"` | `llm/credential.py:_default_ref` | ✅ | `brain.credential_ref` |
| `DEFAULT_API_KEY_ENV` | deepseek/doubao/bailian 各自的全局变量名 | 各 provider 类 | ✅ | `config.yaml :: api_key_env` |
| **`AI_ECONOMY_LOG_LEVEL`** | 无（不设则用 `config.yaml`） | `core/config.py:229` | ✅ | env 直读 |
| **`AI_ECONOMY_DB_PATH`** | 无 | `core/config.py:233` | ✅ | env 直读 |
| `HETERO_*` / `PROD_*` / `SMOKE_LIMIT` | 7200/1800/60、3600/50、600 | 各实验脚本 | ✅ | env |
| `HF_ENDPOINT` | `https://hf-mirror.com` | `decision-lab/smoke.py:3` | ✅ | **import 时 setdefault（副作用）** |

### B5. 交叉依赖与易错点

| # | 问题 | 证据 | 风险 |
|---|---|---|---|
| 1 | **provider 名 = Python 注册键 = YAML key = 日志/记录里的厂商名** | `llm/router.py:300-304` + `config.yaml` + `llm/bailian.py:79,95` | 改名要动 7 个文件 + 6 个测试 |
| 2 | **同一个端点被拆成两个 provider**，只因 `model_env` 不同 | `bailian_qwen` / `bailian_glm` 的 `base_url` **完全相同**（`config.yaml`） | 换模型被迫换 provider 名（上一轮已踩） |
| 3 | **`grok` 是死配置**：`config.yaml` 有完整块（含 `model` / `base_url` / `timeout_seconds: 60`），但**没有 `llm/grok.py`** | `ls llm/grok.py` → 不存在；`router.py` 走 `register_unimplemented` | 误导：看配置以为能用 |
| 4 | **`timeout_seconds` 不一致**：4 个真实 provider 是 `300`，grok 是 `60`，类默认是 `60.0` | `config.yaml` + `openai_compatible.py:234` | 忘记写的 provider 会静默用 60s（run 1 曾因此 5/10 超时） |
| 5 | **doubao 独有的 `extra_body: {thinking: {type: disabled}}`** 只写在 config 里 | `config.yaml : doubao` | **reasoning 关闭是配置行为**，但没有统一的 reasoning 配置位 |
| 6 | **`fallback_provider` 存在但从未被消费** | `core/config.py:349-352`；`llm/router.py:514-516` 注释「未来扩展点（本阶段不做）」 | 配了也不生效，无人告知 |
| 7 | **`AgentConfig` 30 个 typed property 与 `Config.get()` 两套风格并存** | `core/config.py:225`（无类型 + dotted key）vs `:285-426`（typed） | GUI/schema 化时形状不统一 |
| 8 | **`.env.example` 缺 8 个变量** | 实测：11 vs 19 | 新人照 example 配不全 |
| 9 | `main.py:4105` 用 `cfg.get("api_key_env")` + `os.environ` **再次**探测 provider | `main.py:4101-4110` | 多了第 4 个"provider 可用性"判定处（另三处：`is_enabled` / `is_available` / `preflight_credential`） |
| 10 | **`.env` 里放 model 名** | `DEEPSEEK_MODEL` / `DOUBAO_MODEL` / `BAILIAN_QWEN_MODEL` / `BAILIAN_GLM_MODEL` | `.env` 是**全局按变量名共享**的 ⇒ 一改影响所有读它的 Agent（而 model 是"最常变"的参数） |

### B6. 🔴 **"声明了但没人读"的死配置 / 死声明**（本轮新增一批）

| 项 | 声明位置 | 真实读取者 | 后果 |
|---|---|---|---|
| **根目录 `config.yaml`**（项目根！） | 文件本身，含 `identity/economy/brain/capabilities/negotiation/behavior` —— **是个 agent 形状的配置** | **0 个**。`GLOBAL_CONFIG_FILE = CONFIG_DIR/"config.yaml"`（`core/paths.py:30`）、`agent_config_file = agents/<id>/config.yaml`（`:41`） | ⚠️ 仓库里有**第三个 `config.yaml`**，长得像权威配置，**完全没人读** |
| `llm.providers.grok.*` | `config/config.yaml` | `llm/grok.py` **不存在** | 看着能用，实际不可用 |
| `llm.providers.mock.simulated_input_tokens` / `simulated_output_tokens` | `config/config.yaml` | **0 个**（只在 `mock.py` 有别的默认） | 死键 |
| `task.default_timeout_seconds: 300` | `config/config.yaml` | **0 个 `.py`** | 死键 |
| **`requires_explicit_model`** | 4 处类属性（`openai_compatible.py:237`、`deepseek.py:70`、`doubao.py:84`、`bailian.py:57`） | **0 个生产读取者**（只有 `tests/test_doubao_provider.py:70` 断言它） | 真正的强制来自 `DEFAULT_MODEL = ""` + `openai_compatible.py:785-787` 抛 `LLMRequestError`。**标志本身是装饰** |
| **`brain.fallback_provider`** | 10 个 agent config 全都写了 | **`agents/` `llm/` `main.py` 里 grep = 0 命中**！`AgentConfig.fallback_provider`（`core/config.py:349-352`）存在，但 `BrainSettings` **没有这个字段**（`agents/brain.py:64-77`） | **完全死配置**；`llm/router.py:514-516` 也注明 fallback「本阶段不做」 |
| **`llm.cost.*`** | **段在 `config/config.yaml` 里不存在** | `llm/cost.py:86-94` 会读，但读不到 → 全走默认 | **成本规则实际硬编码在 Python**：`DEFAULT_AI_PER_1K_TOKENS = 0.01`（`llm/cost.py:42`）、`unknown_token_policy = "zero"`、`model_rates = {}` —— **GUI 想调价必须先加配置段** |
| `REASONING_FIELDS` | `llm/openai_compatible.py:80` = `("reasoning_content","reasoning")` | 模块级常量 | **不可配置**；全项目无 `reasoning_effort` / `thinking` 配置项 |
| `stream` | `llm/openai_compatible.py:393` 硬编码 `False` | — | 不可配置 |
| `MIN/MAX_COGNITIVE_BUDGET` | `256` / `32768`（`llm/openai_compatible.py:464-465`） | — | 不可配置 |

### B7. 规格 §1 点名但**不存在**的两项

| 项 | 结论 | 证据 |
|---|---|---|
| **retry** | ❌ **`llm/` 里完全没有重试逻辑**。`grep -rni retry llm/*.py` = **0 命中**（只有 3 处文案提到"重试"，无任何代码）。无 backoff、无 `max_retries`、无 `Retry-After` 解析、无 fallback 实现 | `llm/openai_compatible.py:715`、`:753`、`llm/bailian.py:68`（都是文案）；`llm/router.py:514-516` 注明「本阶段不做」。与 `AGENTS.md` 技术债 #3-4 一致 |
| **reasoning / thinking / reasoning_effort** | ⚠️ 只有**只读识别**，没有配置项。`REASONING_FIELDS` 硬编码；`_read_reasoning()` 取回 `reasoning_content` 放进 `LLMResponse.reasoning`，**永不回填 content**。唯一能影响 thinking 的通道是通用逃生舱 **`extra_body`** —— 实际只有 doubao 用了它（`config/config.yaml :: doubao.extra_body = {thinking: {type: disabled}}`） | `llm/openai_compatible.py:80,83-98,309-312,397`；全仓 `reasoning_effort` **0 命中** |

### B8. `LLMRouter` 没有 enable/disable（状态不在内存）

- **只有 `is_enabled(name)`**（`llm/router.py:430-440`）：每次**现读** `llm.providers.<name>.enabled`，**缺省 `True`**（`:438-439`）。
- **没有** `enable` / `disable` / `set_enabled`（grep 0 命中）。
- `available_providers()` = `registry.implemented ∩ is_enabled`（`:400-406`）。
- ⇒ 想"关掉一个 provider"只能改配置文件 + 重启，**没有运行时开关**（符合 `H` 的立场，但要写清楚）。

### B9. 🔴 **agent 配置文件里的注释已经与现实不符**（5 个 novel_* 全中）

| 位置 | 注释声称 | 实际 |
|---|---|---|
| `agents/novel_*/config.yaml:5-7`（5 个文件都有） | 「**为什么 5 个都指同一个 provider/model** … 第一轮实验为了减少变量」 | ❌ **实际分属 4 个 provider**：`doubao` / `bailian_qwen` / `deepseek` / `bailian_glm`（各文件 `:18`） |
| `agents/novel_*/config.yaml:24`（5 个文件都有） | 「⚠️ **这里暂时复用了 agent_a 那把已验证可用的 key**」（并暗示是 deepseek key） | ❌ **5 个里只有 1 个符合**：<br>✅ `novel_world_builder:38` = `DEEPSEEK_KEY_AGENT_A`<br>❌ `novel_plot_architect:38` = `DEEPSEEK_KEY_AGENT_C`（注释 `:28` 自己还写着"AGENT_C → 另一个 Agent 的"）<br>❌ `novel_author:38` = `DOUBAO_API_KEY`（**全局共享名**，不是任何 agent 专属）<br>❌ `novel_editor:38` = `BAILIAN_KEY_AGENT_D`（借用 agent_d）<br>❌ `novel_reader:38` = `BAILIAN_KEY_AGENT_E`（借用 agent_e） |
| `agents/agent_a/config.yaml:35` | `# mock / deepseek / doubao / grok` | ❌ 已注册 5 个（多了 `bailian_qwen`/`bailian_glm`） |
| `agents/agent_a/config.yaml:11` | `# 未来会加：public_key / owner / home_world / status` | ❌ `core/economy.py:190-214` **已在建**这些字段 |

### B10. `agent_b` 走了**另一条**凭据解析路径（同一批 Agent 内部就不一致）

- `agents/agent_b/config.yaml` **没有 `credential:` 块**（文件里只有 `provider` / `model` / `credential_ref`）。
- ⇒ `CredentialResolver` 的 ① 步（agent `api_key_env`）拿不到值 → 落到 ③ `SOURCE_GLOBAL_ENV`（全局 `llm.providers.doubao.api_key_env = DOUBAO_API_KEY`）。
- 而 5 个 novel_* 全部命中 ① `SOURCE_AGENT_ENV`。
- ⇒ **同一套机制，但因为配置文件里少了一个块，就换了优先级档位。** 这本身不算 bug（③ 是设计好的回退），但它说明：**"agent 专属 key" 与 "全局 key" 的区别完全由一个可选块的存不存在决定**，没有显式声明。

### B6'. 隐式默认值的"方向"问题（额外发现）

- `load_env_file` 用 **`override=False`**（`core/config.py:47`）+ 退化路径用 `setdefault`（`:63-64`）
  ⇒ **真实进程环境变量 > `.env` 文件**。方向是一致的 ✅（这点做得对）
- 但 `Config.get` 的两条 env 覆盖（A4）是**后置特判**：先 `get_nested` 再覆盖，
  ⇒ 语义上 env 赢；**与 `base_url`（provider 内 env 赢）一致**，
  **但与 `model`（L2 赢 env）不一致**。**全局没有一条统一规则。**

---

## C. 当前 5 Agent 的真实配置解析

（表见 §A9；这里补"逐字段真实来源"）

```text
novel_world_builder
  ├─ 定义位置：agents/novel_world_builder/config.yaml:18 (provider)
  │             agents/novel_world_builder/config.yaml:19 (model = "")
  │             agents/novel_world_builder/config.yaml:20 (credential_ref)
  │             agents/novel_world_builder/config.yaml:38 (credential.api_key_env)
  ├─ provider = "deepseek"
  │     → llm/router.py:300-304 注册表命中 DeepSeekProvider
  │     → llm/router.py:477 provider_config("deepseek") → config/config.yaml :: llm.providers.deepseek
  ├─ model = "deepseek-chat"
  │     → core/config.py:346  ← config/config.yaml :: llm.providers.deepseek.model  ★ 不是 .env
  │     → BrainSettings.model → Brain.generate(model=…) → resolve_model(…)
  ├─ credential_ref = "novel_world_builder_deepseek"
  │     → agents/brain.py:_credential_for → CredentialResolver.resolve(credential_ref=…)
  ├─ api_key_env = "DEEPSEEK_KEY_AGENT_A"
  │     → llm/credential.py:187-194  ① 命中 → SOURCE_AGENT_ENV
  │     → .env :: DEEPSEEK_KEY_AGENT_A
  └─ API URL = "https://api.deepseek.com"
        → llm/openai_compatible.py:275-280
        → env DEEPSEEK_BASE_URL（.env 有设）→ 否则 config.yaml → 否则类默认
        （三处值相同，无法从行为区分用的是哪个）

novel_author
  ├─ provider = "doubao"       （agents/novel_author/config.yaml）
  ├─ model = "ep-20261004151436-sgwpt"
  │     → AgentConfig.model 回退得到 ""（config.yaml :: llm.providers.doubao.model = ""）
  │     → BrainSettings.model = "" → Brain.generate 传 model=None
  │     → resolve_model(None) = provider.default_model
  │     → llm/openai_compatible.py:284 env DOUBAO_MODEL  ★ 这里才是 .env
  ├─ credential_ref = "novel_author_doubao"
  ├─ api_key_env = "DOUBAO_API_KEY"  → SOURCE_AGENT_ENV
  └─ URL = https://ark.cn-beijing.volces.com/api/v3（env DOUBAO_BASE_URL 优先）
```

**同一份 `brain:` 形状（`model: ""`），两个 Agent 的 model 来源不同。** 这就是 §B1 的具体后果。

---

## D. 当前架构与目标原则的符合程度

**原则**：`Agent ≠ Model ≠ Provider ≠ Credential ≠ Runtime Session`

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1 | Agent identity 是否依赖 provider？ | ✅ **符合** | `identity.agent_id` 与 provider 无关（`core/config.py:285-289`）；`load_agent_config` 用目录名兜底（`:452-455`） |
| 2 | Agent config 是否直接存 API URL？ | ✅ **符合** | `grep base_url\|api_url\|endpoint agents/*/config.yaml` = **0 命中** |
| 3 | Agent config 是否直接引用 `api_key_env`？ | ⚠️ **部分符合**（设计如此） | `brain.credential.api_key_env`（如 `agents/novel_world_builder/config.yaml:38`）。它是**变量名引用**（不是 secret），是凭据解析的 ① 优先级。**代价：Agent 文件与 env 变量名耦合** |
| 4 | Brain 是否直接知道 provider？ | ⚠️ **部分符合** | `BrainSettings.provider`（`agents/brain.py:65`）；`Brain.generate` 有 `provider_switched` 分支（`:391-394`）；`preflight_credential` 走 `router.requires_api_key`。**没有厂商名分支**（有守卫），但**知道 provider 名这个字符串** |
| 5 | ProviderRegistry 是否与 Agent 配置耦合？ | ⚠️ **部分符合** | 注册表本身**不认识 Agent** ✅；但 `provider 名` 必须同时出现在**代码注册表**和 `config.yaml` —— 名字是双重身份 |
| 6 | Runtime Session 是否保存 resolved model/provider/credential？ | ⚠️ **混合** | `stage/limit.py` 的 `RuntimeSession` **只存时间**，不存任何 LLM 信息 ✅；但 `LLMResponse` 带 `provider/requested_model/response_model`（`llm/base.py`）并落 `llm_calls` 表 ✅；`runtime/` 目录**不存在**（无该模块） |
| 7 | switching model 是否需要修改 Agent identity/config？ | ⚠️ **要看情况** | 改 agent 的 model = 改 **1 行** agent config ✅；但若该 provider 在 `config.yaml` 里 `model` 非空，改 `.env` 或 config **不影响**它（B1）；换 provider 则要**同时**存在于注册表 → 可能改代码 |
| 8 | 不同 Agent 用不同 credential 是否依赖特殊代码？ | ✅ **符合** | 统一走 `CredentialResolver` ①②③④，**5/5 都是 `SOURCE_AGENT_ENV`**，零硬编码分支（有守卫 `test_no_provider_branching_anywhere_outside_providers`） |
| 9 | `Agent ≠ Model`？ | ✅ **符合** | Agent 只存 provider/model 引用，不存模型能力/价格 |
| 10 | `Provider ≠ Credential`？ | ✅ **符合** | provider 有 `DEFAULT_API_KEY_ENV` 只是**回退**；实际 key 由 `CredentialResolver` 注入 `api_key_override`（`llm/router.py:483-484`） |

**总评：7 项"符合/基本符合"，3 项"部分符合"，0 项"违反原则"。**
最薄弱的两处是 **④ Brain 知道 provider 名**（设计上可接受）与 **⑤ provider 名的双重身份**（这是 §F 要解决的核心）。

### D2. 额外发现：`Agent ≠ Runtime Session` 实际上是**无关联**

- `stage/limit.py::RuntimeSession` 只有 `limit_seconds / started_at / state / stop_reason`（`stage/limit.py:49-52`），
  **不持有任何 model/provider/credential** ✅
- 而且 `stage/` **根本没接入组合根**（`main.py` 零引用），只有实验脚本用
- ⇒ 这条原则**符合得很彻底**（因为两者压根没关系）

---

## E. 推荐的单一主配置模型

**原则**（对应规格 §8 的 8 条要求）：

```
Adapter（协议实现，代码）  ← 只在代码里
   ↑ 引用
Endpoint（连到哪 + 用哪个 secret 变量名）
   ↑ 引用
Model（模型名 + 它跑在哪个 endpoint）
   ↑ 引用
Agent（身份 + 引用 model / credential）
```

**关键：Agent 只写"用哪个 model 名"，不再写 provider；Model 只写"跑在哪个 endpoint"，不写 URL。**

### E1. 建议 schema（`config/config.yaml`，非秘密部分的唯一来源）

```yaml
version: 1

runtime:                                  # 原 system / storage / economy / task
  log_level: INFO
  database_path: data/economy.db
  currency: AIC
  currency_name: AI Coin
  tokens_per_ai_coin: 10000
  initial_balance: 100
  amount_precision: 4
  insolvency_threshold: 0
  task_default_timeout_seconds: 300
  message_claim_lease_seconds: 300

# ── ① Endpoints：只描述「连到哪」+「secret 变量名」。不含模型、不含 Agent。
endpoints:
  deepseek:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    api_key_env: DEEPSEEK_API_KEY        # 仅全局回退；Agent 级凭据优先
    timeout_seconds: 300
  doubao:
    adapter: openai_compatible
    base_url: https://ark.cn-beijing.volces.com/api/v3
    api_key_env: DOUBAO_API_KEY
    timeout_seconds: 300
    request:                              # 协议细节，不加新代码
      max_tokens_field: max_completion_tokens
      extra_body: {thinking: {type: disabled}}
  bailian:
    adapter: openai_compatible
    base_url: https://dashscope.aliyuncs.com/compatible-mode/v1
    api_key_env: BAILIAN_API_KEY
    timeout_seconds: 300

# ── ② Models：只描述「模型 id + 跑在哪个 endpoint」。不重复 URL。
models:
  deepseek-chat:  {endpoint: deepseek, id: deepseek-chat}
  doubao-novel:   {endpoint: doubao,   id: ep-20261004151436-sgwpt}
  qwen-fast:      {endpoint: bailian,  id: qwen3.8-flash}
  qwen-max:       {endpoint: bailian,  id: qwen3.8-max}

# ── ③ Credentials：只描述「名字 → 环境变量名」。**不含 Agent、不含 key**。
credentials:
  world_builder_key: {env: DEEPSEEK_KEY_AGENT_A}
  plot_architect_key:{env: DEEPSEEK_KEY_AGENT_C}
  author_key:        {env: DOUBAO_API_KEY}
  editor_key:        {env: BAILIAN_KEY_AGENT_D}
  reader_key:        {env: BAILIAN_KEY_AGENT_E}

# ── ⑤ Cost：现在**根本不存在这一段**，成本完全硬编码在 Python（B6）
cost:
  ai_per_1k_tokens: 0.01          # ← llm/cost.py:42 的 DEFAULT_AI_PER_1K_TOKENS
  unknown_token_policy: zero      # ← llm/cost.py:82 的默认
  model_rates: {}                 # ← llm/cost.py:78 的默认

# ── ④ Agents：身份 + 引用。**不重复 endpoint 的 URL，不重复 model 的 id。**
agents:
  novel_author:
    name: Novel Author
    brain:
      model: doubao-novel                  # ← 引用 model 名（provider 由 model 推导）
      credential: author_key               # ← 引用 credential 名
      temperature: 0.7
      max_tokens: 16384
      system_prompt: |
        你是 Novel Author，一个独立的经济主体。…
    economy: {initial_balance: 100, risk_appetite: 0.4}
    capabilities: {skills: [writing], estimated_tokens_per_task: 28000}
    negotiation: {accept_price: 50, opening_ask: 60, walk_away_price: 25, max_rounds: 2}
    behavior: {allow_outsourcing: false, allow_bidding: true}
```

### E2. 这个 schema 如何满足规格 §8 的每一条

| 要求 | 满足方式 |
|---|---|
| Provider / Model / Credential / Agent 关系清晰 | 4 个顶层段，**单向引用**：Agent → Model → Endpoint；Agent → Credential |
| **Agent 不直接保存 provider 的重复信息** | Agent 段**没有 `provider`**，只有 `model: <名>`；provider 由 `models[x].endpoint` 推导 |
| **Model 不重复保存 provider URL** | `models[x]` 只有 `endpoint` 引用 + `id` |
| **Credential 不保存具体 Agent** | `credentials[x]` 只有 `env`；**反向由 Agent 引用** |
| **API Key 本身不进普通配置文件** | 只有变量名；key 仍在 `.env` |
| `.env` 可继续作为 secret backend | 不变（且**建议把 model 名从 `.env` 移出**） |
| 适合 GUI 编辑 | 一个文件、4 个并列段、**引用关系是名字**（GUI 可做下拉框）；`version: 1` 支持未来迁移 |
| **GUI 不需要改 Python** | ⚠️ **前提条件**：把 `ProviderRegistry` 改为 `adapter:` 驱动（见 F3），否则新增 provider 仍要改代码 |
| 修改配置不改 Agent identity / memory / self model | `identity` 只读 `agents.<id>` 的 key（key 就是 agent_id）；**这套 schema 不碰 DB 里任何 Agent/Memory/SelfModel 数据** |

### E3. schema 里**故意不设**的东西

- ❌ 不在 `models` 里放 `temperature` / `max_tokens`（那是 **Agent 的**选择，不是模型的属性）
- ❌ 不在 `credentials` 里放 `provider`（凭据与 provider 正交 —— 同一把 key 可能用于多个 endpoint）
- ❌ 不设 `models[x].provider`（只有 `endpoint`；provider 名被 `endpoint` 取代，**这是消除"双重身份"的关键**）
- ❌ 不设 `agents[x].api_key_env`（改为 `credential: <名>` 引用，**Agent 文件不再出现 env 变量名**）
- ❌ 不设 `secret_ref` / Keychain / 加密（`H-1`）

---

## F. 最小重构方案

### F1. 保留（不动）

| 组件 | 理由 |
|---|---|
| `llm/openai_compatible.py` 的协议/HTTP/错误翻译 | 与配置无关，且已有测试基线 |
| `llm/credential.py` 的四级优先级 | 设计正确、5 Agent 已在用、有守卫 |
| `agents/brain.py` 的 `BrainSettings` / `_credential_for` / 无厂商分支 | 符合原则 |
| `core/config.py` 的 `load_env_file` / `load_yaml` / `get_nested` / `deep_merge` | 复用即可 |
| `Config` / `AgentConfig` 的 **typed property 读取层** | catalog/GUI 可以建立在其之上（见上一轮讨论） |
| `llm/base.py::resolve_model` | 语义正确（显式赢），问题在上游 |

### F2. 改（按优先级）

| # | 文件 | 改什么 | 解决的 B 项 |
|---|---|---|---|
| **F2-1** | `core/config.py:339-347` | **删掉 `AgentConfig.model` 对 `llm.providers.<p>.model` 的隐式回退**（改为只读 `brain.model`，或改为解析 `models:` 引用） | **B1 优先级倒置** |
| **F2-2** | `config/config.yaml` | 按 E1 schema 重组；**删掉 `grok` 死块**；统一 `timeout_seconds` | B2 / B5-3 / B5-4 |
| **F2-3** | `llm/router.py:300-304` | `build_default_registry` 改为**按 `endpoints.*.adapter` 动态注册**（新增 endpoint 不改 Python） | B5-1 / §10 |
| **F2-4** | `.env` | **把 4 个 model 变量移出**（`DEEPSEEK_MODEL` / `DOUBAO_MODEL` / `BAILIAN_QWEN_MODEL` / `BAILIAN_GLM_MODEL`）→ 进 `models:` | B5-10 |
| **F2-5** | `.env.example` | 补齐缺失的 8 个变量名 | B5-8 |
| **F2-6** | `agents/*/config.yaml` | 改为 `brain.model: <model 名>` + `brain.credential: <cred 名>`；去掉 `provider` | E1 |
| **F2-7** | `llm/router.py:514-516` | `fallback_provider` 要么实现、要么从 schema 删除（**现在配了不生效**） | B5-6 |
| **F2-8** | `main.py:6622-6631` | 可选：加全局 `--config` / `--model`（GUI 之外的另一条覆盖路径） | §10 |

### F3. 废弃（删）

| 项 | 理由 |
|---|---|
| **根目录 `config.yaml`** | **第三个 `config.yaml`，0 个读取者**（`core/paths.py:30,41` 证明只读 `config/config.yaml` 与 `agents/<id>/config.yaml`）。它是 agent 形状，最容易误导 |
| `config.yaml :: llm.providers.grok` | provider 未实现（无 `llm/grok.py`），是死配置 |
| `config.yaml :: llm.providers.mock.simulated_input_tokens` / `simulated_output_tokens` | 0 个读取者 |
| `config.yaml :: task.default_timeout_seconds` | 0 个 `.py` 读取者 |
| **`brain.fallback_provider`**（10 个 agent config） | `agents/` `llm/` `main.py` **0 命中**；`BrainSettings` 连字段都没有 |
| **`requires_explicit_model`**（4 处类属性） | 0 个生产读取者；真正生效的是 `DEFAULT_MODEL = ""` |
| `llm.providers.<p>.model`（作为**运行期 model 来源**） | 被 model registry 取代；保留会继续制造 B1 |
| `.env` 里的 4 个 model 变量 | model 是业务配置，不是 secret |
| `AgentConfig.model` 的那行回退 | 见 F2-1 |
| `agents/*/config.yaml :: brain.provider` | 由 `models[x].endpoint` 推导（**过渡期可保留并加兼容读取**） |
| `bailian_qwen` / `bailian_glm` 两个 provider 名 | 合并为 `bailian` 一个 endpoint，模型差异由 `models:` 表达 |
| 5 个 `novel_*/config.yaml:5-7` 与 `:24` 的**过期注释** | 与现实不符（B9），比死代码更危险 —— 它会误导下一个读它的人 |

### F4. 建议的**过渡策略**（避免一次性大爆炸）

```text
第 1 步（零行为变化）：新增 endpoints/models/credentials/agents 四段，与旧段**并存**
第 2 步：实现 ResolvedConfig 解析器，**优先读新段**，缺失时回退旧段
第 3 步：新增守卫「旧段与新段对同一事实给出不同值时 → 报错」（防静默漂移）
第 4 步：把 agent configs 迁到新形状，旧段标记 deprecated
第 5 步：删除旧段 + `AgentConfig.model` 回退
```

---

## G. 迁移风险

| # | 风险 | 具体 | 缓解 |
|---|---|---|---|
| **G1** | **实验配置** | `experiments/` 里有 12 处 env 覆盖（`HETERO_*` / `PROD_*` / `SMOKE_LIMIT`），还有硬编码的 `AGENTS` 列表与 `BUDGET_AIC`。**它们不在 `config.yaml` 里** | 迁移时**不要动实验脚本**；把它们记为"实验参数"而非配置（`H`） |
| **G2** | **`.env` 的 model 变量被删** | 若有人依赖 `.env :: DEEPSEEK_MODEL` 改模型，**迁移后这个入口消失**。且**今天它对 deepseek 已经失效**（B1）⇒ 删除是"把事实说清楚"，但会**改变 bailian/doubao 的既有行为**? 不会 —— 那三个的值会被原样写进 `models:` | 迁移时**逐一比对旧 `.env` 值 == 新 `models[].id`**，不一致就停 |
| **G3** | **`ProviderRegistry` 动态化** | `build_default_registry()` 是硬编码；`register_unimplemented("grok", …)` 的错误提示（`llm/router.py:_HOWTO`）依赖硬编码 | 动态化必须**保留 fail-closed**：`adapter` 不认识 → 明确报错，不能静默变成 mock |
| **G4** | **Agent 配置** | 10 个 `agents/*/config.yaml` **全部被 git 跟踪**（含大量人工注释）；`git` diff 会很大 | 迁移脚本**必须保注释**（用 `ruamel.yaml` 或只做最小行编辑）；**不要整体重写 YAML** |
| **G5** | **测试 fixture** | `tests/conftest.py` 两个 autouse fixture：<br>① `:74-91` 隔离 `.env`：把 `core.config.ENV_FILE` 指向不存在路径（`:85-88`）+ 删 `PROVIDER_ENV_VARS`（`:90-91`）<br>② `:124-162` 钉死 Agent 配置：`DEFAULT_AGENTS → ["agent_a","agent_b"]`（`:139-140`）+ 包装 `core.economy.load_agent_config`（`:143-162`），把 `provider→"mock"`、`model→""`、`pop credential`、`pop credential_ref`、`fallback_provider→""`<br>**它们 monkeypatch 的是函数名与常量名**，改名就红 | 迁移前先列出所有断言 provider 名单的测试（见下），把「精确名单断言」换成「不变量断言」 |
| **G5a** | **🔴 `conftest.py` 的 `.env` 隔离有缺口** | `PROVIDER_ENV_VARS`（`:59-71`）**不含** `BAILIAN_API_KEY` / `BAILIAN_BASE_URL` / `BAILIAN_QWEN_MODEL` / `BAILIAN_GLM_MODEL`，也**不含任何** `*_KEY_AGENT_*`（`DEEPSEEK_KEY_AGENT_A/C`、`BAILIAN_KEY_AGENT_D/E`） | 只有当这些变量被**真的 export 到 shell** 时才会漏进测试进程（`.env` 那条路径已被掐断）。**但这意味着"测试不受本机影响"这条保证对 bailian / agent 专属变量不成立** |
| **G5b** | **精确名单断言清单（重构阻力点）** | `tests/test_llm_provider.py:826` 与 `tests/test_doubao_provider.py:310` 都断言 `registry.implemented == ["bailian_glm","bailian_qwen","deepseek","doubao","mock"]`（**同一断言重复两份**）；`tests/test_doubao_provider.py:298-299` 断言 grok 在 unimplemented；`tests/test_collaborative_production.py:545-546,554` 断言 `requires_api_key` 三例；`tests/test_provider_contract.py:69-88` **硬编码 (类, env名, 模型名, endpoint URL) ×2** | P4/P5 之前必须先把这些换成不变量断言 |
| **G5c** | 测试里的硬编码规模 | `BrainSettings(` **22 处 / 10 文件**；`Brain(` **29 处 / 9 文件**；provider 字面量最多的 5 个文件：`test_llm_provider.py` **57**、`test_deepseek_provider.py` **17**、`test_brain.py` **16**、`test_doubao_provider.py` **10**、`test_collaborative_production.py` **10** | 改名/改 schema 的影响面主要在这里 |
| **G5d** | 实验侧的"反向覆盖" | `experiments/real_api_self_evolution/` 的 7 个脚本**直接写** `agent.brain.settings.provider` / `.model` / `.credential_ref`（18 处，如 `run_experiment.py:194,198,235,238`、`stage2_repeat.py:86,88`）；`heterogeneous_production/preflight.py:64,84-85` 还**调用了私有** `_credential_for()` 与 `_credential_config` | 这些是**绕过配置系统**的写法。迁移时**不要动实验脚本**（`H6`），但要登记为"已知的旁路" |
| **G6** | **secrets** | key 只在 `.env`（gitignored）。`Credential.material` 有 `repr=False`（`llm/credential.py:74`）✅；`_credential_meta` 只返回 ref/source/env 名 ✅。**迁移中绝不能把 key 写进 config.yaml** | 加一条守卫：**扫 `config/**/*.yaml` 里不许出现疑似 key 的字面量**（长随机串 / `sk-` 前缀） |
| **G7** | **backward compatibility** | `AgentConfig` 有 30 个 typed property 被广泛使用（`main.py` / `services/` / `agents/`）。直接改字段名会大面积红 | 保留 property 作为**兼容读取层**，内部改为读新结构 |
| **G8** | **`deepseek-chat` 三处同值** | 今天值相同所以看不出问题；**这正是危险** —— 一旦有人只改一处，B1 就会让"改了但不生效" | 迁移时加守卫：**同一事实在多处的值必须一致，否则报错**（把隐性重复变成显性冲突） |
| **G9** | **`AI_ECONOMY_LOG_LEVEL` / `AI_ECONOMY_DB_PATH` 的后置特判** | `Config.get` 里两条硬编码 if 被删/改会静默失效 | 迁移时把这两条**显式建模**为 `runtime.*` 的 env 覆盖，而不是散落的 if |
| **G10** | **`mock` 是默认 provider** | `llm.default_provider = "mock"`（`config.yaml`）+ `AgentConfig.provider` 兜底也是 `"mock"`。**迁移中若新 schema 校验失败退回 mock，会产生"看起来能跑但全是假数据"** | 新加载器必须 **fail-loud**，不许静默降级到 mock |

---

## H. 暂时不要做的事情

| # | 不做 | 为什么 |
|---|---|---|
| **H1** | ❌ **不引入 Keychain / macOS Security / 加密 secret store** | 现阶段 `.env` 已足够；Keychain 会引入平台耦合与测试困难 |
| **H2** | ❌ **不做 GUI** | 本轮只审计。schema 先稳定，GUI 才有意义（且 `E1` 已为 GUI 预留：一个文件 + 名字引用） |
| **H3** | ❌ **不重写 Provider 层** | `openai_compatible.py` 协议实现是对的；只改**它从哪里拿配置**，不改它怎么发请求 |
| **H4** | ❌ **不改 Agent identity** | `identity.agent_id` 与 provider 无关（D-1 已符合）；改名会影响 DB / 消息 / 账本 |
| **H5** | ❌ **不改 Cognitive architecture** | `cognition/` 本轮**零命中**（它不读 provider/model，只读 `economic_context`） |
| **H6** | ❌ **不把实验参数（`HETERO_*` 等）塞进 `config.yaml`** | 它们是**实验变量**，不是运行时配置；混进去会污染生产配置 |
| **H7** | ❌ **不加 `models[].temperature/max_tokens` 默认值** | 那是 Agent 的选择（`D-E3`）；加了会造出"系统替 Agent 调参"的第二来源 |
| **H8** | ❌ **不改 `tests/conftest.py` 的两个 autouse fixture 的语义** | 它们是"仓库测试基线 ≠ 本机实验配置"的保障，动了会让测试读本机配置（已知假绿来源） |
| **H9** | ❌ **不删 `bailian_qwen` / `bailian_glm` 而不留别名** | 见 G7；应先**加别名**再逐步废弃（与项目一贯的"过渡而不是删除"一致） |
| **H10** | ❌ **不实现 `fallback_provider`** | `llm/router.py:514-516` 明说"本阶段不做"；且它属 Retry 类，在 `FORBIDDEN NOW` 边缘 |

---

## CONFIGURATION REFACTOR PROPOSAL（下一轮实现的输入）

### 目标

> **一份主配置**（`config/config.yaml`，非秘密） + **一个 secret backend**（`.env`，只放 key）
> + **一张引用图**（Agent → Model → Endpoint；Agent → Credential），
> 且**新增/修改 provider、model、credential 不需要改 Python**。

### 交付物（按顺序，每步可独立验收）

| 步 | 交付物 | 验收标准 | 风险 |
|---|---|---|---|
| **P0** | 本文档（已完成） | —— | — |
| **P1** | **配置目录（catalog）+ 只读视图** `./dev.sh config` | 每个可配项都有 `effective + source`；**catalog 覆盖率守卫**（所有被 `config.get()` / typed property 读的 key 都必须在 catalog 里） | 零（纯新增） |
| **P2** | 消除 **B1 优先级倒置** | 删掉 `AgentConfig.model` 回退；加守卫：**同一事实多处不一致即报错** | 🟠 会**改变 deepseek/grok 的实际行为**（目前 `.env` 被屏蔽，删掉后 `.env` 生效）⇒ 必须先比对旧值与新值 |
| **P3** | 新增 `endpoints/models/credentials` 三段（**与旧段并存**） | 新旧段对同一事实**必须一致**，否则报错 | 🟢 |
| **P4** | `ProviderRegistry` 改为 `adapter` 驱动 | 新增一个 endpoint **零 Python 改动**；未知 adapter **fail-loud**（不许退回 mock） | 🟠 注册表是硬编码的，改它影响 `describe()` 的名单断言（6 个测试） |
| **P5** | 迁移 10 个 `agents/*/config.yaml` 到引用式 | `brain.model: <model 名>` + `brain.credential: <cred 名>`；**agent 文件里不再出现 provider 名与 env 变量名** | 🟠 要保注释；要改 6 个测试的名单断言 |
| **P6** | 废弃旧段 | 删除 `llm.providers.<p>.model` 作为运行期来源、`.env` 的 4 个 model 变量、`grok` 死块 | 🟠 需要 G2 的值比对 |
| **P7** | GUI 的写入口（独立的 `*.local.yaml` 覆盖层） | GUI **只写覆盖层**；主配置文件与注释**永不被 GUI 触碰** | 🟢（与 `H2` 一致：不在本轮） |

### 必须同时建立的 4 条守卫（否则重构会静默漂移）

1. **同一事实多处定义 → 值必须一致**（把 B2 的隐性重复变成显性冲突）
2. **catalog 覆盖率**：任何被代码读取的 key 都必须在 catalog 里（否则 GUI 会漏项，像 `.env.example` 一样漂移）
3. **config 里不许出现疑似 secret**（`sk-` 前缀 / 长随机串）
4. **不许静默退回 `mock`**：解析失败必须 raise

### 前置依赖（必须先做，否则 P4/P5 会大面积红）

- 把 **6 个测试**里的「provider 精确名单断言」换成「不变量断言」
  （`tests/test_doubao_provider.py:310`、`tests/test_llm_provider.py:826`、`tests/test_collaborative_production.py:568`、`tests/test_economy_awareness.py:551`、`tests/test_delegation_economy.py:691`、`tests/test_llm_output_contract.py:353`）

### 明确的**不做**（沿用 `H`）

❌ Keychain ❌ GUI ❌ 重写 Provider 层 ❌ 改 Agent identity ❌ 改 Cognitive architecture ❌ 把实验参数塞进生产配置 ❌ 实现 fallback/retry

---

## 附：取证边界与不确定项

**已独立复核（本人逐条 `file:line`）**：A1–A9、B1–B6、C、D、E、F、G、H 的全部关键结论。

**不确定项（不猜）**：

1. `base_url` 三处值完全相同（class / config.yaml / .env），**无法从行为上区分运行时究竟用了哪一个** ——
   我按代码顺序断言"env 优先"，但没有做"删掉 .env 观察行为变化"的实验（那会改动配置，本轮禁止）。
2. `llm/mock.py` 没有 `DEFAULT_BASE_URL` / `DEFAULT_API_KEY_ENV` 等属性（`getattr` 取到空串）；
   它对配置的读取路径与 `openai_compatible` 不同，本轮未展开逐行审计。
3. `Config.get` 的两条 env 特判（`AI_ECONOMY_LOG_LEVEL` / `AI_ECONOMY_DB_PATH`）是否在
   `.env` 里也有同名变量（那会经过 `load_env_file` 再进 `os.environ`），本轮未逐一确认。
4. `main.py` 的 `--agents` / `--db` 之外，是否还有通过 `os.environ` 间接覆盖 `DEFAULT_AGENTS` 的路径 —— 未发现，但未穷举。
