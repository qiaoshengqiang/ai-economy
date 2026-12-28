import {
  app,
  Menu,
  shell,
  type MenuItemConstructorOptions,
} from "electron";

export interface MenuOptions {
  projectRoot: () => string;
  logPath: () => string;
  onOpenMain: () => void;
  onOpenForum: () => void;
  onOpenLifeLog: () => void;
  onRestartEngine: () => void;
}

export function installApplicationMenu(options: MenuOptions): void {
  const isMac = process.platform === "darwin";
  const openProject = () => {
    void shell.openPath(options.projectRoot());
  };
  const openLog = () => {
    void shell.openPath(options.logPath());
  };

  const template: MenuItemConstructorOptions[] = [];
  if (isMac) {
    template.push({
      label: app.name,
      submenu: [
        { role: "about" },
        { type: "separator" },
        {
          label: "重启 AIEOS 引擎",
          click: () => options.onRestartEngine(),
        },
        { label: "打开项目目录", click: openProject },
        { label: "打开引擎日志", click: openLog },
        { type: "separator" },
        { role: "services" },
        { type: "separator" },
        { role: "hide" },
        { role: "hideOthers" },
        { role: "unhide" },
        { type: "separator" },
        { role: "quit" },
      ],
    });
  }

  template.push({
    label: "编辑",
    submenu: [
      { role: "undo" },
      { role: "redo" },
      { type: "separator" },
      { role: "cut" },
      { role: "copy" },
      { role: "paste" },
      { role: "pasteAndMatchStyle" },
      { role: "delete" },
      { role: "selectAll" },
    ],
  });

  template.push({
    label: "视图",
    submenu: [
      { role: "reload" },
      { role: "forceReload" },
      { role: "toggleDevTools" },
      { type: "separator" },
      { role: "resetZoom" },
      { role: "zoomIn" },
      { role: "zoomOut" },
      { type: "separator" },
      { role: "togglefullscreen" },
    ],
  });

  template.push({
    label: "窗口",
    submenu: [
      { label: "显示主窗口", click: () => options.onOpenMain() },
      { label: "讨论区", click: () => options.onOpenForum() },
      { label: "生活日志", click: () => options.onOpenLifeLog() },
      { type: "separator" },
      { role: "minimize" },
      { role: "zoom" },
      ...(isMac
        ? [
            { type: "separator" as const },
            { role: "front" as const },
          ]
        : [{ role: "close" as const }]),
    ],
  });

  template.push({
    label: "引擎",
    submenu: [
      {
        label: "重启引擎",
        click: () => options.onRestartEngine(),
      },
      { label: "打开引擎日志", click: openLog },
      { label: "打开项目目录", click: openProject },
    ],
  });

  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}
