# ADR-0076：Task 级受控依赖安装与资料下载（默认 ask）

- **状态**：Accepted（Phase 1 已实现）
- **Supersedes**：无
- **相关**：`docs/architecture/DEPENDENCIES.md` ·
  `TOOL_RUNTIME_V1_DESIGN.md` · `AGENT_SANDBOX_ISOLATION.md`

## Context

Agent 在真实工作目录中完成任务时经常需要安装依赖或下载公开资料。
现状：

- Builtin `run_tool` 只执行公共工具库，明确禁止下载/安装；
- Pi 的 `bash` 以当前系统用户运行，技术上可直接 `pip/npm/curl`，但无法审批、
  无法追踪，且会污染宿主环境；
- 项目当前没有 OS 级沙箱，直接开放全局安装会进一步扩大权限与供应链风险。

## Decision

1. **默认 `ask`**：Agent 只能发起结构化请求，人类批准后才执行；
2. **Task 级环境**：依赖安装到 `tasks/<task_id>/.aieos/env/`，不修改公共 `.venv`、
   系统环境或全局 `node_modules`；
3. **Provider 化**：Phase 1 只实现 `pip` / `npm`；其他语言通过
   `environment_request` 记录需求、展示给人类，不自动安装；
4. **资料下载独立**：`asset_fetch` 仅允许公开 https，写入当前工作目录内，
   校验大小/路径/sha256 并记录来源；不赋予可执行权限；
5. **审批复用现有提问闭环**：`ask` 时写入 `question.json`，Builtin 暂停为
   `WAITING_HUMAN`，人类回答 `批准` / `拒绝` 后 Controller 执行审批并恢复；
6. **Pi 第一阶段软约束**：prompt 要求通过 `QUESTION.json` 请求人类，不允许直接
   下载/安装；真正强制留给后续沙箱阶段；
7. **配置可覆盖**：`dependencies` 配置可选，缺省为 `mode=ask`、pip/npm 启用、
   npm 默认 `--ignore-scripts`、禁止系统包/全局安装/远程代码来源。

## Consequences

**正面**：

- 解决真实任务依赖缺失与资料下载需求；
- 不污染宿主公共工具库与全局环境；
- 审批、审计、可追溯；扩展其他语言只需新增 Provider，不改核心流程；
- 非代码资料走独立 `asset_fetch`，不与依赖安装混用。

**代价 / 边界**：

- 当前不是 OS 级沙箱：安装脚本与运行代码仍以当前用户权限运行；
- Pi 的 `bash` 仍可能绕过软约束，需后续沙箱强制；
- pip `--target` / npm 任务级 `node_modules` 的能力有限（入口脚本、部分
  ESM 解析等后续完善）；
- 未启用语言 Provider 时只能由人类处理环境需求。

## 备选方案

- **直接开放全局 pip/npm/brew**：拒绝，污染宿主且无法审计/回滚；
- **仅做 prompt 约束**：拒绝，Builtin 无法实际完成依赖安装；
- **先做完整 OS 沙箱再开放**：稳妥但阻塞当前功能；因此先交付 `ask` +
  任务级环境，沙箱完成后再考虑 `allow` 与系统依赖。
