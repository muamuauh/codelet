"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const platform = require("../codelet/web/static/platform.js");
const mobile = require("../codelet/web/static/mobile-local-agent.js");

test("platform URL helpers and local vs remote WS routing", async () => {
  assert.equal(platform.normalizeRelayUrl("codelet.example.com/"), "https://codelet.example.com");
  assert.equal(platform.toWsBase("https://codelet.example.com"), "wss://codelet.example.com");
  assert.equal(platform.toWsBase("http://1.2.3.4:8787"), "ws://1.2.3.4:8787");

  // Remote local_mobile mode returns null so app.js does not spam WS reconnects
  platform.state.isRemote = true;
  platform.state.mode = "local_mobile";
  platform.state.relayUrl = "https://codelet.example.com";
  platform.state.accessToken = "jwt_abc";
  platform.state.activeMachineId = "host_1";
  assert.equal(platform.getWsUrl(12), null);

  // Remote host mode builds relay WS URL with token and last_seq
  platform.state.mode = "remote_host";
  assert.equal(
    platform.getWsUrl(12),
    "wss://codelet.example.com/api/v1/machines/host_1/ws?token=jwt_abc&last_seq=12"
  );
});

test("mobile local agent HTML stripping and memory path validation", () => {
  const txt = mobile.stripHtmlToText("<html><script>alert(1)</script><body><h1>Hello</h1><p>World &amp; AI</p></body></html>");
  assert.equal(txt, "Hello World & AI");

  assert.equal(mobile.validateMemoryPath("user/prefs.md"), "user/prefs.md");
  assert.equal(mobile.validateMemoryPath("/user\\idea.md"), "user/idea.md");
  assert.equal(mobile.validateMemoryPath("../secrets.md"), null);
  assert.equal(mobile.validateMemoryPath("user/note.txt"), null);
});

test("mobile local agent 4-tool ReAct loop (web_fetch, memory sync, queue_for_desktop)", async () => {
  const kv = new Map([
    ["llm_base_url", "https://llm.test/v1"],
    ["llm_model", "test-model"],
    ["llm_api_key", "sk-mobile-low-limit"],
    ["llm_protocol", "openai"],
  ]);
  const queued = [];
  const syncedPushes = [];
  let llmStep = 0;

  const fakePlatform = {
    state: {
      isRemote: true,
      relayUrl: "https://relay.test",
      accessToken: "jwt_1",
      activeMachineId: "host_pc1",
    },
    async secureGet(k) { return kv.get(k) || ""; },
    async secureSet(k, v) { kv.set(k, v); },
    async httpRequest({ url, method }) {
      if (url === "https://docs.example/page" && method === "GET") {
        return { ok: true, status: 200, text: async () => "<article>Codelet mobile works!</article>" };
      }
      if (url === "https://llm.test/v1/chat/completions") {
        llmStep += 1;
        if (llmStep === 1) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              choices: [{
                message: {
                  role: "assistant",
                  content: "",
                  tool_calls: [
                    { id: "tc1", type: "function", function: { name: "web_fetch", arguments: JSON.stringify({ url: "https://docs.example/page" }) } },
                    { id: "tc2", type: "function", function: { name: "memory_write", arguments: JSON.stringify({ path: "user/mobile_note.md", content: "# Mobile Note\nOK" }) } },
                    { id: "tc3", type: "function", function: { name: "queue_for_desktop", arguments: JSON.stringify({ title: "Run pytest", prompt: "Verify relay tests" }) } },
                  ],
                },
              }],
            }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({ choices: [{ message: { role: "assistant", content: "已完成查资料、记记忆并留待办给电脑。" } }] }),
        };
      }
      throw new Error(`unexpected URL ${url}`);
    },
    async relayFetch(path, opts = {}) {
      if (path.startsWith("/api/v1/sync/memory") && (!opts.method || opts.method === "GET")) {
        return { ok: true, status: 200, json: async () => ({ items: [], latest_rev: 0 }) };
      }
      if (path === "/api/v1/sync/memory" && opts.method === "POST") {
        const body = JSON.parse(opts.body);
        syncedPushes.push(...body.items);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            latest_rev: 1,
            accepted: body.items.map((i) => ({ path: i.path, rev: 1, sha256: "abc" })),
            conflicts: [],
          }),
        };
      }
      if (path === "/api/v1/offline-tasks" && opts.method === "POST") {
        const body = JSON.parse(opts.body);
        queued.push(body);
        return { ok: true, status: 200, json: async () => ({ task: { task_id: "task_1", ...body } }) };
      }
      return { ok: false, status: 404, json: async () => ({}) };
    },
  };

  const store = new mobile.LocalStore();
  const agent = new mobile.MobileLocalAgent({ platform: fakePlatform, store });
  const res = await agent.runTurn([], "帮我看下这个文档、记到记忆，并给电脑留个跑测试的任务");

  assert.equal(res.text, "已完成查资料、记记忆并留待办给电脑。");
  assert.equal(res.trace.length, 3);
  assert.equal(res.trace[0].output, "Codelet mobile works!");
  assert.equal(syncedPushes.length, 1);
  assert.equal(syncedPushes[0].path, "user/mobile_note.md");
  assert.equal(queued.length, 1);
  assert.equal(queued[0].target_machine, "host_pc1");

  const readBack = await agent.executeTool("memory_read", { path: "user/mobile_note.md" });
  assert.equal(readBack, "# Mobile Note\nOK");
});
