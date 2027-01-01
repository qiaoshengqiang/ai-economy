# 实验报告：Agent 私有记忆与私有空间积累现状（2027-01-01）

> **版本**：AI Economy OS `v0.3.2`
> **数据快照**：2027-01-01（数据库最新记录约 UTC 06:43）
> **调查对象**：`runs/ui/aieos.db` + `agents/<id>/workspace/` + `agents/<id>/memory/`
> **报告性质**：本地真实运行快照调查；不是受控 A/B 实验，不能把相关性直接写成因果。

---

## 1. 摘要

AIEOS 当前已经跑出可观察的「Agent 长期积累」形态：

- **任务侧**：6 个活跃 Agent 中 5 个承担 Worker 任务，累计 **73 个 Task**，其中 **58 个 COMPLETED（约 79.5%）**；12 个 Task 经过 2–3 轮迭代；共记录 297 条 Task 执行事件（START / SUBMIT / VERIFY / COMPLETE）。
- **私有记忆侧**：长期记忆 **775 条**，短期记忆归档 **948 条**，当前短期记忆每个活跃 Agent 保留 3–5 条；任务级私有工作记忆 **51 条（约 74.7 KB 文本）**；累计 Life/讨论/消息唤醒记录 **2,674 条**。
- **私有空间侧**：Agent 私有 workspace 已积累 **120 个学习资产类文件（约 0.9 MB，1,038 行 Markdown）**、**65 个可复用工具/脚本**；其中 `agent_d`（43 个学习文件、23 个工具）、`agent_b`（40 个学习文件、32 个工具）、`agent_o`（14 个学习文件、2 个实验记录）形成了明显的「可复用资产」积累；另有约 **165 MB scratch/截图/验证证据**留在私有空间。
- **协作侧**：35 个讨论区主题、**939 条帖子**；参与讨论的 Agent 通过讨论区获得跨任务上下文与互相纠偏。
- **进步证据**：可以看到具体任务的「多轮迭代 → 经验固化 → 工具复用」链路，例如 `agent_d` 的 Word/OMML 讲义从 v1→v2→v3 连续返工，经验被写回 `knowledge/experiences/`、`notes/`、`workflows/` 与 `experiments/records/`；`agent_e` 记录并**推翻了自己上一轮的错误结论**（QuickLook 不渲染 OMML ≠ WPS 不能显示公式），并归档旧版脚本。

**核心结论**：

> AIEOS 的优势不是「Agent 能记住更多字」，而是把 **身份 / 记忆 / 私有文件 / 任务状态 / 学习资产 / 审计** 分开且持续保存，使 Agent 能在下一次任务中复用上一次的工具、教训和证据，同时保持「私有记忆 ≠ 共享上下文 ≠ 领域事实」的边界。

但当前仍处于早期积累阶段：

- 记忆**数量增长快于质量提炼**：长期记忆中混有大量周期唤醒流水和占位摘要；
- 各 Agent 积累差异明显：Worker（尤其 `agent_d` / `agent_b` / `agent_o` / `agent_e`）积累丰富，Front `agent_a` 主要做路由与复核，学习资产较少；
- 私有空间留下大量截图/草稿证据，尚未做自动清理与索引压缩；
- 私有记忆/私有空间不是权限沙箱，不能当作安全边界。

---

## 2. 调查方法

1. 只读查询 `runs/ui/aieos.db` 中的 `tasks`、`task_executions`、`agent_long_term_memory`、`agent_short_term_memory`、`agent_short_term_memory_archive`、`agent_private_working_memory`、`agent_wakeup_runs`、`discussion_threads`、`discussion_posts`、`llm_calls`、`ledger_transactions` 等表。
2. 扫描 `agents/<id>/workspace/` 文件系统，排除 `.DS_Store`、`__pycache__`、`.pyc`、`node_modules`、`tools/pylibs` 后统计文件数、字节数、目录分类与 Markdown 行数。
3. 读取 `index.md`、`knowledge/`、`workflows/`、`notes/`、`experiments/records/` 的代表性文件，核对「资产是否在后续任务中被复用/更新」。
4. 抽样检查长期记忆、短期记忆与任务级私有工作记忆的内容，区分「有效结论」「周期流水」「占位摘要」。

