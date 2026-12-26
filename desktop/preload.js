"use strict";

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("codeletDesktop", {
  isDesktop: true,
  platform: process.platform,
  pickWorkspaceDir: (defaultPath) =>
    ipcRenderer.invoke("desktop:pick-workspace", defaultPath || ""),
  saveMarkdown: (filename, content) =>
    ipcRenderer.invoke("desktop:save-markdown", {
      filename: filename || "transcript.md",
      content: String(content ?? ""),
    }),
  openExternal: (url) => ipcRenderer.invoke("desktop:open-external", String(url || "")),
  revealPath: (targetPath) => ipcRenderer.invoke("desktop:reveal-path", String(targetPath || "")),
  setTitle: (title) => ipcRenderer.send("desktop:set-title", String(title || "codelet")),
  setBranding: (branding) =>
    ipcRenderer.send("desktop:set-branding", {
      app_name: String((branding && branding.app_name) || "codelet").slice(0, 40),
    }),
  setTheme: (theme) => {
    if (theme && typeof theme === "object") {
      ipcRenderer.send("desktop:set-theme", {
        theme: String(theme.theme || "dark"),
        palette: String(theme.palette || "warm"),
        bgColor: typeof theme.bgColor === "string" ? theme.bgColor : "",
        symbolColor: typeof theme.symbolColor === "string" ? theme.symbolColor : "",
      });
    } else {
      ipcRenderer.send("desktop:set-theme", String(theme || "dark"));
    }
  },
  reportWorkspace: (cwd) => ipcRenderer.send("desktop:workspace-changed", String(cwd || "")),
  quitApp: () => ipcRenderer.invoke("desktop:quit"),
  getVersion: () => ipcRenderer.invoke("desktop:version"),
  checkForUpdates: () => ipcRenderer.invoke("desktop:check-updates"),
  installUpdate: () => ipcRenderer.invoke("desktop:install-update"),
  getUpdateStatus: () => ipcRenderer.invoke("desktop:update-status"),
  getDesktopPrefs: () => ipcRenderer.invoke("desktop:get-prefs"),
  setDesktopPrefs: (patch) => ipcRenderer.invoke("desktop:set-prefs", patch || {}),
  getVaultInfo: () => ipcRenderer.invoke("desktop:vault-info"),
  saveSecret: (name, value) =>
    ipcRenderer.invoke("desktop:save-secret", {
      name: String(name || ""),
      value: String(value ?? ""),
    }),
  deleteSecret: (name) => ipcRenderer.invoke("desktop:delete-secret", String(name || "")),
  onAction: (callback) => {
    if (typeof callback !== "function") return () => {};
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("desktop:action", listener);
    return () => ipcRenderer.removeListener("desktop:action", listener);
  },
});
