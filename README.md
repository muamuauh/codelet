<div align="center">

<img src="./assets/logo.svg" alt="codelet Logo" width="84" height="84" />

<h1>codelet</h1>

<p><strong>轻量、透明、可扩展的 AI 编码助手框架 · 支持 CLI 终端模式、三栏 Web 工作台与 Windows 桌面客户端</strong></p>

<p>
  异步并行 Agent Loop · 原生联网搜索与网页提炼 · 三层智能输入预测 · 原生 Cockpit 监控驾驶舱 · 四档权限与 Plan 交互澄清/划线审阅 · Plugin API v5 远程网关与加密密钥 · Windows 桌面版（DPAPI 加密 / 自动更新 / 1.4s 极速冷启动）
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
  <strong>简体中文</strong> | <a href="./README_EN.md">English</a>
</p>

<p>
  <a href="#界面预览">界面预览</a> |
  <a href="#核心功能">核心功能</a> |
  <a href="#执行模式与思考强度">执行模式</a> |
  <a href="#两层能力集与插件">插件与技能</a> |
  <a href="#快速开始">快速开始</a> |
  <a href="#架构设计">架构设计</a> |
  <a href="#评测与测试">评测与测试</a> |
  <a href="#深入文档">深入文档</a>
</p>

</div>

---

> **设计理念**：核心引擎（`agent_loop / context / permissions / events / config / telemetry`）保持在 ~3,000 行，精简透明且每一处工程取舍都有明确动机与文档说明；通过极小的 `AgentSink` 协议将核心 `AgentLoop` 与交互界面解耦，一套引擎同时驱动 **Rich 终端 REPL**、**零构建链原生三栏 Web 工作台**与 **Windows 桌面客户端**；默认兼容 Anthropic 原生与任意 OpenAI 协议服务端点（DeepSeek / OpenRouter / Ollama / vLLM 等）。

## 界面预览

<div align="center">
  <img src="./docs/ui.png" alt="codelet Desktop &amp; Web Workbench Preview" width="880" />
  <br />
  <sub><strong>三栏可拖拽工作台与 Windows 桌面客户端 · 左侧会话与两层能力集 · 中栏流式对话与一体化输入卡片 · 右侧 Cockpit / Side /btw / Tasks / Changes</strong></sub>
</div>

## 核心功能

