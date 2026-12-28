# 系统架构

本文档面向想理解 codelet 整体设计的读者。看完之后你应该能回答：每个模块负责什么、CLI / Web / Windows 桌面端如何共享同一套核心引擎、插件与远程网关如何接入，以及扩展点在哪里。

如果想看早期 P1–P5 的演进背景，可参考 [implementation-plan.md](implementation-plan.md)；运行时序图见 [flow-diagrams.md](flow-diagrams.md)；核心不变量与踩坑细节见 [technical-details.md](technical-details.md)。

---

## 1. 核心设计理念

> **Agent Loop 是灵魂，工具与插件是双手，权限与沙盒是护盾，AgentSink 是界面边界。**

整个系统围绕同一个异步 `AgentLoop` 构建：把用户消息发给 LLM → 流式接收推理链与回复（可能含多个 `tool_use`）→ 经权限门与钩子并行执行工具（同文件写自动串行）→ 按原序回填结果 → 直到完成或人工中断。

通过极小的 `AgentSink` 事件协议，同一套引擎无差别驱动 **Rich 终端 CLI**、**零构建链三栏 Web 工作台**与 **Electron Windows 桌面客户端**，并共享 `~/.codelet/` 下的配置、DPAPI 密钥、历史会话、记忆/经验库与定时任务。

---

## 2. 全栈高阶架构

```mermaid
flowchart TB
    subgraph DESKTOP["桌面壳层 (desktop/)"]
        EL["main.js · preload.js · tray.js<br/>并发拉起后端 · 瞬时关闭 · 托盘"]
        UPD["updater.js<br/>后台静默下载 + 右上角重启更新"]
        WAKE["wake_check.js<br/>--wake-check 毫秒级前置校验"]
        VAULT["secrets.js<br/>Windows DPAPI 加密密钥库"]
    end

    subgraph UI["交互层（通过 AgentSink 解耦）"]
        CLI["CLI 终端 (cli.py)<br/>Rich REPL + 单次执行"]
        WEBUI["零构建三栏 Web 工作台 (web/static/)<br/>AGY 侧栏 · Plan A 中栏 · Plan 2A 右栏 · 内嵌 Tasks"]
    end

    subgraph WEBSRV["Web / 托管服务层 (codelet/web/)"]
        SRV["server.py (FastAPI + WS)<br/>ETag / 增量重连 / day_buckets 内嵌"]
        MGD["managed.py & session_service.py<br/>后台值守会话 · 队列 · 会话锁"]
        REM["remote_guard.py & outbound.py<br/>远程白名单护栏 · 通知总线"]
        SCHED["scheduler.py<br/>用户 Cron/Interval/Once + XML 精准唤醒"]
    end

    subgraph CORE["核心引擎 (codelet/)"]
        LOOP["agent_loop.py & turn_state.py<br/>异步主循环 · 串行探针检测 · 自适应思考"]
        BTW["btw.py<br/>隔离上下文旁路问答"]
        TSCH["tool_scheduler.py<br/>并发编排 + 同文件串行 + 顺序回填"]
        GATE["permissions.py + hooks/runner.py<br/>4 档权限 + 高危红线 + Shell Hooks"]
        CTX["context.py & system_prompt.py<br/>L0-L3 分层压缩 · CLAUDE.md / AGENTS.md"]
        PRED["input_prediction.py<br/>L0 本地 / L1 aux+cache_fork / L2 续写"]
        TEL["telemetry.py & trajectory.py<br/>Cache · TTFT · P95 · 实付 Cost · 轨迹"]
    end

    subgraph CAPS["两层能力集 + 知识与自治"]
        PLUG["plugins/ (API v2-v5)<br/>AppPluginHost · 热插拔 · 7 内置插件"]
        TOOLS["tools/ + tool_search.py<br/>精简核心工具 + 延迟加载发现"]
        SUB["subagent/runner.py<br/>explore/worker 预设 · 权限隔离 · 流式中止"]
        KNOW["knowledge.py<br/>UnifiedKnowledgeIndex (Memory / Exp / RAG)"]
        AUTO["autonomy/ + sandbox/<br/>Goals · Watchers · Docker/Native/WSL 沙盒"]
    end

    subgraph LLM["LLM 抽象与持久化"]
        CLIENTS["llm/ (延迟代理 SDK)<br/>Anthropic / OpenAI-Compat / Decision(JEV)"]
        CAT["llm/models.py<br/>动态 /v1/models 目录 TTL 缓存"]
        PERS["persistence/<br/>原子 Session · ArchiveIndex v3 · 全文搜索"]
    end

    EL --> SRV
    EL --> UPD
    EL --> WAKE
    EL --> VAULT
    EL --> WEBUI
    WEBUI <-->|HTTP + WS| SRV
    CLI <--> LOOP
    SRV --> MGD
    SRV --> REM
    SRV --> SCHED
    MGD --> LOOP
    SRV --> PRED
    LOOP --> BTW
    LOOP --> TSCH
    TSCH --> GATE
    TSCH --> TOOLS
    LOOP --> CTX
    LOOP --> TEL
    LOOP --> PLUG
    LOOP --> SUB
    SUB -.->|隔离 SubAgent| LOOP
    LOOP --> KNOW
    MGD --> AUTO
    PLUG --> REM
    PLUG --> SCHED
    LOOP <--> CLIENTS
    CAT -.->|窗口与定价| LOOP
    LOOP --> PERS
```

