# ADR-0067：Builtin 原生 Tool Calling Runtime 与真实 Workdir

- **状态**：Accepted（**V1 已实现**）
- **时间**：2026-12-28
- **Supersedes**：ADR-0061
- **Superseded by**：无

## Context

内置 Work 引擎 `BuiltinWorkRuntime` 一直是「认知 → 决策 → 动作信封」：

1. 操作对象是逻辑 Workspace（`workspace_gateway`），而不是用户真实目录；
2. 每轮要求模型输出 JSON / Action 信封，由 dispatcher 分发；
3. 项目目录模式此前只允许 Pi Work，Builtin 不能直接修改真实项目。

这带来三个问题：

- 用户选择的真实项目目录，Builtin 无法直接工作；
- 文件、草稿、记忆、Tool Runtime 都要经过旧 Action 协议包装，模型容易产出
  坏信封，恢复逻辑复杂；
- Pi 已经使用真实 workdir + 原生工具（read/write/edit/bash），两条引擎
  的能力与体验持续分叉。

同时，Provider 层早已能解析 `LLMResponse.tool_calls`，但缺少原生协议闭环：
`tools` schema 下发、`role="tool"` + `tool_call_id` 回传、`content=null` +
`tool_calls` 响应，以及通用的连续 Tool Loop。

## Decision

新增 Builtin 原生执行链路，与 Pi 共用外围基础设施但不强行统一 Agent Loop：

```text
Initializer → Agent Tool Loop（原生 tool_calls） → Finalizer
```

具体决策：

1. **协议层**：`llm/base.py` 支持 `tool` role、保留 `assistant.tool_calls`、
   校验 `tool_call_id`；`llm/openai_compatible.py` 接受 `content=null` +
   `tool_calls`，并透传 `tools` / `tool_choice`。
2. **真实工作目录**：`work/work_environment.py` 提供薄文件访问层
   （read / write / edit / search / list / stat / delete / tree），
   做路径逃逸（绝对路径、`..`、symlink）与大小 / 搜索上限保护；
   不替代 Workspace Core，也不接管 Pi 的原生工具。
3. **工具集**：`work/native_tools.py` 把真实 workdir 文件工具、
   `work_complete`、私有 workspace、草稿、公共 / 私有 / 短期 / 长期记忆、
   受控 `run_tool` / `tool_help` 暴露为 OpenAI function calling schema。
4. **Tool Loop**：`work/tool_loop.py` 负责模型 ↔ 工具循环、tool 结果回传、
   cancel / deadline / `max_turns` / `max_tool_calls`、`work_complete`
   完成信号与事件输出。
5. **新 Runtime**：`work/builtin_native_runtime.py` 负责初始化（TaskDirectory /
   WorkEnvironment / ProjectLock / WorkLifecycle / prompt / 收件箱）、调用
   Tool Loop、完成收尾（生命状态、round log、记忆摘要）。不再强制
   Cognition / Decision / Summary 阶段。
6. **受控执行**：`tool_runtime/runner.py::run_in_workdir()` 把 `cwd` 指向真实
   workdir，但保留公共工具白名单、`HOME`/`TMPDIR` 隔离与输出上限，
   且**不把 bootstrap 文件写进真实工作目录**。
7. **入口切换**：Controller / CLI 的 Builtin 路径统一使用新 Runtime 与真实
   workdir；SOLO 任务持久化 `acceptance.workdir`，与 Pi 共用
   `TaskDirectory` + `ProjectLockManager`。

🔒 边界：

- Pi 不改变自己的 Agent Loop / 工具 / Session / Discussion / memory bridge；
- Workspace Core v1 / `work/actions.py` 仍保留，供 Team / Demand / 实验
  路径使用；旧 `work/runtime.py` 已删除；
- 不引入任意 bash 工具，不承诺 OS 级沙箱 / ACL。

## Consequences

**正面**：

- Builtin 可以直接操作真实项目目录，并与 Pi 共用 workdir 契约与项目锁；
- 模型通过原生 `tool_calls` 读写文件 / 调工具，不再依赖脆弱 JSON 信封；
- 工具执行结果成为环境事实回传给模型，天然支持多轮连续修复；
- 协议层同时修复了代理 / OpenAI-compatible 场景的 `content=null` 兼容问题；
- 新 Runtime 更薄，取消、超时、工具调用上限、收件箱注入都有直接测试覆盖。

**负面 / 代价**：

- Team / Demand 仍使用旧 Action 信封路径，仓库中仍存在这套 Action 适配层；
- `run_in_workdir` 不写 bootstrap 配置，少数依赖 bootstrap 工具配置的任务
  需要用户项目自己提供配置；
- 真实 workdir 模式下没有 Workspace Core 的 Revision / Audit 事件记录，
  并发保护依赖 ProjectLockManager；
- 旧 `work/runtime.py` 已删除，依赖它的旧测试随清理一起移除。

**因此不能做的事**：

- 不能让 `run_tool` 绕过公共工具白名单直接执行宿主 shell；
- 不能把 bootstrap / 元数据文件写进用户真实项目目录；
- 不能用新 Runtime 去强制统一 Pi 的内部执行方式；
- 不能把真实 workdir 直接写权限当作 OS 级权限隔离。

## 备选方案

1. **继续扩展 Action 信封**：改造成本低，但信封解析与恢复逻辑会继续膨胀；
2. **让 Builtin 复用 Pi RPC**：统一执行方式，但会破坏 Pi / Builtin 的边界，
   也失去 Builtin 的轻量可控特性；
3. **Builtin 继续使用逻辑 Workspace**：保持旧模型，但无法直接修改真实项目，
   与用户目标冲突；
4. **直接开放 bash 工具**：体验最接近 Pi，但 V1 明确不引入任意 shell。

选择原生 Tool Calling + 真实 workdir 薄层，是因为它同时满足「能操作真实
项目」和「保持协议与权限边界清晰」两个目标。

## 证据

- `tests/test_native_tool_protocol.py`：`tool_calls` / `role="tool"` /
  `content=null` / `tools` 透传
- `tests/test_tool_loop.py`：工具循环、完成信号、错误回喂、取消 / 超时 / 上限
- `tests/test_work_environment.py`：真实文件操作与路径逃逸防护
- `tests/test_builtin_native_runtime.py`：真实 workdir 写入 + `work_complete`、
  草稿 promote、受控 `run_tool`、公共工作记忆工具、Controller workdir 占用检查
- 全量 `./dev.sh test -q`：仅剩既有 7 项配置 / 模型 profile 基线失败
