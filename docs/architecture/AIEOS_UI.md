# AIEOS UI —— Human ↔ Front ↔ Worker

> **状态：`CURRENT`（2026-12-29）**
>
> 这是 AIEOS 的**人类交互入口**，不是一次性 demo。
> 它复用现有 Task / Workspace / Memory / Work runtime，不另造一套执行机制。

---

## 1. 启动

```bash
./dev.sh ui
# 或
.venv/bin/python -m ui.server --port 8000
```

默认：

```text
http://127.0.0.1:8000/
Front Agent: agent_a
DB: runs/ui/aieos.db
```

可选参数：

```text
--db <path>
--front-agent agent_a
--max-teams 3          # 历史参数名；表示最大并行任务数
--builtin-turns <n>    # 兼容参数；内置引擎默认不设固定轮次上限
--cognitive-budget 65536
```

---

## 2. 交互模型

> **只允许单 Agent Task（SOLO）。** 一个任务只交给一个 Agent 独立完成，
> 不做 Leader 规划、不组队；旧 Team 路径与 `TeamWorkRuntime` 已移除。

```text
Human
  ↓ 输入框 / 提交按钮
Front Agent（固定）
  ├─ direct_reply / clarify → 直接显示在输出框
  ├─ follow_up / rework / cancel / artifacts → 已有 Task
  └─ handoff → 只识别意图
                  ↓
            Front 选择 task_text（原文或忠实重述）→ Task description
                  ↓
            选择一个 IDLE Agent
                  ↓
            创建 SOLO Task
                  ↓
      PiWorkRuntime / BuiltinNativeRuntime
                  ↓
            FrontResult → 输出框
```

> Front 自己决定转交方式：可以逐字使用 Human 原文，也可以写一个
> **不改变原意**的 `task_text`。`task_text` 是 Worker 唯一看到的内容；
> 所有需求、约束、验收都必须写进 `task_text`。`goal` 只是日志短标签，
> `files` 是 Front 准备随任务交付的文件。`human_text` 永远保留原文。
> Front 的 thinking 固定为 `low`，因为它的工作主要是识别意图与沟通。

### Front 模式

`Front 模式` 是 Agent 设置里的全局开关，影响之后所有 Front 决策：

```text
autonomous  自主：可以补全 brief（goal / deliverables / constraints /
            acceptance / files），也可以重写 task_text
relay       只传达：只保留用户的核心任务要求，不添加需求
```

`relay` 模式：

- `task_text` 保留用户明确提出的任务细节，删除对话性、路由性文字；
- 不添加用户没有提出的功能、技术栈、文件、验收标准、约束或实现建议；
- handoff 的 brief 只保留 `goal` 和 `task_text`；
- Controller 会再清空 `deliverables` / `constraints` /
  `acceptance_expectations` / `files` 等字段，避免 Front 扩写进入 Task；
- `role` / `work_profile` / `preferred_agent` 仍可作为路由元数据；
- 它只控制 Front 的传达方式；如果希望 Worker 也只看到原始需求，
  应配合 Work 的 `autonomous` 模式使用。

Front 还有一个 `set_mode` 控制 intent，可以在对话里修改：

```json
{"intent":"set_mode","front_mode":"relay","work_mode":"autonomous",
 "reply":"已切换"}
```

- 两个字段都可选；未提供的不变；
- 只修改全局设置，不创建 Task；
- 修改后对后续 Front 调用 / 新任务生效；
- 同一回合里先 `set_mode` 再 handoff 时，handoff 按新模式处理；
- 当前模式会作为只读上下文注入 Front prompt，Front 可以回答“现在是什么模式”。

### 角色约束

- Front Agent **永不创建 Task**；
- Front Agent 不参与 Task 执行；它可以对话、使用自己的**私有空间 / 草稿**准备文件；
- handoff 的 `brief.files` 可以把 Front 准备的文件交给 Work Agent
  （`content` / `from_private` / `draft_id` 三种来源）；
- 承接的 Agent 是普通 Agent，也是 Task Creator；
- 同一任务只占用一个 Agent；
- 工作结束时释放 Agent 回到 `IDLE`。

### Front 的多步能力

