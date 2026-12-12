const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const src = fs.readFileSync(require.resolve("../codelet/web/static/app.js"), "utf8");
const ctx = { SVG_COPY: "", fmtCompact: String };
vm.runInNewContext(src.slice(src.indexOf("function escHtml("), src.indexOf("function wireCodeCopies(")), ctx);
vm.runInNewContext(src.slice(src.indexOf("function cacheSummary("), src.indexOf("function onCockpit(")), ctx);

function incremental(text, step) {
  const state = { stable: 0, scanned: 0, lineStart: 0, fence: "" };
  let committed = "";
  for (let offset = 0; offset < text.length; offset += step) {
    const next = text.slice(0, offset + step);
    const start = state.stable;
    ctx.advanceMarkdown(state, next);
    assert.equal(state.scanned, next.length);
    assert.ok(state.stable >= start && state.stable <= next.length);
    committed += ctx.renderMarkdown(next.slice(start, state.stable));
  }
  return committed + ctx.renderMarkdown(text.slice(state.stable));
}

test("arbitrary chunk boundaries match full Markdown, including CRLF and unfinished fences", () => {
  const fence = "\x60".repeat(3);
  const examples = [
    ["# Hello", "", "a | b", "---|---", "1 | 2", "", "- [x] a", "- b", "", "end"],
    ["intro", fence + "js", "const x = 1;", "", "<tag>", fence, "after", "", "end"],
    [fence + "\x60md", fence, "", "inner", fence + "\x60", "", "outside"],
    [fence, fence, "after", "", fence + "js", "a", "", "b"],
    [fence + "py", "print(1)", fence, fence + "text", "last", fence],
  ];
  for (const lines of examples) {
    for (const newline of ["\n", "\r\n"]) {
      const input = lines.join(newline);
      for (const step of [1, 2, 7, 31, 256]) {
        assert.equal(incremental(input, step), ctx.renderMarkdown(input));
      }
    }
  }
});

test("blank lines inside long code stay in the live preview until the matching fence closes", () => {
  const state = { stable: 0, scanned: 0, lineStart: 0, fence: "" };
  const input = "intro\n\n\x60\x60\x60js\n" + "let x = 1;\n\n".repeat(800);
  for (let i = 1; i < input.length; i += 53) ctx.advanceMarkdown(state, input.slice(0, i));
  assert.equal(state.stable, 7);
  assert.equal(state.body, 13);
  const closed = input + "\x60\x60\x60\n";
  ctx.advanceMarkdown(state, closed + "more");
  assert.equal(state.stable, closed.length);
  assert.equal(state.fence, "");
});

test("cockpit distinguishes zero from unknown and explains previous long misses", () => {
  const cache = { total_calls: 5, reported_calls: 3, latest_hit_pct: null };
  assert.match(ctx.cacheSummary(cache, false), /3\/5.*未上报/);
  Object.assign(cache, { latest_hit_pct: 0, long_prompt_tokens: 4096, long_zero_calls: 2, last_zero_hint: "compacted" });
  assert.match(ctx.cacheSummary(cache, false), /最近 0%.*4096.*2 次.*压缩/);
  assert.match(ctx.cacheSummary(cache, true), /Latest 0%.*compacted/);
});
