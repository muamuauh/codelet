"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");

function readJsonSafe(filePath) {
  try {
    if (!fs.existsSync(filePath)) return null;
    const raw = JSON.parse(fs.readFileSync(filePath, "utf8"));
    return raw && typeof raw === "object" ? raw : null;
  } catch (_) {
    return null;
  }
}

function isFinitePositive(v) {
  return typeof v === "number" && Number.isFinite(v) && v > 0;
}

/**
 * Fast, zero-backend preflight for Windows Task Scheduler `--wake-check` launches.
 *
 * Returns `{ shouldWake: true, ... }` only when Windows wake is enabled and at least
 * one user or plugin schedule is due (within `[next_run_at - lead, next_run_at + grace]`).
 * Otherwise the Electron process exits immediately without creating a window, tray,
 * or Python backend.
 */
function shouldProceedWake(opts = {}) {
  const homeDir = opts.homeDir || os.homedir();
  const nowSec = isFinitePositive(opts.nowSec) ? opts.nowSec : Date.now() / 1000;
  const earlyToleranceSec = Math.max(60, Number(opts.earlyToleranceSec) || 180);
  const codeletDir = path.join(homeDir, ".codelet");

  const settings = readJsonSafe(path.join(codeletDir, "settings.json"));
  if (settings && settings.windows_wake === false) {
    return { shouldWake: false, reason: "windows_wake_disabled" };
  }

  const wakeState = readJsonSafe(path.join(codeletDir, "wake_state.json"));
  if (wakeState && wakeState.enabled === false) {
    return { shouldWake: false, reason: "wake_state_disabled" };
  }

  const leadSec = Math.max(
    earlyToleranceSec,
    Number(wakeState && wakeState.lead_seconds) || 60
  );

  if (wakeState && Array.isArray(wakeState.targets)) {
    for (const t of wakeState.targets) {
      if (!t || typeof t !== "object") continue;
      const nextAt = Number(t.next_run_at);
      if (!isFinitePositive(nextAt)) continue;
      const graceSec = Math.max(60, Number(t.grace_seconds) || 1800);
      if (nowSec >= nextAt - leadSec && nowSec <= nextAt + graceSec) {
        return { shouldWake: true, reason: "wake_state_due", target: t };
      }
    }
  }

  // Fallback: inspect user schedules.json directly in case it was edited while closed.
  const schedules = readJsonSafe(path.join(codeletDir, "schedules.json"));
  if (schedules && Array.isArray(schedules.jobs)) {
    for (const j of schedules.jobs) {
      if (!j || typeof j !== "object" || !j.enabled) continue;
      const nextAt = Number(j.next_run_at);
      if (!isFinitePositive(nextAt)) continue;
      const graceSec = Math.max(60, (Number(j.missed_grace_minutes) || 60) * 60);
      if (nowSec >= nextAt - earlyToleranceSec && nowSec <= nextAt + graceSec) {
        return { shouldWake: true, reason: "schedule_due", target: j };
      }
    }
  }

  return { shouldWake: false, reason: "no_due_targets" };
}

module.exports = { shouldProceedWake };
