# AIEOS Desktop（macOS）

> **当前推荐入口：macOS 桌面客户端（v0.3.2）**
> 原生窗口、自动托管 / 复用本地 Python 引擎、SSE 事件流、原生通知、Dock badge、
> 原生目录选择、菜单与托盘、讨论区 / 生活日志独立窗口。
> 浏览器入口保留为备用 / 调试方式。

Electron + TypeScript 桌面壳，继续使用仓库里的 Python AIEOS 引擎。
它不是浏览器套壳：前端静态资源通过 `aieos://app/` 自定义协议加载，
`/api/*` 由 Electron 主进程代理到本地回环上的 Python 引擎。

## 运行

要求：

- macOS
- Node.js >= 22.12（当前开发机为 Node 24）
- 已完成仓库的 Python 环境准备（`.venv/bin/python`）

```bash
cd desktop
npm install
npm run dev
```

也可以使用 `npm start`（同样先执行 TypeScript 编译再启动 Electron）。

## 引擎生命周期

- 启动时优先探测已有 AIEOS 引擎（默认 `127.0.0.1:8000`，或
  `AIEOS_ENGINE_PORT` / `AIEOS_ENGINE_URL`）。如果检测到有效的
  `/api/state`，直接连接它，不重复起第二套调度。
- 没有已有引擎时，选择一个空闲端口启动：

  ```bash
  .venv/bin/python -m ui.server --host 127.0.0.1 --port <port>
  ```

- 引擎 stdout/stderr 追加到 `runs/ui/desktop-engine.log`。
- 退出 App 时会先 `SIGINT` 让引擎优雅关闭，再按需升级为 `SIGTERM` / `SIGKILL`。
- 关闭最后一个窗口不会在 macOS 退出 App，可通过 Dock 重新打开；关闭主窗口时会提示
  「继续后台运行 / 退出 AIEOS」，并支持「不再提示」；Cmd+Q 才退出并停止引擎。
- 窗口大小、位置、最大化状态保存在
  `~/Library/Application Support/AIEOS/window-state.json`，下次启动恢复；
- 退出时自动断开 SSE 事件流并停止引擎。

## 事件流与原生通知

后端新增：

```text
GET /api/events  (SSE)
```

- 连接后立即推送 `snapshot`；
- 状态变化、任务/作业变化、待回答问题出现、未读活动增加时推送 `change`；
- 每 15 秒发送心跳，断线自动重连；
- Electron 主进程消费 SSE：
  - 通过 `desktop:engine-event` 广播给渲染层；
  - 新问题 / 新活动触发 macOS 通知（点击通知显示主窗口）；
  - 待回答问题与未读活动数写入 Dock badge；
  - 主界面监听事件立即刷新；无桌面桥时退回 1.2 秒轮询，桌面端降级轮询为 5 秒。

可选环境变量：

| 变量 | 说明 |
|---|---|
| `AIEOS_PROJECT_ROOT` | 指定 AIEOS 仓库根目录 |
| `AIEOS_PYTHON` | 指定 Python 解释器 |
| `AIEOS_ENGINE_URL` | 指定已运行引擎地址 |
| `AIEOS_ENGINE_PORT` | 指定探测的已有引擎端口（默认 8000） |
| `AIEOS_ATTACH_EXISTING=0` | 不自动连接已有引擎，强制另起一套 |

> ⚠️ 同一份 SQLite 数据同时运行两套引擎会产生重复调度/闹钟。
> 默认自动连接已有引擎就是为了避免这个问题；如果使用
> `AIEOS_ATTACH_EXISTING=0`，请先确认没有正在运行的 `./aieos`。

## 原生能力桥

preload 只通过 `contextBridge` 暴露受限 API：

```js
window.aieosDesktop.getStatus()
window.aieosDesktop.restartEngine()
window.aieosDesktop.chooseDirectory({ title, defaultPath })
window.aieosDesktop.openPath(path)
window.aieosDesktop.showItemInFolder(path)
window.aieosDesktop.openExternal(url)
window.aieosDesktop.onEngineStatus(callback)
window.aieosDesktop.onEngineEvent(callback)
```

- Renderer 启用 `contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`。
- 工作目录选择在桌面端优先使用原生 macOS 打开对话框；浏览器模式仍保留原目录选择器。
- 讨论区 / 生活日志等 `target="_blank"` 链接会打开同一 `aieos://app/` 应用内的新窗口，
  外部 `http(s)` 链接交给系统默认浏览器。
- 菜单栏提供「引擎 → 重启引擎 / 打开引擎日志 / 打开项目目录」；
  「窗口」菜单支持显示主窗口、打开讨论区、打开生活日志；
- 菜单栏托盘（Tray）显示引擎状态，支持显示主窗口、打开讨论区/生活日志/引擎日志、重启引擎、退出。

## 当前范围

- [x] Electron + TypeScript 工程
- [x] 启动 / 健康检查 / 停止 / 重启 Python 引擎
- [x] 自动连接已有引擎
- [x] `aieos://app/` 静态资源 + `/api/*` 代理
- [x] 单实例锁、macOS 应用菜单、基础原生桥
- [x] 工作目录原生选择桥
- [x] 窗口状态持久化
- [x] SSE `/api/events` + 事件驱动刷新
- [x] 原生通知、Dock badge、菜单栏托盘
- [x] 讨论区 / 生活日志独立应用窗口
- [ ] 打包 `.app` / DMG、签名与公证（Phase 3）
- [ ] 自动更新、全局快捷键（Phase 3 后可选）

## 剩余未完成计划（暂缓执行）

