"use strict";

let shell = null;
try {
  ({ shell } = require("electron"));
} catch (_) {
  shell = null;
}

const RELEASES_URL = "https://github.com/muamuauh/codelet/releases";
const INITIAL_CHECK_DELAY_MS = 8000;
const PERIODIC_CHECK_INTERVAL_MS = 4 * 60 * 60 * 1000; // 4 hours

let updater = null;
let initialized = false;
let autoUpdateEnabled = true;
let manualCheckPending = false;
let isDownloading = false;
let downloadedVersion = "";
let targetVersion = "";
let lastStatus = { state: "idle", version: "", percent: 0 };
let initialTimer = null;
let periodicTimer = null;
let boundApp = null;
let getParentWindow = () => null;
let getAppTray = () => null;
let emitStatus = () => {};
let requestAppQuitForInstall = null;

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
  return { ...lastStatus, autoUpdate: autoUpdateEnabled };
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
    au.checkForUpdates().catch(() => {});
  }, INITIAL_CHECK_DELAY_MS);
  if (typeof initialTimer.unref === "function") initialTimer.unref();

  periodicTimer = setInterval(() => {
    if (!autoUpdateEnabled || isDownloading || downloadedVersion) return;
    au.checkForUpdates().catch(() => {});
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
}) {
  boundApp = app;
  getParentWindow = getMainWindow;
  getAppTray = typeof getTray === "function" ? getTray : () => null;
  emitStatus = typeof onStatus === "function" ? onStatus : () => {};
  requestAppQuitForInstall = beforeQuitAndInstall;
  autoUpdateEnabled = autoUpdate !== false;

  if (updaterOverride !== null) {
    updater = updaterOverride;
    initialized = false;
    isDownloading = false;
    manualCheckPending = false;
    downloadedVersion = "";
    targetVersion = "";
    lastStatus = { state: "idle", version: "", percent: 0 };
  }

  if (!app || !app.isPackaged) return;
  const au = _loadUpdater();
  if (!au || initialized) return;
  initialized = true;

  au.autoDownload = autoUpdateEnabled;
  au.autoInstallOnAppQuit = true;
  au.allowPrerelease = false;

  au.on("update-available", (info) => {
    const wasManual = manualCheckPending;
    manualCheckPending = false;
    const ver = info && info.version ? `v${info.version}` : "新版本";
    targetVersion = ver;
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
    const curVer = boundApp && typeof boundApp.getVersion === "function" ? `v${boundApp.getVersion()}` : "";
    if (wasManual) {
      _publishStatus({ state: "up-to-date", version: curVer, percent: 0, manual: true });
    }
  });

  au.on("update-downloaded", (info) => {
    isDownloading = false;
    const ver = info && info.version ? `v${info.version}` : (targetVersion || "新版本");
    downloadedVersion = ver;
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
  if (manual) {
    _publishStatus({ state: "checking", version: "", percent: 0, manual: true });
  }
  try {
    await au.checkForUpdates();
    return { ok: true };
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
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
