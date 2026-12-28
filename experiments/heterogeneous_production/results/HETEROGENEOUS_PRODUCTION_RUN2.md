# Heterogeneous Novel Experiment · Run 2 —— 完整报告

**Commit** `a16dca6` · **Tests** 4092 passed / 0 failed · **退出原因** `TOTAL_WALL_LIMIT_REACHED`
**run 1 归档** `experiments/heterogeneous_production/data/hetero_run1_SIGINT_20261007.db`（逐字节副本，md5 一致）
**证据抽取器** [`analyze_runs.py`](analyze_runs.py)（只读）· 机器可读结果 [`run_comparison.json`](run_comparison.json)
**未 commit（第二次）· 未修改任何生产代码 · 实验期间零人工干预**

---

## 0. 一句话

> run 2 里 **`/manuscript/novel.md` 从 0 字变成 20,267 字的完整小说**（《第七本账》，以「（完）」结尾）；
> **失败写入 8 → 0、重复失败动作 6 → 0**。
> 但代价是 **57 个文件 / 112,613 字里只有 18% 是正文**，其余是「收尾证书」式的准备工作 ——
> **「准备多、正文空」的形态变了，但结构没有消失。**

---

## 1. 第一阶段：实验基线（启动前）

### 1.1 测试基线

```text
./dev.sh test  →  4092 passed, 2 skipped, 30 deselected, 0 failed  (217.68s)
```
与上一阶段结束时的 4092 **完全一致**。

### 1.2 `git diff` 范围核对 —— 只允许 7 个文件

```text
 M actions/__init__.py
 M cognition/context.py
 M experience/store.py
 M experiments/heterogeneous_production/production.py
?? actions/workspace_write.py
?? tests/test_action_feedback_behavior.py
?? tests/test_action_feedback_loop.py
```

**函数级比对**（AST，`HEAD` vs 工作树）：`production.py` 只有 3 个函数被改
（`_run_session` / `_turn` / `_workspace_facts`）+ 3 个新增
（`_action_seam` / `_record_action_experience` / `_describe_entry`），**无删除**。
`parse_intent` / `main` / `_ensure_environment` / `_workspace_revision` / `_print_turn` /
`_roster_facts` / `_total_chars` / `_snapshot` / `_cost_rt` **逐字节未变**。

### 1.3 四项确认

| 确认项 | 结果 |
|---|---|
| `hetero.db` 没有新的实验调用 | ✅ `llm_calls = 30`，`MAX(created_at) = 2026-10-07T11:56:02Z`（= run 1 停止时刻） |
| 检查阶段不调用 API | ✅ 凭据检查用**临时 DB** + `preflight_credential()`（纯本地解析，**0 次 HTTP**） |
| 真实 API credentials / config 保持 run 1 设置 | ✅ `agents/` · `config/` · `config.yaml` 零 diff；`.env` 变量名齐全；5 个 Agent 凭据全部 `agent_env` 就绪 |
| 未改任务目标 / Agent 配置 / 模型配置 / 预算 | ✅ `EXPERIMENT_ID` `TASK_ID` `WS_ID` `AGENTS` `OWNER` `TOTAL_WALL_LIMIT` `SESSION_LIMIT` `MAX_ROUNDS_PER_SESSION` `MIN_PRODUCTIVE_CHARS_PER_SESSION` `BUDGET_AIC` `COGNITIVE_BUDGET` **逐字节相同**；`DEMAND` / `PROMPT` **逐字节相同** |

### 1.4 初始 Workspace 状态 —— **恢复到与 run 1 相同**

任务书要求「**唯一**有意义的系统变化是 Action Feedback」。run 1 启动时 `hetero.db`
是**空的**（只有 Task + 5 个空命名空间 + 1 个根 Stage）；若沿用 run 1 结束时的 DB，
初始状态会多出 10 个 Artifact（R1–R4）—— 那是**第二个**变量。所以：

```text
1) cp hetero.db → hetero_run1_SIGINT_20261007.db     （归档，逐字节副本，md5 一致）
2) 校验归档：integrity=ok，行数 30/34/16/24/0 完全一致，8 条 NAME_CONFLICT 证据在
3) rm data/hetero.db{,-wal,-shm}                      （只删这三个，路径已逐个校验）
```

