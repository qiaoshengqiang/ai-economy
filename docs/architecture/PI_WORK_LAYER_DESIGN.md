# Pi Work Layer Design

> **状态：`CURRENT`（2026-12-27 简化）**
>
> 本文原包含 Task Workspace 双目录、Task Snapshot、manifest、
> 输出仓库与交付要求；这些已随统一工作目录模型移除（见
> [`PROJECT_STATUS.md`](../PROJECT_STATUS.md) 与 [`PROJECT_WORKDIR.md`](PROJECT_WORKDIR.md)）。

## 1. 当前边界

```text
Task Core → PiWorkRuntime → 真实工作目录（默认 workspace/ 或用户选择）
          → Pi RPC（原生 read/write/edit/bash…）
          → agent_settled
          → 文字总结（可选 .aieos/RESULT.md）+ memory ingest
          → Task Core COMPLETED
```

- Pi 直接在 `workdir` 中工作，不再创建 per-task Task Workspace；
- Task 元数据只放在 `tasks/<task_id>/.aieos/`；
- 不再有快照、manifest、变更文件统计或固定交付清单；
- 同一 workdir 树同一时间只允许一个运行中的 Task（目录锁 + 父子路径重叠判定）；
  兄弟子目录可由不同 Task 并行使用；
- 完成条件：Pi 正常结束并产生总结（`RESULT.md` 或 assistant 文本）。

## 2. 模式

- `autonomous`：单阶段自主工作，最小系统提示（推荐）；
- `discussion`：Owner 自动开启任务讨论区，可邀请成员并 @ 唤醒；
- 旧 `workflow`（Prototype → Engineering → Evolution）阶段模式已移除，
  旧配置加载时迁移为 `autonomous`。

## 3. 记忆协议

- `PiMemoryBridge` 通过 `<agent>/memory/pi/` 下的文件协议工作；
- 任务结束由 AIEOS 决定是否合并到短期 / 长期记忆；
- 私有 workspace 与工作目录相互独立。

## 4. 已移除的历史设计

- Task Workspace / Project 双模式与 Workspace Recon；
- `TaskSnapshotStore`（`snapshot.git` / `baseline` / `final` / 阶段快照）；
- `manifest.json` 变更清单与「必须产出真实交付文件」要求；
- `OutputCommitService` 与 `commit_*` 设置；
- Pi `workflow` 阶段模式（Prototype / Engineering / Evolution）。
