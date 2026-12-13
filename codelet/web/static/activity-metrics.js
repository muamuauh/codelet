"use strict";

const ActivityMetrics = (() => {
  function percentile(values, q) {
    const valid = values.filter(v => Number.isFinite(v) && v > 0).sort((a, b) => a - b);
    return valid.length ? valid[Math.ceil(q * valid.length) - 1] : null;
  }

  function compare(rows) {
    const groups = new Map();
    for (const row of rows) {
      const band = row.input_tokens >= 16000 ? "16k+" : row.input_tokens >= 4000 ? "4–16k" : "<4k";
      const id = JSON.stringify([row.model, band]);
      if (!groups.has(id)) groups.set(id, {model:row.model, band, calls:[]});
      groups.get(id).calls.push(row);
    }
    return [...groups.values()].map(({model, band, calls}) => {
      const ok = calls.filter(r => r.kind !== "model_error");
      const priced = ok.filter(r => r.cost_source !== "none" && Number.isFinite(r.cost_usd));
      const sources = new Set(priced.map(r => r.cost_source || "estimate"));
      const known = ok.filter(r => r.cache_reported && r.input_tokens > 0);
      const sum = (list,k) => list.reduce((n,r) => n + (r[k] || 0), 0);
      return {model, band, n:calls.length, ok:ok.length,
        first:percentile(ok.map(r => r.ttft_ms), .5), p95:percentile(ok.map(r => r.latency_ms), .95),
        cache:known.length ? sum(known, "cache_read_tokens") / sum(known, "input_tokens") : null,
        cost:priced.length ? sum(priced, "cost_usd") / priced.length : null,
        basis:priced.length !== ok.length ? "partial" : sources.size > 1 ? "mixed" : [...sources][0]};
    });
  }

  function limits(data, prefs) {
    const hits = [];
    for (const key of ["session", "today"]) {
      const item = data[key];
      if (!item) continue;
      const tokens = item.input_tokens + item.output_tokens;
      if (prefs[key+"Tokens"] > 0 && tokens >= prefs[key+"Tokens"]) hits.push(key+"Tokens");
      if (prefs[key+"Cost"] > 0 && item.cost_basis !== "none" && item.cost_usd >= prefs[key+"Cost"]) hits.push(key+"Cost");
    }
    return hits;
  }

  return {compare, limits};
})();
if (typeof module !== "undefined") module.exports = ActivityMetrics;
