"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { SecretVault } = require("../desktop/secrets.js");
const { BackendManager, findFreePort } = require("../desktop/backend.js");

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