> **读图小贴士**：实线表示直接调用或消息流，虚线表示隔离实例化的子 `AgentLoop`（SubAgent）或元数据同步。

---

## 3. 模块清单

### 3.1 核心引擎与配置

| 模块 | 关键文件 | 职责 |
|---|---|---|
| **主循环与回合状态** | [agent_loop.py](../codelet/agent_loop.py) · [turn_state.py](../codelet/turn_state.py) · [tool_scheduler.py](../codelet/tool_scheduler.py) | 异步 turn loop、并发工具编排（同文件写串行 + 顺序回填）、串行探针检测（serial-probe detector）、自适应步级思考强度、热重载与审批流 |
| **旁路隔离问答** | [btw.py](../codelet/btw.py) | 从主循环独立抽离的 `/btw` 执行器，附带主对话只读快照但绝不写入主历史，支持主回合忙时并发提问与多模态附件 |
| **配置与密钥** | [config.py](../codelet/config.py) · [settings.py](../codelet/settings.py) · [secret_store.py](../codelet/secret_store.py) · [workspace.py](../codelet/workspace.py) | 分层配置（`.env` + 用户/项目 `settings.json` + profiles）、跨平台 DPAPI/Keychain 加密密钥库（带 mtime 缓存与 `[REDACTED]` 脱敏）、`ContextVar` 会话级工作区隔离 |
| **上下文与提示词** | [context.py](../codelet/context.py) · [system_prompt.py](../codelet/system_prompt.py) | L0–L3 四层压缩（`compact_model` 留空默认沿用当前主模型以防丢细节）、5 段占用拆解、自动加载 `CLAUDE.md` 与 `AGENTS.md` |
| **权限与 Hooks** | [permissions.py](../codelet/permissions.py) · [hooks/runner.py](../codelet/hooks/runner.py) | `normal / ask / plan / auto` 四档权限门、`denied_patterns` 高危红线、`PreToolUse / PostToolUse / UserPromptSubmit` Shell 钩子 |
| **知识统一门面** | [knowledge.py](../codelet/knowledge.py) · [experience.py](../codelet/experience.py) · [harness_surface.py](../codelet/harness_surface.py) | `UnifiedKnowledgeIndex` 聚合 Memory、Experience（`inv`/`dom`）与 RAG，统一约束系统提示预算并拦截密钥/评测泄露 |
| **输入预测** | [input_prediction.py](../codelet/input_prediction.py) | 三层输入预测后端：L0 本地启发 + 历史前缀、L1 回合后预测（`aux` / `cache_fork` 双引擎）、L2 实时停顿续写 |
| **遥测与审计** | [telemetry.py](../codelet/telemetry.py) · [trajectory.py](../codelet/trajectory.py) · [session_audit.py](../codelet/session_audit.py) | Token、缓存读写、TTFT/P95/`tok/s`、中转站实付成本、轨迹 JSONL 与零 LLM 成本过程审计 |

### 3.2 LLM、工具、子代理与插件