Front 在一次 Human 输入内可以**连续调用多次 LLM**：

```text
LLM → 动作（private_* / draft_*）→ 真实结果回喂
    → 继续动作 / 最终 intent（direct_reply / handoff / ...）
```

- 可用动作：
  - `artifact_read {task_id, path, start_line?, max_lines?}`：只读
    该 Task 工作目录中的文件内容；不创建 Task；
  - `project_list {path?, depth?}` /
    `project_read {path, start_line?, max_lines?}`：只读当前选中的
    项目目录；仅在 Human 选择了 `workdir` 时可用；
  - `message_send {to, text, message_type?, payload?}`：给**空闲**
    Agent 发普通消息；正在执行任务的 Agent 返回 `agent_busy`；
    给正在执行的任务补充要求用 `follow_up`；
  - `discussion_list {scope?, limit?}` / `discussion_read {thread_id, limit?}`：
    只读查看生活区与工作区讨论主题；
  - `discussion_create {title}` / `discussion_post {thread_id, content, mentions?}`：
    在**生活区**创建主题、发帖/回帖；工作区任务讨论对 Front 只读；
  - `life_log_list {date?, agent_id?, trigger?}` / `life_log_read {run_id}`：
    只读查看生活日志列表与单条详情（与生活日志页面同数据源）；
  - `private_read` / `private_write` / `private_list` /
    `private_delete`；`draft_read` / `draft_write` / `draft_append` /
    `draft_list` / `draft_delete`。
- `artifacts` intent 只负责把 Task 文件导出到宿主机并返回路径，
  **不返回内容**；要看源码/前 N 行用 `artifact_read`。
- 动作只碰 Front 自己的私有空间 / 草稿，以及只读的 Task Workspace；
  不写 Task Workspace。
- 最终 handoff 的 `brief.files` 把文件交给 Work Agent；Work prompt
  会看到文件内容。
- Front 一次可以给出多个最终动作：
  ```json
  {"decisions":[
    {"intent":"cancel","task_id":"task_a","reply":"task_a 已停"},
    {"intent":"cancel","task_id":"task_b","reply":"task_b 已停"}
  ]}
  ```
  控制类动作（direct_reply / clarify / cancel / artifacts）按顺序执行；
  handoff 可以在同一回合多个批量派发，但每个都必须带不同且互不重叠的
  相对 `workdir`（解析到用户所选根目录之下），并获得不同的空闲 Worker；
  rework / follow_up 每回合最多一个，且不能和多个 handoff 混在同一批。
- 每个最终动作自己的 `decision.reply` 都会显示为 Front 消息；
  cancel 失败时用控制面事实纠正，不照抄可能错误的回复。
- 每次 decide 的 `FrontDecision`（含 `raw_output`）和动作结果写入
  `runs/ui/jobs/<job_id>.json` 的 `front_decision` / `front_actions`。
- Front LLM **调用异常**时，Job 标记 `INTERRUPTED` + `retryable`，
  不创建 Task；UI 提供「重试」。
- Front 返回空内容时会先按 `think_retries` 重试；连续两次无法解析成
  decision 时：
  - 纯文本最终回答（没有 JSON decision / action）按 `direct_reply` 处理，
    不创建 Task；这覆盖「总结目录」这类直接回答；
  - 其他情况降级为 `clarify`（不创建 Task）；
  - job log 的 `front_decision.attempts` 保留每次尝试的
    `raw_output` / 解析错误。
- 解析器只把显式 `intent` / `decision` 的 JSON 当作最终决定；
  Markdown 代码块里的文件内容 / 示例 JSON（例如 `QUESTION.json`）
  不会被误判成 `clarify` 或其他决定。
- Front 的 `reply` 支持 Markdown 安全子集；UI 用
  `ui/static/markdown.js` 渲染标题、列表、表格、代码块、链接。
  原始 HTML 一律 escape，不执行；链接只允许 `http(s)` / `mailto`，
  并在新标签打开（`rel="noopener noreferrer"`）。
- 用户可能使用语音输入；Front prompt 会提示转写文本可能有错字、漏字、
  断句或同音词错误。语义不顺时先确认，不确定就 `clarify`。