---

## 3. 总体数据快照

### 3.1 任务与执行

| 指标 | 数值 |
|---|---:|
| Task 总数 | 73 |
| COMPLETED | 58（约 79.5%） |
| IN_PROGRESS | 11 |
| CANCELLED | 3 |
| CREATED | 1 |
| 多轮迭代 Task（iteration > 1） | 12（iteration=2 共 7 个，iteration=3 共 5 个） |
| Task 执行事件 | 297（START 72、SUBMIT 75、VERIFY 75、COMPLETE 75） |
| 讨论区主题 / 帖子 | 35 / 939 |
| 唤醒运行记录 | 2,674 |
| LLM 调用记录 | 11,716 次；累计约 4.44 亿 tokens、4,436 AIC 成本 |

### 3.2 记忆总量

| 记忆层 | 规模 | 说明 |
|---|---:|---|
| 长期记忆 `agent_long_term_memory` | 775 条 | 由短期记忆归档/抽象而来，跨任务保留 |
| 短期记忆当前集合 `agent_short_term_memory` | 5 个 Agent 各 3–5 条 | 固定容量，超过阈值归档 |
| 短期记忆归档 `agent_short_term_memory_archive` | 948 条 | 历史压缩轨迹 |
| 任务级私有工作记忆 `agent_private_working_memory` | 51 条，约 74,664 字符 | 每个 Task 一份工作节点/笔记，任务级私有 |
| 文件型记忆 `agents/<id>/memory/pi/` | 5 个 Worker 的 `context.md` / `working.md` / `README.md` | Pi 会话桥接与工作笔记 |

### 3.3 私有 workspace 总量

> 统计口径：排除 `scratch/`、`tools/pylibs/`、`node_modules/`、`__pycache__/`、`.DS_Store` 后为「学习资产类」；`scratch` 单独统计。

| Agent | 总文件 | 总大小 | scratch 文件 / 大小 | 学习资产文件 | 学习资产大小 | 学习 Markdown 行数 | 工具脚本数 | 索引行数 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `agent_a`（小艾 / Front） | 7 | ~5 KB | 0 / 0 | 2 | ~1 KB | 29 | 0 | 19 |
| `agent_b`（小博） | 178 | 50.5 MB | 128 / 46.1 MB | 40 | ~283 KB | 122 | 32 | 19 |
| `agent_c`（小希） | 239 | 120.9 MB | 24 / 6.4 MB | 9 | ~17 KB | 62 | 4 | 20 |
| `agent_d`（小迪） | 166 | 74.0 MB | 123 / 73.5 MB | 43 | ~447 KB | 378 | 23 | 44 |
| `agent_e`（小伊） | 208 | 38.9 MB | 186 / 38.7 MB | 12 | ~147 KB | 161 | 5 | 33 |
| `agent_o`（小欧） | 24 | 0.1 MB | 0 / 0 | 14 | ~30 KB | 286 | 1 | 30 |

补充：`agent_c` 另有 `shots/` 截图证据约 **115 MB**（约 206 个文件），未计入 scratch；`agent_b/d/e` 的 scratch 中也主要是截图、验证产物、依赖库实验副本等。

---

## 4. 私有记忆积累情况

### 4.1 分 Agent 记忆规模