| 模块 | 核心能力 |
| :--- | :--- |
| **异步并行 Agent Loop** | 原生 `asyncio` 驱动，单轮多 `tool_use` 经 `asyncio.gather` 并发执行并严格按原始顺序回填（同文件并发写自动串行防覆盖），单个工具异常自动隔离；上游瞬时 5xx / 408 / 429 与断连自动指数退避重试，支持 `edit_file` 批量 `edits`/`replace_all`、实时 Token / 推理链流式输出、随时 **Stop** 中断，以及 `AUTO` 模式下未完成 todo 自动续跑（带 `auto_continue_max` 与暂停原因提示）。 |
| **原生联网搜索与网页提炼** | 内置 `web_search` 与加固版 `web_fetch`：支持 **DeepSeek Search & Fetch API**（高质长摘要 + 遇到反爬/403/空白 SPA 自动云端回退抓取）、**博查 Bocha / Tavily / Perplexity / Exa / Serper / Brave / SearXNG** 及 **Exa 零 Key MCP / DDG / Yahoo / 360** 自动多级兜底；支持全局与单次域名白/黑名单过滤、`web_fetch(url, prompt=...)` 轻量模型按焦点提炼，以及设置中心「联网搜索」DPAPI 加密配置与一键测试。 |
| **三层智能输入预测** | 对齐 Codex / Claude Code 的三层混合预测：**L0 本地即时层**（0ms 助手回复提示 + 工作区历史前缀匹配）、**L1 回合后单句预测**（支持轻量模型 `aux` 与 Codex 风格 `cache_fork` 缓存复用双模式）、**L2 打字停顿实时 AI 续写**（光标后 Mirror Overlay 灰字渲染，支持 `Tab` 接受、`Ctrl+→` 按词接受与中文 IME 防护）。 |
| **原生 Office 文档读取与技能** | `read_file` 原生免依赖直读 `.docx` / `.xlsx` / `.pdf`（带表格与分段结构化提取），内置 **`office-docs`** 技能引导高质量文档检视与生成。 |
| **[工作台记录](docs/optimization-roadmap.md)** | 从左侧查看回合时间线、缓存和模型对比、预算、后台任务与会话分支。可按会话设置费用和 Token 提醒，启用 Cockpit 后还能查看跨会话记录并设置当日提醒。 |
| **原生 Cockpit 驾驶舱** | 内置 `cockpit` 插件（默认启用）：顶部支持按项目筛选、历史会话检视与 3s 级自动刷新；SVG 上下文环形仪表盘 + 5 段悬浮构成明细 + 一键 `/compact`；精确解析缓存读写（含 `cacheCreationInputTokens` / `ephemeral_*`）与中转站实付 `cost`（支持按 profile 切换计费来源），将摘要/标题/`/btw`/router 等辅助调用独立记账；TTFT / 均值 / P95 延迟与 `tok/s` 近 24 轮趋势图及跨会话今日 / 7 日消费统计。 |
| **CLI 终端模式（Rich REPL & 单次执行）** | 零浏览器依赖的终端交互模式（`codelet` 或 `python -m codelet`），支持交互式 REPL 与单次命令行任务（`codelet "任务描述"`），完整复用核心 `AgentLoop`、流式输出、diff 审批、`--mode` / `--effort` / `--profile` / `--resume` / `--trace` 及绝大多数 `/slash` 命令，适合 SSH 远程开发、纯终端工作流与脚本集成；与 Web / 桌面端共享 `~/.codelet/` 配置、会话与定时任务列表。 |
| **桌面客户端与三栏工作台** | 提供 **Windows 独立桌面版**（Electron + 内置 PyInstaller 后端，并行冷启动 + 延迟代理 LLM SDK）：采用 **AGY Desktop 风格左侧栏**、**Plan A 编辑型自适应中栏 + T1 统一顶栏 + 行内斜杠命令药丸**、**Plan 2A 极简下拉右侧栏与对话内展开 Tasks** 及合成层点击微动效；内置 4 套配色排印与 4 档字号（WCAG AA 对比度）、历史按天折叠与会话秒切（`resumed` 内嵌 `day_buckets` + `DocumentFragment` 批量渲染）、全文搜索（`Ctrl+Shift+F`）、关闭窗口瞬时退出、开机静默自启（`--hidden`）、**精准一次性 Windows 定时唤醒**（合并用户与插件 `next_run_at` + `--wake-check` 毫秒级前置守卫，零空转）、**后台静默自动更新与右上角重启更新胶囊**；六分区 **设置中心（通用 / 模型与接口 / 安全与联网 / 自主能力 / 插件 / 关于）**，支持模型路由（`compact_model` 留空默认沿用主模型）与 Windows DPAPI 加密存储。 |
| **`/btw` 隔离侧栏问答** | 独立抽离的旁路提问执行器（`btw.py`，Web 右侧 `Side /btw` + CLI `/btw`），支持直接粘贴、选择或拖入图片与文本文件，可附带主对话只读快照但**绝不污染主上下文**，即使主回合正在运行中也可以并发提问。 |
| **动态模型目录与多 Provider** | 自动从 OpenAI 兼容端点（`GET /v1/models`）拉取最新模型目录并本地 TTL 缓存（默认 24h），带搜索、厂商分组、上下文窗口 / 价格 / Vision / Reasoning 能力标签、手柄拖拽排序与一键刷新；定价与上下文上限自动同步到遥测与压缩预算。 |
| **四层压缩、延迟工具与 SubAgent** | L0 超长输出落盘 → L1 保留区零 LLM 清理 → L2 七节结构化滚动摘要（默认沿用主模型、归档完整 UI 历史）→ L3 配对安全硬上限；核心工具 Schema 精简 + **`tool_search` 延迟按需加载** + `UnifiedKnowledgeIndex` 知识预算控长 + 自动加载 `CLAUDE.md` / `AGENTS.md`；`task` 并行子代理支持 **`explore`（只读）/ `worker`** 预设、实时进度流式汇报、级联中止、权限/远程隔离与步数耗尽无工具汇总。 |
| **GitHub Skill 安装与 Creator** | 同时支持扁平 `*.md` 与目录包 `<name>/SKILL.md`；贴入 GitHub 链接即可通过 `install_skill` / `/install` 拉取、审计脚本安全并**热重载**；内置 **`skill-creator`**、**`plugin-creator`**、只读内省工具 **`plugin_info`** 与 `create_plugin_pack`，按自然语言即可生成并原地热挂载完整插件包。 |

