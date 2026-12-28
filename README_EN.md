<div align="center">

<img src="./assets/logo.svg" alt="codelet Logo" width="84" height="84" />

<h1>codelet</h1>

<p><strong>Lightweight, Transparent, Extensible AI Coding Agent Framework — CLI Terminal Mode, 3-Pane Web Workbench &amp; Windows Desktop App</strong></p>

<p>
  Async Parallel Agent Loop · Native Web Search &amp; Extraction · 3-Tier Input Prediction · Native Cockpit Telemetry · 4 Modes with Interactive Plan Clarification · Plugin API v5 Remote Gateway &amp; Encrypted Secrets · Windows Desktop (DPAPI Vault / Auto-Update / 1.4s Cold Start)
</p>

<p>
  <img src="https://img.shields.io/static/v1?label=Version&message=v0.1.35&color=10b981&style=flat-square" alt="Version" />
  <img src="https://img.shields.io/static/v1?label=Tests&message=811+Python+%2B+50+Node&color=22c55e&style=flat-square" alt="Tests" />
  <img src="https://img.shields.io/static/v1?label=License&message=MIT&color=2563eb&style=flat-square" alt="License" />
  <img src="https://img.shields.io/static/v1?label=Python&message=3.10%2B&color=0f172a&style=flat-square" alt="Python" />
  <img src="https://img.shields.io/static/v1?label=UI&message=CLI+%7C+Web+%7C+Desktop&color=0284c7&style=flat-square" alt="UI" />
  <img src="https://img.shields.io/static/v1?label=Platform&message=Windows+%7C+macOS+%7C+Linux&color=475569&style=flat-square" alt="Platform" />
</p>

<p>
  <a href="./README.md">简体中文</a> | <strong>English</strong>
</p>

<p>
  <a href="#preview">Preview</a> |
  <a href="#key-features">Key Features</a> |
  <a href="#modes--thinking-effort">Modes &amp; Effort</a> |
  <a href="#two-layer-capabilities">Plugins &amp; Skills</a> |
  <a href="#quick-start">Quick Start</a> |
  <a href="#architecture">Architecture</a> |
  <a href="#evaluations--tests">Tests</a>
</p>

</div>

---

> **Design Philosophy**: Keep the core engine (`agent_loop`, `context`, `permissions`, `events`, `config`, `telemetry`) compact and readable (~3,000 LOC) with every design trade-off documented. A minimal `AgentSink` protocol decouples `AgentLoop` from UI rendering so one engine drives a **Rich CLI REPL**, a **zero-build 3-pane local Web Workbench**, and a **Windows Desktop App**. Works natively with Anthropic and any OpenAI-compatible endpoint (DeepSeek, OpenRouter, Ollama, vLLM, etc.).

## Preview

<div align="center">
  <img src="./docs/ui.png" alt="codelet Desktop &amp; Web Workbench Preview" width="880" />
  <br />
  <sub><strong>Resizable 3-Pane Workbench &amp; Windows Desktop App · Conversations &amp; 2-Layer Capabilities · Streaming Chat &amp; Unified Composer · Cockpit / Side /btw / Tasks / Changes</strong></sub>
</div>

## Key Features

