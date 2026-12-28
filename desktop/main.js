"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { app, BrowserWindow, dialog, ipcMain, nativeTheme, screen, shell } = require("electron");
const { BackendManager } = require("./backend");
const { SecretVault } = require("./secrets");
const { createAppTray } = require("./tray");
const { shouldProceedWake } = require("./wake_check");
const {
  setupAutoUpdater,
  checkForUpdates,
  installDownloadedUpdate,
  setAutoUpdateEnabled,
  getUpdateStatus,
} = require("./updater");

const STATE_FILE = () => path.join(app.getPath("userData"), "desktop-state.json");
const REPO_ROOT = path.resolve(__dirname, "..");

let mainWindow = null;
let tray = null;
let backend = null;
let vault = null;
let backendOrigin = "";
let closeDialogOpen = false;

function extractWorkspaceArg(argv) {
  if (!Array.isArray(argv)) return "";
  const startIdx = app.isPackaged ? 1 : 2;
  for (let i = startIdx; i < argv.length; i++) {
    const raw = String(argv[i] || "").trim().replace(/^["']|["']$/g, "");
    if (!raw || raw.startsWith("-") || raw === ".") continue;
    try {
      const resolved = path.resolve(raw);
      if (fs.existsSync(resolved) && fs.statSync(resolved).isDirectory()) {
        return resolved;
      }
    } catch (_) {}
  }
  return "";
}
let isQuitting = false;
let trayTipShown = false;
let currentWorkspace = "";
const START_HIDDEN = process.argv.includes("--hidden");
const WAKE_CHECK = process.argv.includes("--wake-check");

function getOpenAtLogin() {
  try {
    if (app.isPackaged && typeof app.getLoginItemSettings === "function") {
      return Boolean(app.getLoginItemSettings().openAtLogin);
    }
  } catch (_) {}
  return Boolean(loadState().openAtLogin);
}

function setOpenAtLogin(enabled) {
  const on = Boolean(enabled);
  saveState({ openAtLogin: on });
  try {
    if (app.isPackaged && typeof app.setLoginItemSettings === "function") {
      app.setLoginItemSettings({
        openAtLogin: on,
        args: ["--hidden"],
      });
    }
  } catch (err) {
    console.error("[desktop] setLoginItemSettings failed:", err);
  }
  return getOpenAtLogin();
}

function loadState() {
  try {
    const raw = fs.readFileSync(STATE_FILE(), "utf8");
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (_) {
    return {};
  }
}

function saveState(patch) {
  const prev = loadState();
  const next = { ...prev, ...patch };
  try {
    fs.mkdirSync(path.dirname(STATE_FILE()), { recursive: true });
    fs.writeFileSync(STATE_FILE(), JSON.stringify(next, null, 2), "utf8");
  } catch (_) {}
}

function clampBounds(bounds) {
  const fallback = { width: 1360, height: 860 };
  if (!bounds || typeof bounds.width !== "number" || typeof bounds.height !== "number") {
    return fallback;
  }
  const width = Math.max(960, Math.min(bounds.width, 3840));
  const height = Math.max(620, Math.min(bounds.height, 2160));
  if (typeof bounds.x !== "number" || typeof bounds.y !== "number") {
    return { width, height };
  }
  const visible = screen.getAllDisplays().some((d) => {
    const area = d.workArea;
    return (
      bounds.x + 80 >= area.x &&
      bounds.x <= area.x + area.width - 80 &&
      bounds.y >= area.y &&
      bounds.y <= area.y + area.height - 80
    );
  });
  return visible ? { x: bounds.x, y: bounds.y, width, height } : { width, height };
}

function isSafeHttpUrl(url) {
  return /^https?:\/\//i.test(String(url || ""));
}

function resolveAsset(filename) {
  const unpacked = path.join(
    __dirname.replace(/app\.asar([\\/]|$)/i, "app.asar.unpacked$1"),
    "assets",
    filename
  );
  if (fs.existsSync(unpacked)) return unpacked;
  return path.join(__dirname, "assets", filename);
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function toggleMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (mainWindow.isVisible() && !mainWindow.isMinimized()) {
    mainWindow.hide();
  } else {
    showMainWindow();
  }
}

function dispatchAction(type, data = {}) {
  showMainWindow();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send("desktop:action", { type, ...data });
  }
}

async function quitApp() {
  if (isQuitting) return;
  isQuitting = true;
  if (mainWindow && !mainWindow.isDestroyed()) {
    try {
      const maximized = mainWindow.isMaximized();
      const bounds = maximized ? mainWindow.getNormalBounds() : mainWindow.getBounds();
      saveState({ bounds: { ...bounds, maximized }, lastWorkspace: currentWorkspace });
    } catch (_) {}
    // Hide window immediately so clicking × feels instant rather than frozen.
    try {
      mainWindow.hide();
    } catch (_) {}
  }
  if (tray) {
    try {
      tray.destroy();
    } catch (_) {}
    tray = null;
  }
  if (backend) {
    try {
      await Promise.race([
        backend.stop(),
        new Promise((r) => setTimeout(r, 1800)),
      ]);
    } catch (_) {}
  }
  try {
    for (const win of BrowserWindow.getAllWindows()) {
      if (!win.isDestroyed()) win.destroy();
    }
  } catch (_) {}
  app.exit(0);
}

function userSettingsPath() {
  return path.join(os.homedir(), ".codelet", "settings.json");
}

function getAutoUpdate() {
  const st = loadState();
  return typeof st.autoUpdate === "boolean" ? st.autoUpdate : true;
}

function setAutoUpdate(enabled) {
  const on = Boolean(enabled);
  saveState({ autoUpdate: on });
  setAutoUpdateEnabled(on);
  return on;
}

function getCloseBehavior() {
  try {
    const p = userSettingsPath();
    if (fs.existsSync(p)) {
      const raw = JSON.parse(fs.readFileSync(p, "utf8"));
      const cb = typeof raw?.close_behavior === "string" ? raw.close_behavior.trim().toLowerCase() : "";
      if (cb === "ask" || cb === "tray" || cb === "quit") return cb;
    }
  } catch (_) {}
  const st = loadState();
  const cb = typeof st.closeBehavior === "string" ? st.closeBehavior.trim().toLowerCase() : "";
  return cb === "tray" || cb === "quit" || cb === "ask" ? cb : "ask";
}

function persistCloseBehavior(cb) {
  if (cb !== "ask" && cb !== "tray" && cb !== "quit") return;
  saveState({ closeBehavior: cb });
  try {
    const p = userSettingsPath();
    fs.mkdirSync(path.dirname(p), { recursive: true });
    let raw = {};
    if (fs.existsSync(p)) {
      const parsed = JSON.parse(fs.readFileSync(p, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) raw = parsed;
    }
    raw.close_behavior = cb;
    fs.writeFileSync(p, JSON.stringify(raw, null, 2) + "\n", "utf8");
  } catch (_) {}
}

const PALETTE_CHROME = {
  warm:   { dark: { bg: "#141311", sym: "#aba498" }, light: { bg: "#f3efe9", sym: "#5f5a52" } },
  indigo: { dark: { bg: "#0e0f12", sym: "#9aa0b0" }, light: { bg: "#f0f2f6", sym: "#535a6e" } },
  nordic: { dark: { bg: "#151820", sym: "#a5b0c2" }, light: { bg: "#eaeef4", sym: "#535e70" } },
  sage:   { dark: { bg: "#111312", sym: "#a1aba5" }, light: { bg: "#eff1ef", sym: "#525b56" } },
};

function resolveChromeColors(theme, palette, overrideBg, overrideSym) {
  const palKey = Object.prototype.hasOwnProperty.call(PALETTE_CHROME, palette) ? palette : "warm";
  const isDark = theme === "light" ? false : (theme === "dark" ? true : nativeTheme.shouldUseDarkColors);
  const fallback = PALETTE_CHROME[palKey][isDark ? "dark" : "light"];
  const hexRe = /^#[0-9a-f]{6}$/i;
  return {
    isDark,
    palette: palKey,
    bg: hexRe.test(String(overrideBg || "").trim()) ? String(overrideBg).trim() : fallback.bg,
    sym: hexRe.test(String(overrideSym || "").trim()) ? String(overrideSym).trim() : fallback.sym,
  };
}

function registerIpc() {
  ipcMain.handle("desktop:pick-workspace", async (_event, defaultPath) => {
    const startDir =
      defaultPath && fs.existsSync(defaultPath)
        ? defaultPath
        : currentWorkspace && fs.existsSync(currentWorkspace)
          ? currentWorkspace
          : os.homedir();
    const res = await dialog.showOpenDialog(mainWindow, {
      title: "选择工作区目录",
      defaultPath: startDir,
      properties: ["openDirectory", "createDirectory"],
    });
    if (res.canceled || !res.filePaths || !res.filePaths.length) {
      return null;
    }
    const chosen = res.filePaths[0];
    currentWorkspace = chosen;
    saveState({ lastWorkspace: chosen });
    return chosen;
  });

  ipcMain.handle("desktop:save-markdown", async (_event, { filename, content }) => {
    const baseDir = currentWorkspace && fs.existsSync(currentWorkspace)
      ? currentWorkspace
      : app.getPath("documents");
    const res = await dialog.showSaveDialog(mainWindow, {
      title: "导出对话记录",
      defaultPath: path.join(baseDir, filename || "transcript.md"),
      filters: [
        { name: "Markdown", extensions: ["md"] },
        { name: "All Files", extensions: ["*"] },
      ],
    });
    if (res.canceled || !res.filePath) {
      return { ok: false, canceled: true };
    }
    try {
      fs.writeFileSync(res.filePath, String(content ?? ""), "utf8");
      return { ok: true, canceled: false, path: res.filePath };
    } catch (err) {
      return { ok: false, canceled: false, error: err.message };
    }
  });

  ipcMain.handle("desktop:open-external", async (_event, url) => {
    if (!isSafeHttpUrl(url)) return false;
    await shell.openExternal(url);
    return true;
  });

  ipcMain.handle("desktop:reveal-path", async (_event, targetPath) => {
    if (!targetPath || !fs.existsSync(targetPath)) return false;
    const stat = fs.statSync(targetPath);
    if (stat.isDirectory()) {
      await shell.openPath(targetPath);
    } else {
      shell.showItemInFolder(targetPath);
    }
    return true;
  });

  ipcMain.on("desktop:set-title", (_event, title) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setTitle(String(title || "codelet"));
    }
  });

  ipcMain.on("desktop:set-branding", (_event, branding) => {
    // Plugins can rebrand the app (ctx.set_branding); keep the tray tooltip in sync.
    const name = String((branding && branding.app_name) || "codelet").slice(0, 40);
    if (tray && !tray.isDestroyed()) {
      tray.setToolTip(name === "codelet" ? "codelet — Local AI Coding Workbench" : name);
    }
  });

  ipcMain.on("desktop:set-theme", (_event, payload) => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    const isObj = payload && typeof payload === "object";
    const themeStr = isObj ? String(payload.theme || "").toLowerCase() : String(payload || "").toLowerCase();
    const palStr = isObj ? String(payload.palette || "warm").toLowerCase() : (loadState().palette || "warm");
    const c = resolveChromeColors(themeStr, palStr, isObj ? payload.bgColor : "", isObj ? payload.symbolColor : "");
    saveState({ theme: themeStr === "light" || themeStr === "dark" ? themeStr : "", palette: c.palette });
    try {
      if (process.platform !== "darwin" && typeof mainWindow.setTitleBarOverlay === "function") {
        mainWindow.setTitleBarOverlay({
          color: c.bg,
          symbolColor: c.sym,
          height: 34,
        });
      }
      if (typeof mainWindow.setBackgroundColor === "function") {
        mainWindow.setBackgroundColor(c.bg);
      }
    } catch (_) {}
  });

  ipcMain.on("desktop:workspace-changed", (_event, cwd) => {
    if (cwd && typeof cwd === "string") {
      currentWorkspace = cwd;
      saveState({ lastWorkspace: cwd });
    }
  });

  ipcMain.handle("desktop:quit", async () => {
    await quitApp();
    return true;
  });

  ipcMain.handle("desktop:version", () => app.getVersion());
  ipcMain.handle("desktop:check-updates", () => checkForUpdates(app, { manual: true }));
  ipcMain.handle("desktop:install-update", () => installDownloadedUpdate());
  ipcMain.handle("desktop:update-status", () => getUpdateStatus());

  ipcMain.handle("desktop:get-prefs", () => ({
    closeBehavior: getCloseBehavior(),
    openAtLogin: getOpenAtLogin(),
    autoUpdate: getAutoUpdate(),
  }));

  ipcMain.handle("desktop:set-prefs", (_event, patch) => {
    if (patch && typeof patch.closeBehavior === "string") {
      const cb = patch.closeBehavior.trim().toLowerCase();
      if (cb === "ask" || cb === "tray" || cb === "quit") {
        persistCloseBehavior(cb);
      }
    }
    if (patch && typeof patch.openAtLogin === "boolean") {
      setOpenAtLogin(patch.openAtLogin);
    }
    if (patch && typeof patch.autoUpdate === "boolean") {
      setAutoUpdate(patch.autoUpdate);
    }
    return {
      ok: true,
      closeBehavior: getCloseBehavior(),
      openAtLogin: getOpenAtLogin(),
      autoUpdate: getAutoUpdate(),
    };
  });

  ipcMain.handle("desktop:vault-info", () => {
    const available = vault ? vault.isAvailable() : false;
    return {
      available,
      storage: available ? (process.platform === "win32" ? "dpapi" : "os-keychain") : "unavailable",
      keys: vault ? vault.listSecretNames() : [],
    };
  });

  ipcMain.handle("desktop:save-secret", (_event, payload) => {
    if (!vault) return { ok: false, error: "Secret vault not initialized." };
    return vault.setSecret(payload?.name, payload?.value);
  });

  ipcMain.handle("desktop:delete-secret", (_event, name) => {
    if (!vault) return { ok: false, error: "Secret vault not initialized." };
    return vault.deleteSecret(name);
  });
}