---

## 执行模式与思考强度

### 四档权限模式（`--mode` / `/mode` / UI 实时切换）

| 模式 | 定位 | 文件写入 / 编辑 | 终端命令 (`bash`) | 适用场景 |
| :--- | :---: | :--- | :--- | :--- |
| **`normal`** | 标准协同 | 预览 Diff 并等待确认 | 常用安全开发命令自动放行，其余确认 | 日常高效编码与调试 |
| **`ask`** | 步步确认 | 预览 Diff 并等待确认 | 所有非只读命令均弹窗 / 提示确认 | 关键代码与谨慎改动（默认） |
| **`plan`** | 只读规划 | 硬拦截（白名单机制） | 仅放行只读查询命令，拒绝任何写入 | 先 `ask_user_question` 交互澄清选项，再生成可划线批注审阅与一键批准执行的方案 |
| **`auto`** | 全自动执行 | 自动批准执行 | 自动执行（仍强制拦截 `denied_patterns` 高危红线） | 明确边界内的连续批处理任务（有未完成 todo 时自动续跑） |

### 五档可调思考强度（`--effort` / `/effort` / `Think` 胶囊 / Cockpit）

| 档位 | 说明 | 底层协议映射 |
| :--- | :--- | :--- |
| **`auto`**（默认） | 跟随当前模型默认思考策略 | 不附加参数，保持上游默认 |
| **`off`** | 关闭思考链，最低延迟与成本 | OpenAI 兼容端点传 `reasoning_effort="none"`；Anthropic 不启用 `thinking` |
| **`low`** | 轻度思考，适合常规小改与问答 | OpenAI 兼容端点 `low`；Anthropic `budget_tokens=2048` |
| **`medium`** | 中度思考，平衡推理质量与速度 | OpenAI 兼容端点 `medium`；Anthropic `budget_tokens=6144` |
| **`high`** | 深度思考，适合架构设计与疑难排查 | OpenAI 兼容端点 `high`；Anthropic `budget_tokens=12288` |

> 对不支持思考强度参数的普通模型，客户端会自动捕获上游拒绝并静默降级重试，不会导致回合中断。

---

## 两层能力集与插件

codelet 采用清晰的两层能力架构，左侧栏直观分区、全部支持会话中热插拔：

- **上层 · Plugins（功能包层 · Plugin API v2–v5）**：将一组相关的 `Tools + Skills + Commands + Panels + Middleware + TurnPolicy` 捆绑为可一键启停的功能包，支持 `*.py` 单文件、entry points 以及目录包 `.codelet/plugins/<name>/`（`plugin.py` + `skills/`）。每个插件拥有**可逆生命周期句柄（`PluginHandle.dispose()` / `ctx.effect()`）**与可选 **`requires` 依赖拓扑排序 + 级联卸载**，勾选即可原地热插拔；同时提供完整的扩展能力：
  - **后台任务与 UI 定制（API v2）**：`ctx.background()` 托管后台轮询、`ctx.notify()` 线程安全通知、`ctx.submit_prompt()` 唤醒 Agent、`ctx.refresh_panel()` 动态刷新面板，以及卸载即还原的 `set_branding` / `set_theme` / `add_css` 外观定制；
  - **加密密钥配置（API v3）**：`settings_schema` 支持 `type: "secret"` 密文表单项，经 Windows DPAPI / 系统 Keychain 加密存储（不落 `settings.json`），支持 `ctx.secret()` / `ctx.secret_env()` 注入子进程并对输出与通知自动 `[REDACTED]` 脱敏；
  - **程序级常驻与定时唤醒接入（API v4）**：通过 `setup_app(app)` 在整个后端只运行一份常驻实例，配合 `app.session(...)` 在插件仓库工作区维护专属值守会话，并通过 `app.register_schedule_view()` 自动将插件定时任务纳入 Windows 精准一次性唤醒；
  - **远程网关桥接（API v5 `gateway`）**：通过 `app.open_ws_channel()`、`app.proxy_http()`（经内核路由白名单 `remote_guard.py` 强制防护）与 `app.subscribe_events()` 零端口暴露接入移动端远程控制，插件停用即物理断开；
  - **自省与延迟发现**：内置只读 `plugin_info` 工具与 `tool_search` 延迟发现工具，按需激活插件/MCP 工具以保持主上下文前缀紧凑。
