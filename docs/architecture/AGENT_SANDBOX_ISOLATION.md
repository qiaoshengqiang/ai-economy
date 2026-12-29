# Agent 执行沙箱与隔离（待办）

> **状态：`FUTURE`（问题已记录，方案未实现，暂无排期）**
>
> 本文记录「Agent 与 AIEOS 运行在同一 OS 用户下、没有内核级隔离」这一
> 已确认风险，以及 2026-12 对主流 coding agent harness 沙箱做法的调研。
> 先记录、后实现；实现前不把任何隔离能力写成 `CURRENT`。

---

## 1. 问题

### 1.1 当前真实边界（`CURRENT`）

| 约束 | 实际强度 | 说明 |
|---|---|---|
| `WorkEnvironment` 路径防逃逸 | 进程内软约束 | 只约束遵守它的内置文件工具；不约束被执行的代码 |
| `ToolRunner` allowlist / `shell=False` / 独立 run 目录 | 进程内软约束 | 限制的是「启动什么程序」，**不是「程序能访问什么」** |
| Pi 的 `bash / read / write / edit` | 无隔离 | 以当前 macOS 用户权限运行 |
| 内置 `run_tool`（python / pytest / node / playwright） | 无隔离 | 运行的代码同样拥有当前用户权限 |
| 桌面端 Electron | 与引擎分离但同机 | 见 `desktop/`；本轮不涉及 |

**结论**：AIEOS 引擎、数据、Agent 进程都在同一个 OS 用户下。
只要 Agent 执行任意代码（Pi `bash`、内置 `run_tool`），它就能：

- 读取/修改宿主机上当前用户可访问的**任何文件**：`.env`、`config/`、
  `runs/`、`tasks/`、`agents/*/memory`、`data/*.db`、`~/.ssh`、
  其他项目目录、浏览器数据等；
- 访问网络（把读到的内容外传）；
- 破坏 AIEOS 自身配置、数据库与历史记录。

> `.venv` 只隔离 Python 依赖，**不是安全沙箱**。
> 项目工作区路径校验、目录锁、`ProjectLock` 也都**不是权限边界**。
> 这套现状最接近「没有 permissions 的 OpenCode」。

### 1.2 风险场景

- Agent 失控 / 误操作执行 `rm -rf`、覆盖配置或数据库；
- 通过提示注入读取密钥并外传；
- 修改 `node_modules`、脚本等，由宿主后来的正常操作在沙箱外执行；
- 在同一用户下越过工作目录读取其他项目或私人文件。

---

## 2. 主流 harness 调研（2026-12）

> 仅作方向参考；来源为各家官方文档 / 工程博客。不是本项目承诺。

| Harness | 自带默认沙箱 | macOS | Linux | 网络 | 真正隔离的范围 |
|---|---|---|---|---|---|
| **Codex** | 有（permission profiles，默认 `:workspace`） | Seatbelt（`sandbox-exec`） | bubblewrap + seccomp | 默认关闭；可走域名代理 | 所有被 spawn 的命令及子进程 |
| **Claude Code** | 有（`/sandbox` 可选） | Seatbelt | bubblewrap + socat | 域名代理 | 默认只包 Bash；`sandbox-runtime` 可包整个进程 |
| **Cursor** | 有（2.0 起默认 / auto-review） | Seatbelt | Landlock + seccomp（bubblewrap 兜底） | 默认有限 / 需放行 | 终端命令；MCP 等在外 |
| **Gemini CLI** | 有（`-s` / `GEMINI_SANDBOX`） | Seatbelt 多档 profile | Docker / Podman / gVisor / LXC | 可关；容器默认有网络 | 工具执行；可选整进程容器 |
| **GitHub Copilot CLI** | 本地沙箱（public preview） | Seatbelt | bubblewrap | 有限 | 终端命令 |
| **OpenCode** | ❌ 无内置 OS 沙箱 | — | — | — | 仅权限/审批规则；shell 以宿主用户权限运行 |
| **OpenHands / Docker Sandboxes** | 容器 / microVM | — | Docker / microVM | 由容器网络决定 | 整个 Agent 运行时 |

### 2.1 共同架构

真正做隔离的 harness 都分两层：

1. **策略 / 审批层（软边界）**
   - permission profiles、`allow / ask / deny`、按命令 / 路径 / 域名匹配、
     审批弹窗、项目级配置；
   - 解决「Agent 想做什么要让你知道」，**不解决**「Agent 失控时能干什么」；
   - 项目内配置不能成为提权途径（Codex 用 managed requirements 限制可选
     profile；Claude Code 默认 deny 会被持久化的 hooks / MCP 配置）。
2. **内核执行层（硬边界）**
   - macOS Seatbelt、Linux bubblewrap / Landlock / seccomp、Windows MXC；
   - 关键：约束**整棵子进程树**（子进程继承限制），不是靠 Agent 自觉；
   - 通常配合：写只限工作区 + 拒写关键目录（`.git`、`.env` 等）、
     网络默认关或走域名代理、单条命令提权需审批；
   - 不信任代码本身时仍需容器 / VM / microVM。

### 2.2 Codex 的细节（最完整）

- `:workspace` profile：只允许写工作区；`.git`、`.codex`、`.agents`、
  `.aws` 只读；**读文件默认放开**（文档自述工作区外的 API key 配置仍可能可读）；
- 网络默认禁用；开启时走本地 HTTP/SOCKS 代理，按域名 allow/deny，
  先判定再解析 DNS；
- macOS：Seatbelt SBPL（Apple 已标 deprecated，但 Chrome、Cursor、
  Claude Code 仍在使用）；
