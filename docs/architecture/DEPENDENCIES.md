# Task 级依赖安装与资料下载

> **状态：`CURRENT`（Phase 1，默认 `ask`）**
>
> 相关：ADR-0076 · [`TOOL_RUNTIME_V1_DESIGN.md`](TOOL_RUNTIME_V1_DESIGN.md) ·
> [`AGENT_SANDBOX_ISOLATION.md`](AGENT_SANDBOX_ISOLATION.md)

---

## 1. 边界

Agent 需要安装依赖 / 下载外部资料时，不能直接获得全局 `pip/npm/brew/curl` 权限。当前实现：

- **默认模式 `ask`**：Agent 发起请求，人类批准后执行；
- **安装位置**：`tasks/<task_id>/.aieos/env/`，不写公共 `.venv`、系统环境或全局 `node_modules`；
- **Provider**：Phase 1 只实现 Python `pip` 与 Node `npm`；其他语言通过 `environment_request` 记录需求；
- **资料下载**：`asset_fetch` 仅允许公开 `https`，保存到当前工作目录内，默认需批准；
- **审计**：依赖/审批记录写入 `tasks/<task_id>/.aieos/dependency_audit.json`、`approvals/<id>.json`；
  资料来源记录写入 `asset_audit.json`；
- **不是 OS 沙箱**：安装脚本与执行代码仍以当前用户权限运行；真正强制隔离在后续阶段。

Pi 第一阶段只有 prompt 软约束（要求通过 `QUESTION.json` 请求人类处理，不直接执行 `pip/npm/curl`），
不代表强制边界。

## 2. 配置

`config/config.yaml` 可选 `dependencies` 段；缺失时使用默认值：

```yaml
dependencies:
  mode: ask                    # deny | ask | allow
  providers:
    pip:
      enabled: true
    npm:
      enabled: true
      allow_scripts: false     # 默认 --ignore-scripts
  asset_fetch:
    enabled: true
    allowed_domains: []        # 空 = 允许任何公开 https 域名；非空则按域名 allowlist
    max_file_mb: 200
    max_total_mb: 500
  timeout_seconds: 300
  allow_system_packages: false
  allow_global_install: false
  allow_remote_code: false
```

## 3. 工具（Builtin 原生工具）

- `dependency_install {manager, manifest?, packages?, reason}`
  - manager：`pip` / `npm`
  - 只允许工作目录内相对 manifest；拒绝 `..`、绝对路径
  - 拒绝 `-` 开头 / `git+` / `file:` / URL 包（`allow_remote_code=false`）
  - `ask` 模式：创建 pending approval，写入 `question.json`，Builtin 暂停为
    `WAITING_HUMAN`；人类通过提问弹窗选择 `批准` / `拒绝`，Controller 在恢复前
    执行或拒绝，并把结果写入 `ANSWER.json` 回喂 Agent
  - `allow` 模式：直接执行并继续 Tool Loop
- `asset_fetch {url, path, sha256?, reason}`
  - 只允许 `https`；拒绝 localhost / 内网 / 保留地址 / URL 凭证 / 路径穿越
  - 写临时文件后原子替换；不赋予可执行权限；校验 sha256 与大小配额
  - `ask` 模式同样需要人类批准
- `environment_request {kind?, name, reason, suggested_command?}`
  - 仅记录到 `tasks/<task_id>/.aieos/environment_requests.json`，Task 详情页可见
  - 不安装、不执行任何命令

## 4. 运行时环境注入

`ToolRunner` 的 `run_tool` 执行时读取当前 Task 的 env：

- Python：`tasks/<task_id>/.aieos/env/python/site-packages` 注入 `PYTHONPATH`
- Node：`tasks/<task_id>/.aieos/env/node/node_modules` 注入 `NODE_PATH`

公共工具库、`.venv`、`run_tool` 的只读边界保持不变。

## 5. 测试

`tests/test_agent_dependencies.py`：默认策略、pip/npm 审批与执行、非法请求拒绝、
asset_fetch 安全校验 / 审批 / sha256 / 审计、environment_request、allow 模式、
Builtin 等待审批与恢复、Controller 回答审批并恢复 Builtin。
