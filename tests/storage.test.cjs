const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

function setup() {
  const src = fs.readFileSync(require.resolve("../codelet/web/static/app.js"), "utf8");
  const released = [], discarded = [];
  const ctx = {
    URL: { createObjectURL: file => "blob:" + file.name, revokeObjectURL: url => released.push(url) },
    attachments: [], btwAttachments: [], _uploadingChips: [], stagedFiles: new Map(), stagedBtwFiles: new Map(),
    btwLocalUrls: new Map(), delivery: { queues: new Map(), pending: new Map() },
    connectionId: "tab", storageAction: async (action, ids) => discarded.push([action, ...ids]),
  };
  vm.runInNewContext(src.slice(src.indexOf("const historyBucketCache ="), src.indexOf("function preferredHistoryMode("))
    + "\nthis.pages = historyBucketCache; this.live = activeBlobUrls;", ctx);
  return { ctx, released, discarded };
}

test("closing a transcript releases only unused image previews", () => {
  const { ctx, released, discarded } = setup();
  assert.equal(ctx.trackBlobUrl({ type: "text/plain" }), "");
  const [preview, queued, staged, pending] = ["preview", "queued", "staged", "pending"].map(
    name => ({ url: ctx.trackBlobUrl({ type: "image/png", name }), upload_id: name }));
  ctx.delivery.queues.set("old", [{ attachments: [queued] }]);
  ctx.stagedBtwFiles.set("other", [staged]);
  ctx.delivery.pending.set("sending", { attachments: [pending] });
  ctx.revokeAllBlobUrls();
  assert.deepEqual(released, [preview.url]);
  ctx.discardUploads([queued]);
  assert.equal(ctx.live.size, 2);
  assert.deepEqual(discarded, [["release", "queued"]]);
});

test("history cache evicts old pages and skips large tool outputs", () => {
  const { ctx } = setup();
  for (let i = 0; i < 15; i++) ctx.setBucketCache(i, [{ text: "history" }]);
  assert.equal(ctx.pages.size, 12);
  assert.equal(ctx.pages.has(0), false);
  ctx.setBucketCache(15, [{ steps: [{ output: "x".repeat(300000) }] }]);
  assert.equal(ctx.pages.has(15), false);
});
