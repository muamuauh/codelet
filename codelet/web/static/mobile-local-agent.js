/* Mobile Local Agent (4-tool offline-capable engine) + Remote Control Companion UI.
 *
 * Strictly zero LLM traffic hits codelet-relay:
 * - Phone stores its own low-limit API key via CodeletPlatform.secureSet (Android Keystore in APK).
 * - Calls upstream OpenAI-compatible or Anthropic-compatible APIs directly via CodeletPlatform.httpRequest
 *   (CORS-free native OkHttp in Capacitor APK; standard fetch in PWA).
 * - Built-in v0.1 4 tools:
 *     1. Multimodal chat + image attachment (client-side <=1600px compression)
 *     2. web_fetch(url) — CORS-free webpage text extraction
 *     3. memory_list / memory_read / memory_write — IndexedDB mirror synced with VPS /api/v1/sync/memory
 *     4. queue_for_desktop(title, prompt, workspace) — saves to VPS /api/v1/offline-tasks (manual start on PC)
 */
(function (root) {
  "use strict";

  const DB_NAME = "codelet_mobile_local_v1";
  const DB_VERSION = 1;

  // ------------------------------------------------------------------ HTML text extractor (pure JS, Node-testable)

  function stripHtmlToText(rawHtml, maxChars = 12000) {
    let text = String(rawHtml || "");
    text = text.replace(/<(script|style|noscript|svg)[^>]*>[\s\S]*?<\/\1>/gi, " ");
    text = text.replace(/<[^>]+>/g, " ");
    text = text
      .replace(/&nbsp;/gi, " ")
      .replace(/&amp;/gi, "&")
      .replace(/&lt;/gi, "<")
      .replace(/&gt;/gi, ">")
      .replace(/&quot;/gi, '"')
      .replace(/&#39;/gi, "'");
    text = text.replace(/[ \t\r\f\v]+/g, " ").replace(/\n{3,}/g, "\n\n").trim();
    return text.slice(0, maxChars);
  }

  function validateMemoryPath(rawPath) {
    const clean = String(rawPath || "").trim().replace(/\\/g, "/").replace(/^\/+/, "");
    if (!clean || !clean.endsWith(".md")) return null;
    const parts = clean.split("/");
    if (parts.some((p) => !p || p === "." || p === "..")) return null;
    return clean;
  }

  // ------------------------------------------------------------------ Local IndexedDB store (with in-memory fallback for tests)

  class LocalStore {
    constructor() {
      this._mem = { memory: new Map(), sessions: new Map(), meta: new Map() };
      this._dbPromise = null;
    }

    _open() {
      if (this._dbPromise) return this._dbPromise;
      if (typeof indexedDB === "undefined") {
        this._dbPromise = Promise.resolve(null);
        return this._dbPromise;
      }
      this._dbPromise = new Promise((resolve) => {
        try {
          const req = indexedDB.open(DB_NAME, DB_VERSION);
          req.onupgradeneeded = () => {
            const db = req.result;
            if (!db.objectStoreNames.contains("memory")) db.createObjectStore("memory", { keyPath: "path" });
            if (!db.objectStoreNames.contains("sessions")) db.createObjectStore("sessions", { keyPath: "id" });
            if (!db.objectStoreNames.contains("meta")) db.createObjectStore("meta", { keyPath: "key" });
          };
          req.onsuccess = () => resolve(req.result);
          req.onerror = () => resolve(null);
        } catch (_) {
          resolve(null);
        }
      });
      return this._dbPromise;
    }

    async _tx(storeName, mode, fn) {
      const db = await this._open();
      if (!db) return null;
      return new Promise((resolve, reject) => {
        const tx = db.transaction(storeName, mode);
        const store = tx.objectStore(storeName);
        const req = fn(store);
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
    }

    async listMemory() {
      const db = await this._open();
      if (!db) return Array.from(this._mem.memory.values()).filter((m) => !m.tombstone);
      const rows = await this._tx("memory", "readonly", (s) => s.getAll());
      return (rows || []).filter((m) => !m.tombstone);
    }

    async getMemory(path) {
      const db = await this._open();
      if (!db) return this._mem.memory.get(path) || null;
      return (await this._tx("memory", "readonly", (s) => s.get(path))) || null;
    }

    async putMemory(entry) {
      const db = await this._open();
      if (!db) {
        this._mem.memory.set(entry.path, { ...entry });
        return;
      }
      await this._tx("memory", "readwrite", (s) => s.put(entry));
    }

    async getMeta(key, fallback = null) {
      const db = await this._open();
      if (!db) return this._mem.meta.has(key) ? this._mem.meta.get(key) : fallback;
      const row = await this._tx("meta", "readonly", (s) => s.get(key));
      return row ? row.value : fallback;
    }

    async setMeta(key, value) {
      const db = await this._open();
      if (!db) {
        this._mem.meta.set(key, value);
        return;
      }
      await this._tx("meta", "readwrite", (s) => s.put({ key, value }));
    }

    async saveSession(session) {
      const db = await this._open();
      if (!db) {
        this._mem.sessions.set(session.id, { ...session });
        return;
      }
      await this._tx("sessions", "readwrite", (s) => s.put(session));
    }

    async getSession(id) {
      const db = await this._open();
      if (!db) return this._mem.sessions.get(id) || null;
      return (await this._tx("sessions", "readonly", (s) => s.get(id))) || null;
    }
  }

  // ------------------------------------------------------------------ 4-Tool Definitions (OpenAI tool-call schema)

  const LOCAL_TOOLS = [
    {
      type: "function",
      function: {
        name: "web_fetch",
        description: "Fetch a webpage URL and extract readable plain text (for docs, articles, news).",
        parameters: {
          type: "object",
          properties: { url: { type: "string", description: "HTTP or HTTPS URL to fetch" } },
          required: ["url"],
        },
      },
    },
    {
      type: "function",
      function: {
        name: "memory_read",
        description: "List all shared memory markdown files (when path is omitted) or read one file by relative path.",
        parameters: {
          type: "object",
          properties: { path: { type: "string", description: "Optional relative .md path, e.g. user/prefs.md" } },
        },
      },
    },
    {
      type: "function",
      function: {
        name: "memory_write",
        description: "Create or update a shared memory markdown file (synced with desktop Codelet via relay).",
        parameters: {
          type: "object",
          properties: {
            path: { type: "string", description: "Relative .md path, e.g. user/idea.md" },
            content: { type: "string", description: "Full markdown content" },
          },
          required: ["path", "content"],
        },
      },
    },
    {
      type: "function",
      function: {
        name: "queue_for_desktop",
        description: "Leave a coding or desktop task in the PC offline task queue (manual start when PC is online).",
        parameters: {
          type: "object",
          properties: {
            title: { type: "string", description: "Short task title" },
            prompt: { type: "string", description: "Detailed instructions for desktop Codelet" },
            workspace: { type: "string", description: "Optional workspace path or project name" },
          },
          required: ["title", "prompt"],
        },
      },
    },
  ];

  // ------------------------------------------------------------------ Local Agent Runner

  class MobileLocalAgent {
    constructor({ platform, store } = {}) {
      this.platform = platform || root.CodeletPlatform;
      this.store = store || new LocalStore();
      this.systemPrompt =
        "你是 Codelet 随身轻量助手，运行在用户的 Android 手机上。\n" +
        "规则：\n" +
        "1. 始终用简体中文回复，简洁清晰。\n" +
        "2. 可调用 web_fetch 联网查资料、memory_read/memory_write 读写与电脑共享的长期记忆。\n" +
        "3. 如果任务需要改本地代码仓库、跑测试或执行电脑命令，请帮用户梳理清楚需求后，调用 queue_for_desktop 留到电脑待办队列（电脑上线后由用户手动点启动）。";
    }

    async loadLlmConfig() {
      return {
        baseUrl: (await this.platform.secureGet("llm_base_url")) || "https://api.openai.com/v1",
        model: (await this.platform.secureGet("llm_model")) || "",
        apiKey: (await this.platform.secureGet("llm_api_key")) || "",
        protocol: (await this.platform.secureGet("llm_protocol")) || "openai", // "openai" | "anthropic"
      };
    }

    async saveLlmConfig({ baseUrl, model, apiKey, protocol }) {
      if (baseUrl !== undefined) await this.platform.secureSet("llm_base_url", String(baseUrl).trim().replace(/\/+$/, ""));
      if (model !== undefined) await this.platform.secureSet("llm_model", String(model).trim());
      if (apiKey !== undefined && apiKey !== "") await this.platform.secureSet("llm_api_key", String(apiKey).trim());
      if (protocol !== undefined) await this.platform.secureSet("llm_protocol", protocol === "anthropic" ? "anthropic" : "openai");
    }

    async syncMemory() {
      if (!this.platform.state.relayUrl || !this.platform.state.accessToken) {
        return { ok: false, error: "未登录 Relay，仅使用手机本地记忆" };
      }
      const sinceRev = Number((await this.store.getMeta("memory_rev", 0)) || 0);
      const rPull = await this.platform.relayFetch(`/api/v1/sync/memory?since_rev=${sinceRev}`);
      if (!rPull.ok) return { ok: false, error: `拉取记忆失败 (${rPull.status})` };
      const pullData = await rPull.json();
      let latestRev = Number(pullData.latest_rev || sinceRev);
      let pulled = 0;
      for (const item of pullData.items || []) {
        const clean = validateMemoryPath(item.path);
        if (!clean) continue;
        const local = await this.store.getMemory(clean);
        if (local && local.dirty && local.content !== item.content) {
          // Preserve remote conflict copy locally
          const conflictPath = clean.replace(/\.md$/i, ".conflict-desktop.md");
          await this.store.putMemory({
            path: conflictPath,
            content: String(item.content || ""),
            rev: Number(item.rev || latestRev),
            tombstone: false,
            dirty: false,
            updatedAt: Date.now(),
          });
        } else {
          await this.store.putMemory({
            path: clean,
            content: String(item.content || ""),
            rev: Number(item.rev || latestRev),
            tombstone: Boolean(item.tombstone),
            dirty: false,
            updatedAt: Date.now(),
          });
        }
        pulled += 1;
      }

      const allLocal = await this.store.listMemory();
      const dirtyItems = allLocal.filter((m) => m.dirty);
      let pushed = 0;
      if (dirtyItems.length > 0) {
        const payload = dirtyItems.map((m) => ({
          path: m.path,
          content: m.content,
          tombstone: Boolean(m.tombstone),
          ...(m.rev ? { base_rev: m.rev } : {}),
        }));
        const rPush = await this.platform.relayFetch("/api/v1/sync/memory", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ items: payload }),
        });
        if (rPush.ok) {
          const pushData = await rPush.json();
          latestRev = Math.max(latestRev, Number(pushData.latest_rev || latestRev));
          for (const acc of pushData.accepted || []) {
            const cur = await this.store.getMemory(acc.path);
            if (cur) {
              cur.rev = Number(acc.rev || latestRev);
              cur.dirty = false;
              await this.store.putMemory(cur);
            }
            if (!acc.noop) pushed += 1;
          }
          for (const conf of pushData.conflicts || []) {
            const clean = validateMemoryPath(conf.path);
            if (!clean) continue;
            await this.store.putMemory({
              path: clean.replace(/\.md$/i, ".conflict-desktop.md"),
              content: String(conf.server_content || ""),
              rev: Number(conf.server_rev || latestRev),
              tombstone: false,
              dirty: false,
              updatedAt: Date.now(),
            });
          }
        }
      }
      await this.store.setMeta("memory_rev", latestRev);
      return { ok: true, pulled, pushed, latestRev };
    }

    async executeTool(name, args) {
      if (name === "web_fetch") {
        const url = String((args && args.url) || "").trim();
        if (!/^https?:\/\//i.test(url)) return "Error: 仅支持 http/https URL";
        const res = await this.platform.httpRequest({ url, method: "GET", timeoutMs: 20000 });
        if (!res.ok) return `Error: HTTP ${res.status}`;
        const html = await res.text();
        return stripHtmlToText(html, 10000) || "(空页面)";
      }

      if (name === "memory_read") {
        const rawPath = args && args.path ? String(args.path).trim() : "";
        if (!rawPath) {
          const rows = await this.store.listMemory();
          if (!rows.length) return "(暂无共享记忆文件)";
          return rows.map((r) => `- ${r.path} (${(r.content || "").length} chars)`).join("\n");
        }
        const clean = validateMemoryPath(rawPath);
        if (!clean) return "Error: 非法记忆路径（必须为相对 .md 路径）";
        const row = await this.store.getMemory(clean);
        return row && !row.tombstone ? row.content : `未找到记忆文件: ${clean}`;
      }

      if (name === "memory_write") {
        const clean = validateMemoryPath(args && args.path);
        if (!clean) return "Error: 非法记忆路径（必须为相对 .md 路径）";
        const content = String((args && args.content) || "");
        const prev = await this.store.getMemory(clean);
        await this.store.putMemory({
          path: clean,
          content,
          rev: prev ? prev.rev : 0,
          tombstone: false,
          dirty: true,
          updatedAt: Date.now(),
        });
        const syncRes = await this.syncMemory().catch(() => ({ ok: false }));
        return syncRes.ok ? `已保存并同步记忆：${clean}` : `已保存在手机本地（待联网同步）：${clean}`;
      }

      if (name === "queue_for_desktop") {
        const title = String((args && args.title) || "").trim();
        const prompt = String((args && args.prompt) || "").trim();
        const workspace = String((args && args.workspace) || "").trim();
        if (!prompt) return "Error: prompt 不能为空";
        if (!this.platform.state.relayUrl || !this.platform.state.accessToken) {
          return "Error: 未登录 Relay，无法提交到电脑待办队列";
        }
        const res = await this.platform.relayFetch("/api/v1/offline-tasks", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            title: title || prompt.slice(0, 48),
            prompt,
            workspace,
            target_machine: this.platform.state.activeMachineId || "any_host",
          }),
        });
        if (!res.ok) return `Error: 提交待办失败 (HTTP ${res.status})`;
        const data = await res.json();
        return `已加入电脑待办队列（ID: ${data.task.task_id}，电脑上线后由你手动点启动）。`;
      }

      return `Error: 未知工具 ${name}`;
    }

    async _callOpenAI(cfg, messages) {
      const endpoint = cfg.baseUrl.endsWith("/chat/completions")
        ? cfg.baseUrl
        : `${cfg.baseUrl}/chat/completions`;
      const res = await this.platform.httpRequest({
        url: endpoint,
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${cfg.apiKey}`,
        },
        body: JSON.stringify({
          model: cfg.model,
          messages,
          tools: LOCAL_TOOLS,
          tool_choice: "auto",
        }),
        timeoutMs: 60000,
      });
      if (!res.ok) {
        const errText = await res.text().catch(() => "");
        throw new Error(`LLM HTTP ${res.status}: ${errText.slice(0, 240)}`);
      }
      const data = await res.json();
      const msg = data.choices && data.choices[0] && data.choices[0].message;
      if (!msg) throw new Error("LLM 返回空响应");
      return {
        text: typeof msg.content === "string" ? msg.content : "",
        toolCalls: (msg.tool_calls || []).map((tc) => ({
          id: tc.id || `tc_${Date.now()}`,
          name: tc.function && tc.function.name,
          args: (() => {
            try {
              return JSON.parse((tc.function && tc.function.arguments) || "{}");
            } catch (_) {
              return {};
            }
          })(),
        })),
        rawMessage: msg,
      };
    }

    async _callAnthropic(cfg, messages) {
      const endpoint = cfg.baseUrl.endsWith("/messages")
        ? cfg.baseUrl
        : `${cfg.baseUrl}/v1/messages`.replace("/v1/v1/", "/v1/");
      const sysParts = [];
      const anthMsgs = [];
      for (const m of messages) {
        if (m.role === "system") {
          sysParts.push(String(m.content || ""));
          continue;
        }
        if (m.role === "tool") {
          anthMsgs.push({
            role: "user",
            content: [{ type: "tool_result", tool_use_id: m.tool_call_id, content: String(m.content || "") }],
          });
          continue;
        }
        if (Array.isArray(m.content)) {
          const blocks = m.content.map((b) => {
            if (b.type === "image_url" && b.image_url && b.image_url.url) {
              const match = /^data:([^;]+);base64,(.+)$/.exec(b.image_url.url);
              if (match) {
                return { type: "image", source: { type: "base64", media_type: match[1], data: match[2] } };
              }
            }
            return { type: "text", text: String(b.text || "") };
          });
          anthMsgs.push({ role: m.role, content: blocks });
        } else {
          anthMsgs.push({ role: m.role, content: String(m.content || "") });
        }
      }
      const tools = LOCAL_TOOLS.map((t) => ({
        name: t.function.name,
        description: t.function.description,
        input_schema: t.function.parameters,
      }));
      const res = await this.platform.httpRequest({
        url: endpoint,
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "x-api-key": cfg.apiKey,
          "anthropic-version": "2023-06-01",
          "anthropic-dangerous-direct-browser-access": "true",
        },
        body: JSON.stringify({
          model: cfg.model,
          max_tokens: 4096,
          system: sysParts.join("\n\n"),
          messages: anthMsgs,
          tools,
        }),
        timeoutMs: 60000,
      });
      if (!res.ok) {
        const errText = await res.text().catch(() => "");
        throw new Error(`Anthropic HTTP ${res.status}: ${errText.slice(0, 240)}`);
      }
      const data = await res.json();
      const blocks = Array.isArray(data.content) ? data.content : [];
      const text = blocks.filter((b) => b.type === "text").map((b) => b.text).join("");
      const toolCalls = blocks
        .filter((b) => b.type === "tool_use")
        .map((b) => ({ id: b.id, name: b.name, args: b.input || {} }));
      return { text, toolCalls, rawMessage: { role: "assistant", content: text } };
    }

    async runTurn(history, userText, { imageDataUrl = "", onToolStep = null, maxSteps = 5 } = {}) {
      const cfg = await this.loadLlmConfig();
      if (!cfg.apiKey || !cfg.model) {
        throw new Error("请先在「本地模型设置」填写手机专用低限额 API Key 与模型名");
      }
      const userContent = imageDataUrl
        ? [
            { type: "text", text: userText || "请分析这张图片" },
            { type: "image_url", image_url: { url: imageDataUrl } },
          ]
        : userText;

      const messages = [
        { role: "system", content: this.systemPrompt },
        ...history,
        { role: "user", content: userContent },
      ];

      const trace = [];
      for (let step = 0; step < maxSteps; step += 1) {
        const reply =
          cfg.protocol === "anthropic"
            ? await this._callAnthropic(cfg, messages)
            : await this._callOpenAI(cfg, messages);

        if (!reply.toolCalls || reply.toolCalls.length === 0) {
          return { text: reply.text || "(无回复)", trace };
        }

        messages.push(reply.rawMessage);
        for (const tc of reply.toolCalls) {
          if (typeof onToolStep === "function") onToolStep({ phase: "start", name: tc.name, args: tc.args });
          let output = "";
          try {
            output = await this.executeTool(tc.name, tc.args);
          } catch (err) {
            output = `Error: ${err && err.message ? err.message : String(err)}`;
          }
          trace.push({ name: tc.name, args: tc.args, output });
          if (typeof onToolStep === "function") onToolStep({ phase: "done", name: tc.name, output });
          messages.push({ role: "tool", tool_call_id: tc.id, content: output });
        }
      }
      return { text: "已达到单轮工具调用上限，请继续追问。", trace };
    }
  }

  // ------------------------------------------------------------------ Client-side image compression (<=1600px)

  function compressImageFile(file, maxSide = 1600, quality = 0.82) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error("读取图片失败"));
      reader.onload = () => {
        const img = new Image();
        img.onerror = () => resolve(String(reader.result || ""));
        img.onload = () => {
          const scale = Math.min(1, maxSide / Math.max(img.width || 1, img.height || 1));
          const w = Math.max(1, Math.round(img.width * scale));
          const h = Math.max(1, Math.round(img.height * scale));
          const canvas = document.createElement("canvas");
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext("2d");
          if (!ctx) return resolve(String(reader.result || ""));
          ctx.drawImage(img, 0, 0, w, h);
          resolve(canvas.toDataURL("image/jpeg", quality));
        };
        img.src = String(reader.result || "");
      };
      reader.readAsDataURL(file);
    });
  }

  // ------------------------------------------------------------------ Companion UI Bootstrap (only shown in Remote/APK mode)

  async function mountCompanionUI() {
    const P = root.CodeletPlatform;
    if (!P || !P.state.isRemote || !root.document) return;
    P.registerServiceWorker();
    await P.loadSavedAuth();

    const agent = new MobileLocalAgent({ platform: P });
    const bar = root.document.getElementById("remote-bar");
    const overlay = root.document.getElementById("mobile-local-pane");
    const authDialog = root.document.getElementById("remote-auth-modal");
    if (!bar) return;

    bar.classList.remove("hidden");

    const modeSelect = root.document.getElementById("remote-mode-select");
    const authBtn = root.document.getElementById("remote-auth-btn");
    const pairBtn = root.document.getElementById("remote-pair-btn");
    const pairOut = root.document.getElementById("remote-pair-code");
    const localMsgs = root.document.getElementById("ml-messages");
    const localInput = root.document.getElementById("ml-input");
    const localSend = root.document.getElementById("ml-send");
    const localImgInput = root.document.getElementById("ml-img-input");
    const localImgPreview = root.document.getElementById("ml-img-preview");
    const localSyncBtn = root.document.getElementById("ml-sync-btn");
    const localCfgBtn = root.document.getElementById("ml-cfg-btn");
    const localCfgBox = root.document.getElementById("ml-cfg-box");
    const localQueueBtn = root.document.getElementById("ml-queue-btn");

    let pendingImage = "";
    let localHistory = [];
    const savedSess = await agent.store.getSession("default");
    if (savedSess && Array.isArray(savedSess.messages)) {
      localHistory = savedSess.messages;
    }

    function renderLocalMessages() {
      if (!localMsgs) return;
      localMsgs.innerHTML = "";
      if (!localHistory.length) {
        const empty = root.document.createElement("div");
        empty.className = "ml-empty";
        empty.textContent = "手机本地模式（电脑离线可用）：支持多轮对话、拍照识图、联网读网页、读写共享 Memory、一键留任务给电脑。";
        localMsgs.appendChild(empty);
        return;
      }
      for (const m of localHistory) {
        const el = root.document.createElement("div");
        el.className = `ml-msg ml-${m.role}`;
        if (m.imageDataUrl) {
          const im = root.document.createElement("img");
          im.src = m.imageDataUrl;
          im.className = "ml-thumb";
          el.appendChild(im);
        }
        const txt = root.document.createElement("div");
        txt.className = "ml-text";
        txt.textContent = typeof m.content === "string" ? m.content : "";
        el.appendChild(txt);
        localMsgs.appendChild(el);
      }
      localMsgs.scrollTop = localMsgs.scrollHeight;
    }

    function syncVisibility() {
      const showLocal = P.state.mode === "local_mobile";
      if (overlay) overlay.classList.toggle("hidden", !showLocal);
      if (authBtn) {
        authBtn.textContent = P.state.accessToken ? "已登录" : "登录 Relay";
      }
      if (pairBtn) {
        pairBtn.classList.toggle("hidden", !P.state.accessToken);
      }
    }

    async function refreshMachines() {
      if (!P.state.relayUrl || !P.state.accessToken) {
        renderMachineOptions();
        return;
      }
      try {
        const res = await P.relayFetch("/api/v1/machines");
        if (res.ok) {
          const data = await res.json();
          P.state.machines = data.machines || [];
          if (!P.state.activeMachineId && P.state.machines.length > 0) {
            const online = P.state.machines.find((m) => m.online) || P.state.machines[0];
            await P.setActiveMachine(online.machine_id);
          }
        }
      } catch (_) {}
      renderMachineOptions();
    }

    function renderMachineOptions() {
      if (!modeSelect) return;
      modeSelect.innerHTML = "";
      const optLocal = root.document.createElement("option");
      optLocal.value = "local_mobile";
      optLocal.textContent = "📱 手机本地模式 (24/7)";
      modeSelect.appendChild(optLocal);

      for (const m of P.state.machines || []) {
        const opt = root.document.createElement("option");
        opt.value = `host:${m.machine_id}`;
        opt.textContent = `${m.online ? "🟢" : "⚪"} ${m.name}${m.pending_tasks ? ` (${m.pending_tasks}待办)` : ""}`;
        modeSelect.appendChild(opt);
      }

      if (P.state.mode === "remote_host" && P.state.activeMachineId) {
        modeSelect.value = `host:${P.state.activeMachineId}`;
      } else {
        modeSelect.value = "local_mobile";
      }
    }

    if (modeSelect) {
      modeSelect.addEventListener("change", async () => {
        const v = modeSelect.value;
        if (v === "local_mobile") {
          await P.setMode("local_mobile");
          syncVisibility();
        } else if (v.startsWith("host:")) {
          await P.setActiveMachine(v.slice(5));
          await P.setMode("remote_host");
          syncVisibility();
          if (typeof root.connect === "function") root.connect();
        }
      });
    }

    if (authBtn && authDialog) {
      authBtn.onclick = () => {
        const urlIn = root.document.getElementById("ra-url");
        if (urlIn && !urlIn.value) urlIn.value = P.state.relayUrl || "";
        authDialog.classList.remove("hidden");
      };
      const closeBtn = root.document.getElementById("ra-close");
      if (closeBtn) closeBtn.onclick = () => authDialog.classList.add("hidden");
      const submitBtn = root.document.getElementById("ra-submit");
      if (submitBtn) {
        submitBtn.onclick = async () => {
          const errEl = root.document.getElementById("ra-err");
          if (errEl) errEl.textContent = "";
          const relayUrl = P.normalizeRelayUrl(root.document.getElementById("ra-url")?.value);
          const username = String(root.document.getElementById("ra-user")?.value || "").trim();
          const password = String(root.document.getElementById("ra-pass")?.value || "");
          const totp = String(root.document.getElementById("ra-totp")?.value || "").trim();
          if (!relayUrl || !username || !password || !totp) {
            if (errEl) errEl.textContent = "请完整填写 Relay 地址、用户名、密码和 6 位 2FA 验证码";
            return;
          }
          submitBtn.disabled = true;
          try {
            const res = await P.httpRequest({
              url: `${relayUrl}/api/v1/auth/login`,
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ username, password, totp, device_name: "Android Companion", os: "android" }),
            });
            if (!res.ok) {
              const d = await res.json().catch(() => ({}));
              throw new Error(d.detail || `登录失败 (${res.status})`);
            }
            const data = await res.json();
            P.state.relayUrl = relayUrl;
            P.state.accessToken = data.access_token;
            P.state.refreshToken = data.refresh_token;
            P.state.deviceId = data.device_id;
            await P.secureSet("relay_url", relayUrl);
            await P.secureSet("access_token", data.access_token);
            await P.secureSet("refresh_token", data.refresh_token);
            await P.secureSet("device_id", data.device_id);
            authDialog.classList.add("hidden");
            await refreshMachines();
            await agent.syncMemory().catch(() => {});
            syncVisibility();
          } catch (err) {
            if (errEl) errEl.textContent = err.message || String(err);
          } finally {
            submitBtn.disabled = false;
          }
        };
      }
    }

    if (pairBtn && pairOut) {
      pairBtn.onclick = async () => {
        pairBtn.disabled = true;
        try {
          const res = await P.relayFetch("/api/v1/devices/pair-code", { method: "POST" });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const data = await res.json();
          pairOut.textContent = `配对码: ${data.code} (60s有效)`;
          pairOut.classList.remove("hidden");
        } catch (err) {
          pairOut.textContent = `失败: ${err.message}`;
          pairOut.classList.remove("hidden");
        } finally {
          pairBtn.disabled = false;
        }
      };
    }

    if (localImgInput) {
      localImgInput.addEventListener("change", async () => {
        const f = localImgInput.files && localImgInput.files[0];
        if (!f) return;
        pendingImage = await compressImageFile(f);
        if (localImgPreview) {
          localImgPreview.src = pendingImage;
          localImgPreview.classList.remove("hidden");
        }
      });
    }

    if (localCfgBtn && localCfgBox) {
      localCfgBtn.onclick = async () => {
        const hidden = localCfgBox.classList.toggle("hidden");
        if (!hidden) {
          const cfg = await agent.loadLlmConfig();
          const b = root.document.getElementById("ml-cfg-base");
          const m = root.document.getElementById("ml-cfg-model");
          const p = root.document.getElementById("ml-cfg-proto");
          if (b) b.value = cfg.baseUrl;
          if (m) m.value = cfg.model;
          if (p) p.value = cfg.protocol;
        }
      };
      const saveCfg = root.document.getElementById("ml-cfg-save");
      if (saveCfg) {
        saveCfg.onclick = async () => {
          await agent.saveLlmConfig({
            baseUrl: root.document.getElementById("ml-cfg-base")?.value,
            model: root.document.getElementById("ml-cfg-model")?.value,
            apiKey: root.document.getElementById("ml-cfg-key")?.value,
            protocol: root.document.getElementById("ml-cfg-proto")?.value,
          });
          localCfgBox.classList.add("hidden");
        };
      }
    }

    if (localSyncBtn) {
      localSyncBtn.onclick = async () => {
        localSyncBtn.disabled = true;
        try {
          const r = await agent.syncMemory();
          localSyncBtn.textContent = r.ok ? `同步完成 ↓${r.pulled} ↑${r.pushed}` : "同步失败";
          setTimeout(() => { localSyncBtn.textContent = "同步记忆"; }, 2500);
        } finally {
          localSyncBtn.disabled = false;
        }
      };
    }

    if (localQueueBtn) {
      localQueueBtn.onclick = async () => {
        const text = String(localInput?.value || "").trim();
        if (!text) return;
        localQueueBtn.disabled = true;
        try {
          const msg = await agent.executeTool("queue_for_desktop", { title: text.slice(0, 40), prompt: text });
          localHistory.push({ role: "assistant", content: msg });
          await agent.store.saveSession({ id: "default", messages: localHistory.slice(-40) });
          if (localInput) localInput.value = "";
          renderLocalMessages();
        } finally {
          localQueueBtn.disabled = false;
        }
      };
    }

    async function sendLocal() {
      const text = String(localInput?.value || "").trim();
      if (!text && !pendingImage) return;
      const img = pendingImage;
      pendingImage = "";
      if (localInput) localInput.value = "";
      if (localImgPreview) localImgPreview.classList.add("hidden");
      if (localImgInput) localImgInput.value = "";

      localHistory.push({ role: "user", content: text || "[图片]", imageDataUrl: img || "" });
      renderLocalMessages();
      if (localSend) localSend.disabled = true;
      try {
        const apiHistory = localHistory.slice(0, -1).map((m) => ({ role: m.role, content: m.content }));
        const out = await agent.runTurn(apiHistory, text, { imageDataUrl: img });
        localHistory.push({ role: "assistant", content: out.text });
        await agent.store.saveSession({ id: "default", messages: localHistory.slice(-40) });
      } catch (err) {
        localHistory.push({ role: "assistant", content: `错误：${err.message || err}` });
      } finally {
        if (localSend) localSend.disabled = false;
        renderLocalMessages();
      }
    }

    if (localSend) localSend.onclick = sendLocal;
    if (localInput) {
      localInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          sendLocal();
        }
      });
    }

    renderLocalMessages();
    await refreshMachines();
    syncVisibility();
    if (P.state.mode === "remote_host" && P.state.accessToken && P.state.activeMachineId && typeof root.connect === "function") {
      root.connect();
    }
  }

  const exported = {
    LocalStore,
    MobileLocalAgent,
    LOCAL_TOOLS,
    stripHtmlToText,
    validateMemoryPath,
    mountCompanionUI,
  };

  root.CodeletMobile = exported;
  if (typeof root.document !== "undefined") {
    if (root.document.readyState === "loading") {
      root.document.addEventListener("DOMContentLoaded", () => { mountCompanionUI(); });
    } else {
      mountCompanionUI();
    }
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
