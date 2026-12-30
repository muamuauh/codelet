"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { EventEmitter } = require("node:events");
const { SecretVault } = require("../desktop/secrets.js");
const { BackendManager, findFreePort } = require("../desktop/backend.js");
const updaterMod = require("../desktop/updater.js");

function makeMockStorage({ available = true } = {}) {
  return {
    isEncryptionAvailable: () => available,
    encryptString: (plain) => Buffer.from("ENC:" + plain, "utf8"),
    decryptString: (buf) => {
      const s = buf.toString("utf8");
      if (!s.startsWith("ENC:")) throw new Error("corrupt ciphertext");
      return s.slice(4);
    },
  };
}

test("SecretVault encrypts, lists, decrypts, deletes, and skips corrupt entries cleanly", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codelet-vault-test-"));
  try {
    const vault = new SecretVault(tmpDir, { storageBackend: makeMockStorage() });
    assert.equal(vault.isAvailable(), true);
    assert.deepEqual(vault.listSecretNames(), []);

    // Reject invalid env key names
    const bad = vault.setSecret("bad-key!", "secret");
    assert.equal(bad.ok, false);

    // Store & retrieve encrypted secret
    const res = vault.setSecret("LLM_API_KEY", "sk-test-12345678");
    assert.equal(res.ok, true);
    assert.deepEqual(vault.listSecretNames(), ["LLM_API_KEY"]);
    // Plaintext must never appear on disk
    const rawOnDisk = fs.readFileSync(vault.filePath, "utf8");
    assert.equal(rawOnDisk.includes("sk-test-12345678"), false);
    assert.deepEqual(vault.getDecryptedEnv(), { LLM_API_KEY: "sk-test-12345678" });

    // No lingering .tmp files after atomic write
    const leftTmp = fs.readdirSync(tmpDir).filter((f) => f.endsWith(".tmp"));
    assert.deepEqual(leftTmp, []);

    // Inject a corrupt entry alongside valid entry -> valid still decrypts
    const parsed = JSON.parse(rawOnDisk);
    parsed.entries.BROKEN_KEY = Buffer.from("NOT_ENC", "utf8").toString("base64");
    fs.writeFileSync(vault.filePath, JSON.stringify(parsed), "utf8");
    assert.deepEqual(vault.getDecryptedEnv(), { LLM_API_KEY: "sk-test-12345678" });

    // Delete removes entry cleanly
    vault.deleteSecret("LLM_API_KEY");
    assert.deepEqual(vault.getDecryptedEnv(), {});
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("SecretVault fails closed when OS encryption is unavailable", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codelet-vault-off-"));
  try {
    const vault = new SecretVault(tmpDir, { storageBackend: makeMockStorage({ available: false }) });
    assert.equal(vault.isAvailable(), false);
    const res = vault.setSecret("LLM_API_KEY", "sk-secret");
    assert.equal(res.ok, false);
    assert.deepEqual(vault.getDecryptedEnv(), {});
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("BackendManager ring-buffers logs, resolves dev command, and uses isPackaged for CODELET_DESKTOP_EXE", async () => {
  const repoRoot = path.resolve(__dirname, "..");
  const mgr = new BackendManager({ isPackaged: false, repoRoot, resourcesPath: repoRoot });

  // Log ring buffer caps at 120 entries
  for (let i = 0; i < 150; i++) {
    mgr._pushLog("stdout", `line-${i}`);
  }
  assert.equal(mgr.logs.length, 120);
  assert.equal(mgr.logs[0], "[stdout] line-30");
  assert.equal(mgr.getRecentLogs(2), "[stdout] line-148\n[stdout] line-149");

  // Dev command resolution targets python -m codelet.web on 127.0.0.1
  const cmd = mgr._resolveCommand(19999, repoRoot);
  assert.ok(cmd.args.includes("codelet.web"));
  assert.ok(cmd.args.includes("127.0.0.1"));
  assert.ok(cmd.args.includes("19999"));

  // Packaged mode throws a clear error when bundled executable is missing
  const pkgMgr = new BackendManager({ isPackaged: true, repoRoot, resourcesPath: path.join(os.tmpdir(), "nonexistent-codelet-res") });
  assert.throws(() => pkgMgr._resolveCommand(19999, ""), /Bundled backend executable not found/);

  // Regression guard: backend.js checks `this.isPackaged` (not typo `this.packaged`)
  const backendSrc = fs.readFileSync(path.join(repoRoot, "desktop", "backend.js"), "utf8");
  assert.equal(backendSrc.includes("this.packaged"), false);
  assert.equal(backendSrc.includes("this.isPackaged ? { CODELET_DESKTOP_EXE"), true);

  // findFreePort binds an ephemeral port cleanly when preferredPort=0
  const port = await findFreePort(0);
  assert.ok(Number.isInteger(port) && port > 0);
});

test("Silent background auto-updater downloads without modals, exposes status, and installs silently", async () => {
  updaterMod._resetUpdaterForTests();
  try {
    const fakeAu = new EventEmitter();
    fakeAu.autoDownload = false;
    fakeAu.autoInstallOnAppQuit = false;
    fakeAu.checkCalls = 0;
    fakeAu.downloadCalls = 0;
    fakeAu.quitArgs = null;
    fakeAu.checkForUpdates = async () => { fakeAu.checkCalls += 1; };
    fakeAu.downloadUpdate = async () => { fakeAu.downloadCalls += 1; };
    fakeAu.quitAndInstall = (isSilent, forceRunAfter) => { fakeAu.quitArgs = [isSilent, forceRunAfter]; };

    const statuses = [];
    let quitHookRan = false;
    const fakeApp = { isPackaged: true, getVersion: () => "0.1.35" };

    updaterMod.setupAutoUpdater({
      app: fakeApp,
      getMainWindow: () => null,
      getTray: () => null,
      autoUpdate: true,
      updaterOverride: fakeAu,
      onStatus: (st) => statuses.push(st),
      beforeQuitAndInstall: async () => { quitHookRan = true; },
    });

    assert.equal(fakeAu.autoDownload, true);
    assert.equal(fakeAu.autoInstallOnAppQuit, true);
    assert.equal(updaterMod.getUpdateStatus().autoUpdate, true);

    // Simulate silent background update discovery -> progress -> ready
    fakeAu.emit("update-available", { version: "0.1.36" });
    fakeAu.emit("download-progress", { percent: 55, transferred: 5500, total: 10000, bytesPerSecond: 1000 });
    fakeAu.emit("update-downloaded", { version: "0.1.36" });

    assert.equal(statuses.at(-1).state, "downloaded");
    assert.equal(statuses.at(-1).version, "v0.1.36");
    assert.equal(updaterMod.getUpdateStatus().state, "downloaded");
    assert.equal(updaterMod.getUpdateStatus().version, "v0.1.36");

    // Clicking "Restart to update" invokes cleanup hook + silent NSIS quitAndInstall(true, true)
    const inst = await updaterMod.installDownloadedUpdate();
    assert.equal(inst.ok, true);
    assert.equal(quitHookRan, true);
    assert.deepEqual(fakeAu.quitArgs, [true, true]);

    // Toggling autoUpdate off updates autoDownload flag immediately
    assert.equal(updaterMod.setAutoUpdateEnabled(false), false);
    assert.equal(fakeAu.autoDownload, false);
    assert.equal(updaterMod.getUpdateStatus().autoUpdate, false);
  } finally {
    updaterMod._resetUpdaterForTests();
  }
});

test("Auto-updater writes fallback app-update.yml when bundled config is missing and logs silent errors", () => {
  updaterMod._resetUpdaterForTests();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "codelet-updater-test-"));
  const emptyResDir = path.join(tmpDir, "resources-empty");
  const fullResDir = path.join(tmpDir, "resources-full");
  const userDataDir = path.join(tmpDir, "userData");
  fs.mkdirSync(emptyResDir, { recursive: true });
  fs.mkdirSync(fullResDir, { recursive: true });
  fs.writeFileSync(path.join(fullResDir, "app-update.yml"), "provider: github\nowner: muamuauh\nrepo: codelet\n", "utf8");

  try {
    // 1. Missing bundled app-update.yml -> writes fallback in userData and assigns updateConfigPath
    const fakeAu = new EventEmitter();
    fakeAu.checkForUpdates = async () => {};
    fakeAu.updateConfigPath = null;
    const statuses = [];
    const fakeApp = {
      isPackaged: true,
      getVersion: () => "0.1.35",
      getPath: (name) => (name === "userData" ? userDataDir : tmpDir),
    };

    updaterMod.setupAutoUpdater({
      app: fakeApp,
      getMainWindow: () => null,
      getTray: () => null,
      autoUpdate: true,
      updaterOverride: fakeAu,
      resourcesPathOverride: emptyResDir,
      onStatus: (st) => statuses.push(st),
    });

    assert.ok(fakeAu.updateConfigPath && fs.existsSync(fakeAu.updateConfigPath));
    const yml = fs.readFileSync(fakeAu.updateConfigPath, "utf8");
    assert.ok(yml.includes("provider: github"));
    assert.ok(yml.includes("owner: muamuauh"));
    assert.ok(yml.includes("repo: codelet"));
    assert.ok(yml.includes("updaterCacheDirName: codelet-desktop-updater"));
    assert.ok(fakeAu.logger && typeof fakeAu.logger.error === "function");

    // Silent background error is logged and stored in lastError without emitting UI error toast
    fakeAu.emit("error", new Error("net::ERR_CONNECTION_TIMED_OUT"));
    assert.equal(statuses.length, 0);
    const st = updaterMod.getUpdateStatus();
    assert.equal(st.lastError, "net::ERR_CONNECTION_TIMED_OUT");
    assert.ok(st.logPath && fs.existsSync(st.logPath));
    const logText = fs.readFileSync(st.logPath, "utf8");
    assert.ok(logText.includes("Bundled app-update.yml missing"));
    assert.ok(logText.includes("ERR_CONNECTION_TIMED_OUT"));

    // 2. Existing bundled app-update.yml -> does NOT override updateConfigPath
    updaterMod._resetUpdaterForTests();
    const fakeAu2 = new EventEmitter();
    fakeAu2.checkForUpdates = async () => {};
    fakeAu2.updateConfigPath = null;
    updaterMod.setupAutoUpdater({
      app: fakeApp,
      getMainWindow: () => null,
      getTray: () => null,
      autoUpdate: false,
      updaterOverride: fakeAu2,
      resourcesPathOverride: fullResDir,
    });
    assert.equal(fakeAu2.updateConfigPath, null);
  } finally {
    updaterMod._resetUpdaterForTests();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("Renderer and Electron IPC wire top-right update pill and autoUpdate setting", () => {
  const repoRoot = path.resolve(__dirname, "..");
  const html = fs.readFileSync(path.join(repoRoot, "codelet", "web", "static", "index.html"), "utf8");
  const js = fs.readFileSync(path.join(repoRoot, "codelet", "web", "static", "app.js"), "utf8");
  const preload = fs.readFileSync(path.join(repoRoot, "desktop", "preload.js"), "utf8");
  const mainJs = fs.readFileSync(path.join(repoRoot, "desktop", "main.js"), "utf8");

  assert.ok(html.includes('id="update-pill"'));
  assert.ok(html.includes('id="st-about-auto-update"'));
  assert.ok(js.includes("triggerRestartToUpdate"));
  assert.ok(js.includes("getUpdateStatus"));
  assert.ok(preload.includes("desktop:update-status"));
  assert.ok(mainJs.includes("desktop:update-status"));
  assert.ok(mainJs.includes("getAutoUpdate"));
  assert.ok(mainJs.includes("mainWindow.hide()"));
  assert.ok(mainJs.includes("app.exit(0)"));
  assert.ok(mainJs.includes("--wake-check"));
  assert.ok(mainJs.includes("shouldProceedWake"));
  const pkg = JSON.parse(fs.readFileSync(path.join(repoRoot, "desktop", "package.json"), "utf8"));
  assert.ok(pkg.build.files.includes("wake_check.js"));
});

test("All HTML data-i18n* and JS t() keys exist in both I18N.zh and I18N.en", () => {
  const repoRoot = path.resolve(__dirname, "..");
  const html = fs.readFileSync(path.join(repoRoot, "codelet", "web", "static", "index.html"), "utf8");
  const js = fs.readFileSync(path.join(repoRoot, "codelet", "web", "static", "app.js"), "utf8");
  const m = js.match(/const I18N = (\{[\s\S]*?\n\});/);
  assert.ok(m, "I18N table not found in app.js");
  // eslint-disable-next-line no-new-func
  const I18N = new Function(`return (${m[1]});`)();
  const keys = new Set();
  for (const hit of html.matchAll(/data-i18n(?:-[a-z]+)?="([^"]+)"/g)) keys.add(hit[1]);
  for (const hit of js.matchAll(/\bt\(\s*["']([^"']+)["']\s*[,)]/g)) keys.add(hit[1]);
  const missingZh = [...keys].filter((k) => !Object.prototype.hasOwnProperty.call(I18N.zh, k));
  const missingEn = [...keys].filter((k) => !Object.prototype.hasOwnProperty.call(I18N.en, k));
  assert.deepEqual(missingZh, [], `Missing zh i18n keys: ${missingZh.join(", ")}`);
  assert.deepEqual(missingEn, [], `Missing en i18n keys: ${missingEn.join(", ")}`);
});

test("shouldProceedWake gates --wake-check launches on due user or plugin targets", () => {
  const { shouldProceedWake } = require("../desktop/wake_check.js");
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "codelet-wake-"));
  const dot = path.join(home, ".codelet");
  fs.mkdirSync(dot, { recursive: true });
  const now = 1800000000;

  try {
    // 1. Empty state -> do not wake
    assert.deepEqual(shouldProceedWake({ homeDir: home, nowSec: now }), {
      shouldWake: false,
      reason: "no_due_targets",
    });

    // 2. Plugin target 4 hours in the future -> do not wake
    fs.writeFileSync(path.join(dot, "settings.json"), JSON.stringify({ windows_wake: true }));
    fs.writeFileSync(path.join(dot, "wake_state.json"), JSON.stringify({
      version: 1,
      enabled: true,
      lead_seconds: 60,
      next_wake_at: now + 14340,
      targets: [{ id: "plugin:quant-ops:preflight", source: "plugin", next_run_at: now + 14400, grace_seconds: 1800 }],
    }));
    assert.equal(shouldProceedWake({ homeDir: home, nowSec: now }).shouldWake, false);

    // 3. Plugin target 60s away -> wake!
    const early = shouldProceedWake({ homeDir: home, nowSec: now + 14340 });
    assert.equal(early.shouldWake, true);
    assert.equal(early.reason, "wake_state_due");

    // 4. Plugin target 10 minutes past (within 30m grace) -> wake!
    const grace = shouldProceedWake({ homeDir: home, nowSec: now + 15000 });
    assert.equal(grace.shouldWake, true);

    // 5. Plugin target 2 hours past (outside 30m grace) -> do not wake!
    assert.equal(shouldProceedWake({ homeDir: home, nowSec: now + 21600 }).shouldWake, false);

    // 6. Disabled in settings.json -> never wake even when due
    fs.writeFileSync(path.join(dot, "settings.json"), JSON.stringify({ windows_wake: false }));
    assert.deepEqual(shouldProceedWake({ homeDir: home, nowSec: now + 14340 }), {
      shouldWake: false,
      reason: "windows_wake_disabled",
    });

    // 7. schedules.json fallback when wake_state.json is absent
    fs.writeFileSync(path.join(dot, "settings.json"), JSON.stringify({ windows_wake: true }));
    fs.unlinkSync(path.join(dot, "wake_state.json"));
    fs.writeFileSync(path.join(dot, "schedules.json"), JSON.stringify({
      jobs: [{ id: "u1", enabled: true, next_run_at: now + 30, missed_grace_minutes: 60 }],
    }));
    const fb = shouldProceedWake({ homeDir: home, nowSec: now });
    assert.equal(fb.shouldWake, true);
    assert.equal(fb.reason, "schedule_due");
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});