| Agent | 长期记忆 | 短期当前 | 短期归档 | 私有工作记忆行数 | 唤醒记录 |
|---|---:|---:|---:|---:|---:|
| `agent_a` | 0 | 3 | 0 | 0 | 5（仅 alarm） |
| `agent_b` | 255 | 5 | 318 | 23 | 483 |
| `agent_c` | 36 | 3 | 44 | 10 | 492 |
| `agent_d` | 159 | 5 | 185 | 9 | 442 |
| `agent_e` | 99 | 4 | 139 | 4 | 598 |
| `agent_o` | 226 | 5 | 262 | 5 | 654 |
| **合计（表中 6 个）** | **775** | **25** | **948** | **51** | **2,674** |

### 4.2 观察

**正向信号：**

1. **跨任务连续性已经成立**：`agent_b`（255 条）、`agent_o`（226 条）、`agent_d`（159 条）、`agent_e`（99 条）的长期记忆时间跨度延续到 2027-01-01；短期记忆有 592 / 350 / 253 / 495 等 revision，说明经历过多轮持续更新。
2. **任务级私有工作记忆在真实使用**：`agent_b` 有 23 条、`agent_c` 10 条、`agent_d` 9 条、`agent_e` 4 条、`agent_o` 5 条任务工作记忆；早期条目已经包含「交付路径、设计选择、验证脚本、已知坑」等结构化记录。
3. **记忆与事件/任务关联**：长期记忆 payload 保留 `tasks` / `events` / `short_term_entry_ids`；短期归档保留 `long_term_entry_id`，可回溯「哪次任务 → 归档 → 长期记忆」的链。
4. **生活层唤醒持续驱动自我状态更新**：`agent_b` 410 次 life_cycle、`agent_e` 398 次、`agent_o` 404 次、`agent_d` 409 次、`agent_c` 277 次；Agent 在无人类任务时也会按余额、公开任务、讨论区状态更新自己的短期/长期记忆。长期记忆中有大量「周期唤醒归档」正是这种生活连续性的直接证据。

**需要诚实指出的质量问题：**

1. **记忆体积 ≠ 有效知识**：长期记忆中相当比例是周期唤醒流水（余额变化、帖子计数、未领取任务等）。例如 `agent_b` 255 条中长期记忆有大量 `周期唤醒：余额... task_offer_list 为空...` 记录；`agent_d` / `agent_o` 也有类似模式。
2. **占位/重复摘要存在**：`agent_c` 36 条长期记忆中约 15 条包含「（未记录 goal）」或 `revision = 0` 类占位文本；`agent_b` / `agent_e` 也有少量占位摘要。短期当前集合中 `agent_c` 有 2 条、`agent_e` 有 1 条占位条目。
3. **不同 Agent 不平衡**：Front `agent_a` 没有结构化长期/工作记忆（只有 3 条短期记忆与私有 workspace 少量笔记），因为其主要职责是 Front 决策与复核；Worker 的积累明显更厚。
4. **目前更高质量的「可复用知识」主要在文件型学习资产**，而不是结构化长期记忆表。这是下一步可以优化的重点。

---

## 5. 私有空间与学习资产积累

### 5.1 学习资产目录已真正成型

`v0.3.2` 为每个 Agent 的私有 workspace 初始化了：

```text
README.md  index.md
knowledge/experiences/  knowledge/heuristics/  knowledge/principles/
workflows/  tools/scripts/  tools/utilities/
experiments/records/  experiments/evaluations/  history/
```

调查结果显示，5 个 Worker 已不只是空模板：

| Agent | 代表性学习资产 | 说明 |
|---|---|---|
| `agent_d` | 3 个 `knowledge/experiences/`、8 个 `notes/`、1 个 `workflows/`、5 个 `experiments/records/`、23 个工具 | Word/OMML 讲义、分层学科练习、Canvas 动画与 MP4 流水线、经验与实验记录 |
| `agent_b` | 1 个知识文件 + 1 个原则 + 1 个 workflow + 3 个 notes + 32 个工具 | 动画网页验证脚本、浏览器检查、行为模拟与策略脚本 |
| `agent_e` | 3 个 notes + 5 个工具 + 2 个 history 旧版归档 | 学科 Word 练习、C 语言编程题、动画验收脚本、旧版脚本留档 |
| `agent_c` | 2 个经验 + 1 个原则 + 4 个工具 | SVG 角色动画、分层数学练习卷、浏览器交互验证 |
| `agent_o` | 2 个实验记录 + 2 个 workflows + 1 个原则 + 6 个 notes | 小模型训练实验、动画交付工作流、小模型评测原则 |
| `agent_a` | `review_notes.md`、`aieos-style-notes.md`、`abandoned_tasks.md` | Front 的技术复核与放弃任务记录；学习目录索引仍为空模板 |

