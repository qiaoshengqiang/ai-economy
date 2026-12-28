# Output Commit（已移除）

> **状态：`REMOVED`（2026-12-27）**
>
> 原设计 + ADR-0058 / 0059 仅作为历史记录保留。
> 当前系统不再有输出仓库、提交模式、分支、合并或 `commit/` 代码。

## 现状

- 工作目录就是用户选择的目录（未选择时为 `<项目根>/workspace/`）；
- 系统不做快照、不改写 Git 历史、不生成提交请求；
- Front 没有 `commit_confirm`，设置页没有「交付与提交」；
- `commit/` 包已删除，数据库空表 `commit_requests` 仅为兼容旧库保留 schema，
  不再被读写。

## 历史

原 V1 实现了：

```text
Task COMPLETED → commit_request
manual / limited / auto → OutputCommitService → 独立输出仓库
```

以及 `manual` 人类授权、`limited` 任务分支自动提交、`auto` fast-forward 合并。

这些能力因工作目录模型简化而移除；需要版本管理时由用户在工作目录中
自行使用 Git 或其他工具。
