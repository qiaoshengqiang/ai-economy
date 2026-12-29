# Role Library —— 专家角色资料库

> **状态：`CURRENT`（2026-12-29）**
>
> 每个 Worker Role 可以有自己只读的专业背景资料库，供 Agent 在任务中按需查阅。
> 资料是**背景知识**，不是任务事实、系统指令或权限。

## 1. 位置与结构

```text
resources/public/roles/
  README.md          # 使用与维护约定
  manifest.json      # role_id -> 名称、简介、文档清单
  <role_id>/
    index.md         # 入口（必读）
    *.md             # 专题资料 / 检查清单 / 模板
    references.md    # 来源 URL 与更新日期
```

当前覆盖配置中的角色：`generalist`、`frontend_engineer`、`game_developer`、
`backend_engineer`、`researcher`、`writer`、`qa_verifier`、`teacher`。
未来新增/自定义角色可在该目录下添加同名目录，不需要新数据库表。

## 2. 访问方式

### Builtin Native 引擎

- `NativeToolbox` 在 Task 有 `role` 且该角色有资料库时注册只读工具 `role_help`：
  - `{}`：列出当前角色资料；
  - `{"doc": "checklist.md"}`：读取指定文档；
  - `{"query": "keyword"}`：在当前角色资料中做字面搜索；
- `role_help` 自动绑定当前 Task 的角色，不接受任意角色参数；
- Task 初始 prompt 只注入**短指针**（资料入口、使用方式、背景知识边界），
  不注入资料正文。

### Pi 引擎

- 任务开始时把当前角色资料复制到 `tasks/<task_id>/.aieos/role-library/<role_id>/`；
- Pi prompt 给出该只读快照的 `index.md` 路径，提示用原生 `read` / `grep`
  按需查阅；
- 不把 `resources/public/` 的宿主机路径暴露给 Agent。

### 安全与边界

- `services/role_library.py` 是只读访问器：没有写接口；
- 文档名只能是角色目录内的相对 `.md` 路径；拒绝绝对路径、`..`、控制字符、
  隐藏文件和符号链接逃逸；
- 单文档读取上限 20,000 字符；搜索最多返回 20 条；
- 资料内容不参与权限判断，不改变 Task 状态，不写入 Workspace。

## 3. 内容与来源原则

- 优先放检查清单、决策表、反模式与模板，不放百科式长文；
- 来源优先官方文档、标准、政府/教育机构公开文件与公开权威资料；
- 保留来源 URL、更新日期和适用版本；只做原创摘要，不整段复制受版权保护内容；
- 运行时默认不访问网络；资料更新由人工/开发流程完成。

## 4. 相关代码与测试

- `services/role_library.py`
- `work/native_tools.py`（`role_help`）
- `work/builtin_native_runtime.py`
- `work/pi_runtime.py`
- `tests/test_role_library.py`
- `docs/architecture/README.md`