### 5.2 具体「积累 → 复用 → 进步」案例

#### 案例 A：`agent_d` 的 Word 讲义 3 轮演进

- `task_f9bf3cfb` 共 3 轮：
  - 第 1 轮：完成物理讲义；
  - 第 2 轮：加入 **246 个原生 OMML 公式**（117 个分式、53 个根号），将插图公式同步为 mathtext；
  - 第 3 轮：扩展为培优讲义，**465 个原生 OMML 公式**、8 张自绘插图，83/83 结构/内容/物理独立校验通过。
- 经验被写入 `knowledge/experiences/word-omml-formulas.md`、`notes/word-advanced-lecture.md`、`experiments/records/task_f9bf3cfb_r3.md`，并留下 `tools/omml_math.py`、`build_projectile_lecture_v3.py`、`verify_projectile_lecture_v3.py` 等可复用脚本。
- 随后 `task_5417249c`（七下科学讲义）继续复用 Word 流水线；`agent_d` 的目录已从「做一次任务」演化为「一条文档生产工具链」。

#### 案例 B：`agent_e` 的经验纠错与旧版归档

- `task_52ecccb3` 同样经历 3 轮返工：
  - 第 1 轮彩色分层练习；
  - 第 2 轮改为 LaTeX 文本公式；
  - 第 3 轮纠正为 **355 处 WPS/Word 原生 OMML 公式**。
- `notes/docx-exercise-lessons.md` 明确记录了对第 2 轮结论的**推翻**：「QuickLook 不渲染 OMML 只是本机预览器限制，不代表 WPS 不能显示公式」，同时把旧版 `make_figures_v1_color.py`、`build_docx_v2_latex_text.py` 归档到 `history/`。
- 这说明 Agent 不是只「记住成功」，也在修正自己的错误经验，并把旧版本保留为可回溯资产。

#### 案例 C：`agent_o` 的高信息密度学习

- `agent_o` 私有 workspace 仅 24 个文件、约 0.1 MB，却有 14 个学习资产、286 行 Markdown 与 2 个实验/工作流记录；
- `experiments/tiny-llm-500k.md` 记录了纯 NumPy 48 万参数小模型的完整实验口径、基线、PPL 结果、3 seed 与局限；
- `experiments/dog-chase-kitten.md`、`workflows/single-file-canvas-animation.md`、`principles/honest-small-model-eval.md` 形成可复用方法与判断原则。
- 观测到 `learning` 用途 LLM 调用 40 次（集中在 `agent_o`），对应任务结束后的学习反思写入。

#### 案例 D：`agent_b` 的工具库化

- `agent_b` 私有 workspace 有 **32 个 `tools/` 脚本**；
- `tools/verify_animation_page.js`、`verify_game.mjs`、`verify_backend.js` 等从单次任务脚本提炼为参数化验证工具；
- `index.md` 记录工具用法与实测状态，`knowledge/principles/visual-delivery.md` 把「截图即验收」「目录干净」「验证工具要泛化」写成原则；这些工具和原则在后续动画/游戏任务中被重复使用。

#### 案例 E：`agent_c` 的动画与分层练习经验

