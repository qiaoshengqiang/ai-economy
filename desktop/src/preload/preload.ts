import { contextBridge, ipcRenderer } from "electron";

const bridge = {
  platform: process.platform,

  getStatus: () => ipcRenderer.invoke("desktop:get-status"),

  restartEngine: () => ipcRenderer.invoke("desktop:restart-engine"),

  chooseDirectory: (options?: {
    title?: string;
    defaultPath?: string;
  }) => ipcRenderer.invoke("desktop:choose-directory", options || {}),

  openPath: (targetPath: string) =>
    ipcRenderer.invoke("desktop:open-path", targetPath),

  showItemInFolder: (targetPath: string) =>
    ipcRenderer.invoke("desktop:show-item-in-folder", targetPath),

  openExternal: (url: string) =>
    ipcRenderer.invoke("desktop:open-external", url),

  onEngineStatus: (
    callback: (status: unknown) => void,
  ): (() => void) => {
    const listener = (_event: unknown, status: unknown) => {
      callback(status);
    };
    ipcRenderer.on("desktop:engine-status", listener);
    return () => {
      ipcRenderer.removeListener("desktop:engine-status", listener);
    };
  },

  onEngineEvent: (
    callback: (event: unknown) => void,
  ): (() => void) => {
    const listener = (_event: unknown, payload: unknown) => {
      callback(payload);
    };
    ipcRenderer.on("desktop:engine-event", listener);
    return () => {
      ipcRenderer.removeListener("desktop:engine-event", listener);
    };
  },
};

contextBridge.exposeInMainWorld("aieosDesktop", bridge);
