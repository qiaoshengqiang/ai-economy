"""Electron 桌面壳 Phase 0 结构与边界守卫（不启动 Electron / 不调 LLM）。"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_desktop_package_and_scripts():
    pkg = json.loads(_read("desktop/package.json"))
    assert pkg["main"] == "dist/main/main.js"
    assert "build" in pkg["scripts"]
    assert "dev" in pkg["scripts"]
    assert "electron" in pkg["devDependencies"]
    assert "typescript" in pkg["devDependencies"]
    # 配置仓库根 .gitignore，避免 node_modules / 编译产物进入版本控制
    ignore = _read(".gitignore")
    assert "desktop/node_modules/" in ignore
    assert "desktop/dist/" in ignore


def test_desktop_renderer_is_sandboxed_and_uses_app_protocol():
    main = _read("desktop/src/main/main.ts")
    protocol = _read("desktop/src/main/protocol.ts")
    preload = _read("desktop/src/preload/preload.ts")

    assert "contextIsolation: true" in main
    assert "nodeIntegration: false" in main
    assert "sandbox: true" in main
    assert 'const SCHEME = "aieos"' in protocol
    assert "AIEOS_APP_URL" in main
    assert "protocol.registerSchemesAsPrivileged" in protocol
    assert "net.fetch" in protocol
    assert "startsWith(root + path.sep)" in protocol
    # Preload 只暴露白名单桥，不暴露 ipcRenderer / node API
    assert 'contextBridge.exposeInMainWorld("aieosDesktop"' in preload
    assert "ipcRenderer" in preload
    assert "require('fs')" not in preload and 'require("fs")' not in preload


def test_desktop_windows_reuse_main_and_secondary_windows():
    main = _read("desktop/src/main/main.ts")

    assert "requestSingleInstanceLock" in main
    assert "secondaryWindows" in main
    assert "createMainWindow" in main
    assert "openSecondaryWindow" in main
    # 不允许 window.open 无脑新建窗口（曾导致重复的首页窗口）。
    assert "createAppWindow(url)" not in main
    assert "win !== mainWindow && isMainRoute(parsed)" in main


def test_desktop_close_window_shows_background_notice():
    main = _read("desktop/src/main/main.ts")

    assert "showCloseNotice" in main
    assert "AIEOS 将继续在后台运行" in main
    assert "继续后台运行" in main
    assert "退出 AIEOS" in main
    assert "不再提示" in main
    assert "close-notice.json" in main


def test_desktop_engine_supervisor_and_native_bridge():
    engine = _read("desktop/src/main/engine.ts")
    main = _read("desktop/src/main/main.ts")
    preload = _read("desktop/src/preload/preload.ts")
    app_js = _read("ui/static/app.js")

    assert '"-m", "ui.server"' in engine
    assert '"--host", "127.0.0.1"' in engine
    assert "findFreePort" in engine
    assert "attachExisting" in engine
    assert "/api/health" in engine
    assert "/api/state" in engine
    assert 'child.kill("SIGINT")' in engine
    assert 'child.kill("SIGTERM")' in engine
    assert 'child.kill("SIGKILL")' in engine
    assert "before-quit" in main
    assert "desktop:choose-directory" in main
    assert "desktop:engine-event" in main
    assert "EngineEventStream" in main
    assert "onEngineEvent" in preload
    assert "setBadge" in main
    assert "trayTemplate.png" in main
    # 浏览器模式仍保留原目录选择器；桌面模式优先原生选择
    assert "window.aieosDesktop" in app_js
    assert "desktop.chooseDirectory" in app_js
    assert "onEngineEvent" in app_js
    assert "repoPickerModal.hidden = false" in app_js