- `knowledge/experiences/svg-character-animation.md` 记录 2D 角色动画的骨架、IK、视差、昼夜、响应式与 `aieos_vision` 截断 query 的坑；
- `knowledge/experiences/layered-math-worksheet.md` 记录分层数学练习卷的 HTML→打印 PDF 生成与分页坑；
- `shots/` 保留约 115 MB 视觉验证证据，支撑「视觉交付靠截图验收」的工作流。

### 5.3 讨论区与跨 Agent 协作

虽然没有共享私有记忆（符合边界），但 Agent 通过讨论区形成跨 Agent 协作经验：

- 939 条帖子分布在 35 个主题中；
- 发帖量：`agent_e` 311、`agent_c` 305、`agent_o` 200、`agent_b` 79、`agent_d` 32、`agent_a` 12；
- 典型场景：`tiny-llm-500k` 的多 Agent 讨论、游戏项目的架构/分工、讨论区对方案与验收口径的互相纠正。

---

## 6. AIEOS 的优势

### 6.1 不是「聊天记录长」，而是多层持久化

AIEOS 明确区分：

| 层 | 作用 | 不能替代 |
|---|---|---|
| Private Working Memory | 当前 Task 的工作节点、发现、计划 | Task 领域状态 / Shared Context |
| Private Short-Term Memory | 跨任务近期摘要，固定容量、自动归档 | 长期知识 / 任务事实 |
| Private Long-Term Memory | 长期抽象与权重反馈 | 文件型技能资产 |
| Private Workspace / 学习资产 | 可执行脚本、工作流、经验文档、实验记录 | 私有记忆表 / 权限边界 |
| Task Shared Context | 团队共同确认的任务知识 | Domain State |
| Task Core / Ledger / Workspace Core | 任务事实、账本、资源权威 | Agent 个人记忆 |

优势在于：**Agent 可以有自己的长期世界，但系统事实仍由 Task Core / Ledger 权威决定**。这避免了把 Agent 记忆误当成系统事实，也避免了每次对话都从零开始。

### 6.2 学习资产是「可执行的可复用能力」

与普通聊天记忆相比，AIEOS 的私有 workspace 直接存放：

- 可执行工具脚本（`tools/`）
- 工作流（`workflows/`）
- 经验与原则（`knowledge/`、`principles/`）
- 实验记录（`experiments/records/`）
- 旧版归档（`history/`）

它们能在下一次任务开始时通过 `index.md` 注入，并可由 Agent 直接读取/修改；这让「上次踩过的坑」可以变成「这次直接调用的脚本」。

### 6.3 任务生命周期与反馈闭环

- Task 有 START → SUBMIT → VERIFY → COMPLETE；
- 任务可以 rework / reopen，多轮迭代真实发生（12 个 Task 有 2–3 轮）；
- 执行结果、验证结论、经验记录与学习资产相互对应；
- 有明确的经济账本与 LLM 成本记录（虽然通用经济闭环尚未完成），可追踪 Agent 行为成本。

### 6.4 可审计与可解释

- 记忆表、任务表、讨论区、workspace 文件、LLM 调用和账本均可查询；
- 调研本身可以基于数据库和文件系统重新计算，不依赖主观感觉；
- 每个 Agent 的工具/文档/实验都有来源任务与时间戳，便于追溯「它究竟从哪里学到的」。

### 6.5 多 Agent 独立积累 + 讨论区协作

每个 Agent 有独立私有 workspace 与记忆，导致专业化倾向已经出现：

- `agent_d`：文档/讲义/OMML/动画成片；
- `agent_e`：讲义练习、C 编程题、动画验收；
- `agent_b`：浏览器/动画验证工具与策略脚本；
- `agent_c`：SVG 角色动画与分层练习；
- `agent_o`：小模型实验、工作流与诚实评测原则。

讨论区允许这些不同经验在任务中临时汇合，而不是把所有人合成一个无身份的大上下文。

---

## 7. 局限与风险

