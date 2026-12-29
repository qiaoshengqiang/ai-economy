# 工作目录模型（简化版）

> **状态：`CURRENT`（简化版，2026-12-29）**
>
> 原 Project Workdir Phase 1/2 设计（ADR-0060 / 0065）仅作为历史记录保留。
> 当前只有一个「工作目录」概念，不再区分 Task Workspace 与 Project Workdir。

## 1. 模型

```text
root workdir = 用户选择的目录；未选择时为 <项目根>/workspace/
handoff workdir = 相对 root workdir 的可选子目录（省略 = root 本身）
Builtin / Pi cwd = 解析后的 handoff workdir
```

- 默认工作目录 `<项目根>/workspace/` 自动创建并加入 `.gitignore`；
- 用户可以在输入区芯片选择其他目录，或恢复默认目录；
- 目录校验：绝对路径、存在且是目录、不能位于 `tasks/` 内、
  不能是 AIEOS 主仓库根目录；
- Front 的 `handoff` 可以带相对 `workdir`：系统把它解析到根目录内并自动创建；
  拒绝绝对路径、`..`、symlink 逃逸、已有文件；
- 同一 workdir 树同一时间只运行一个 Task（目录锁）；相同目录或父子目录
  视为重叠，不能并发；兄弟子目录可以并行；
- Front 一次回合可以派发多个 `handoff`，但每个都必须指定不同且互不重叠的
  相对 `workdir`，并且各自占用一个不同的空闲 Worker；不满足时整批拒绝，
  不部分派发；
- `rework / follow_up` 仍然一次只能一个；
- Builtin Native 与 Pi 共用同一真实 `workdir` 与 `ProjectLockManager` 目录锁；
- Task 元数据（`TASK_DOC.md`、`work_state.json`、`pi-session`、`RESULT.md` 等）
  保存在 `tasks/<task_id>/.aieos/`，不写入工作目录；
- `acceptance` 只记录解析后的 `workdir`。

## 2. 已移除

- `workspace_mode=project/task` 双模式与 `project_path`；
- Workspace Recon（判断新建/修改、选择目标子目录）；
- Shadow snapshot / manifest / 变更文件列表；
- Git worktree / 项目分支 / 自动提交 / 合并；
- 固定交付文件与交付清单要求。

## 3. 历史

原 Phase 2 的 Git worktree 隔离、预览、项目分支合并方案未实现，
随本次简化一并从当前模型移除；需要版本管理时由用户直接使用目录中的
Git 或其他工具。
