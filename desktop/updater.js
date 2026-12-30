"use strict";

const fs = require("fs");
const path = require("path");

let shell = null;
try {
  ({ shell } = require("electron"));
} catch (_) {
  shell = null;
}

const RELEASES_URL = "https://github.com/muamuauh/codelet/releases";
const INITIAL_CHECK_DELAY_MS = 8000;
const PERIODIC_CHECK_INTERVAL_MS = 4 * 60 * 60 * 1000; // 4 hours
const MAX_LOG_BYTES = 256 * 1024;
const DEFAULT_UPDATE_CONFIG_YML = [
  "owner: muamuauh",
  "repo: codelet",
  "provider: github",
  "updaterCacheDirName: codelet-desktop-updater",
  "",
].join("\n");

let updater = null;
let initialized = false;
let autoUpdateEnabled = true;
let manualCheckPending = false;
let isDownloading = false;
let downloadedVersion = "";
let targetVersion = "";
let lastStatus = { state: "idle", version: "", percent: 0 };
let lastError = "";
let lastCheckedAt = "";
let logFilePath = "";
let initialTimer = null;
let periodicTimer = null;
let boundApp = null;
let getParentWindow = () => null;
let getAppTray = () => null;
let emitStatus = () => {};
let requestAppQuitForInstall = null;

function _appendLog(level, msg) {
  if (!logFilePath) return;
  try {
    fs.mkdirSync(path.dirname(logFilePath), { recursive: true });
    try {
      const st = fs.statSync(logFilePath);
      if (st.size > MAX_LOG_BYTES) {
        const tail = fs.readFileSync(logFilePath, "utf8").slice(-Math.floor(MAX_LOG_BYTES / 2));
        fs.writeFileSync(logFilePath, tail, "utf8");
      }
    } catch (_) {}
    const line = `[${new Date().toISOString()}] [${level}] ${String(msg || "")}\n`;
    fs.appendFileSync(logFilePath, line, "utf8");
  } catch (_) {}
}

function _createUpdaterLogger() {
  const fmt = (args) => args.map((a) => {
    if (a instanceof Error) return a.stack || a.message;
    if (typeof a === "object" && a !== null) {
      try { return JSON.stringify(a); } catch (_) { return String(a); }
    }
    return String(a);
  }).join(" ");
  return {
    info: (...args) => _appendLog("INFO", fmt(args)),
    warn: (...args) => _appendLog("WARN", fmt(args)),
    error: (...args) => _appendLog("ERROR", fmt(args)),
    debug: (...args) => _appendLog("DEBUG", fmt(args)),
  };
}

function _ensureUpdateConfig(app, au, resourcesPathOverride = null) {
  const resPath = resourcesPathOverride !== null ? resourcesPathOverride : process.resourcesPath;
  const bundledPath = resPath ? path.join(resPath, "app-update.yml") : "";
  if (bundledPath && fs.existsSync(bundledPath)) {
    return bundledPath;
  }
  if (!app || typeof app.getPath !== "function") return "";
  try {
    const userData = app.getPath("userData");
    if (!userData) return "";
    const fallbackPath = path.join(userData, "app-update.fallback.yml");
    fs.mkdirSync(userData, { recursive: true });
    fs.writeFileSync(fallbackPath, DEFAULT_UPDATE_CONFIG_YML, "utf8");
    au.updateConfigPath = fallbackPath;
    _appendLog("WARN", `Bundled app-update.yml missing (${bundledPath || "unknown"}); using fallback config at ${fallbackPath}`);
    return fallbackPath;
  } catch (err) {
    _appendLog("ERROR", `Failed to write fallback app-update.yml: ${err && err.message ? err.message : String(err)}`);
    return "";
  }
}

function _loadUpdater() {
  if (updater !== null) return updater;
  try {
    ({ autoUpdater: updater } = require("electron-updater"));
  } catch (_) {
    updater = false;
  }
  return updater;
}

function _setProgress(fraction, tooltipText) {
  const win = getParentWindow();
  if (win && !win.isDestroyed() && typeof win.setProgressBar === "function") {
    try { win.setProgressBar(fraction); } catch (_) {}
  }
  const tr = getAppTray();
  if (tr && !tr.isDestroyed() && typeof tr.setToolTip === "function") {
    try {
      tr.setToolTip(tooltipText || "codelet — Local AI Coding Workbench");
    } catch (_) {}
  }
}

function _publishStatus(status) {
  lastStatus = { ...status };
  try {
    emitStatus(lastStatus);
  } catch (_) {}
}

function getUpdateStatus() {
  return {
    ...lastStatus,
    autoUpdate: autoUpdateEnabled,
    lastError,
    lastCheckedAt,
    logPath: logFilePath,
  };
}

function _clearTimers() {
  if (initialTimer) {
    clearTimeout(initialTimer);
    initialTimer = null;
  }
  if (periodicTimer) {
    clearInterval(periodicTimer);
    periodicTimer = null;
  }
}