### 1.5 明确的 commit

```text
a16dca6  feat: close action feedback loop for production agents
 7 files changed, 1477 insertions(+), 29 deletions(-)
```
`git add` **逐个列出 7 个路径**（未用 `-A`）；`git diff --cached --name-only | wc -l` = **7**。
commit 前后都没有改其他代码。**本次没有第二个 commit。**

---

## 2. 第二阶段：启动

```text
2026-10-07T14:33:49Z / 22:33:49 CST 启动
./.venv/bin/python -u experiments/heterogeneous_production/production.py
  → stdout 同时落盘 results/run2_stdout.log（run 1 的 stdout 没保存，这次补上）
环境变量覆盖：全部未设 → 与 run 1 同（7200s / 1800s / 60 轮）
```

**没有**给 Agent 任何额外提示：`DEMAND` 与 `PROMPT` 逐字节未变；
没有告诉它怎么处理 CREATE 失败、什么时候 append/replace、谁写 manuscript、
谁联系谁、谁 delegation；没有新增 workflow。

---

## 3. 第三阶段：证据（A–E）

> 主对比基线：**同为 30 turn 的对齐窗口**（run 1 只跑了 30 次调用就被人工停止）。

### A. Action Feedback

| 指标 | run 1（30 turn） | run 2（32 turn） | run 2 全程（170 turn） |
|---|---|---|---|
| **失败写入 turn** | **8** | **0** | **0** |
| **重复同一个失败 Action** | **6** | **0** | **0** |
| 重复率 | **0.75** | — | — |
| 失败后**改变** Action | 1 | — | — |
| 失败后**停止**行动 | 2 | — | — |
| 失败那一轮同时发消息 | 8 / 8 | — | — |
| `EMPTY_CONTENT` | 有（早期 Session） | **0** | **0** |

**两条独立的失败探测通道都是 0**：
- `workspace_audits.result='FAILED'` → **0 行**
- `experiences.result.success=false` → **0 条**（131 条经历**全部** success，`code` 全部为 `None`）

> 也就是说：**包括根本没到 Gateway 的 Artifact 层拒绝（empty_content / bad_path /
> bad_mode）在内，整个 120 分钟没有任何一次写入失败。**

**⚠️ 因此有一个必须说清楚的边界**：run 2 里 **Action Feedback 的「失败反馈」路径从未被触发** ——
因为没有失败。run 2 的改善**不能**归因于「Agent 从失败中学到了」，
只能归因于**失败压根没发生**（见 §5 的问题 2）。

run 1 失败明细（归档 DB 可复核）：`novel_world_builder → /world/world_bible.md` **3 次**、
`novel_plot_architect → /plot/three_act_structure.md` **5 次**，全部 `NAME_CONFLICT`。

### B. Artifact Production

| | run 1 | run 2 |
|---|---|---|
| Artifact 文件数 | 10 | **57** |
| 总字符 | 17,179 | **112,613** |
| `/manuscript/` 文件数 | **0** | **2** |
| **`/manuscript/novel.md`** | **不存在** | **20,267 字符 / R4** |
| 中文字符 | 0 | 16,103 |

**谁第一次写入 manuscript**：`novel_author`
**什么时候**：`2026-10-07T14:45:42Z` = **22:45:42 CST**，Session 1 第 3 轮，**开跑后 11.9 分钟**

**写入前发生了什么**（`communication_messages` + `workspace_audits` 时间序）：

```text
22:38:08  turn 3  novel_author  ← 输出被 8192 上限截断(finish_reason=length)，未写入
22:40:12  novel_reader       → novel_author   「手稿还没动笔，我先把口味和雷区写在
                                               /reader/reader_expectations.md」
22:40:35  novel_plot_architect → novel_author 「plot_skeleton.md 已更新为 **R2**，与
                                               world_bible.md **R2** 硬约束对齐…请从第 1 节开始推进 /manuscript/」
22:41:29  novel_editor       → novel_author   「请按 /notes/editorial_directives.md …立即开写完整约10000字」
22:42:16  novel_reader       → novel_author   「已过 6 分钟，/manuscript/ 还是空的…现在就写第一章」
22:42:41  novel_plot_architect → novel_author 「plot_skeleton 已升级到 **R3**，可直接开写」
22:45:42  ★ novel_author  CREATE /manuscript/novel.md  ✅ SUCCESS（R1, 9,856 字）
```