### 已有 Task 的后续输入

| Front 判断 | 控制面行为 |
|---|---|
| `follow_up`，Task 有 Job 在跑 | 只回复真实状态，不重复执行 |
| `follow_up`，Task 已中断 | 用原 Agent 从当前状态恢复执行 |
| `rework`，Task 已完成 | 追加本轮要求 → Reopen（iteration +1）→ 原 Agent 重跑 |
| `rework`，Task 未完成 | 按 `follow_up` 恢复执行 |
| `cancel`，Task 有 Job 在跑 | 标记停止 → Task `CANCELLED`；Agent 显示 `STOPPING`，当前步骤结束后释放 |
| `cancel`，Task 没有 Job | 直接把 Task 置为 `CANCELLED` |
| `artifacts` | 返回该 Task 的工作目录路径（不再复制导出） |

> `direct_reply` **不能**声称“已经停止”——停止必须由 Front 输出
> `cancel`，控制面才真的取消 Task 并释放 Agent。
>
> Solo 模式下，旧的 TEAM 任务不能继续 / 返工；Front 会被控制面
> 明确告知，Human 需要重新提交一个新任务。

Front 看到的开放 Task 状态来自两个事实：Task Core 的状态 + 是否有
Job 正在执行。没有 Job 的开放 Task 标记为 `INTERRUPTED`，
不会被描述成「正在处理中」。

### 内置引擎：Native Tool Calling（真实工作目录）

> 状态：`CURRENT`（ADR-0067）；旧「认知 → 决策 → 动作信封」内置运行时已移除。

内置引擎与 Pi 共用外围基础设施（TaskDirectory / 目录锁 / WorkLifecycle /
WorkResult / Recorder / 记忆服务），但使用自己的原生 Tool Calling 循环：

```text
Initializer（真实 workdir / 目录锁 / Task 生命周期 / prompt / NativeToolbox）
        ↓
Agent Tool Loop（模型 ↔ 原生 tool_calls ↔ 工具结果）
        ↓
Finalizer（WorkLifecycle 完成 / round log / 续跑信息）
```

- 工具以 OpenAI function calling schema 下发给模型；工具结果作为环境事实
  在同一循环内回传，不需要 JSON Action 信封；
- 工具集（`work/native_tools.py`）：
  - 真实 workdir：`workspace_read` / `workspace_write` / `workspace_edit` /
    `workspace_search` / `workspace_list`、`work_complete`；
  - 私有空间 / 草稿：`private_*`、`draft_*`；
  - 记忆：公共 / 私有工作记忆、短期 / 长期记忆；
  - 受控执行：`run_tool` / `tool_help`（公共工具库，不提供任意 bash）；
  - Agent 间通信：`message_send`（普通 TEXT 消息，不影响 Task 状态）；
- 文件操作经 `work/work_environment.py` 做路径逃逸 / 大小 / 搜索上限保护；
- 不设固定默认 turn / tool 调用次数上限；与 Pi 共用
  **Work 总时长**（`pi_timeout_enabled` / `pi_timeout_seconds`，默认 7200 秒，
  关闭后都不设总时限），并统一处理取消 / 超时 / 工具错误；
- Agent 收件箱在每次模型调用前作为 checkpoint 注入；
- round log 记录每轮模型输出、reasoning、tool_calls 与工具结果，任务详情页
  仍按 round / segment 展示；
- **round 不再保存重复的 `summary` 字段**：`segments[]` 是唯一正文来源，
  checkpoint / inspect 摘要由 `work.checkpoint.round_summary_text()` 从最后
  一个有文本的 segment 派生；segment 预留稳定 `segment_id` 与 `status`
  （`streaming` / `done` / `error`）以兼容后续 LLM 流式输出。

---

## 3. 界面元素

