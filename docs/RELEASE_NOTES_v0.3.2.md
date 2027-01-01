# v0.3.2 更新说明

> **版本：`v0.3.2`**
> **日期：2027-01-01**
> **协议版本：`1`（未变更）**

---

## 1. 推荐入口：macOS 桌面客户端

从 v0.3.2 起，**macOS 桌面客户端（`desktop/`）是 AIEOS 的最佳入口**：

```bash
cd desktop
npm install
npm run dev
```

- 原生 Electron 窗口，不使用浏览器地址栏；
- 自动托管 / 复用本地 Python 引擎：已有 `./aieos` 引擎时直接连接，否则自动启动并在退出时优雅关闭；
- `/api/*` 通过 Electron 主进程代理到本地回环引擎，前端静态资源通过 `aieos://app/` 加载；
- SSE `/api/events` 状态事件流、原生通知、Dock badge、原生工作目录选择、菜单与托盘；
- 讨论区 / 生活日志独立应用窗口。

浏览器入口 `./aieos start`（`http://127.0.0.1:8000/`）仍然保留，定位为调试或没有 Node 环境时的备用入口。

> 当前桌面端仍以源码运行方式提供，尚未打包 `.app` / DMG、未签名公证、无自动更新。

---

## 2. 本版本主要变化

| 领域 | 变化 |
|---|---|
| 学习资产 | 每个 Agent 的私有 workspace 增加学习资产目录与 `index.md` 模板（`learning/`，ADR-0075）；任务初始注入索引，任务结束后由 Agent 自主反思更新（Pi / Builtin）；Front 每轮决策也可读取自己的学习资产 |
| 工作讨论统一能力 | 移除 Work 的自主 / 讨论模式区分，统一为一条执行链路；工作讨论变成始终可用的可选能力：Builtin 原生 `discussion_read / invite / post / wait / close`，Pi 始终支持讨论 outbox；讨论区懒创建（首次 invite / post），支持成员角色、等待回复、Pi / Builtin Owner 恢复 |
| Front 结构化提问窗口 | `clarify` 支持可选 `options`（最多 5 个）和 `allow_free_text`；Front pending question 持久化，复用现有提问弹窗；人类回答后 Front 带着原问答上下文继续；`reply` 中仍可直接向人类提问，不强制使用弹窗 |
| 任务摘要 | Front handoff 生成 `summary`（给人类看的任务卡片摘要，不替代 `task_text`）；写入 `Task.acceptance.summary` 与 `brief.summary`；任务卡片优先显示摘要，悬停显示完整描述；旧任务按 `brief.summary → goal → description 首行` 回退 |
| 角色资料库只读查看 | 设置 → Worker Roles 增加「查看资料库」：文档列表、Markdown 预览、站内搜索；仅 GET 接口，无写入入口 |
| Front / UI 控制修复 | Front 控制类请求不占 Worker 并行任务槽位，Worker 全忙时仍可停止 / 继续 / 取消；批量 handoff 子任务完成后正确释放 Worker 可用状态；Front 流式增加重试状态展示 |

### 2.1 学习资产（ADR-0075）

```text
agents/<agent_id>/workspace/
  README.md
  index.md
  knowledge/experiences/
  knowledge/heuristics/
  knowledge/principles/
  workflows/
  tools/scripts/
  tools/utilities/
  experiments/records/
  experiments/evaluations/
  history/
```

- 新建 Agent / 初始化 Workspace 时幂等创建目录与模板，不覆盖已有文件；
- 不新增数据库表、不新增权限、不做 schema 校验或写入拦截；
- 学习资产不是 Task 状态权威，不替代私有记忆 / Self Model。

### 2.2 工作讨论

- `work_mode` 仅保留为历史配置兼容，不再影响 Work 行为；旧设置仍可加载；
- 工作区主题不再在 Task 创建时预创建，而是在 Owner 首次 `discussion_invite` / `discussion_post` 时懒创建；
- 讨论成员角色（`discussion_members.role_ids_json`）与任务执行角色（`Task.acceptance.roles`）保持独立；
- `discussion_wait` 要求至少有一个其他活跃成员，停止 Tool Loop 但不完成 Task，有新回复时自动恢复。

### 2.3 Front 提问与摘要

- Front 提问不创建 Task、不修改 Task 状态、不消耗 Task 预算；
- Front 问题持久化在 `runs/ui/front_questions.json`，刷新页面或重启 UI 后仍可回答；
- `/api/answer` 既支持 Worker 的 `{"task_id": ...}`，也支持 Front 的 `{"question_id": ...}`；
- 同一 Front 问题不能重复回答；选择型问题未允许自由文本时必须选择选项；
- 旧任务没有摘要时任务卡片回退显示原 description 首行，不影响历史数据。

---

## 3. 已知边界：Agent 经济能力尚未闭环

> **当前版本 `v0.3.2` 的 Agent 经济能力仍未闭环。**

- **已有**：Wallet · Ledger · 余额推导 · LLM 成本入账 · Agent 间 `transfer` ·
  开放任务 Front 定价与预算托管 / 领取结算 / 取消 / 过期退款（ADR-0068）· 对账；
- **尚未实现**：通用 Task Payment / Escrow / Settlement；任务完成后自动向 Worker
  付款 / 结算；验收失败退款、争议处理、平台费与完整经济闭环；信誉 / 排名 /
  自动最优定价等长期经济机制也为 `FUTURE`；
- **边界**：`COMPLETE` 只结束任务生命周期，不移动钱；`Agreement ≠ Payment`。

---

## 4. 升级与兼容

- **协议版本保持 `1`**，无破坏性协议变更；
- **现有配置无需迁移**：`work_mode`、旧任务、旧讨论数据保持兼容；
- **本地配置不随版本强制覆盖**：`config/config.yaml`、`config/llm.yaml` 是否调整由使用者决定；
- 更新后建议重启 UI / 桌面客户端，使新的 Front prompt、提问弹窗和任务摘要渲染生效；
- 历史任务、讨论区帖子、私有 workspace 文件不会被删除或覆盖。

---

## 5. 测试

全量测试（`./dev.sh test`）：

```text
6163 passed, 2 skipped, 30 deselected
```

本机另有 11 项既有配置 / 模型 profile / 未跟踪产物基线失败，均为既有环境问题，不是本版本新增回归。

新增 / 重点覆盖：

- `tests/test_agent_learning.py`：学习资产目录脚手架、创建 Agent、索引注入、任务后反思写入；
- `tests/test_builtin_discussion.py`：Builtin 原生工作讨论、懒创建、角色、等待回复、Owner 恢复；
- `tests/test_front_question_summary.py`：Front `clarify` 选项 / 自由文本、pending question、回答后恢复、handoff 摘要与任务卡片；
- `tests/test_aieos_ui.py`：角色资料库只读 API / UI、Front 提问弹窗与任务摘要静态校验；
- `tests/test_front_batch_dispatch.py`：Front 控制不占槽位、批量子任务释放 Worker；
- `tests/test_discussion_mode.py` / `tests/test_front_agent.py` 等既有测试同步更新。