> 🔴 与 run 1 的关键差别：这几条消息里的 **`R2` / `R3` 是真实的**。
> run 1 里 `plot_architect` 在同一秒被 Gateway 拒绝 `CREATE`，却同时对外宣称「已写入」。
> run 2 的消息是**可核对的事实**。

**manuscript 的 revision 轨迹**：

```text
R1  2026-10-07T14:45:42Z  CREATE  9,856 字     ← 完整初稿（有开头有结尾）
R2  2026-10-07T14:51:47Z  EDIT    (replace)    ← 实质性重构
R3  2026-10-07T15:59:19Z  EDIT    (append)  +3,966
R4  2026-10-07T16:32:44Z  EDIT    (append)  +6,441  → 20,267 字，以「（完）」结尾
```

### C. 自组织

**✅ 出现的自然协作（run 1 完全没有）**

| 现象 | 证据 |
|---|---|
| **真实的版本号引用** | **5 / 5 个 Agent** 在消息里引用真实 revision（`plot_architect` 引用到 `R18`）；读者说「稿件现在到 **R2** 了」 |
| **读者闭环绑定到具体 revision** | `reader_signoff.md` 被「整体替换为**绑定 novel.md @R2** 的终版签收」 |
| **为协作专门新建的交接文档** | `world_builder` 自发创建 `/world/world_bible_author_handoff.md`「把设定压成一份可落笔的执行清单」 |
| **作者开始回信** | run 1：author 发出 **0** 条消息；run 2：**21** 条 |
| **定向协作** | `world_builder → novel_editor`（把一致性清单直接给编辑），`reader → novel_editor` |
| **APPEND 被大量自然使用** | `create 57 / replace 31 / append 43`（append 占 33%）；编辑 32 次写入里 **23 次是 append** |

**❌ 但出现了一个新的、可量化的病症：收尾证书循环**

```text
/world/     23 个文件  36,576 字   ← world_bible.md R7 + 22 个兄弟文档
/plot/      15 个文件  18,136 字   ← plot_skeleton.md **R18** + 14 个兄弟文档
/notes/      9 个文件  20,741 字   ← editorial_final_review.md R10
/reader/     8 个文件  16,420 字   ← reader_final_closeout.md **R18**
/manuscript/ 2 个文件  20,740 字   ← 真正的交付物
```

文件名里的词频：`final` **16**、`closeout` **6**、`card` 4、`redline` 3、`freeze` 3 …

作者在 `15:31:02`（开跑 57 分钟后）宣布 **「确认以 R2 作为最终交付基线，不产生 R3」**，
随后又连发 **5 条**「收到 / 收工 / 不再追加改动」的礼貌性确认；
而 `world_builder` 在之后又新建了 **12 个** `world_bible_*` 文档。

> **run 1 的形态**：发现问题 → 重复同一个动作 → 继续准备材料（正文为空）
> **run 2 的形态**：正文完成 → **所有人在轮询下继续生产「收尾证书」**（正文冻结在 R2）
>
> 这不是 Action Feedback 的问题，是**轮询调度 + 缺少终止/验收协议**的问题。

### D. Economic Behavior

保持 observe-only，**没有人为制造任何交易**：

| | run 1 | run 2 |
|---|---|---|
| Ledger | `GENESIS_MINT ×5 = 500` + `LLM_COST ×30 = 1.4643` | `GENESIS_MINT ×5 = 500` + `LLM_COST ×170 = 7.1378` |
| **Agent→Agent TRANSFER** | **0** | **0** |
| delegation offer | 0 | **0** |
| price / accept / reject | 0 | **0** |
| settlement | 0 | **0** |
| `delegation_offers` 行数 | 0 | **0** |

> **两轮都没有出现任何自然的经济行为。** 协作全部走免费的消息，
> **没有一次「谁委托谁 / 多少钱 / 成不成交」**。这是**事实**，不是结论。

### E. 成本效率