function createWindow() {
  const saved = loadState();
  const bounds = clampBounds(saved.bounds);
  const iconFile = process.platform === "win32" ? "icon.ico" : "icon.png";
  const chrome = resolveChromeColors(saved.theme || "", saved.palette || "warm", "", "");
  const initBg = chrome.bg;
  const initSym = chrome.sym;

  mainWindow = new BrowserWindow({
    ...bounds,
    minWidth: 640,
    minHeight: 540,
    show: false,
    title: "codelet",
    icon: resolveAsset(iconFile),
    backgroundColor: initBg,
    titleBarStyle: process.platform === "darwin" ? "hiddenInset" : "hidden",
    ...(process.platform !== "darwin"
      ? {
          titleBarOverlay: {
            color: initBg,
            symbolColor: initSym,
            height: 34,
          },
        }
      : {}),
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  if (saved.bounds && saved.bounds.maximized) {
    mainWindow.maximize();
  }

  mainWindow.once("ready-to-show", () => {
    if (!START_HIDDEN) {
      mainWindow.show();
    }
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isSafeHttpUrl(url)) shell.openExternal(url);
    return { action: "deny" };
  });

  mainWindow.webContents.on("will-navigate", (event, url) => {
    if (backendOrigin && url.startsWith(backendOrigin)) return;
    if (!backendOrigin && url.startsWith("file://")) return;
    event.preventDefault();
    if (isSafeHttpUrl(url)) shell.openExternal(url);
  });

  // Prevent mouse side buttons (Back/Forward) from navigating back to splash.html.
  mainWindow.on("app-command", (event, cmd) => {
    if (cmd === "browser-backward" || cmd === "browser-forward") {
      event.preventDefault();
    }
  });

  function hideToTray() {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    mainWindow.hide();
    if (!trayTipShown && tray && process.platform === "win32") {
      trayTipShown = true;
      try {
        tray.displayBalloon({
          iconType: "info",
          title: "codelet 仍在后台运行",
          content: "窗口已最小化到系统托盘。点击托盘图标可重新打开，右键可退出。",
        });
      } catch (_) {}
    }
  }

  mainWindow.on("close", (event) => {
    if (isQuitting) return;
    event.preventDefault();
    const maximized = mainWindow.isMaximized();
    const b = maximized ? mainWindow.getNormalBounds() : mainWindow.getBounds();
    saveState({ bounds: { ...b, maximized }, lastWorkspace: currentWorkspace });

    const behavior = getCloseBehavior();
    if (behavior === "tray") {
      hideToTray();
      return;
    }
    if (behavior === "quit") {
      quitApp();
      return;
    }

    if (closeDialogOpen) return;
    closeDialogOpen = true;
    dialog.showMessageBox(mainWindow, {
      type: "question",
      title: "关闭 codelet",
      message: "关闭窗口时希望如何处理？",
      detail: "最小化到系统托盘可保持后台常驻以便秒开；你随时可以在「设置 → 通用」中更改此行为。",
      buttons: ["最小化到托盘", "直接退出", "取消"],
      defaultId: 0,
      cancelId: 2,
      checkboxLabel: "记住我的选择（以后不再提示）",
      checkboxChecked: false,
    }).then((res) => {
      closeDialogOpen = false;
      if (res.response === 0) {
        if (res.checkboxChecked) persistCloseBehavior("tray");
        hideToTray();
      } else if (res.response === 1) {
        if (res.checkboxChecked) persistCloseBehavior("quit");
        quitApp();
      }
    }).catch(() => {
      closeDialogOpen = false;
    });
  });

  mainWindow.loadFile(path.join(__dirname, "splash.html"), {
    query: { theme: chrome.isDark ? "dark" : "light", palette: chrome.palette },
  });
}

function startBackendEarly() {
  const saved = loadState();
  const cliWorkspace = extractWorkspaceArg(process.argv);
  const initialWorkspace = cliWorkspace
    ? cliWorkspace
    : saved.lastWorkspace && fs.existsSync(saved.lastWorkspace)
      ? saved.lastWorkspace
      : app.isPackaged
        ? os.homedir()
        : REPO_ROOT;
  currentWorkspace = initialWorkspace;
  if (cliWorkspace) saveState({ lastWorkspace: cliWorkspace });

  backend = new BackendManager({
    isPackaged: app.isPackaged,
    repoRoot: REPO_ROOT,
    resourcesPath: process.resourcesPath,
  });

  const secretEnv = vault ? vault.getDecryptedEnv() : {};
  const promise = backend.start({
    workspace: initialWorkspace,
    secretEnv,
    onUnexpectedExit: (code, logs) => {
      if (isQuitting) return;
      dialog.showErrorBox(
        "codelet 后端意外退出",
        `后端进程已退出 (code=${code})。\n\n${logs || "(无日志)"}`
      );
    },
  });
  return { saved, promise };
}

async function finishLoadBackend({ saved, promise }) {
  try {
    const info = await promise;
    backendOrigin = info.origin;
    if (mainWindow && !mainWindow.isDestroyed()) {
      // Clear HTTP disk cache only when app version changed to keep cold starts fast.
      const curVer = app.getVersion();
      if (saved.lastCachedVersion !== curVer) {
        await mainWindow.webContents.session.clearCache().catch(() => {});
        saveState({ lastCachedVersion: curVer });
      }
      await mainWindow.loadURL(info.entryUrl);
      // Drop splash.html from navigation history so Back can never return to it.
      try {
        if (mainWindow.webContents.navigationHistory && typeof mainWindow.webContents.navigationHistory.clear === "function") {
          mainWindow.webContents.navigationHistory.clear();
        } else if (typeof mainWindow.webContents.clearHistory === "function") {
          mainWindow.webContents.clearHistory();
        }
      } catch (_) {}
    }
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents
        .executeJavaScript(`window.__setSplashError && window.__setSplashError(${JSON.stringify(msg)});`)
        .catch(() => {});
    }
  }
}