> 当前决定：**先把功能和 UI 体验打磨稳定，再启动正式打包**。
> 以下内容保留为后续任务清单，不代表当前 `CURRENT` 能力。

### Phase 3：打包与分发（暂缓）

目标：做成可独立启动、可更新、可分发的 macOS App。

- [ ] 应用标识与资源
  - [ ] 正式 Bundle ID、版本号、应用图标、About 信息
  - [ ] 统一 app 名称、菜单文案、README / 帮助链接
- [ ] Electron 打包配置
  - [ ] 集成 Electron Forge 或 electron-builder
  - [ ] 构建 `AIEOS.app` 与 DMG
  - [ ] 区分 Apple Silicon / Intel（或明确只支持 arm64）
  - [ ] 资源路径适配：`app.asar` 内静态资源与 `trayTemplate.png`
- [ ] Python 引擎交付策略
  - [ ] 方案 A：开发者/本机模式，选择已有 AIEOS 仓库目录
        （已有 `AIEOS_PROJECT_ROOT` 与引擎托管能力，需补首次启动目录选择
        与持久化）
  - [ ] 方案 B：独立安装模式，内嵌 Python 运行时或独立引擎可执行文件；
        明确项目配置、`.env`、`runs/`、`tasks/`、`agents/` 的默认位置
  - [ ] 打包后启动 / 健康检查 / 退出清理 / 引擎日志路径验证
- [ ] 分发安全
  - [ ] Hardened Runtime、Developer ID 签名、notarization
  - [ ] 首次启动权限与 Gatekeeper 验证
  - [ ] 评估 App Sandbox 与「启动子进程 / 访问任意项目目录」的冲突，
        明确采用非 MAS 直接分发（DMG）或 XPC/Helper 方案
  - [ ] 更新通道与签名校验
- [ ] 自动更新
  - [ ] 更新源、通道、版本比较、签名验证、失败回滚
  - [ ] 可选 Sparkle / Electron 更新方案；打包前不引入
- [ ] 发布前验证
  - [ ] 新机器无 `.venv` / 无缓存 / 首次启动 smoke
  - [ ] 升级覆盖安装不丢数据库、配置、窗口状态
  - [ ] 卸载残留与清理说明

### 桌面体验增强（可按需做）

- [ ] 通知细粒度控制
  - [ ] 系统设置里控制：新问题 / 新活动 / 引擎异常通知
  - [ ] 通知点击聚焦对应窗口或页面（当前仅聚焦主窗口）
  - [ ] 通知权限状态提示
- [ ] 全局快捷键
  - [ ] 显示/隐藏主窗口
  - [ ] 聚焦输入框
  - [ ] 快捷键冲突与可配置化
- [ ] 菜单栏 / Dock 增强
  - [ ] 菜单栏只显示未读数；可选隐藏 Dock 图标
  - [ ] Dock 菜单：快速打开讨论区 / 生活日志 / 重启引擎
  - [ ] 今日生活日志摘要入口
- [ ] 多窗口与路由
  - [ ] 记忆所有窗口的尺寸与位置，而不是只保存主窗口
  - [ ] 讨论区 / 生活日志单实例复用或按需多开
  - [ ] Deep Link：`aieos://` 打开任务 / 讨论 / 日志
  - [ ] 主窗口状态恢复（当前选中的任务 / 页面）
- [ ] 渲染层长期演进
  - [ ] 现有 `ui/static` 保持 Web 端兼容的同时逐步模块化
  - [ ] 视 UI 复杂度决定是否迁移到 Vite/React/Vue；不在现阶段强制迁移
  - [ ] 统一 API 错误提示、离线/引擎重启中状态提示
  - [ ] 页面切换与事件流状态可视化（连接中 / 重连中）

### 工程与质量

- [ ] Electron 主进程单元测试
  - [ ] `EngineManager` 启停/异常退出/端口冲突
  - [ ] `EngineEventStream` 重连与解析
  - [ ] `window-state` 越界/损坏 JSON 恢复
- [ ] 安全加固
  - [ ] 显式 CSP、权限请求白名单、IPC 参数校验补全
  - [ ] 本地引擎访问令牌（可选，避免本机其他进程访问）
  - [ ] 打包前安全审计清单
- [ ] 可观测性
  - [ ] 引擎日志轮转与打开日志入口统一
  - [ ] 前端错误上报/本地日志（不上传，本地可查看）
  - [ ] 启动耗时、引擎就绪耗时、SSE 重连次数记录
- [ ] 文档
  - [ ] 桌面端故障排查（引擎启动失败、端口占用、SSE 断开）
  - [ ] 打包后首次使用说明
  - [ ] 架构文档与 `docs/architecture/AIEOS_UI.md` 交叉引用

### 明确不在计划内

- 不把 Electron 壳改成 WKWebView 浏览器套壳；
- 现阶段不做 SwiftUI / Rune 全量原生重写；
- 不把 `ui/static` 拆成必须重新构建的重型前端工程作为前置条件；
- 不在功能稳定前投入签名、公证和自动更新流水线。

## 文件结构

```text
desktop/
├── package.json
├── tsconfig.json
└── src/
    ├── main/
    │   ├── main.ts          # 窗口 / 生命周期 / IPC
    │   ├── engine.ts        # Python 引擎启停与健康检查
    │   ├── protocol.ts      # aieos:// 协议与静态资源/API 代理
    │   ├── project-root.ts  # 项目根目录 / Python 解析
    │   └── menu.ts          # macOS 应用菜单
    └── preload/
        └── preload.ts       # contextBridge 原生桥
```