| 模块 | 关键文件 | 职责 |
|---|---|---|
| **LLM 抽象与决策** | [llm/factory.py](../codelet/llm/factory.py) · [llm/anthropic_client.py](../codelet/llm/anthropic_client.py) · [llm/openai_compat.py](../codelet/llm/openai_compat.py) · [llm/decision.py](../codelet/llm/decision.py) · [llm/models.py](../codelet/llm/models.py) | 延迟代理 SDK 导入（显著降低冷启动）、Anthropic 与 OpenAI 兼容双向翻译、5xx/429 指数退避重试、JEV 决策路由统计与 `/v1/models` TTL 目录缓存 |
| **工具系统与延迟发现** | [tools/base.py](../codelet/tools/base.py) · [tools/tool_search.py](../codelet/tools/tool_search.py) · [tools/web_search.py](../codelet/tools/web_search.py) · [tools/web_fetch.py](../codelet/tools/web_fetch.py) · [tools/file_read.py](../codelet/tools/file_read.py) | 精简核心工具 Schema + `tool_search` 延迟按需加载；原生多级联网搜索（DeepSeek / Bocha / Tavily / Exa / DDG 等）；免依赖直读 `.docx/.xlsx/.pdf` |
| **SubAgent 系统** | [subagent/runner.py](../codelet/subagent/runner.py) · [tools/task_tool.py](../codelet/tools/task_tool.py) | `explore`（只读探索）/ `worker`（可执行）预设、实时进度流式回报、可中止执行、远程/权限硬隔离、独立遥测分账、步数耗尽自动无工具汇总 |
| **插件系统（API v2–v5）** | [plugins/base.py](../codelet/plugins/base.py) · [plugins/runtime.py](../codelet/plugins/runtime.py) · [plugins/app.py](../codelet/plugins/app.py) · [plugins/loader.py](../codelet/plugins/loader.py) · [plugins/builtin/](../codelet/plugins/builtin/) | 可逆热插拔（`PluginHandle` + 依赖级联卸载）、DPAPI 密钥、程序级常驻 `AppPluginHost`、只读调度视图、API v5 `gateway` 远程通道，以及 7 个内置插件（`cockpit / mcp / rag / memory / evolve / sandbox / router`） |
| **技能与命令** | [skills/loader.py](../codelet/skills/loader.py) · [skills/installer.py](../codelet/skills/installer.py) · [slash/loader.py](../codelet/slash/loader.py) | 扁平 `*.md` & `<name>/SKILL.md` 目录包、GitHub 安全审计热安装、内置 `skill-creator / plugin-creator / office-docs`、自定义 `/command` 模板 |
| **自治与多后端沙盒** | [autonomy/](../codelet/autonomy/) · [sandbox/](../codelet/sandbox/) | 目标自主运行（`goals / supervisor / checkpoint / verifier / reflector / advisor / watchers`）；Docker / Windows Native ACL / Unix Native / WSL bwrap 沙盒后端与代理 |

### 3.3 持久化、Web 后端、调度与桌面壳

| 模块 | 关键文件 | 职责 |
|---|---|---|
| **持久化与检索** | [persistence/session.py](../codelet/persistence/session.py) · [persistence/history.py](../codelet/persistence/history.py) · [persistence/plans.py](../codelet/persistence/plans.py) · [persistence/session_search.py](../codelet/persistence/session_search.py) | Windows 并发重试原子 JSON 快照、`ArchiveIndex` v3 索引与按天分桶、Plan 持久化与全文检索 |
| **Web 后端与远程护栏** | [web/server.py](../codelet/web/server.py) · [web/managed.py](../codelet/web/managed.py) · [web/remote_guard.py](../codelet/web/remote_guard.py) · [web/session_service.py](../codelet/web/session_service.py) · [web/turn_events.py](../codelet/web/turn_events.py) | FastAPI + WebSocket（内嵌 `day_buckets`、增量重连 `resumed_delta` 与待审批重放、ETag/文件缓存）、后台托管会话、内核级远程 HTTP 路由白名单 |
| **定时调度与精准唤醒** | [scheduler.py](../codelet/scheduler.py) | 用户级 Cron / Interval / Once 调度器 + 合并用户与插件 `next_run_at` 生成跨区域 ISO-8601 XML 一次性 Windows 唤醒任务（`CodeletAutoWake`）并落盘 `wake_state.json` |
| **Web 前端（零构建链）** | [web/static/index.html](../codelet/web/static/index.html) · [web/static/app.js](../codelet/web/static/app.js) · [web/static/style.css](../codelet/web/static/style.css) · [web/static/activity.js](../codelet/web/static/activity.js) · [web/static/queue-tray.js](../codelet/web/static/queue-tray.js) | AGY Desktop 风格左侧栏、Plan A 编辑型自适应中栏 + T1 统一顶栏 + 行内斜杠命令药丸、Plan 2A 下拉切换右侧栏与对话内展开 Tasks、6 分区设置中心（WCAG AA 对比度）、DocumentFragment 批量渲染与合成层过渡动效 |
| **Electron 桌面客户端** | [desktop/main.js](../desktop/main.js) · [desktop/backend.js](../desktop/backend.js) · [desktop/wake_check.js](../desktop/wake_check.js) · [desktop/updater.js](../desktop/updater.js) · [desktop/secrets.js](../desktop/secrets.js) · [desktop/tray.js](../desktop/tray.js) | 并行冷启动后端、秒关窗口（先隐窗清托盘 + 限时清理 + `app.exit(0)`）、`--wake-check` 毫秒级前置拦截、AGY 风格后台静默自动更新与右上角重启更新胶囊、DPAPI 密钥库与半屏停靠 |

