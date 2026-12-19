/* Thin cross-platform capability adapter (Desktop Web / Android PWA / Capacitor 8 APK).
 * Loaded BEFORE app.js so remote mode transparently routes /api/* and /ws via codelet-relay
 * while keeping local 127.0.0.1 desktop behavior 100% untouched.
 */
(function (root) {
  "use strict";

  const STORAGE_PREFIX = "codelet_remote_";

  function isLocalHostName(host) {
    const h = String(host || "").toLowerCase();
    return h === "127.0.0.1" || h === "localhost" || h === "[::1]";
  }

  function detectCapacitor() {
    try {
      return Boolean(root.Capacitor && typeof root.Capacitor.isNativePlatform === "function" && root.Capacitor.isNativePlatform());
    } catch (_) {
      return false;
    }
  }

  function detectRemoteMode() {
    if (detectCapacitor()) return true;
    try {
      const qs = new URLSearchParams(root.location ? root.location.search : "");
      if (qs.get("remote") === "1") return true;
      if (qs.get("remote") === "0") return false;
      if (root.location && !isLocalHostName(root.location.hostname) && root.location.protocol !== "file:") {
        return true;
      }
    } catch (_) {}
    return false;
  }

  function normalizeRelayUrl(raw) {
    let s = String(raw || "").trim().replace(/\/+$/, "");
    if (!s) return "";
    if (!/^https?:\/\//i.test(s)) s = "https://" + s;
    return s;
  }

  function toWsBase(httpBase) {
    const norm = normalizeRelayUrl(httpBase);
    if (norm.startsWith("https://")) return "wss://" + norm.slice(8);
    if (norm.startsWith("http://")) return "ws://" + norm.slice(7);
    return norm;
  }

  const state = {
    isNative: detectCapacitor(),
    isRemote: detectRemoteMode(),
    mode: "local_mobile", // "remote_host" | "local_mobile" (used only when isRemote=true)
    relayUrl: "",
    accessToken: "",
    refreshToken: "",
    deviceId: "",
    activeMachineId: "",
    machines: [],
  };

  // --- Secure key-value storage (Android Keystore via Capacitor SecureStorage / Preferences, fallback localStorage) ---

  function _getSecurePlugin() {
    try {
      const plugins = root.Capacitor && root.Capacitor.Plugins;
      if (plugins && plugins.SecureStoragePlugin) return { kind: "secure", p: plugins.SecureStoragePlugin };
      if (plugins && plugins.Preferences) return { kind: "prefs", p: plugins.Preferences };
    } catch (_) {}
    return null;
  }

  async function secureGet(key) {
    const k = STORAGE_PREFIX + key;
    const plug = _getSecurePlugin();
    if (plug) {
      try {
        if (plug.kind === "secure") {
          const r = await plug.p.get({ key: k });
          return r && typeof r.value === "string" ? r.value : "";
        }
        const r = await plug.p.get({ key: k });
        return r && typeof r.value === "string" ? r.value : "";
      } catch (_) {
        return "";
      }
    }
    try {
      return root.localStorage.getItem(k) || "";
    } catch (_) {
      return "";
    }
  }

  async function secureSet(key, value) {
    const k = STORAGE_PREFIX + key;
    const v = String(value == null ? "" : value);
    const plug = _getSecurePlugin();
    if (plug) {
      try {
        await plug.p.set({ key: k, value: v });
        return;
      } catch (_) {}
    }
    try {
      root.localStorage.setItem(k, v);
    } catch (_) {}
  }

  async function secureDelete(key) {
    const k = STORAGE_PREFIX + key;
    const plug = _getSecurePlugin();
    if (plug) {
      try {
        await plug.p.remove({ key: k });
        return;
      } catch (_) {}
    }
    try {
      root.localStorage.removeItem(k);
    } catch (_) {}
  }

  // --- CORS-free HTTP (CapacitorHttp in Android APK, standard fetch in browser) ---

  const _origFetch = typeof root.fetch === "function" ? root.fetch.bind(root) : null;

  async function httpRequest({ url, method = "GET", headers = {}, body = undefined, timeoutMs = 45000 }) {
    const capHttp = root.Capacitor && root.Capacitor.Plugins && root.Capacitor.Plugins.CapacitorHttp;
    if (state.isNative && capHttp && typeof capHttp.request === "function") {
      const opts = {
        url,
        method: String(method || "GET").toUpperCase(),
        headers: { ...headers },
        connectTimeout: timeoutMs,
        readTimeout: timeoutMs,
      };
      if (body !== undefined && body !== null) {
        opts.data = typeof body === "string" ? body : body;
      }
      const res = await capHttp.request(opts);
      const rawData = res.data;
      const text = typeof rawData === "string" ? rawData : JSON.stringify(rawData == null ? "" : rawData);
      return {
        ok: res.status >= 200 && res.status < 300,
        status: res.status,
        headers: res.headers || {},
        text: async () => text,
        json: async () => (typeof rawData === "object" && rawData !== null ? rawData : JSON.parse(text)),
      };
    }
    if (!_origFetch) throw new Error("fetch unavailable");
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    try {
      const res = await _origFetch(url, {
        method: String(method || "GET").toUpperCase(),
        headers,
        body: body !== undefined && body !== null ? (typeof body === "string" ? body : JSON.stringify(body)) : undefined,
        signal: ctrl ? ctrl.signal : undefined,
      });
      return res;
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  // --- Relay token lifecycle ---

  async function loadSavedAuth() {
    const savedUrl = await secureGet("relay_url");
    if (savedUrl) {
      state.relayUrl = normalizeRelayUrl(savedUrl);
    } else if (state.isRemote && !state.isNative && root.location && root.location.origin) {
      state.relayUrl = normalizeRelayUrl(root.location.origin);
    }
    state.refreshToken = await secureGet("refresh_token");
    state.accessToken = await secureGet("access_token");
    state.deviceId = await secureGet("device_id");
    state.activeMachineId = await secureGet("active_machine_id");
    const savedMode = await secureGet("mode");
    if (savedMode === "remote_host" || savedMode === "local_mobile") {
      state.mode = savedMode;
    }
    return state;
  }

  let _refreshInFlight = null;

  async function refreshAccessToken() {
    if (_refreshInFlight) return _refreshInFlight;
    _refreshInFlight = (async () => {
      if (!state.relayUrl || !state.refreshToken) return false;
      const res = await httpRequest({
        url: `${state.relayUrl}/api/v1/auth/refresh`,
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: state.refreshToken }),
        timeoutMs: 15000,
      });
      if (!res.ok) {
        if (res.status === 401) {
          state.accessToken = "";
          state.refreshToken = "";
          await secureDelete("access_token");
          await secureDelete("refresh_token");
        }
        return false;
      }
      const data = await res.json();
      state.accessToken = String(data.access_token || "");
      state.refreshToken = String(data.refresh_token || state.refreshToken);
      state.deviceId = String(data.device_id || state.deviceId);
      await secureSet("access_token", state.accessToken);
      await secureSet("refresh_token", state.refreshToken);
      await secureSet("device_id", state.deviceId);
      return Boolean(state.accessToken);
    })().finally(() => {
      _refreshInFlight = null;
    });
    return _refreshInFlight;
  }

  async function relayFetch(path, options = {}) {
    if (!state.relayUrl) throw new Error("未配置 Relay 地址");
    const url = `${state.relayUrl}/${String(path || "").replace(/^\/+/, "")}`;
    const headers = { ...(options.headers || {}) };
    if (state.accessToken) headers["Authorization"] = `Bearer ${state.accessToken}`;
    let res = await httpRequest({
      url,
      method: options.method || "GET",
      headers,
      body: options.body,
      timeoutMs: options.timeoutMs || 25000,
    });
    if (res.status === 401 && state.refreshToken) {
      const refreshed = await refreshAccessToken();
      if (refreshed) {
        headers["Authorization"] = `Bearer ${state.accessToken}`;
        res = await httpRequest({
          url,
          method: options.method || "GET",
          headers,
          body: options.body,
          timeoutMs: options.timeoutMs || 25000,
        });
      }
    }
    return res;
  }

  // --- Transparent fetch proxy for app.js when viewing a remote desktop host ---

  if (state.isRemote && _origFetch) {
    root.fetch = async function (input, init) {
      const rawUrl = typeof input === "string" ? input : (input && input.url) || "";
      if (rawUrl.startsWith("/api/") && !rawUrl.startsWith("/api/v1/")) {
        if (!state.relayUrl || !state.accessToken || !state.activeMachineId || state.mode !== "remote_host") {
          return new Response(JSON.stringify({ detail: "Remote host not connected" }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
        const proxiedUrl = `${state.relayUrl}/api/v1/machines/${encodeURIComponent(state.activeMachineId)}/proxy${rawUrl}`;
        const hdrs = new Headers((init && init.headers) || {});
        hdrs.set("Authorization", `Bearer ${state.accessToken}`);
        let resp = await _origFetch(proxiedUrl, { ...(init || {}), headers: hdrs });
        if (resp.status === 401 && state.refreshToken) {
          const ok = await refreshAccessToken();
          if (ok) {
            hdrs.set("Authorization", `Bearer ${state.accessToken}`);
            resp = await _origFetch(proxiedUrl, { ...(init || {}), headers: hdrs });
          }
        }
        return resp;
      }
      return _origFetch(input, init);
    };
  }

  function getWsUrl(lastSeq) {
    if (!state.isRemote) {
      const proto = root.location && root.location.protocol === "https:" ? "wss" : "ws";
      return `${proto}://${root.location.host}/ws`;
    }
    if (state.mode !== "remote_host" || !state.relayUrl || !state.accessToken || !state.activeMachineId) {
      return null;
    }
    const base = toWsBase(state.relayUrl);
    const q = new URLSearchParams({ token: state.accessToken });
    if (typeof lastSeq === "number" && lastSeq > 0) q.set("last_seq", String(lastSeq));
    return `${base}/api/v1/machines/${encodeURIComponent(state.activeMachineId)}/ws?${q.toString()}`;
  }

  function registerServiceWorker() {
    if (state.isNative) return;
    try {
      if (root.navigator && "serviceWorker" in root.navigator && root.location && root.location.protocol === "https:") {
        root.navigator.serviceWorker.register("/static/sw.js").catch(() => {});
      }
    } catch (_) {}
  }

  function onVisibilityChange(cb) {
    if (!root.document || typeof root.document.addEventListener !== "function") return () => {};
    const handler = () => cb(root.document.hidden ? "background" : "foreground");
    root.document.addEventListener("visibilitychange", handler);
    return () => root.document.removeEventListener("visibilitychange", handler);
  }

  const api = {
    state,
    normalizeRelayUrl,
    toWsBase,
    secureGet,
    secureSet,
    secureDelete,
    httpRequest,
    loadSavedAuth,
    refreshAccessToken,
    relayFetch,
    getWsUrl,
    registerServiceWorker,
    onVisibilityChange,
    async setMode(mode) {
      state.mode = mode === "remote_host" ? "remote_host" : "local_mobile";
      await secureSet("mode", state.mode);
    },
    async setActiveMachine(machineId) {
      state.activeMachineId = String(machineId || "");
      await secureSet("active_machine_id", state.activeMachineId);
    },
  };

  root.CodeletPlatform = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