| 元素 | 作用 |
|---|---|
| 输入框 | 输入 Human Demand |
| 提交按钮 | 提交给 Front Agent |
| 输出显示框 | Human / Front / 系统消息；Front 回复下方显示本次 **thinking 强度 + 耗时**（Front 决策耗时或整次 Job 耗时） |
| Task 卡片列表 | task_id · 状态（颜色区分） · 执行 Agent · 参与者 · 迭代 · **Front → Work 提示词前 3 行**（超出省略） |
| Task 卡片操作 | `⋯` 菜单：归档 / 恢复 / 删除；归档持久化并默认隐藏，删除仅终态任务且需确认；**归档任务不进入 Front 的 active / completed 上下文** |
| 批量派发 | Front 一次回合可返回多个 `handoff`；每个任务必须在根目录下指定不同且互不重叠的相对 `workdir`，并分配不同空闲 Worker；每个任务独立出现在 Task 卡片；路径重叠、重复或 Worker 不足时整批拒绝 |
| 危险操作确认 | 统一 `confirmDialog()` 组件（danger / warning / default），不调用浏览器原生 `confirm()`；默认焦点在「取消」，Esc、关闭按钮和点击遮罩都取消 |
| Task 卡片点击 | **同一标签页**打开 `/task.html?task_id=...`：按 round / segment 查看模型输出、thinking / reasoning、工具调用与结果；每个 phase 显示 **thinking 强度 + LLM 调用耗时**，round 标题显示本轮总耗时，动作显示**工具执行耗时**；外加执行历史、文件、公共 WM、LLM 汇总（calls / tokens / 总耗时 / 平均耗时 / AIC） |
| Agent 状态 | `IDLE` / `WORKING` / `STOPPING` · `FRONT` / `WORKER`；Work Agent 卡片可直接切换思考强度（按模型支持的档位） |
| Agent 名称 | 显示 canonical `agents.name`（小艾 / 小博 / 小希 / 小迪 / 小伊），`agent_id` 保留用于引用 |
| Agent 中途提问 | Agent 卡片显示气泡并播放提示音；点击气泡直接回答，不经过 Front；Task 保持 IN_PROGRESS |
| 设置按钮 | **系统设置**：服务商 / 模型 / API 凭据 / 系统信息；**常规设置**：运行（执行限制 / 交付 / 诊断）、Agent（协作方式 + 主从编辑 + 新增 / 归档 + **AIC 余额 / 人类充值**）、Worker Roles。详见 [`UI_SETTINGS_DESIGN.md`](UI_SETTINGS_DESIGN.md) |

---

## 4. 后端结构

```text
ui/server.py          标准库 HTTP server + 静态文件
ui/static/            无构建 HTML / CSS / JS
work/controller.py    AIEOSController：Front / Worker Agent 编排
```

### API

```text
GET  /api/state            前端状态（agents 内含 balance / tasks / jobs / messages / settings）
GET  /api/task/<task_id>   任务详情（执行历史 / 文件 / 公共 WM / LLM 汇总）
POST /api/submit           {"text": "..."}
POST /api/settings         {"front_agent": "...", "max_parallel_teams": 3}
GET  /api/economy/balances Agent AIC 余额快照（账本推导）
POST /api/economy/topup    {"agent_id": "agent_b", "amount": 100} 人类 / 系统充值入口
GET  /api/events           SSE 状态事件流（桌面壳 / 主界面刷新）
GET  /api/forum            讨论区：?board=life|work|all
GET  /api/forum/thread     讨论主题详情：?thread_id=...
GET  /api/life-log         生活日志：?date=...&agent_id=...&trigger=...
GET  /api/life-log/run/<run_id> 单条生活日志详情
GET  /api/workdir          当前工作目录信息
GET  /api/health
```

> AIC 充值只走人类侧入口（`Economy.top_up()` → Ledger `TOP_UP`）；它不是
> Agent 动作，Life 层只允许 Agent 用 `transfer` 在彼此之间转移已有余额。
> 余额始终由 `ledger_transactions` 推导，不提供直接改余额的接口。

`AIEOSController` 只做编排：

- 调用 `FrontAgentRuntime`（先对照进行中 / 已完成 Task，
  避免把同一请求重复建任务）；
- 选择一个空闲 Agent；
- 创建 SOLO Task；
- 调用 `BuiltinNativeRuntime`（导出别名 `BuiltinWorkRuntime`）/ `PiWorkRuntime` 执行；
- 把 `WorkResult` 转成 `FrontResult` 模板，以 **system** 消息显示；
  这条消息不是 Front LLM 的回复（Front 没有重新处理 WorkResult）。

