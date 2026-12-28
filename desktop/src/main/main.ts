import {
  app,
  BrowserWindow,
  dialog,
  ipcMain,
  Menu,
  nativeImage,
  Notification,
  screen,
  shell,
  Tray,
  type MenuItemConstructorOptions,
} from "electron";
import * as fs from "node:fs";
import * as path from "node:path";
import { EngineManager, type EngineSnapshot } from "./engine";
import {
  EngineEventStream,
  type EngineIncomingEvent,
} from "./events";
import { installApplicationMenu } from "./menu";
import {
  AIEOS_APP_URL,
  installProtocolHandler,
  registerSchemePrivileges,
} from "./protocol";
import { resolveProjectRoot } from "./project-root";
import {
  loadWindowState,
  saveWindowState,
  type PersistedWindowState,
} from "./window-state";

app.setName("AIEOS");
registerSchemePrivileges();

let engine: EngineManager | null = null;
let engineEvents: EngineEventStream | null = null;
let projectRoot = "";
let mainWindow: BrowserWindow | null = null;
const secondaryWindows = new Map<string, BrowserWindow>();
const mainWindowSet = new WeakSet<BrowserWindow>();
const skipCloseNotice = new WeakSet<BrowserWindow>();
let closeNoticePending = false;
let tray: Tray | null = null;
let wasRunning = false;
let startupErrorShown = false;
let quitting = false;
let stoppingForQuit = false;
let stoppedForQuit = false;
let windowStateTimer: NodeJS.Timeout | null = null;
let lastBadgeCount = -1;
let seenQuestionKeys = new Set<string>();
const activeNotifications = new Set<Notification>();

interface RestoredWindowState {
  x?: number;
  y?: number;
  width: number;
  height: number;
  maximized: boolean;
}