- **底层 · Base Capabilities（原子能力层）**：`Tools`（按 `Core / From plugins / Self-evolved` 分组）与 `Skills`（按 `Built-in / From plugins / Standalone · Project / Standalone · Global` 分组），支持细粒度单独开关。

### 内置插件一览

| 插件 | 默认 | 捆绑工具 / 技能 / 命令 / 面板 | 核心能力 |
| :--- | :---: | :--- | :--- |
| **`cockpit`** | ✅ 启用 | `cockpit_status` · `✦ session-diagnostics` · `/cockpit` | 上下文 5 段监控、缓存命中、速度/延迟曲线与跨会话消费统计 |
| **`mcp`** | 可选 | `mcp__<server>__*` · `✦ mcp-usage` · `/mcp` · `◫ MCP` | 零外部依赖 MCP 桥接（支持 `stdio` 本地子进程与远程 `http`/SSE **后台并发非阻塞握手**），自动标注只读/工具标签，卸载自动清理子进程 |
| **`rag`** | 可选 | `search_docs` · `✦ workspace-research` · `/rag` | 本地纯 Python BM25 全文检索（无外部 embedding API 依赖） |
| **`memory`** | 可选 | `memory` · `✦ memory-hygiene` · `/memory` | 跨会话有类型 Markdown 记忆（项目级 / 用户级），按 key 覆写、拒存密钥 |
| **`evolve`** | 可选 | `create_tool` · `create_plugin_pack` · `experience` · `/evolve` | 自进化与经验闭环：热挂载自建工具/插件包（失败原子回滚）、`inv`/`dom` 结构化经验库（含 SurfaceSpec 防密钥/防泄露护栏）及零成本 `/evolve audit\|reflect` 真实会话审计 |
| **`sandbox`** | 可选 | `sandbox` | 在一次性无网络 Docker 容器中隔离执行高风险命令（挂载 `/workspace`） |
| **`router`** | 可选 | `TurnPolicy` | 意图路由：自动将问答 / 规划类回合收紧为只读，防止擅自改文件 |

### 新安装 Skill 的三路自动归类

1. **随插件捆绑**：放入 `.codelet/plugins/<pack>/skills/` 或通过 `install_skill(scope="plugin", plugin="<pack>")` 安装，随插件热插拔；
2. **Frontmatter 声明**：在 YAML 头写可选的 `plugin: <name>`（随对应插件启停）或 `category: <tag>`（如 `review / testing / ops`）；
3. **零配置独立安装**：直接放入 `.codelet/skills/` 或 `~/.codelet/skills/`，自动归入 `Standalone · Project` / `Standalone · Global`，写完或 `/install` 后自动热重载立即生效。

---

## 快速开始

### 方式 A：直接下载 Windows 桌面客户端（推荐，零 Python 环境）