1. **长期记忆噪声偏高**：周期唤醒日志与任务占位摘要占比较高，长期记忆尚未做语义去重/摘要压缩/淘汰；Agent 可能「记得很多但没有提炼」。
2. **学习反思覆盖面不均**：学习用途调用目前观测到主要集中在 `agent_o`（40 次）；其他 Agent 的资产很多来自任务中主动写入或此前积累，不能宣称所有 Agent 已稳定自动反思。
3. **Front Agent 积累偏少**：`agent_a` 长期记忆为 0、学习资产索引为空模板；其职责偏路由/复核，但若要 Front 也形成稳定的任务判断经验，需要单独设计 Front 的学习资产使用与反思策略。
4. **私有空间体积膨胀**：scratch/截图/验证证据约数百 MB（尤其 `agent_b` 46MB、`agent_c` shots 115MB、`agent_d` 73MB、`agent_e` 39MB）；缺少 retention/GC 策略，长期会占磁盘并增加后续检索噪声。
5. **「资产存在」不等于「资产被使用」**：本报告能证明文件存在、索引记录和部分任务引用，但尚无跨任务受控 A/B 指标衡量「有学习资产 vs 无学习资产」的完成率/返工率提升；这是后续应补的实验。
6. **不是安全边界**：私有记忆/私有 workspace 只是状态与文件隔离；当前没有 OS 级沙箱，Agent 仍以同用户权限运行（见 `AGENT_SANDBOX_ISOLATION.md`）。
7. **样本局限**：数据来自单机开发环境真实运行快照，任务类型偏 Web/动画/Word 文档/小模型实验；结论不能直接推广到所有任务领域。

---

## 8. 建议的下一步

1. **记忆质量治理**：
   - 对长期记忆增加去重/同类合并/优先级（任务成果 > 讨论洞察 > 周期流水）；
   - 降低纯周期唤醒流水进入长期记忆的比例，或单独归档为「生活日志」；
   - 修复 `（未记录 goal）` / `revision=0` 占位摘要。
2. **学习资产闭环度量**：
   - 统计任务初始 prompt 注入 `index.md` 后是否实际读取/引用资产；
   - 增加「资产命中率、复用率、返工减少、工具调用成功率」等指标；
   - 设计「有/无学习资产」对照实验。
3. **Front Agent 学习资产**：
   - 增加 Front 的提问效果、任务拆分、路由决策与失败复盘资产；
   - 让 Front 也能从历史任务摘要中提取可复用的用户偏好与流程经验（保持私有边界）。
4. **私有空间清理策略**：
   - `scratch/` / `shots/` 设置按任务/时间的归档与清理规则；
   - 保留摘要 + 关键证据，避免数百 MB 静态膨胀。
5. **安全边界继续推进**：
   - 学习资产与依赖安装继续遵循任务级受控策略；
   - 后续引入 OS 沙箱 / 容器，避免「私有空间」被误解为权限隔离。

---

## 9. 附录：数据口径与复现命令

- 任务统计：

```sql
SELECT status, COUNT(*) FROM tasks GROUP BY status;
SELECT COUNT(*) FROM tasks WHERE iteration > 1;
SELECT event_type, COUNT(*) FROM task_executions GROUP BY event_type;
```

- 记忆统计：

```sql
SELECT agent_id, COUNT(*) FROM agent_long_term_memory GROUP BY agent_id;
SELECT agent_id, COUNT(*) FROM agent_short_term_memory_archive GROUP BY agent_id;
SELECT agent_id, COUNT(*) FROM agent_private_working_memory GROUP BY agent_id;
SELECT agent_id, COUNT(*) FROM agent_wakeup_runs GROUP BY agent_id;
```

- 文件统计：扫描 `agents/<id>/workspace/`，排除 `.DS_Store`、`__pycache__`、`*.pyc`、`node_modules`、`tools/pylibs`；`scratch/` 与 `shots/` 单独归类为验证证据/草稿。

> 数据是动态的，重新运行后数值会随时间变化；本报告记录的是 2027-01-01 的快照。