function _scheduleBackgroundChecks(au) {
  _clearTimers();
  if (!autoUpdateEnabled || !au) return;
  initialTimer = setTimeout(() => {
    initialTimer = null;
    if (!autoUpdateEnabled || isDownloading || downloadedVersion) return;
    lastCheckedAt = new Date().toISOString();
    _appendLog("INFO", "Triggering initial silent update check");
    au.checkForUpdates().catch((err) => {
      const msg = err && err.message ? err.message : String(err);
      lastError = msg;
      _appendLog("ERROR", `Initial silent checkForUpdates rejected: ${msg}`);
    });
  }, INITIAL_CHECK_DELAY_MS);
  if (typeof initialTimer.unref === "function") initialTimer.unref();

  periodicTimer = setInterval(() => {
    if (!autoUpdateEnabled || isDownloading || downloadedVersion) return;
    lastCheckedAt = new Date().toISOString();
    _appendLog("INFO", "Triggering periodic silent update check");
    au.checkForUpdates().catch((err) => {
      const msg = err && err.message ? err.message : String(err);
      lastError = msg;
      _appendLog("ERROR", `Periodic silent checkForUpdates rejected: ${msg}`);
    });
  }, PERIODIC_CHECK_INTERVAL_MS);
  if (typeof periodicTimer.unref === "function") periodicTimer.unref();
}

function setAutoUpdateEnabled(enabled) {
  autoUpdateEnabled = Boolean(enabled);
  const au = _loadUpdater();
  if (au && initialized) {
    au.autoDownload = autoUpdateEnabled;
    if (autoUpdateEnabled) {
      _scheduleBackgroundChecks(au);
      // If nothing has been checked/downloaded yet, trigger a gentle silent check.
      if (!isDownloading && !downloadedVersion && lastStatus.state === "idle") {
        au.checkForUpdates().catch(() => {});
      }
    } else {
      _clearTimers();
    }
  }
  return autoUpdateEnabled;
}

async function installDownloadedUpdate() {
  const au = _loadUpdater();
  if (!au || !downloadedVersion) return { ok: false, reason: "not-downloaded" };
  _appendLog("INFO", `Installing downloaded update ${downloadedVersion} via quitAndInstall(true, true)`);
  _setProgress(-1);
  if (typeof requestAppQuitForInstall === "function") {
    await requestAppQuitForInstall();
  }
  // Silent NSIS install + auto-relaunch after update (AGY Desktop / VS Code UX).
  au.quitAndInstall(true, true);
  return { ok: true };
}