| Module | Capabilities |
| :--- | :--- |
| **Async Parallel Agent Loop** | Native `asyncio` loop dispatching multiple tool calls concurrently via `asyncio.gather` while preserving exact `tool_use` order (serializing concurrent writes to the same file) and isolating per-tool errors; automatic exponential backoff retries on transient upstream 5xx / 408 / 429 and connection drops; supports batched `edit_file` (`edits`/`replace_all`), live text & reasoning streaming with instant **Stop** cancellation, and `AUTO`-mode auto-continue while todo items remain open. |
| **Native Web Search & Smart Fetch** | Built-in `web_search` and hardened `web_fetch` supporting **DeepSeek standalone Search & Fetch APIs** (model-ready summaries + automatic cloud fallback on anti-bot/403/SPA pages), **Bocha / Tavily / Perplexity / Exa / Serper / Brave / SearXNG**, plus zero-key fallback (**Exa MCP / DDG / Yahoo / 360**); includes global & per-call domain allow/block lists, `web_fetch(url, prompt=...)` lightweight model extraction, and a DPAPI-encrypted Settings Center panel with one-click live testing. |
| **3-Tier Input Prediction** | Codex / Claude Code–inspired hybrid prediction: **L0** instant local reply cues & per-workspace input history prefix completion, **L1** post-turn next-prompt prediction (`aux` lightweight model default + Codex-style `cache_fork` prefix-cache reuse), and **L2** debounced mid-typing AI suffix completion rendered via caret-aligned mirror overlay (`Tab` accept, `Ctrl+→` word-by-word, IME-safe). |
| **Native Office Docs & Fast Startup** | `read_file` natively parses `.docx`, `.xlsx`, and `.pdf` (bundled with built-in **`office-docs`** skill); non-blocking concurrent HTTP MCP handshakes, TTL-cached sandbox probes, mtime-cached DPAPI vault, and deferred background app-plugin restore bring packaged desktop cold start down to ~1.4s. |
| **[Activity](docs/optimization-roadmap.md)** | Open Activity in the sidebar for turn timelines, cache details, model comparisons, budgets, background jobs and conversation branches. Set session limits locally. Enable Cockpit for daily limits and cross-session metrics. |
| **Native Cockpit Plugin** | Default-enabled `cockpit` plugin featuring project/session selector & 3s live refresh, SVG context ring + 5-segment hover breakdown + one-click `/compact`, accurate cache-write & relay-billed cost accounting (`auto` / `estimate` / `provider` per profile, auxiliary calls tracked separately), TTFT/Avg/P95 latency & `tok/s` 24-turn trend charts, and cross-session today / 7-day spend charts. |
| **CLI Terminal Mode (Rich REPL & One-Shot)** | Full-featured terminal workflow (`codelet` or `python -m codelet`) with zero browser overhead: supports interactive REPL and one-shot commands (`codelet "prompt"`), sharing the exact same `AgentLoop`, streaming output, diff approvals, `--mode` / `--effort` / `--profile` / `--resume` / `--trace`, and `/slash` commands — ideal for SSH sessions, headless servers, and shell scripting. Shares `~/.codelet/` config and sessions seamlessly with Web & Desktop. |
| **Windows Desktop & 3-Pane Workbench** | Standalone **Windows Desktop App** (Electron + bundled PyInstaller FastAPI sidecar with parallel boot & lazy-proxy LLM SDKs): features **AGY Desktop left sidebar**, **Plan A adaptive editorial center pane + T1 unified topbar + inline slash command pills**, **Plan 2A single-dropdown right sidebar & expandable in-chat Tasks**, and compositor micro-transitions; 4 WCAG AA palettes & 4 font-size tiers, fast session switching (`day_buckets` embedded in `resumed` + `DocumentFragment` batching), full-text search (`Ctrl+Shift+F`), instant window quit, silent start-at-login (`--hidden`), **precise one-shot Windows Task Scheduler wake** (merging user + plugin schedules with `--wake-check` preflight guard), **silent background auto-updates with top-right restart pill**, and a 6-section **Settings Center** (**General / Models & API / Security & Web / Autonomy / Plugins / About**) with DPAPI encrypted secrets. |
| **Isolated `/btw` Side Q&A** | Extracted side-panel Q&A runner (`btw.py`, `Side /btw` & CLI `/btw`) supporting pasted, attached, or dropped images and text files with optional read-only main-context snapshot — **never mutates main conversation messages** and runs concurrently even while a main turn is busy. |
| **Dynamic Model Catalog** | Periodically fetches models from OpenAI-compatible endpoints (`GET /v1/models`) with local TTL disk cache, searchable picker, vendor tabs, context length / pricing / vision / reasoning badges, handle-only drag reordering, and automatic pricing + context-window sync. |
| **4-Layer Compaction, Deferred Tools & SubAgents** | L0 large-output spill → L1 zero-LLM old tool output clearing → L2 7-section rolling summary (defaulting empty `compact_model` to the active main model to preserve fidelity) → L3 pair-safe hard ceiling; slim core schemas + **`tool_search` deferred on-demand discovery** + `UnifiedKnowledgeIndex` prompt budget caps + `CLAUDE.md` / `AGENTS.md` loading; parallel `task` subagents with **`explore` (read-only) / `worker`** presets, live progress streaming, abortable cancellation, permission/remote isolation, and tool-less synthesis fallback. |
| **GitHub Skill Hot-Install & Creator** | Supports both flat `*.md` and `<name>/SKILL.md` bundles (`scripts/`, `references/`); paste any GitHub URL or run `/install <url>` for frontmatter normalization, script security audit, and instant hot-reload; ships with built-in **`skill-creator`**, **`plugin-creator`**, read-only **`plugin_info`** introspection, and `create_plugin_pack`. |