if (process.platform === "win32") {
  app.setAppUserModelId("io.github.gjq00.codelet");
}

const wakeBlocked = WAKE_CHECK && !shouldProceedWake().shouldWake;
if (wakeBlocked) {
  app.exit(0);
} else {
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", (_event, commandLine) => {
    const silent = Array.isArray(commandLine) && commandLine.includes("--hidden");
    if (!silent) showMainWindow();
    const targetDir = extractWorkspaceArg(commandLine);
    if (targetDir) {
      currentWorkspace = targetDir;
      saveState({ lastWorkspace: targetDir });
      dispatchAction("open-workspace", { path: targetDir });
    }
  });

  app.whenReady().then(async () => {
    vault = new SecretVault(app.getPath("userData"));
    // Spawn Python backend immediately so it boots in parallel with Electron window & tray creation.
    const backendBoot = startBackendEarly();
    registerIpc();
    createWindow();

    const trayIcon = resolveAsset(process.platform === "win32" ? "icon.ico" : "tray.png");
    tray = createAppTray({
      iconPath: trayIcon,
      onToggleWindow: () => toggleMainWindow(),
      onNewChat: () => dispatchAction("new-chat"),
      onPickWorkspace: () => dispatchAction("pick-workspace"),
      onOpenWorkspaceFolder: () => {
        const target = currentWorkspace && fs.existsSync(currentWorkspace) ? currentWorkspace : os.homedir();
        shell.openPath(target);
      },
      onOpenSettings: () => dispatchAction("open-settings"),
      onCheckUpdates: () => checkForUpdates(app, { manual: true }),
      onQuit: () => quitApp(),
    });

    await finishLoadBackend(backendBoot);

    // Defer auto-updater wiring until after first paint so it never competes with cold boot.
    setTimeout(() => {
      if (isQuitting) return;
      setupAutoUpdater({
        app,
        getMainWindow: () => mainWindow,
        getTray: () => tray,
        autoUpdate: getAutoUpdate(),
        onStatus: (status) => {
          if (mainWindow && !mainWindow.isDestroyed()) {
            mainWindow.webContents.send("desktop:action", { type: "update-status", ...status });
          }
        },
        beforeQuitAndInstall: async () => {
          isQuitting = true;
          if (tray) {
            try { tray.destroy(); } catch (_) {}
            tray = null;
          }
          if (backend) {
            try { await backend.stop(); } catch (_) {}
          }
        },
      });
    }, 1500);
  });

  app.on("before-quit", (event) => {
    if (!isQuitting) {
      event.preventDefault();
      quitApp();
    }
  });

  app.on("window-all-closed", (event) => {
    // Keep alive in system tray until explicit quit.
    if (!isQuitting) {
      event.preventDefault();
    }
  });
}
}