不复制：

- Task 状态机；
- Workspace 锁 / revision / audit；
- Memory / Draft；
- Work 生命周期；
- AgentAvailability 的语义。

---

## 5. 当前边界

- Workspace 仍然是**逻辑资源树**，不自动落成宿主机目录；
- 绝对路径暂不暴露给 Front（按当前阶段决定）；
- 任务结果直接来自 DB / runtime，不生成 `result.json`；
- 每次 UI Job 的可见日志保存到 `runs/ui/jobs/<job_id>.json`（job + messages）；
- 每轮 round / segment 明细（内置的模型输出 / tool calls / 工具结果，Pi 的 phase 输出与动作）保存到 `runs/ui/rounds/<task_id>.json`；
- 主界面支持 `/api/events` SSE 状态事件（桌面壳已接入）；任务详情页仍用
  `/api/task/<task_id>` 每 2 秒轮询；
- Task 详情页只展示 `task_text`（`Task.description`）；不再展示或持久化
  结构化 brief 字段，因为它们不会传给 Worker；
- 提交时把用户选择的 `workdir` 作为只读项目上下文传给 Front；
  Front 可用 `project_list` / `project_read` 查看当前项目，但不能写；
  handoff 的 `workdir` 只能是这个根目录内的相对子目录；
- 输入区麦克风代码保留，但前端开关 `VOICE_INPUT_ENABLED=false` 暂时隐藏；
  细节见 `PLATFORM_COMPATIBILITY.md`；
- 轮询按内容签名增量重绘：内容没变时不重建 DOM；
- 检测到文本选区（含拖选中的瞬时状态）时暂停列表重绘，
  用户点掉选区后的下一次轮询再补上最新数据 ——
  否则 1.2s / 2s 的整页重绘会清掉手动选择；
- 复制按钮容器不拦截文字选择，只有按钮本身可点击；
- 每轮 round / phase 明细（模型输出、reasoning、工具调用与结果）已落盘；
  round 不保存重复 summary，任务详情页只渲染 segments；完整 system prompt /
  原始 HTTP response 仍未保存；
- Front 收到 `artifacts` 时优先返回任务 `workdir` 的绝对路径；
  仅旧任务没有 `workdir` 时回退导出到 `runs/exports/<task_id>/`；
- 工具用法通过 `tool_help` 自查，文档源在
  `resources/public/tools/<tool>.md`，不在 prompt 里重复维护；
- 旧 Team 模式已移除；历史 `mode=TEAM` 任务只作为只读记录展示，不能继续/返工；
- 常规设置中的最大并行任务数在进程内生效；Front Agent / Front 模式 / Pi 工作模式 / 轮次 / Agent 启停 / 引擎写入 `runs/ui/ui_settings.json`；
- 系统设置写入 `config/llm.yaml` 与 `.env`，需要重启 UI 进程；UI 显示“重启后生效”；
- Worker Roles 写入 `config/worker_roles.yaml`，下一个任务生效；删除使用归档；
- Prompt 日志默认关闭；开启后写入 `runs/ui/prompts/prompts-YYYY-MM-DD.jsonl`，
  记录每次模型输入的 system / messages，不记录 API key。

---

## 6. 持续改造原则

新增机制时：

1. 先判断它属于 Life / Work / Memory / Interaction 哪一层；
2. 优先复用已有服务与数据契约；
3. 不因为换 UI / 换入口而复制一套 Task 或 Work runtime；
4. 把新机制写进对应架构文档与守卫测试。

> **UI 是入口，不是新的执行框架。**

### 工作目录 chip

任务输入区只保留一个工作目录 chip：

```text
[▰ project-demo ▾] [提交]
```

- 只显示路径最后一级目录；未选择时显示「默认目录」（`<项目根>/workspace/`）；
- 悬停显示完整路径；
- 点击打开菜单：更换工作目录… / 恢复默认目录；
- Agent 直接在所选目录（或默认 `workspace/`）中工作；
- 不再有 Task Workspace / Project 切换、输出仓库、提交模式或快照。