测试规模：**811 项 Python 单元/集成测试 + 50 项 Node 前端与桌面契约测试**全量通过。

---

## 4. 关键概念分层

```mermaid
flowchart LR
    subgraph T1["Tier 1: 用户输入"]
        UI["user prompt"]
        SLASH["/cmd args"]
    end
    subgraph T2["Tier 2: 能力概念"]
        TOOL["Tool<br/>有副作用的执行原语"]
        SKILL["Skill<br/>按需注入的程序性知识<br/>无副作用"]
        PACK["Plugin Pack<br/>可逆热插拔功能包<br/>Tools + Skills + Panels + App Daemon"]
        AGENT["SubAgent<br/>隔离上下文的并发子代理<br/>explore / worker"]
    end
    subgraph T3["Tier 3: 运行时实现"]
        REG["ToolRegistry + tool_search"]
        IDX["SkillIndex"]
        PH["AppliedPlugins / AppPluginHost"]
        SESSION["SubAgentSession"]
    end
    UI --> AGENT
    SLASH --> UI
    AGENT --> TOOL
    AGENT --> SKILL
    PACK --> TOOL
    PACK --> SKILL
    TOOL --> REG
    SKILL --> IDX
    PACK --> PH
    AGENT --> SESSION
```

四个核心概念**严格区分**：
- **Tool** = 执行（有副作用），通过 LLM `tool_use` 调用；高频核心工具常驻，其余工具支持经 `tool_search` 延迟按需加载。
- **Skill** = 知识注入（无副作用），通过 `skill` 工具按需取出正文。
- **Plugin** = 打包与生命周期管理（支持 API v2–v5 后台任务、DPAPI 密钥、常驻会话与远程网关）。
- **SubAgent** = 上下文隔离的执行分叉（带 `explore` 只读 / `worker` 可写预设、深度上限与步数耗尽汇总）。

> 例："代码审计"应该是 skill 还是 subagent？**skill 写"该怎么审"，subagent 才"真的去审"**。主代理先 `skill(name="python-review")` 取得规范，再用 `task(preset="explore", ...)` 并行派发只读排查。

---

## 5. 配置解析优先级

四层叠加，高优先级覆盖低优先级：

```text
CLI flags  >  --profile X  >  settings.profile  >  LLM_*(env-driven)  >  "anthropic"
```

详细规则见 [technical-details.md](technical-details.md#8-配置解析优先级)。

---

## 6. 扩展点速查

| 想做什么 | 改/加哪里 |
|---|---|
| 加新核心工具 | 写一个 `Tool` 子类，注册到 [ToolRegistry](../codelet/tools/base.py)（次要工具可标记 `deferred=True` 经 `tool_search` 按需暴露） |
| 打包独立功能（不改核心） | 写目录插件 `.codelet/plugins/<name>/plugin.py`（支持 Plugin API v2–v5，见 [plugin-architecture.md](plugin-architecture.md)） |
| 接入远程控制 / 外部通道 | 实现 Plugin API v5 `setup_app(app)`，通过 `app.open_ws_channel` / `app.proxy_http` 接入内核白名单 [remote_guard.py](../codelet/web/remote_guard.py) |
| 接入插件定时唤醒 | 在 `setup_app(app)` 注册 `app.register_schedule_view(fn)` 返回 `next_run_at`，自动纳入 `CodeletAutoWake` 精准唤醒 |
| 加新中转站 / 模型源 | 在「设置 → 模型与接口」添加（密钥自动进 DPAPI），或在 `.env` / `settings.json` 配 profile |
| 加新 hook 事件 | 在 [HookRunner.fire](../codelet/hooks/runner.py) 触发并在 `settings.json` 配置 shell 脚本 |
| 加新 slash 命令 / skill | 写 `.codelet/commands/<name>.md` 或 `.codelet/skills/<name>/SKILL.md`（也可用 `/install <github-url>` 热安装） |
| 调整上下文压缩策略 | [context.py](../codelet/context.py) 的 `compact_if_needed`（`compact_model` 留空默认沿用当前主模型） |

---

## 7. 进一步阅读

- 运行时流程与桌面/唤醒/重连时序图 → [flow-diagrams.md](flow-diagrams.md)
- 实现细节与不变量深入 → [technical-details.md](technical-details.md)
- 插件架构（API v2–v5 与远程网关） → [plugin-architecture.md](plugin-architecture.md)
- 完整使用手册 → [user-manual.md](user-manual.md)
- 设计决策 Q&A → [interview-qa.md](interview-qa.md)