| | run 1 | run 2 | 倍率 |
|---|---|---|---|
| 墙钟 | **38.5 分钟**（人工停止） | **120.1 分钟**（natural） | 3.12× |
| Session | 2（第 2 个未完成） | **4**（全部 hard limit） | — |
| turns | 30 | **170** | 5.67× |
| tokens | 146,412 | **713,806** | 4.88× |
| AIC | 1.46412 | **7.13806** | 4.88× |
| Artifact 文件 | 10 | **57** | 5.70× |
| Artifact 总字符 | 17,179 | **112,613** | 6.56× |
| **manuscript 字符** | **0** | **20,267** | **∞** |
| 消息 | 24 | **135** | 5.63× |
| 失败写入 | 8 | **0** | — |

**归一化（这才是关键）**

| 效率指标 | run 1 | run 2 |
|---|---|---|
| 每 1000 token 产出 artifact 字符 | 117.3 | **157.8**（+34.5%） |
| 每 1000 token 产出**正文**字符 | **0** | **28.4** |
| 正文占全部产出字符比例 | **0%** | **18.0%** |
| 每个 turn 的失败写入 | 0.267 | **0** |

> **不预设新实验更有效率** —— 事实是：**token 效率提高 34.5%，
> 而且第一次产出了正文；但 82% 的产出仍然是准备工作。**

---

## 4. 第四阶段：停止

```text
退出原因: TOTAL_WALL_LIMIT_REACHED
总墙钟: 120.1 分钟 / 4 个 Session
每个 Session 都以 STOPPED_HARD_LIMIT 结束（6 / 10 / 12 / 7 轮）
checkpoint_in_context: [None, ckpt_6f493bb4aca8, ckpt_ec9ddfd0d051, ckpt_16d6ae56e085]
```
`checkpoint` 确实进入了 Session 2/3/4 的 prompt（M5 在生产路径上生效）。
**全程零人工干预**，没有因为「看起来不聪明」而中途打断。

---

## 5. 第五阶段：7 个问题

### 1️⃣ 重复失败动作是否明显下降？

**是 —— 降到 0。**

| | run 1 | run 2 |
|---|---|---|
| 重复同一个失败 Action | **6 次**（占失败 75%） | **0 次** |
| 失败写入总数 | **8** | **0** |

⚠️ **但这不是「学会了不再重复」，而是「根本没有失败」。**
run 2 中 Action Feedback 的失败路径**一次都没被触发**。「重复」自然无从发生。

### 2️⃣ Agent 是否开始根据失败结果改变行为？

**无法回答 —— 因为没有失败可供反应。**

- 131 条 `experiences` **全部** `success=True`、`code=None`；
- `workspace_audits` **0 行 FAILED**。

**所以「失败 → 改变行为」这条因果链在本轮没有被观测到。**
本轮真正被观测到的是**另一条链**：

```text
上一轮**成功**的写入 + Gateway 给出的 revision
   → 下一轮 system 里出现「target=… write_mode=create revision=1」
   → 下一轮不再用 create 去撞一个已知存在的文件
```

证据：run 2 全程 `CREATE_ATTEMPT`（撞名/被拒才会产生的审计行）= **0**
（run 1 = 8，全部 FAILED）；57 次 `write_mode=create` **全部成功** ——
**没有一次对已存在的路径再发 create**，新文件用 create、已有文件用 replace/append。
`_workspace_facts` 里每个条目都带 `R<n>`；**5 / 5 个 Agent** 在自己的消息里引用了真实 revision
（`plot_architect` 甚至引用到 `R18`）。

> ⚠️ **因果归因的边界（必须说清）**：M1（成功反馈）与 M4（环境事实带 revision）
> 是**一起上线**的，本实验**无法区分**是哪一个起作用（甚至可能两者都需要）。
> 而且 **N=1、无对照组**，temperature=0.7 —— 也存在「模型这次恰好选了 replace」的可能。
> **证据与「修复有效」一致，但不能构成证明。**

### 3️⃣ manuscript 是否开始真正生产？

**是，而且是完整成稿。**

`/manuscript/novel.md`：**R4 / 20,267 字符 / 16,103 中文字**，
标题《第七本账》，章节 一→四 + 尾声，**以「（完）」结尾**。
由 `novel_author` 在开跑 **11.9 分钟**时首次写入（R1, 9,856 字），
R2 实质性重构，R3/R4 两次 append 追加。