function setupAutoUpdater({
  app,
  getMainWindow,
  getTray,
  onStatus,
  beforeQuitAndInstall,
  autoUpdate = true,
  updaterOverride = null,
  resourcesPathOverride = null,
}) {
  boundApp = app;
  getParentWindow = getMainWindow;
  getAppTray = typeof getTray === "function" ? getTray : () => null;
  emitStatus = typeof onStatus === "function" ? onStatus : () => {};
  requestAppQuitForInstall = beforeQuitAndInstall;
  autoUpdateEnabled = autoUpdate !== false;
  logFilePath = "";
  if (app && typeof app.getPath === "function") {
    try {
      const userData = app.getPath("userData");
      if (userData) logFilePath = path.join(userData, "updater.log");
    } catch (_) {}
  }

  if (updaterOverride !== null) {
    updater = updaterOverride;
    initialized = false;
    isDownloading = false;
    manualCheckPending = false;
    downloadedVersion = "";
    targetVersion = "";
    lastError = "";
    lastCheckedAt = "";
    lastStatus = { state: "idle", version: "", percent: 0 };
  }

  if (!app || !app.isPackaged) return;
  const au = _loadUpdater();
  if (!au || initialized) return;
  initialized = true;

  au.logger = _createUpdaterLogger();
  _ensureUpdateConfig(app, au, resourcesPathOverride);

  au.autoDownload = autoUpdateEnabled;
  au.autoInstallOnAppQuit = true;
  au.allowPrerelease = false;
  const curVer = typeof app.getVersion === "function" ? app.getVersion() : "";
  _appendLog("INFO", `AutoUpdater initialized (version=${curVer}, autoUpdate=${autoUpdateEnabled})`);

  au.on("update-available", (info) => {
    const wasManual = manualCheckPending;
    manualCheckPending = false;
    lastError = "";
    const ver = info && info.version ? `v${info.version}` : "新版本";
    targetVersion = ver;
    _appendLog("INFO", `Update available: ${ver} (manual=${wasManual})`);
    if (downloadedVersion === ver) {
      _publishStatus({ state: "downloaded", version: ver, percent: 100, manual: wasManual });
      return;
    }
    if (isDownloading) return;

    // Silent background download (both when autoUpdate is enabled and on manual check).
    isDownloading = true;
    downloadedVersion = "";
    _publishStatus({
      state: "downloading",
      version: ver,
      percent: 0,
      transferred: 0,
      total: 0,
      bytesPerSecond: 0,
      manual: wasManual,
    });
    if (!au.autoDownload && typeof au.downloadUpdate === "function") {
      au.downloadUpdate().catch((err) => {
        isDownloading = false;
        const msg = err && err.message ? err.message : String(err);
        _setProgress(-1);
        _publishStatus({ state: "error", version: ver, message: msg, manual: wasManual });
      });
    }
  });

  au.on("download-progress", (p) => {
    const pct = Math.max(0, Math.min(100, Number(p && p.percent ? p.percent : 0)));
    const ver = targetVersion || "新版本";
    // Keep taskbar calm during silent background downloads; only update tray tooltip.
    const tr = getAppTray();
    if (tr && !tr.isDestroyed() && typeof tr.setToolTip === "function") {
      try { tr.setToolTip(`codelet — 正在后台下载更新 ${ver} (${Math.round(pct)}%)`); } catch (_) {}
    }
    _publishStatus({
      state: "downloading",
      version: ver,
      percent: pct,
      transferred: Number((p && p.transferred) || 0),
      total: Number((p && p.total) || 0),
      bytesPerSecond: Number((p && p.bytesPerSecond) || 0),
      manual: Boolean(lastStatus.manual),
    });
  });

  au.on("update-not-available", () => {
    const wasManual = manualCheckPending;
    manualCheckPending = false;
    lastError = "";
    const curVer = boundApp && typeof boundApp.getVersion === "function" ? `v${boundApp.getVersion()}` : "";
    _appendLog("INFO", `Up to date (${curVer}, manual=${wasManual})`);
    if (wasManual) {
      _publishStatus({ state: "up-to-date", version: curVer, percent: 0, manual: true });
    }
  });

  au.on("update-downloaded", (info) => {
    isDownloading = false;
    lastError = "";
    const ver = info && info.version ? `v${info.version}` : (targetVersion || "新版本");
    downloadedVersion = ver;
    _appendLog("INFO", `Update downloaded and ready: ${ver}`);
    _setProgress(-1, `codelet — ${ver} 已就绪，重启以自动更新`);
    // No intrusive OS modal popup — renderer displays top-right "重启以更新" pill.
    _publishStatus({ state: "downloaded", version: ver, percent: 100 });
  });

  au.on("error", (err) => {
    const wasManual = manualCheckPending || Boolean(lastStatus.manual);
    manualCheckPending = false;
    isDownloading = false;
    _setProgress(-1);
    const msg = err && err.message ? err.message : String(err);
    lastError = msg;
    _appendLog("ERROR", `AutoUpdater error (manual=${wasManual}): ${msg}`);
    if (wasManual) {
      _publishStatus({ state: "error", version: targetVersion, message: msg, manual: true });
    }
  });

  if (autoUpdateEnabled) {
    _scheduleBackgroundChecks(au);
  }
}

async function checkForUpdates(app, { manual = true } = {}) {
  const win = getParentWindow();
  if (!app || !app.isPackaged) {
    if (manual) {
      _publishStatus({
        state: "dev",
        version: app && typeof app.getVersion === "function" ? `v${app.getVersion()}` : "",
        message: "当前处于开发模式，自动更新仅在打包安装版生效。",
        manual: true,
      });
    }
    return { ok: false, reason: "dev" };
  }
  const au = _loadUpdater();
  if (!au) {
    if (manual && shell) shell.openExternal(RELEASES_URL);
    return { ok: false, reason: "unavailable" };
  }
  if (downloadedVersion) {
    _publishStatus({ state: "downloaded", version: downloadedVersion, percent: 100, manual: Boolean(manual) });
    return { ok: true, state: "downloaded", version: downloadedVersion };
  }
  if (isDownloading) {
    _publishStatus({ ...lastStatus, manual: Boolean(manual) });
    return { ok: true, state: "downloading", version: targetVersion };
  }
  manualCheckPending = Boolean(manual);
  lastCheckedAt = new Date().toISOString();
  _appendLog("INFO", `Checking for updates (manual=${manualCheckPending})`);
  if (manual) {
    _publishStatus({ state: "checking", version: "", percent: 0, manual: true });
  }
  try {
    await au.checkForUpdates();
    return { ok: true };
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    lastError = msg;
    _appendLog("ERROR", `checkForUpdates threw (manual=${manualCheckPending}): ${msg}`);
    if (manualCheckPending) {
      manualCheckPending = false;
      _publishStatus({ state: "error", version: targetVersion, message: msg, manual: true });
    }
    return { ok: false, error: msg };
  }
}

function _resetUpdaterForTests() {
  _clearTimers();
  updater = null;
  initialized = false;
  autoUpdateEnabled = true;
  manualCheckPending = false;
  isDownloading = false;
  downloadedVersion = "";
  targetVersion = "";
  lastError = "";
  lastCheckedAt = "";
  logFilePath = "";
  lastStatus = { state: "idle", version: "", percent: 0 };
  boundApp = null;
}

module.exports = {
  setupAutoUpdater,
  checkForUpdates,
  installDownloadedUpdate,
  setAutoUpdateEnabled,
  getUpdateStatus,
  _resetUpdaterForTests,
};