前往 [GitHub Releases](https://github.com/muamuauh/codelet/releases/latest) 下载适合你的安装包：

| 安装包 | 说明 |
| :--- | :--- |
| **`codelet-Setup-x.y.z.exe`**（推荐） | 标准 Windows 安装程序（默认装到用户目录、免管理员权限、自动创建桌面/开始菜单快捷方式、注册资源管理器右键 **Open with codelet**、冷启动最快、支持 `electron-updater` 自动更新） |
| **`codelet-x.y.z-portable.exe`** | 单文件便携版，下载后双击即用，不写入安装记录 |
| **`codelet-x.y.z-win-x64-unpacked.zip`** | 解压即用目录版，解压后直接运行 `codelet.exe` |

打开后点击左下角设置齿轮图标（**设置中心**），在 **模型与接口** 中添加或编辑提供商（支持 OpenAI / Anthropic / DeepSeek / Kimi / ZenMux / OpenRouter 等内置目录或任意自定义兼容 API），填入 `API Key`（通过 Windows DPAPI 加密保存，绝不落明文）即可开用；还可在 **通用** 中切换中英双语、主题与关闭窗口行为，在 **插件** 中可视化启停并配置每个插件的专属参数，在 **关于** 中查看版本号与一键检查更新。

### 方式 B：从源码运行（CLI / Web / 桌面开发模式）

> Windows + miniconda 详细实操与排坑指南见 [USAGE.md](./USAGE.md)。

#### 1. 安装环境

```bash
conda create -n codelet python=3.10 -y
conda activate codelet
pip install -e ".[dev,web]"
```

### 2. 配置 LLM（最快只需 `.env` 三行）

```bash
cp .env.example .env
```

```ini
# .env — 兼容任意 OpenAI 协议端点（DeepSeek / OpenRouter / Ollama / 自建网关等）
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-xxx
LLM_MODEL=deepseek-chat
# LLM_PROVIDER=openai   # 默认 openai；使用 Anthropic 原生时设 anthropic
```

> Shell 导出的环境变量优先级高于 `.env`；也可在 [`.codelet/settings.json`](./.codelet/settings.json) 中配置多套命名 `profiles` 并通过 `--profile <name>` 切换。解析优先级：`CLI 参数 > --profile > settings.json > .env (LLM_*) > anthropic`。

### 3. 启动 CLI 终端模式或 Web 工作台

codelet 同时提供 **CLI 终端模式** 与 **本地三栏 Web 工作台**，两者共用同一套核心引擎、`.env` / `settings.json` 配置与会话存档（在 CLI 里跑的会话可以直接在 Web / 桌面端继续，反之亦然）：

```bash
# ① CLI 终端交互式 REPL（已安装可编辑包后也可直接输入 `codelet`）
python -m codelet

# ② CLI 单次执行（跑完即退出，适合脚本或快速提问）
python -m codelet --mode normal --effort medium "在当前目录找出所有 TODO 注释"

# ③ CLI 常用参数：切换 profile / 恢复会话 / 关闭流式 / 记录轨迹
python -m codelet --profile deepseek --resume <session-id>
python -m codelet --no-stream --no-telemetry "列出所有测试文件"
python -m codelet --help

# ④ 启动本地三栏 Web 工作台（自动打开浏览器；加 --no-open 禁用自动打开）
python -m codelet.web
# 或一键脚本：./run-web.ps1 (Windows) / ./run-web.sh (macOS/Linux)
```

> **提示**：CLI 模式支持通过内置 `schedule_task` 工具增删改查定时任务（`~/.codelet/schedules.json`）；如需定时任务自动到点触发，请在 Web 工作台或桌面客户端（支持开机静默托盘常驻）中运行。

### 常用内置 Slash 命令（Web & CLI 通用）

| 命令 | 作用 |
| :--- | :--- |
| `/models [kw\|refresh]` · `/model [id]` | 查看 / 搜索 / 刷新模型目录，或切换当前模型 |
| `/mode [normal\|ask\|plan\|auto]` | 切换四档权限模式 |
| `/effort [auto\|off\|low\|medium\|high]` | 切换五档思考强度 |
| `/btw <question>` | 在隔离侧栏发起旁路提问（不污染主上下文） |
| `/compact [focus]` · `/clear` | 手动压缩上下文（可指定保留重点）/ 清空新开会话 |
| `/install <github-url> [--global] [--plugin <pack>]` | 从 GitHub 拉取并安全审计、热安装 Skill |
| `/schedule` | 打开右侧 `Schedules` 定时任务面板（Web / 桌面端；CLI 可直接对话调用 `schedule_task`） |
| `/cockpit [refresh]` · `/cost` · `/usage` | 打开 Cockpit 监控面板 / 查看会话与 7 日消费统计 |
| `/diff` · `/todos` · `/export` | 查看 Git 变更 / 任务清单 / 导出对话为 Markdown |
| `/evolve [exp\|audit [N]\|reflect]` | 查看经验卡与自进化工具 / 零成本审计真实会话 / 生成反思简报（需启用 `evolve`） |
| `/tools` · `/skills` · `/commands` · `/sessions` · `/resume <id>` | 查看能力集与会话管理 |

---

## 架构设计

```mermaid
flowchart LR
    subgraph UI["UI 层（AgentSink 解耦）"]
        CLI["Rich 终端 REPL<br/>cli.py / RichSink"]
        Web["三栏 Web &amp; Electron 桌面工作台<br/>Plan A / 2A · 静默更新 · --wake-check"]
    end

    subgraph Core["Core Engine（codelet/）"]
        Loop["AgentLoop + TurnState + btw.py<br/>并行调度 · 串行探针检测 · 自适应思考"]
        Gate["PermissionGate + Hooks + Sandbox<br/>normal / ask / plan / auto"]
        Ctx["ConversationContext + UnifiedKnowledgeIndex<br/>L0-L3 压缩 · CLAUDE.md / AGENTS.md"]
        Tel["Telemetry + Scheduler<br/>Cache · TTFT · 精准一次性唤醒"]
    end

    subgraph Caps["两层能力集"]
        Plugins["Plugins · Packs（API v2-v5 · 可逆热插拔）<br/>cockpit / mcp / rag / memory / evolve / sandbox / router"]
        Atoms["Base Capabilities + SubAgent<br/>Core Tools + tool_search 延迟加载 + explore/worker"]
    end

    subgraph LLM["LLM 抽象层（延迟代理 SDK）"]
        Catalog["ModelCatalog<br/>/models TTL 缓存 + 定价同步"]
        Clients["AnthropicClient / OpenAICompatClient<br/>流式文本 · 推理链 · JEV 决策"]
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

### 目录结构

```text
codelet/
├── assets/logo.svg                    # 项目图标
├── codelet/
│   ├── agent_loop.py / turn_state.py  # 异步主循环、回合状态、串行探针检测与热重载
│   ├── btw.py / tool_scheduler.py     # 隔离 /btw 执行器与并发工具编排器（同文件写串行）
│   ├── cli.py                         # Rich 终端 REPL 与 CLI 入口
│   ├── config.py / settings.py        # 配置模型、.env / settings.json 分层加载与 profile 解析
│   ├── context.py / system_prompt.py  # L0–L3 分层压缩（默认沿用主模型）、CLAUDE.md & AGENTS.md 加载
│   ├── knowledge.py                   # UnifiedKnowledgeIndex 统一知识门面与预算控制
│   ├── permissions.py                 # 两层权限门（高危规则 + 四档模式）
│   ├── scheduler.py                   # 用户定时任务 + 合并插件计划的 XML 精准一次性 Windows 唤醒
│   ├── telemetry.py                   # Token / 缓存读写 / TTFT / P95 / tok/s / 中转站实付成本统计
│   ├── secret_store.py                # 跨平台加密密钥库（Windows DPAPI / Keychain / 0600 文件，带 mtime 缓存）与输出脱敏
│   ├── input_prediction.py            # 三层输入预测后端引擎（L1 aux/cache_fork + L2 实时续写）
│   ├── workspace.py                   # 会话级工作目录隔离（ContextVar，防止多会话并发窜目录）
│   ├── experience.py / harness_surface.py # 结构化经验库（inv/dom）与 SurfaceSpec 护栏
│   ├── session_audit.py               # 零 LLM 成本真实会话过程审计与反思简报生成
│   ├── events.py                      # AgentSink 协议（CLI 与 Web 解耦边界）
│   ├── autonomy/ & sandbox/           # 自主目标运行（Goals/Watchers）与 Docker/Windows/Unix/WSL 多后端沙盒
│   ├── llm/                           # 延迟代理 SDK 客户端（Anthropic / OpenAI-compat / JEV 决策）与动态 ModelCatalog
│   ├── plugins/                       # Plugin API v2–v5（base / runtime / app / loader）与 7 个内置插件
│   ├── skills/                        # 扁平 & SKILL.md 加载器、GitHub installer、内置 skill/plugin-creator 与 office-docs
│   ├── tools/                         # 精简核心工具 + tool_search 延迟加载（file / bash / web_search / web_fetch / task 等）
│   ├── hooks/                         # PreToolUse / PostToolUse / UserPromptSubmit shell hooks
│   ├── persistence/                   # 原子 Session 持久化、ArchiveIndex v3 分桶索引与全文搜索
│   ├── subagent/                      # explore/worker 预设隔离并行子代理（实时进度 / 级联中止 / 权限隔离）
│   └── web/                           # FastAPI + WebSocket 后端（managed 会话 / remote_guard 远程护栏）与零构建链三栏前端
├── desktop/                           # Electron Windows 桌面客户端（并行冷启 / 秒退 / wake_check.js / 静默更新 / DPAPI）
├── scripts/                           # 版本同步校验脚本（bump-version.py）等工程工具
├── evals/                             # 本地任务评测、压缩/记忆/路由评测、离线 Harness 优化器（harness_opt）、SWE-bench Lite 适配器
├── docs/                              # 完整使用手册、架构图、13 张时序图、18 项技术细节、插件架构、评测与发版指南
└── tests/                             # 811 项 Python 单元与集成测试（+ 50 项 Node 前端/桌面契约测试）
```

---

## 评测与测试

```bash
# 运行全部 Python 单元与端到端集成测试（811 passed）
pytest -q

# 运行全部前端与桌面端 Node 契约回归测试（50 passed）
node --test tests/*.test.cjs

# 校验多文件版本号一致性（CI 每次 push/PR 自动检查）
python scripts/bump-version.py --check

# 零成本审计近期真实会话 / 运行离线 Harness 优化器冒烟测试
python -m evals.session_audit --recent 10
python -m evals.harness_opt --dry-run --max-tasks 2

# 运行本地执行式任务评测（evals/tasks/*.yaml）
python -m evals.runner

# 运行 SWE-bench Lite stage-1 预测生成（--gold 可零成本冒烟测全链路）
python -m evals.swebench.run_swebench --gold --limit 5
```

- **全量回归测试**：`762 passed`（pytest）+ `41 passed`（Node），覆盖核心 Loop、5xx/429 指数退避重试、原生 `web_search`（DeepSeek/Bocha/Tavily/Perplexity/Exa/MCP）与 `web_fetch` 轻量提炼及云端反爬兜底、三层输入预测（L0/L1/L2）、原生 `.docx`/`.xlsx`/`.pdf` 读取、启动缓存与非阻塞 MCP、权限与 AUTO 自动续跑、批量编辑与同文件写串行、L0–L3 压缩与归档、历史按天折叠与全文搜索、中转站 Token/费用核算、模型目录、设置中心、Cockpit、Plugin API v2–v5、DPAPI 加密密钥脱敏、程序级后台值守会话与工作区隔离、Plan 交互澄清与划线批注、`/btw` 多模态附件、结构化经验库与 SurfaceSpec 护栏。
- **专项评测成果**：上下文结构化压缩保留率 `59/60`（摘要输入省约 80%）；跨会话记忆纠偏遵守率 `3/20 → 19/20`；意图路由误改率 `1/16 → 0/16`；SWE-bench Lite 实测详见 [`evals/swebench/README.md`](./evals/swebench/README.md)。

---

## 深入文档

| 文档 | 内容 |
| :--- | :--- |
| [docs/user-manual.md](./docs/user-manual.md) | 完整使用手册（桌面端 / Web 工作台 / CLI / 主题 / 插件 / 自进化） |
| [USAGE.md](./USAGE.md) | Windows + miniconda 实操指南与常见排坑 |
| [docs/architecture.md](./docs/architecture.md) | 模块责任划分与扩展点 |
| [docs/plugin-architecture.md](./docs/plugin-architecture.md) | Plugin API v2–v4、两层能力集与七大内置插件详解 |
| [docs/flow-diagrams.md](./docs/flow-diagrams.md) | 9 张 Mermaid 运行时核心路径时序图 |
| [docs/technical-details.md](./docs/technical-details.md) | 12 个易踩坑的实现细节 |
| [docs/interview-qa.md](./docs/interview-qa.md) | 30 个 Agent 工程设计权衡 Q&A |
| [docs/evaluation.md](./docs/evaluation.md) | 评测框架设计与过程指标 |
| [docs/releasing.md](./docs/releasing.md) | 版本号管理、发版步骤与 CI 流水线 |

---

## License

MIT © 2026 [muamuauh](https://github.com/muamuauh)