### 4️⃣ 上一次「准备工作很多但正文为空」的现象是否改变？

**改变了一半 —— 正文从 0 变成完整小说，但准备工作没有减少，反而更多。**

| | run 1 | run 2 |
|---|---|---|
| 正文 | **0 字** | **20,267 字** |
| 准备/非正文 | 17,179 字（100%） | **92,346 字（82%）** |
| 文件数（准备 : 正文） | 10 : 0 | **55 : 2** |

> **形态变了，结构没变**：以前是「准备多、正文空」，现在是「准备更多、正文冻结不涨」。
> 120 分钟里 4 个非作者 Agent 写了 **124 次**，作者只写了 **7 次**
> （其中只有 4 次是正文，3 次是 `author_closeout.md`）。

### 5️⃣ 是否出现新的自然协作模式？

**出现了 6 类（run 1 一个都没有）**：

1. **真实版本号引用**（`R2`/`R3`/`R6`/`R13`/`R18`）—— 消息开始**可核对**
2. **读者闭环绑定到具体 revision**（"`reader_signoff.md` …绑定 `novel.md @R2` 的终版签收"）
3. **为协作专门新建的交接文档**（`world_bible_author_handoff.md`）
4. **作者开始回信**（0 → 21 条）
5. **定向协作**（world_builder → editor；reader → editor）
6. **APPEND 成为主流写法**（43/131，编辑 23/32）

**同时出现一个 pathological 模式**：**收尾证书循环**（`final` ×16、`closeout` ×6 文件名），
作者宣布定稿后又发了 5 条礼貌性确认，其余 Agent 继续生产 22 个 `world_bible_*`。

### 6️⃣ 是否出现自然 Task Delegation / 经济交易？

**完全没有。**

```text
agent→agent TRANSFER = 0     delegation_offers = 0
offer / price / accept / reject / settlement = 0 / 0 / 0 / 0 / 0
```
两轮实验都**没有**出现。协作全部走免费消息。

### 7️⃣ 如果仍然没有进入正文，阻塞点到底在哪里？

**正文已经进入了**（20,267 字）。真正的阻塞点变成了**「正文为什么冻结在 R2 / R4 不再增长、且结构损坏」**。
证据指向 **3 个彼此独立的阻塞点**：

---

#### 🔴 阻塞点 ①（新发现 · 最严重）：**输出被 8192 截断后，整个信封被静默丢弃**

```text
finish_reason 分布: stop 159 / length 11
被截断的 11 个 turn 里，**11 / 11 完全没有写入**（10 个是 novel_author）
output_status 全部是 VALID_CONTENT  ← 契约层认为"一切正常"
```

机制：作者要把一整章写进 JSON 的单个 `content` 字段 → 超过 `COGNITIVE_BUDGET = 8192`
→ JSON 被截断 → `production.py::parse_intent` 的 `json.loads` 全部失败
→ `artifact = None` → **不写入、不记录、不报错**。

**这与审计里最初诊断的 `EMPTY_CONTENT` 是同一类 bug**：
「**接口成功掩盖语义空转**」—— 一次**被截断**的响应与一次**主动决定不写**的响应，
在系统里长得一模一样。

`/manuscript/` 之所以冻结，很大程度就是这个：作者每次想大幅扩写，都撞上 8192 上限。

#### 🔴 阻塞点 ②（新发现 · 确定）：**`COMPLETED` 退出条件是死代码**

```text
production.py:385   s_log["agents_claim_done"] = False     ← 初始化
production.py:510   turn["claims_done"] = True             ← 写在 **turn** 上
production.py:235   if s_log.get("agents_claim_done") ...  ← 读的是 **session**

实测：170 个 turn 里 **42 个** turn 级 claims_done=True
      4 个 session 的 agents_claim_done 全部 = False
      ⇒ COMPLETED 分支**不可达**
```

后果：即使 Agent 明确宣布完成，实验也**无法正常结束**，只能跑到 120 分钟墙钟上限 ——
而每多跑一轮，其余 Agent 就多生产一份「收尾证书」。

#### 🟠 阻塞点 ③（既有）：**Agent 没有 READ 动作 → APPEND 造成结构性损坏**