---

## Modes & Thinking Effort

### 4 Permission Modes (`--mode` / `/mode` / UI Switcher)

| Mode | File Edits | Shell Commands (`bash`) | Best For |
| :--- | :--- | :--- | :--- |
| **`normal`** | Unified diff approval | Safe dev commands auto-run; others confirm | Everyday collaborative coding |
| **`ask`** *(default)* | Unified diff approval | All non-read-only commands confirm | Cautious changes on sensitive repos |
| **`plan`** | Hard-blocked (allowlist) | Read-only inspection commands only | Interactive clarifying options (`ask_user_question`), inline plan annotations & one-click approve |
| **`auto`** | Auto-approved | Auto-run (hard `denied_patterns` guard stays on) | Fast autonomous batch edits (auto-continues while todos remain open) |

### 5 Thinking Effort Levels (`--effort` / `/effort` / `Think` Pill / Cockpit)

- **`auto`** *(default)* — follows the upstream model's default reasoning behavior
- **`off`** — disables reasoning (`reasoning_effort="none"` on OpenAI-compatible endpoints; omits Anthropic `thinking`)
- **`low` / `medium` / `high`** — maps to `reasoning_effort` on OpenAI-compatible endpoints and `thinking.budget_tokens` (`2048 / 6144 / 12288`) on Anthropic, with automatic fallback retry for non-reasoning models.

---

## Two-Layer Capabilities

- **Upper Layer · Plugins (`Plugins · Packs` · Plugin API v2–v5)**: Hot-pluggable feature packs bundling `Tools + Skills + Commands + Dynamic UI Panels + Middleware + TurnPolicy`. Features **reversible `PluginHandle.dispose()` / `ctx.effect()`** in-place hot-plugging, optional **`requires` topological ordering + cascade unmount**, directory bundles (`.codelet/plugins/<name>/`), **API v2** managed background jobs / notifications / agent wake-up / reversible UI branding & theme overrides, **API v3** encrypted `type: "secret"` settings (Windows DPAPI / OS Keychain + automatic `[REDACTED]` output scrubbing), **API v4** app-scope `setup_app(app)` daemons, plugin-owned background sessions (`app.session(...)`), and `register_schedule_view` (integrated into precise Windows wake), **API v5** `gateway` virtual WS/HTTP remote bridge protected by kernel-enforced `remote_guard.py`, and read-only `plugin_info` introspection.
  - Built-in plugins: **`cockpit`** *(default on)*, **`mcp`** *(stdio & HTTP/SSE MCP bridge)*, **`rag`**, **`memory`**, **`evolve`** *(with `create_plugin_pack`, `inv`/`dom` structured `experience` library + `SurfaceSpec` guards, and zero-cost `/evolve audit|reflect`)*, **`sandbox`**, **`router`**.
- **Base Layer · Capabilities (`Tools` & `Skills`)**: Fine-grained toggles grouped by origin (`Core / From plugins / Self-evolved` for tools; `Built-in / From plugins / Standalone · Project / Standalone · Global` for skills). Ships with built-in **`skill-creator`** and **`plugin-creator`** skills.

---

## Quick Start

### Option A: Download Windows Desktop App (Recommended, Zero Setup)