- Linux：vendored bubblewrap + `codex-linux-sandbox` 加载 seccomp-bpf
  （`no_new_privs`），禁网络或只允许连到代理；
- Windows：MXC；
- 单条命令可申请提权（`require_escalated` 时审批）；
- 已知缺口：MCP server 默认不在沙箱内，需要手动包；只能管命令，
  防不了「改 `node_modules` 后宿主编辑器执行」。

### 2.3 其他要点

- **Claude Code**：内置「沙箱化 Bash」只覆盖 Bash / PowerShell，Read / Edit /
  MCP / hooks 仍直接在宿主运行；要包住整个进程用
  `@anthropic-ai/sandbox-runtime`；官方建议
  `--dangerously-skip-permissions` 或无人值守时放进 sandbox runtime /
  devcontainer / VM；默认 deny `.git/hooks`、`.mcp.json`、
  `.claude/commands` 等。
- **OpenCode**：文档明确警告
  `shell runs with the host user's filesystem, process, and network authority`；
  默认基础策略是 `* allow`（仅 `*.env` 之类 `ask`），
  `external_directory` 默认允许工作区外路径访问；强隔离靠外部容器 /
  Docker Sandboxes / microVM 方案。
- **Gemini CLI**：Seatbelt 多档 profile（`permissive` / `restrictive` / `strict`
  × `open` / `proxied`）；Docker / Podman 容器按相同绝对路径挂载工作区；
  可选 gVisor `runsc`；被拒绝时可弹 sandbox expansion request 临时扩权。

---

## 3. AIEOS 的候选方向（未决策）

> 以下是备选，不是已定设计。动手前需要先出 ADR。

### 方向 A：Linux 容器运行引擎 + 宿主机 Electron 外壳

- 容器内运行 Python 引擎 + Pi CLI + Agent 执行 + 数据卷；
- 宿主机只保留 Electron 桌面壳和 `ui/static`，通过
  `AIEOS_ENGINE_URL` / `127.0.0.1:8000` 连接容器内引擎；
- 只挂载**一个工作副本目录**；不挂载 Home、`~/.ssh`、其他项目；
- 使用独立低额度 API Key，不共用宿主 `.env`；
- 预计占用 10–20 GB（Docker Desktop 基础 + 镜像 + 数据 + 工作副本）。

需要处理的点：

1. **外部引擎模式**：当前 Electron 的 `EngineManager.attachExisting` 能探测
   `127.0.0.1:8000` 或 `AIEOS_ENGINE_URL`，但要加「只连接外部引擎、
   绝不回退启动本机 Python」的模式；
2. **容器生命周期**：手动 `docker compose up/down`，或让 Electron 管理
   `docker start/stop`；
3. **路径映射**：Electron 选择的宿主机目录需按相同绝对路径挂进容器
   （参考 Gemini CLI 的做法），并限定只允许选挂载的 workspace；
4. **Electron IPC 限制**：`chooseDirectory` / `openPath` / `showItemInFolder`
   / `openExternal` 只作用于 workspace 目录；
5. **Linux 兼容性**：Playwright 当前用 `channel: chrome`，容器内需要
   Linux Chromium 依赖或跳过；Pi CLI 有 Linux arm64 prebuild。

### 方向 B：macOS 原生 Seatbelt

- 在内置 `run_tool` 启动子进程、Pi CLI 启动子进程处统一套
  `sandbox-exec` profile（参考 Codex / Cursor / Claude Code 的 SBPL）；
- 写限定工作区、拒读密钥目录、默认断网或只允许代理；
- 风险：`sandbox-exec` 被 Apple 标记 deprecated、无稳定文档；需要封装
  统一的「沙箱 API」，并处理子进程继承与单条命令提权审批。

### 方向 C：策略 / 审批层（叠加，不替代硬边界）

- 借鉴 OpenCode 的 `allow / ask / deny` 与按命令 / 路径 / 域名匹配；
- 危险配置（hooks / MCP / 权限文件）默认 deny，项目级规则不能放宽
  全局限制；
- 只解决知情与控制体验，**不当作隔离边界**。

### 不论哪种方向都要遵守

- 只给 Agent **工作副本**；原项目保留在宿主机，审查后再合并；
- 不把宿主机 `.env`、SSH key、浏览器数据、其他项目挂入容器；
- 记住：模型请求本身会离开沙箱；数据一旦被读，仍需网络限制来防外传；
- 容器 / 宿主机共享内核漏洞不在防护范围内；需要更强隔离时用 VM。

---

## 4. 未来实现的验收标准（草稿）

- Agent 执行进程无法读取宿主机 `.env`、`~/.ssh`、AIEOS 仓库外其他项目；
- 写入只能落在工作区 / 明确授权的目录；
- 默认无外网，或只能经域名代理访问许可域名；
- 子进程树继承同一限制；
- 用恶意脚本 / 越界读取测试验证沙箱真的拒绝（含反向测试）；
- 桌面上关闭应用不重启引擎时，外部容器引擎行为有明确文档。

---

## 5. 关联文档

- [TOOL_RUNTIME_V1_DESIGN.md](TOOL_RUNTIME_V1_DESIGN.md) · ADR-0040（受控执行，`CURRENT`）
- [PROJECT_STATUS.md](../PROJECT_STATUS.md) —— 已知限制
- [PLATFORM_COMPATIBILITY.md](PLATFORM_COMPATIBILITY.md)
- [ARCHITECTURE_CONSTITUTION.md](ARCHITECTURE_CONSTITUTION.md) §7（V1 范围与硬边界）