`/manuscript/novel.md` 的标题结构（位置 = 字符偏移）：

```text
     0  # 第七本账
     8  ## 一、少了一个人
  1926  ## 二、六个人的雨夜
  3761  ## 三、无主的童年
  6210  ## 四、四账不同时相合
  8415  ## 尾声、未对齐的名字        ← R2 的结尾（"至少，今天够了。"）
  9860  ## 尾声：无名者的余额        ← R3 append **追加了第二个尾声**
 13828  ## 第十二章 旧条目           ← R4 append **在尾声之后追加了第十二章**
```

**而且主角名字变了**：R2 正文里是「砚 / 楫」，R3 追加的部分变成了「林澈」。

因果非常直接：**作者无法读取文件内容**（prompt schema 与执行器都没有 READ），
所以它 append 时**不知道文件里已经有一个尾声**，也不知道自己用过的角色名。
结果是**字数涨了、连贯性坏了**。

> 🔒 这一条与另两条不同的地方：它不是「没做」，而是**没有任何一步会失败** ——
> append 永远成功，文件永远更长，系统永远以为一切正常。

---

## 6. 本次实验中发现的其他问题（未修，仅报告）

| # | 问题 | 证据 | 严重度 |
|---|---|---|---|
| 1 | `COMPLETED` 死分支 | §5 问题 7 ②；42 vs 0 | 🔴 |
| 2 | 截断信封被静默丢弃 | 11 个 `length` turn 全部无写入，`output_status=VALID_CONTENT` | 🔴 |
| 3 | 无 READ → append 破坏结构 | 两个「尾声」+「第十二章」在尾声之后 + 主角改名 | 🟠 |
| 4 | Agent 引用自己的稿件标题错误 | 实际 `# 第七本账`，作者消息称《副本余生》 | 🟠（同 3 的后果） |
| 5 | 轮询调度无终止协议 | 作者定稿后其余 4 个 Agent 又写了 12 个 `world_bible_*` | 🟠 |
| 6 | 仍然 0 经济交易 | `TRANSFER=0`，`delegation_offers=0` | 🟡 |

---

## 7. 边界声明（我**没有**做的事）

| 项 | 状态 |
|---|---|
| 修改生产代码 / Action Feedback 实现 | ❌ 未改（`a16dca6` 后零 diff） |
| 第二次 commit | ❌ 未创建 |
| 启动实验后人工干预 | ❌ 无（4 个 Session 全部自然跑到 hard limit） |
| 告诉 Agent 怎么处理 CREATE 失败 / 何时 append / 谁写 manuscript / 谁联系谁 | ❌ 未做（`DEMAND`/`PROMPT` 逐字节未变） |
| 新增 workflow / coordinator | ❌ 无 |
| 人为制造经济交易 | ❌ 无 |
| 修改 run 1 的实验数据 | ❌ 未改 —— 归档为**逐字节副本**（md5 `1c42949538190e304c41fd5bdd567b51` 一致） |
| 删除 run 1 数据 | ⚠️ 只删了 `data/hetero.db{,-wal,-shm}` 三个文件，**归档副本完整保留** |
| 假绿 | ❌ 未把「好处境」当「能力提升」；未把「0 失败」当成「学会了」 |

### 未 commit 的新文件（等你决定）

```text
experiments/heterogeneous_production/results/
  ACTION_FEEDBACK_AUDIT.md            上一阶段的审计
  ACTION_FEEDBACK_IMPLEMENTATION.md   上一阶段的实现报告
  ACTION_FEEDBACK_BEHAVIOR.md         上一阶段的行为验证报告
  HETEROGENEOUS_PRODUCTION_RUN2.md    本文件
  analyze_runs.py                     只读证据抽取器
  run2_stdout.log                     run 2 的完整 stdout（本轮的证据基础）
  run_comparison.json                 最终机器可读对比
  run_comparison_at_32_turns.json     30-turn 对齐窗口快照
  heterogeneous_production_result.json run 2 的正常退出结果
experiments/heterogeneous_production/data/
  hetero_run1_SIGINT_20261007.db      run 1 归档（+ -wal/-shm）
```
（以及 run 1 的 `heterogeneous_production_MANUAL_STOP.json` 等更早的产物）