Download from [GitHub Releases](https://github.com/muamuauh/codelet/releases/latest):
- **`codelet-Setup-x.y.z.exe`** *(Recommended)* — Per-user NSIS installer (no admin required, Start Menu/Desktop shortcuts, Explorer right-click **"Open with codelet"**, fastest startup, automatic GitHub Releases update checks).
- **`codelet-x.y.z-portable.exe`** — Single-file portable executable.
- **`codelet-x.y.z-win-x64-unpacked.zip`** — Extract and run `codelet.exe` directly.

Click the bottom-left **Settings (⚙)** button to open the Settings Center — configure providers & API Keys (stored encrypted via Windows DPAPI), switch UI language (Chinese / English) and close-to-tray behavior under **General**, toggle and configure individual plugins under **Plugins**, and check for updates under **About**.

### Option B: Run from Source (CLI / Web / Desktop Dev)

```bash
conda create -n codelet python=3.10 -y
conda activate codelet
pip install -e ".[dev,web]"

cp .env.example .env
# Edit .env: set LLM_BASE_URL, LLM_API_KEY, LLM_MODEL
```

```bash
# 1. Interactive CLI REPL (or simply `codelet` when installed in PATH)
python -m codelet

# 2. One-shot CLI prompt with mode & thinking effort
python -m codelet --mode normal --effort medium "Audit TODOs across this repo"

# 3. Resume a saved session or switch profile from CLI
python -m codelet --profile deepseek --resume <session-id>

# 4. Launch local 3-pane Web Workbench
python -m codelet.web
```

> CLI mode shares the same `~/.codelet/` config, sessions, and `schedule_task` store as Web & Desktop. Background 15-second schedule polling runs in the Web / Desktop server process.

---

## Architecture

```mermaid
flowchart LR
    subgraph UI["UI Layer (via AgentSink)"]
        CLI["Rich CLI REPL"]
        Web["3-Pane Web &amp; Electron Desktop<br/>Plan A / 2A · Silent Updates · --wake-check"]
    end

    subgraph Core["Core Engine (codelet/)"]
        Loop["AgentLoop + TurnState + btw.py<br/>Parallel Scheduler · Serial-Probe Detector"]
        Gate["PermissionGate + Hooks + Sandbox"]
        Ctx["ConversationContext + UnifiedKnowledgeIndex<br/>L0-L3 Compaction · CLAUDE.md / AGENTS.md"]
        Tel["Telemetry + Scheduler<br/>Cache · TTFT · Precise One-Shot Wake"]
    end

    subgraph Caps["2-Layer Capabilities"]
        Plugins["Plugins · Packs (API v2-v5 · Reversible)<br/>cockpit / mcp / rag / memory / evolve / sandbox / router"]
        Atoms["Base Capabilities + SubAgent<br/>Core Tools + tool_search + explore/worker"]
    end

    subgraph LLM["LLM Abstraction (Lazy SDK Proxies)"]
        Catalog["ModelCatalog<br/>TTL Disk Cache + Pricing Sync"]
        Clients["AnthropicClient / OpenAICompatClient<br/>Streaming · Reasoning · JEV Decision"]
    end

    CLI <--> Loop
    Web <--> Loop
    Loop --> Gate
    Loop --> Ctx
    Loop --> Tel
    Plugins --> Atoms
    Loop --> Plugins
    Loop --> Atoms
    Loop <--> Clients
    Catalog -.->|"context_window / pricing"| Loop
```

---

## Evaluations & Tests

```bash
pytest -q                                        # 811 passed
node --test tests/*.test.cjs                     # 50 passed
python scripts/bump-version.py --check           # verify version sync across all 6 files
python -m evals.session_audit --recent 10        # zero-cost real-session process audit
python -m evals.harness_opt --dry-run            # offline contrastive harness optimizer smoke test
python -m evals.runner                           # local task eval suite
python -m evals.swebench.run_swebench --gold --limit 5
```

Deep-dive docs (in Chinese): [docs/user-manual.md](./docs/user-manual.md) · [USAGE.md](./USAGE.md) · [docs/architecture.md](./docs/architecture.md) · [docs/plugin-architecture.md](./docs/plugin-architecture.md) · [docs/flow-diagrams.md](./docs/flow-diagrams.md) · [docs/technical-details.md](./docs/technical-details.md) · [docs/evaluation.md](./docs/evaluation.md) · [docs/interview-qa.md](./docs/interview-qa.md) · [docs/releasing.md](./docs/releasing.md).

---

## License

MIT © 2026 [muamuauh](https://github.com/muamuauh)