function placeholderHtml(title: string, detail: string): string {
  const escaped = (value: string) =>
    value
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\n/g, "<br />");
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>AIEOS</title>
<style>
  html, body { height: 100%; margin: 0; }
  body {
    display: flex; align-items: center; justify-content: center;
    background: #080b12; color: #e6edf7;
    font: 14px/1.6 -apple-system, BlinkMacSystemFont, "PingFang SC",
          "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  }
  .box {
    max-width: 680px; padding: 28px 32px; border: 1px solid #233044;
    border-radius: 16px; background: #101722;
  }
  h1 { margin: 0 0 12px; font-size: 18px; color: #5ee0ff; }
  p { margin: 8px 0; color: #8b9bb0; }
  code { color: #e6edf7; white-space: pre-wrap; word-break: break-word; }
</style>
</head>
<body>
  <div class="box">
    <h1>${escaped(title)}</h1>
    <p><code>${escaped(detail)}</code></p>
  </div>
</body>
</html>`;
}

function loadDataPage(
  win: BrowserWindow,
  title: string,
  detail: string,
): Promise<void> {
  const url = "data:text/html;charset=utf-8,"
    + encodeURIComponent(placeholderHtml(title, detail));
  return win.loadURL(url);
}

function sharedWebPreferences() {
  return {
    preload: path.join(__dirname, "..", "preload", "preload.js"),
    contextIsolation: true,
    nodeIntegration: false,
    sandbox: true,
    spellcheck: true,
  };
}

function openExternalSafely(rawUrl: string): void {
  try {
    const parsed = new URL(rawUrl);
    if (
      parsed.protocol === "http:"
      || parsed.protocol === "https:"
      || parsed.protocol === "mailto:"
    ) {
      void shell.openExternal(rawUrl);
    }
  } catch (_error) {
    // ignore invalid URLs
  }
}

function windowStateFile(): string {
  return path.join(app.getPath("userData"), "window-state.json");
}

function initialWindowState(): RestoredWindowState {
  const fallback: RestoredWindowState = {
    width: 1440,
    height: 920,
    maximized: false,
  };
  const saved = loadWindowState(windowStateFile());
  if (!saved) return fallback;
  const width = Math.max(1024, Math.min(Math.round(saved.width), 4000));
  const height = Math.max(700, Math.min(Math.round(saved.height), 3000));
  const state: RestoredWindowState = {
    width,
    height,
    maximized: saved.maximized,
  };
  if (typeof saved.x === "number" && typeof saved.y === "number") {
    const visible = screen.getAllDisplays().some((display) => {
      const area = display.workArea;
      return (
        saved.x! + width > area.x + 80
        && saved.x! < area.x + area.width - 80
        && saved.y! + height > area.y + 80
        && saved.y! < area.y + area.height - 80
      );
    });
    if (visible) {
      state.x = Math.round(saved.x);
      state.y = Math.round(saved.y);
    }
  }
  return state;
}

function persistWindowState(win: BrowserWindow): void {
  if (!win || win.isDestroyed()) return;
  const bounds = win.getBounds();
  const state: PersistedWindowState = {
    x: bounds.x,
    y: bounds.y,
    width: bounds.width,
    height: bounds.height,
    maximized: win.isMaximized(),
  };
  try {
    saveWindowState(windowStateFile(), state);
  } catch (_error) {
    // 窗口状态保存失败不影响使用
  }
}

function scheduleWindowStateSave(win: BrowserWindow): void {
  if (windowStateTimer) clearTimeout(windowStateTimer);
  windowStateTimer = setTimeout(() => {
    windowStateTimer = null;
    if (!win.isDestroyed()) persistWindowState(win);
  }, 300);
}

function isAppUrl(parsed: URL): boolean {
  return parsed.protocol === "aieos:" && parsed.hostname === "app";
}

function isMainRoute(parsed: URL): boolean {
  return (
    parsed.pathname === ""
    || parsed.pathname === "/"
    || parsed.pathname === "/index.html"
  );
}

function routeKey(parsed: URL): string {
  return `${parsed.pathname}${parsed.search}`;
}

function existingMainWindow(): BrowserWindow | null {
  if (mainWindow && !mainWindow.isDestroyed()) return mainWindow;
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed() && mainWindowSet.has(win)) {
      mainWindow = win;
      return win;
    }
  }
  return null;
}

function closeNoticeFile(): string {
  return path.join(app.getPath("userData"), "close-notice.json");
}

function closeNoticeDisabled(): boolean {
  try {
    const data = JSON.parse(fs.readFileSync(closeNoticeFile(), "utf8"));
    return Boolean(data && data.disabled);
  } catch (_error) {
    return false;
  }
}

function disableCloseNotice(): void {
  try {
    const file = closeNoticeFile();
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, JSON.stringify({ disabled: true }), "utf8");
  } catch (_error) {
    // 忽略：仅影响下次是否提示
  }
}

async function showCloseNotice(win: BrowserWindow): Promise<void> {
  if (closeNoticePending) return;
  closeNoticePending = true;
  try {
    const result = await dialog.showMessageBox(win, {
      type: "info",
      buttons: ["继续后台运行", "退出 AIEOS", "取消"],
      defaultId: 0,
      cancelId: 2,
      message: "AIEOS 将继续在后台运行",
      detail:
        "关闭窗口不会停止引擎：任务、闹钟和 Agent 仍会继续运行。\n"
        + "可从菜单栏 AIEOS 图标重新打开窗口；"
        + "要彻底退出（并停止引擎）请按 Cmd+Q 或选择「退出 AIEOS」。",
      checkboxLabel: "不再提示",
      checkboxChecked: false,
      noLink: true,
    });
    if (result.checkboxChecked && result.response !== 2) {
      disableCloseNotice();
    }
    if (win.isDestroyed()) return;
    if (result.response === 1) {
      app.quit();
      return;
    }
    if (result.response === 2) {
      return;
    }
    skipCloseNotice.add(win);
    win.close();
  } catch (_error) {
    if (!win.isDestroyed()) {
      skipCloseNotice.add(win);
      win.close();
    }
  } finally {
    closeNoticePending = false;
  }
}

function attachMainWindowCloseNotice(win: BrowserWindow): void {
  win.on("close", (event) => {
    if (quitting || closeNoticeDisabled() || skipCloseNotice.has(win)) {
      return;
    }
    event.preventDefault();
    void showCloseNotice(win);
  });
}

function createMainWindow(
  initialUrl?: string,
  options: { placeholder?: string; restoreState?: boolean } = {},
): BrowserWindow {
  const existing = existingMainWindow();
  if (existing) return existing;
  const win = createAppWindow(initialUrl, options);
  mainWindowSet.add(win);
  mainWindow = win;
  attachMainWindowCloseNotice(win);
  return win;
}

function openSecondaryWindow(
  rawUrl: string,
  options: { placeholder?: string } = {},
): BrowserWindow | null {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch (_error) {
    return null;
  }
  if (!isAppUrl(parsed)) return null;
  if (isMainRoute(parsed)) {
    focusMainWindow();
    return null;
  }
  const key = routeKey(parsed);
  const existing = secondaryWindows.get(key);
  if (existing && !existing.isDestroyed()) {
    if (existing.isMinimized()) existing.restore();
    existing.show();
    existing.focus();
    return existing;
  }
  const win = createAppWindow(parsed.toString(), options);
  secondaryWindows.set(key, win);
  win.once("closed", () => {
    if (secondaryWindows.get(key) === win) secondaryWindows.delete(key);
  });
  return win;
}

function createAppWindow(
  initialUrl?: string,
  options: { placeholder?: string; restoreState?: boolean } = {},
): BrowserWindow {
  const restore = options.restoreState ? initialWindowState() : null;
  const win = new BrowserWindow({
    ...(restore && typeof restore.x === "number" ? { x: restore.x } : {}),
    ...(restore && typeof restore.y === "number" ? { y: restore.y } : {}),
    width: restore?.width ?? 1440,
    height: restore?.height ?? 920,
    minWidth: 1024,
    minHeight: 700,
    show: false,
    backgroundColor: "#080b12",
    title: "AIEOS",
    webPreferences: sharedWebPreferences(),
  });

  win.once("ready-to-show", () => {
    if (win.isDestroyed()) return;
    if (restore?.maximized) win.maximize();
    win.show();
  });
  win.on("closed", () => {
    if (mainWindow === win) mainWindow = null;
  });

  if (options.restoreState) {
    const schedule = () => scheduleWindowStateSave(win);
    win.on("resize", schedule);
    win.on("move", schedule);
    win.on("maximize", schedule);
    win.on("unmaximize", schedule);
    win.on("close", () => persistWindowState(win));
  }

  win.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const parsed = new URL(url);
      if (isAppUrl(parsed)) {
        if (isMainRoute(parsed)) {
          focusMainWindow();
        } else {
          openSecondaryWindow(parsed.toString());
        }
      } else {
        openExternalSafely(url);
      }
    } catch (_error) {
      openExternalSafely(url);
    }
    return { action: "deny" };
  });

  win.webContents.on("will-navigate", (event, url) => {
    try {
      const parsed = new URL(url);
      if (isAppUrl(parsed)) {
        if (win !== mainWindow && isMainRoute(parsed)) {
          // 次级窗口里的「返回对话」不再变成第二个首页窗口：
          // 关闭次级窗口并聚焦/创建唯一主窗口。
          event.preventDefault();
          if (!win.isDestroyed()) win.close();
          focusMainWindow();
          return;
        }
        return;
      }
    } catch (_error) {
      // fall through
    }
    event.preventDefault();
    openExternalSafely(url);
  });

  if (initialUrl) {
    void win.loadURL(initialUrl);
  } else if (options.placeholder) {
    void loadDataPage(win, "正在启动 AIEOS", options.placeholder);
  }
  return win;
}

function focusMainWindow(): void {
  const existing = existingMainWindow();
  if (existing) {
    if (existing.isMinimized()) existing.restore();
    existing.show();
    existing.focus();
    return;
  }
  if (engine && engine.status === "running") {
    createMainWindow(AIEOS_APP_URL, { restoreState: true });
    return;
  }
  const win = createMainWindow(undefined, {
    placeholder: "正在启动 Python 引擎…",
    restoreState: true,
  });
  void startEngineAndLoad(win);
}

function openRouteWindow(route: string): void {
  if (!route || route === "/" || route === "/index.html") {
    focusMainWindow();
    return;
  }
  if (!engine || engine.status !== "running") {
    focusMainWindow();
    return;
  }
  const base = AIEOS_APP_URL.replace(/\/$/, "");
  const normalized = route.startsWith("/") ? route : `/${route}`;
  openSecondaryWindow(`${base}${normalized}`);
}

function broadcastStatus(snapshot: EngineSnapshot): void {
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send("desktop:engine-status", snapshot);
    }
  }
}

function broadcastEngineEvent(event: EngineIncomingEvent): void {
  const payload = { event: event.event, data: event.data };
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send("desktop:engine-event", payload);
    }
  }
}

function updateDockBadge(payload: unknown): void {
  const data = (payload && typeof payload === "object")
    ? payload as Record<string, unknown>
    : {};
  const rawUnread = Number(data.activity_unread || 0);
  const unread = Number.isFinite(rawUnread) ? Math.max(0, rawUnread) : 0;
  const questionCount = Array.isArray(data.pending_questions)
    ? data.pending_questions.length
    : 0;
  const count = Math.max(unread, questionCount);
  if (count === lastBadgeCount) return;
  lastBadgeCount = count;
  try {
    app.dock?.setBadge(count > 0 ? String(count) : "");
  } catch (_error) {
    // 非 macOS 或 dock 不可用时忽略
  }
}

function showNativeNotification(title: string, body: string): void {
  if (!Notification.isSupported()) return;
  const notification = new Notification({ title, body });
  activeNotifications.add(notification);
  notification.on("close", () => {
    activeNotifications.delete(notification);
  });
  notification.on("click", () => {
    activeNotifications.delete(notification);
    focusMainWindow();
  });
  notification.show();
}

function handleIncomingEvent(event: EngineIncomingEvent): void {
  const data = (
    event.data && typeof event.data === "object"
  ) ? event.data as Record<string, unknown> : {};

  if (event.event === "snapshot" || event.event === "change") {
    const questions = Array.isArray(data.pending_questions)
      ? data.pending_questions as Array<Record<string, unknown>>
      : [];
    const currentKeys = new Set(
      questions
        .map((item) => String(item.key || ""))
        .filter(Boolean),
    );
    if (event.event === "snapshot") {
      seenQuestionKeys = currentKeys;
    } else {
      const rawNew = Array.isArray(data.new_questions)
        ? data.new_questions as Array<Record<string, unknown>>
        : [];
      const fresh = rawNew.filter((item) => {
        const key = String(item.key || "");
        return key && !seenQuestionKeys.has(key);
      });
      seenQuestionKeys = currentKeys;
      if (fresh.length) {
        const first = fresh[0];
        showNativeNotification(
          "需要你回答",
          `${String(first.agent_name || first.agent_id || "Agent")}：`
          + String(first.question || "有新的问题待回答"),
        );
      } else if (Number(data.activity_increased || 0) > 0) {
        showNativeNotification(
          "新的 Agent 活动",
          `Agent 产生了 ${Number(data.activity_increased)} 条新活动`,
        );
      }
    }
    updateDockBadge(data);
  }

  broadcastEngineEvent(event);
}

function engineStatusLabel(status: string): string {
  switch (status) {
    case "running": return "运行中";
    case "starting": return "启动中";
    case "restarting": return "重启中";
    case "stopping": return "停止中";
    case "failed": return "启动失败";
    case "stopped": return "已停止";
    default: return status;
  }
}

function updateTrayMenu(): void {
  if (!tray) return;
  const snapshot = engine?.snapshot();
  const statusText = snapshot
    ? `引擎：${engineStatusLabel(snapshot.status)}`
      + (snapshot.port ? ` · :${snapshot.port}` : "")
    : "引擎：未初始化";
  const template: MenuItemConstructorOptions[] = [
    { label: statusText, enabled: false },
    { type: "separator" },
    { label: "显示主窗口", click: () => focusMainWindow() },
    { label: "讨论区", click: () => openRouteWindow("/static/forum.html") },
    { label: "生活日志", click: () => openRouteWindow("/static/life-log.html") },
    { type: "separator" },
    { label: "重启引擎", click: () => { void handleMenuRestart(); } },
    {
      label: "打开引擎日志",
      click: () => {
        if (engine) void shell.openPath(engine.logPath);
      },
    },
    { type: "separator" },
    { label: "退出 AIEOS", click: () => app.quit() },
  ];
  tray.setContextMenu(Menu.buildFromTemplate(template));
}

function setupTray(): void {
  if (tray) return;
  const iconPath = path.join(app.getAppPath(), "assets", "trayTemplate.png");
  const image = nativeImage.createFromPath(iconPath);
  if (image.isEmpty()) return;
  image.setTemplateImage(true);
  tray = new Tray(image);
  tray.setToolTip("AIEOS");
  tray.on("click", () => focusMainWindow());
  updateTrayMenu();
}

async function startEngineAndLoad(win: BrowserWindow | null): Promise<void> {
  if (!engine) return;
  try {
    await engine.start();
    if (win && !win.isDestroyed()) {
      await win.loadURL(AIEOS_APP_URL);
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    if (win && !win.isDestroyed()) {
      await loadDataPage(
        win,
        "AIEOS 引擎启动失败",
        `${message}\n\n日志：${engine.logPath}\n\n可通过菜单「引擎 → 重启引擎」重试。`,
      );
    }
    if (!startupErrorShown) {
      startupErrorShown = true;
      dialog.showErrorBox(
        "AIEOS 引擎启动失败",
        `${message}\n\n日志：${engine.logPath}`,
      );
    }
  }
}

async function reloadWindowsAfterRestart(): Promise<void> {
  for (const win of BrowserWindow.getAllWindows()) {
    if (win.isDestroyed()) continue;
    const currentUrl = win.webContents.getURL();
    if (currentUrl.startsWith("aieos://")) {
      win.reload();
    } else if (win === mainWindow) {
      await win.loadURL(AIEOS_APP_URL);
    }
  }
}

async function restartEngine(
  options: { reload?: boolean } = {},
): Promise<{
  ok: boolean;
  error?: string;
  status?: EngineSnapshot;
}> {
  if (!engine) {
    return { ok: false, error: "引擎管理器未初始化" };
  }
  try {
    await engine.restart();
    if (options.reload !== false) {
      await reloadWindowsAfterRestart();
    }
    return { ok: true, status: engine.snapshot() };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return { ok: false, error: message, status: engine.snapshot() };
  }
}

function registerIpcHandlers(): void {
  ipcMain.handle("desktop:get-status", () => {
    return engine?.snapshot() ?? null;
  });

  ipcMain.handle("desktop:restart-engine", async () => {
    return restartEngine({ reload: false });
  });

  ipcMain.handle(
    "desktop:choose-directory",
    async (_event, rawOptions: unknown) => {
      const options = (rawOptions && typeof rawOptions === "object")
        ? rawOptions as Record<string, unknown>
        : {};
      const title = typeof options.title === "string" && options.title.trim()
        ? options.title.trim()
        : "选择工作目录";
      const defaultPath = typeof options.defaultPath === "string"
        && options.defaultPath.trim()
        ? options.defaultPath.trim()
        : projectRoot;
      const dialogOptions = {
        title,
        defaultPath,
        properties: ["openDirectory", "createDirectory"] as Array<
          "openDirectory" | "createDirectory"
        >,
      };
      const result = mainWindow
        ? await dialog.showOpenDialog(mainWindow, dialogOptions)
        : await dialog.showOpenDialog(dialogOptions);
      if (result.canceled || !result.filePaths.length) {
        return { ok: false, canceled: true };
      }
      return { ok: true, path: result.filePaths[0] };
    },
  );

  ipcMain.handle("desktop:open-path", async (_event, rawPath: unknown) => {
    if (typeof rawPath !== "string" || !path.isAbsolute(rawPath)) {
      return { ok: false, error: "invalid_path" };
    }
    const error = await shell.openPath(rawPath);
    return error ? { ok: false, error } : { ok: true };
  });

  ipcMain.handle(
    "desktop:show-item-in-folder",
    async (_event, rawPath: unknown) => {
      if (typeof rawPath !== "string" || !path.isAbsolute(rawPath)) {
        return { ok: false, error: "invalid_path" };
      }
      shell.showItemInFolder(rawPath);
      return { ok: true };
    },
  );

  ipcMain.handle(
    "desktop:open-external",
    async (_event, rawUrl: unknown) => {
      if (typeof rawUrl !== "string") {
        return { ok: false, error: "invalid_url" };
      }
      try {
        const parsed = new URL(rawUrl);
        if (!["http:", "https:", "mailto:"].includes(parsed.protocol)) {
          return { ok: false, error: "unsupported_protocol" };
        }
      } catch (_error) {
        return { ok: false, error: "invalid_url" };
      }
      await shell.openExternal(rawUrl);
      return { ok: true };
    },
  );
}

async function handleMenuRestart(): Promise<void> {
  const result = await restartEngine({ reload: true });
  if (!result.ok) {
    const message = result.error || "重启失败";
    if (mainWindow && !mainWindow.isDestroyed()) {
      await dialog.showMessageBox(mainWindow, {
        type: "error",
        title: "重启 AIEOS 引擎失败",
        message,
      });
    } else {
      dialog.showErrorBox("重启 AIEOS 引擎失败", message);
    }
  }
}

async function boot(): Promise<void> {
  projectRoot = resolveProjectRoot({
    resourcesPath: process.resourcesPath,
    moduleDir: __dirname,
  });
  const staticDir = path.join(projectRoot, "ui", "static");
  engineEvents = new EngineEventStream();
  engineEvents.on("event", (event: EngineIncomingEvent) => {
    handleIncomingEvent(event);
  });
  engine = new EngineManager({ projectRoot });

  engine.on("status", (snapshot: EngineSnapshot) => {
    if (snapshot.status === "running") {
      wasRunning = true;
      startupErrorShown = false;
      if (engine?.baseUrl) engineEvents?.connect(engine.baseUrl);
    } else {
      engineEvents?.disconnect();
      if (snapshot.status === "stopped" || snapshot.status === "failed") {
        seenQuestionKeys = new Set();
        updateDockBadge({ activity_unread: 0, pending_questions: [] });
      }
      if (
        snapshot.status === "failed"
        && wasRunning
        && !quitting
        && !startupErrorShown
      ) {
        wasRunning = false;
        startupErrorShown = true;
        dialog.showErrorBox(
          "AIEOS 引擎已停止",
          `${snapshot.error || "引擎异常退出"}\n\n日志：${snapshot.logPath}`,
        );
      }
    }
    broadcastStatus(snapshot);
    updateTrayMenu();
  });

  installProtocolHandler({
    staticDir,
    getEngineBaseUrl: () => engine?.baseUrl ?? null,
  });
  registerIpcHandlers();
  installApplicationMenu({
    projectRoot: () => projectRoot,
    logPath: () => engine?.logPath ?? "",
    onOpenMain: () => focusMainWindow(),
    onOpenForum: () => openRouteWindow("/static/forum.html"),
    onOpenLifeLog: () => openRouteWindow("/static/life-log.html"),
    onRestartEngine: () => {
      void handleMenuRestart();
    },
  });
  setupTray();

  const win = createMainWindow(undefined, {
    placeholder: "正在启动 Python 引擎，首次启动可能需要几秒…",
    restoreState: true,
  });
  await startEngineAndLoad(win);
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    focusMainWindow();
  });

  app.whenReady().then(() => {
    void boot();
  });

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      focusMainWindow();
    }
  });

  app.on("window-all-closed", () => {
    if (process.platform !== "darwin") {
      app.quit();
    }
  });

  app.on("before-quit", (event) => {
    quitting = true;
    engineEvents?.disconnect();
    if (!engine || stoppedForQuit) return;
    event.preventDefault();
    if (stoppingForQuit) return;
    stoppingForQuit = true;
    void engine.stop().finally(() => {
      stoppedForQuit = true;
      app.quit();
    });
  });

  process.on("SIGTERM", () => {
    app.quit();
  });
  process.on("SIGINT", () => {
    app.quit();
  });
}
