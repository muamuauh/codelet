# codelet 完整使用手册

> **适用范围**：Windows 独立桌面客户端 · 本地三栏 Web 工作台 · CLI 终端 REPL 与单次执行。  
> 三种交互形态共用同一套核心 `AgentLoop` 引擎、`~/.codelet/` 全局配置、加密密钥库与历史会话存档（CLI 跑完的会话可直接在桌面端继续，反之亦然）。
>
> - Windows + miniconda 环境排坑与纯 CLI 速查亦可参阅根目录 [USAGE.md](../USAGE.md)。
> - 架构原理、插件 API 开发与评测细节见 [docs/README.md](./README.md)。

---

## 目录

1. [快速开始与安装](#1-快速开始与安装)
2. [三栏工作台界面与日常交互](#2-三栏工作台界面与日常交互)
3. [执行模式与思考强度](#3-执行模式与思考强度)
4. [设置中心：主题配色、模型路由与桌面行为](#4-设置中心主题配色模型路由与桌面行为)
5. [快捷键与 Slash 命令速查](#5-快捷键与-slash-命令速查)
6. [两层能力集：插件、技能、Hooks 与定时任务](#6-两层能力集插件技能hooks-与定时任务)
7. [自进化经验库、会话审计与离线优化](#7-自进化经验库会话审计与离线优化)
8. [上下文压缩与省钱实战技巧](#8-上下文压缩与省钱实战技巧)
9. [配置文件、数据目录与 Windows 排坑](#9-配置文件数据目录与-windows-排坑)

---

## 1. 快速开始与安装

### 1.1 方式 A：Windows 桌面客户端（推荐，零 Python 环境）

从 [GitHub Releases](https://github.com/muamuauh/codelet/releases/latest) 下载对应安装包即可开箱使用（内嵌 PyInstaller 后端，无需本地 Python）：

| 安装包 | 特点与适用场景 |
| :--- | :--- |
| **`codelet-Setup-x.y.z.exe`**（推荐） | 标准用户级安装（免管理员权限），自动创建快捷方式、注册资源管理器右键 **Open with codelet**，支持 `electron-updater` 在线检查并显示进度自动更新 |
| **`codelet-x.y.z-portable.exe`** | 单文件便携版，双击即用，不写入系统安装记录 |
| **`codelet-x.y.z-win-x64-unpacked.zip`** | 绿色解压版，解压后直接运行 `codelet.exe` |

**首次配置 3 步走**：
1. 打开客户端后，点击左下角 **齿轮图标（设置中心）** → **模型与接口**。
2. 选择内置提供商（OpenAI / Anthropic / DeepSeek / Kimi / ZenMux / OpenRouter 等）或切换「自定义模型 API」，填入 `API Key`（Windows 下经 **DPAPI 加密**保存，绝不落明文）。
3. 回到主界面底部工具栏，选择工作目录、模型、思考强度与权限模式，即可开始对话。

---

### 1.2 方式 B：从源码运行（开发 / CLI / 本地 Web）

```powershell
# 1. 创建并激活 conda 环境（每次新开终端执行）
conda create -n codelet python=3.10 -y
conda activate codelet
$env:PYTHONUTF8="1"          # 防止 Windows 终端中文输出 GBK 报错
pip install -e ".[dev,web]"

# 2. 最简配置：复制 .env.example 为 .env 并填写三行
# LLM_BASE_URL=https://api.deepseek.com/v1
# LLM_API_KEY=sk-xxx
# LLM_MODEL=deepseek-chat
# LLM_PROVIDER=openai        # 默认 openai；使用 Anthropic 原生时填 anthropic
```

> 配置解析优先级（高 → 低）：`CLI 命令行参数 > --profile > settings.json 默认值 > .env (LLM_*) > 内置默认 (anthropic)`。

### 1.3 常用启动命令

```powershell
# ① 启动本地三栏 Web 工作台（默认自动打开浏览器；加 --no-open 仅启动服务）
python -m codelet.web
# 或直接运行仓库脚本：./run-web.ps1 (Windows) / ./run-web.sh (macOS/Linux)

# ② CLI 交互式 REPL（已安装可编辑包后可直接输入 `codelet`）
python -m codelet

# ③ CLI 单次执行（跑完即退出，适合脚本或快速任务）
python -m codelet --mode normal --effort medium "找出当前项目所有 TODO 注释"

# ④ 恢复历史会话 / 切换 profile / 记录轨迹 JSONL
python -m codelet --profile deepseek --resume <session-id>
python -m codelet --trace --no-stream "运行单元测试并总结失败原因"
```

常用 CLI 参数：`--profile`、`--provider (anthropic|openai)`、`--model`、`--base-url`、`--api-key`、`--mode (normal|ask|plan|auto)`、`--effort (auto|off|low|medium|high)`、`--max-turns`、`--no-stream`、`--no-telemetry`、`--no-persist`、`--resume <id>`、`--trace`。

---

## 2. 三栏工作台界面与日常交互

codelet 的 Web 与桌面端采用 **左-中-右三栏可拖拽工作台**（拖动分割线调宽，双击分割线恢复默认）：

```mermaid
flowchart LR
    L["左侧栏 Sidebar (AGY Desktop 风格)<br/>多工作区会话分组 · 实时筛选<br/>Plugins / Tools / Skills 热开关<br/>设置中心快捷入口"]
    C["中栏 Dialogue (Plan A 自适应 + T1 统一顶栏)<br/>编辑型排印 · 思考/执行扁平时间线 · 内嵌可展开 Tasks<br/>按天折叠/搜索 · 斜杠命令药丸 · 瘦身输入框与三层预测"]
    R["右侧抽屉 Inspector (Plan 2A 下拉切换)<br/>Cockpit · Side /btw · Plan<br/>Changes · Schedules · 插件动态面板"]
    L --- C --- R
```

### 2.1 左侧栏：会话管理与能力热开关

- **AGY Desktop 风格导航布局**：顶部收口会话搜索与多工作区分组，底部提供简洁的设置中心入口（点击插件入口会直接定位到设置中心的插件页）。
- **工作区分组与筛选**：历史会话按项目目录自动折叠分组；顶部提供**实时过滤框**，可按标题快速检索历史会话。
- **未读与待审批徽标**：后台值守会话（如定时任务或常驻插件会话）产生新消息或挂起审批时，在对应会话项及**已折叠的工作区分组标题**上都会显示醒目角标，不会被长标题截断。
- **两层能力集原地热插拔**：无需重启，直接在左侧栏勾选即可启停：
  - **上层 `Plugins`**：一键启停功能包（连带挂载/卸载其工具、技能、命令、面板与中间件）。
  - **底层 `Base Capabilities`**：按 `Tools`（Core / From plugins / Self-evolved）与 `Skills`（Built-in / From plugins / Standalone）细粒度开关单个能力。

### 2.2 中栏：流式对话、T1 统一顶栏与消息交互

- **Plan A 编辑型自适应排版**：正文采用舒适的编辑型字阶与行高，去除多余外框线，用户消息采用右对齐气泡；关闭任意侧栏后主栏内容宽度自动随可用空间延展；弹窗、侧栏与面板切换配备轻快的合成层微动效。
- **T1 统一顶栏与历史切换**：会话标题旁直接内嵌「平铺 / 按天 / 按周」历史视图切换与全文搜索（`Ctrl+Shift+F`），右侧收口主题、通知与抽屉按钮，避免双层顶栏挤压正文空间。
- **实时执行时间线与对话内 Tasks**：
  - 工具调用与思考过程在运行中以扁平、自动跟随滚动的时间线（最大 260px）展示，完成后自动收起为精简摘要条；SubAgent 探索步骤实时回报进度并按只读探索分组折叠。
  - 模型通过 `todo_write` 维护的任务清单直接内嵌展示在主对话内（支持点击展开/收起，不再占用右侧栏空间）。
- **瘦身输入框、斜杠命令药丸与三层输入预测**：
  - 输入 `/` 指令（如 `/compact`）在输入框上方自动渲染为行内指令药丸，发出后在用户气泡中以高亮芯片展示。
  - 支持 **L0 本地启发与历史前缀**、**L1 回合后预测（`aux` / `cache_fork` 双模式）** 与 **L2 停顿灰字续写**（`Tab` 接受、`Ctrl+→` 按词接受，兼容中文输入法）。
- **智能流式跟随与回到底部**：
  - 助手输出时自动跟随底部；只要**向上滚轮或拖滚动条翻看上文**，立即解除自动跟随，绝不强行弹回。
  - 离开底部时，输入框上方浮现 **「↓ 有新内容」** 胶囊按钮，点击平滑回底。
- **消息快捷操作**（悬停消息卡片显示）：
  - **用户消息**：`复制`、`编辑重发`（填回输入框修改并重发）。
  - **助手消息**：`Copy`（复制 Markdown）、`Fork`（以当前会话为起点克隆分叉出新会话）。
- **代码块与工具输出阅读优化**：
  - 超过 **25 行**的代码块自动支持**折叠 / 展开**，并带有一键 **Copy** 与 **Wrap（自动换行）** 切换；引用块（`blockquote`）内的围栏代码同样渲染为样式化代码卡片。
  - 工具调用卡片支持一键复制工具原始输出；流式执行期间实时刷新耗时与 Token 数。
- **历史按天折叠与极速会话切换**：
  - 凡属于常驻托管会话、跨多天会话或包含早于今天的历史日期的会话，自动进入**按天折叠**视图（今天新建的当天对话保持清爽平铺）：**非今天的旧日期桶默认收起**，点击按需懒加载展开；切换会话时后端将 `day_buckets` 直接内嵌在 WebSocket `resumed` 帧中并由前端 `DocumentFragment` 批量渲染，消除额外 HTTP 往返与卡顿。
  - 按 **`Ctrl+Shift+F`** 可在包含已折叠历史的完整记录中全文搜索。
- **多模态附件与大图预览**：
  - 直接**粘贴截图、点击 `+` 选择、或拖拽图片/文本文件**到输入框，上传瞬间显示乐观占位芯片（可预览、可取消）；点击对话中任意图片即可打开 **Lightbox 全屏大图预览**（`Esc` 关闭）。
- **运行中发消息（排队 / 立即发送）**：
  - 助手回复期间输入新消息，默认按设置加入**发送队列**（顶部队列托盘可查看/删除），也可按 **`Ctrl+Enter`** 临时切换为「立即发送」或「排队」。
- **断线重连与审批恢复**：
  - 本地后端短暂重启或断连时，顶部显示状态横幅并指数退避自动重连；`resumed_delta` 重连帧会自动重放挂起中的权限审批弹窗，不丢状态。
  - 桌面端拦截鼠标侧键前进/后退导航，防止误触退回启动页。

### 2.3 右侧 Inspector 抽屉（Plan 2A 极简下拉切换）

右侧栏采用 **Plan 2A** 统一顶栏下拉切换器替代拥挤的多排标签页，各面板统一沉静低噪视觉风格；非激活面板在闲置时自动休眠以节省资源，产生相关事件（如新 Plan）时智能唤醒：

| 面板 | 核心用途 |
| :--- | :--- |
| **`Cockpit`** | 原生驾驶舱：SVG 上下文 5 段构成环形图、一键 `/compact`、缓存读写命中率、TTFT / 均值 / P95 延迟与 `tok/s` 趋势图、中转站实付成本与今日/7日跨会话消费；支持按项目筛选与历史会话检视 |
| **`Side /btw`** | 隔离侧栏问答：在不污染主上下文的前提下随时提问（主回合运行中也能并发问），支持附带主对话只读快照、支持粘贴/拖入图片与文件附件 |
| **`Plan`** | 持久计划视图：Plan 模式下生成的实施计划自动存为 Markdown 并固定在此，支持版本切换、折叠、复制、下载 `.md`、存入工作区、**划线添加行内批注**，以及一键「批准并执行」或「Auto 执行」 |
| **`Changes`** | Git 工作区变更：查看当前分支、已修改文件列表及点击展开行级 Diff |
| **`Schedules`** | 用户与插件定时任务面板：可视化创建/启停/立即运行/删除用户 Cron/间隔/一次性任务，并只读展示常驻插件（如 `quant-ops`）的计划任务与下次唤醒时间 |
| **插件面板** | 如 `MCP`、`quant-ops`、`codelet-remote` 等插件注入的专属监控面板，支持可配置自动刷新与手动刷新 |

---

## 3. 执行模式与思考强度

### 3.1 四档权限模式（`--mode` / `/mode` / 输入框右下角胶囊）

| 模式 | 文件写入与编辑 | 终端命令 (`bash`) | 适用场景 |
| :--- | :--- | :--- | :--- |
| **`ask`**（默认） | 预览 Diff，弹窗确认后写入 | 所有非只读命令均需确认 | 高敏感代码、谨慎改动 |
| **`normal`** | 预览 Diff，弹窗确认后写入 | 常用安全开发命令（`git status`、`pytest` 等）自动放行，其余确认 | 日常高效开发与调试 |
| **`plan`** | **硬拦截**（仅允许写计划文件） | 仅放行只读查询命令，拒绝任何修改 | 先通过交互式问卷澄清需求、产出可划线审阅的实施计划 |
| **`auto`** | 自动执行 | 自动执行（仍强制拦截 `denied_patterns` 高危危险命令） | 明确边界内的批处理任务；开启 `auto_continue` 后有未完成 todo 会自动续跑 |

> 在审批弹窗中，按 **`Ctrl+Enter`** 可直接批准，按 **`Esc`** 拒绝；拒绝时模型会结合你的反馈调整方案。

### 3.2 五档思考强度（`--effort` / `/effort` / 输入框底部 `Think` 胶囊）

| 档位 | 行为说明 | 协议映射 |
| :--- | :--- | :--- |
| **`auto`**（默认） | 跟随当前模型默认策略 | 不附加额外参数 |
| **`off`** | 关闭思考链，最低延迟与成本 | OpenAI: `reasoning_effort="none"`；Anthropic: 关闭 `thinking` |
| **`low`** | 轻度思考，适合简单改动与问答 | OpenAI: `low`；Anthropic: `budget_tokens=2048` |
| **`medium`** | 中度思考，平衡推理质量与速度 | OpenAI: `medium`；Anthropic: `budget_tokens=6144` |
| **`high`** | 深度思考，适合架构设计与疑难排查 | OpenAI: `high`；Anthropic: `budget_tokens=12288` |

> 对不支持推理强度参数的普通模型，客户端会自动捕获上游拒绝并静默降级重试，不会中断对话。

---

## 4. 设置中心：六分区配置、模型路由与桌面行为

点击左侧栏左下角 **齿轮图标** 打开六分区设置中心（**通用 / 模型与接口 / 安全与联网 / 自主能力 / 插件 / 关于**，底部带**粘性保存条**与「有未保存的更改」提示，修改后若未保存直接关闭会二次确认防丢失）。

### 4.1 通用（General）

#### 外观与排印
- **明暗模式**：`跟随系统` / `浅色 (Light)` / `深色 (Dark)`（顶栏右上角也有一键切换按钮）。
- **4 套内置配色与排印方案**（点击色板卡片**立即生效并持久化**，桌面端标题栏与启动 Splash 画面同步配色）：
  1. **暖曜石与纸感 (`warm`，默认)**：温润低蓝光暖灰 + 陶土红点缀，长时间阅读最舒适。
  2. **石墨靛蓝 (`indigo`)**：工程极简冷石墨 + 靛蓝强调，Linear 风格高辨识度。
  3. **北欧雾蓝 (`nordic`)**：低饱和雾蓝灰 + 冰青点缀，夜间护眼。
  4. **鼠尾草工作室 (`sage`)**：柔和去荧光的绿松鼠尾草色系，保留 codelet 品牌绿韵味。
- **4 档对话正文字号**：`紧凑` / `标准` / `舒适` / `大号`，同步调节对话正文、用户气泡与输入框排版行距，即时生效。
- **界面语言**：`简体中文` / `English` 即时切换。

#### 桌面与窗口行为
- **关闭主窗口时**：`每次询问` / `最小化到系统托盘` / `直接退出应用`（选择「直接退出」时瞬间隐藏窗口并销毁托盘，限时清理后端后直接彻底退出进程，不再卡顿残留）。
- **启动时显示**：`恢复上次会话` 或 `显示空白主界面`。
- **开机自动静默启动**：开机后自动启动并常驻托盘（不弹主窗），保障后台定时任务与值守插件不掉线。
- **系统级唤醒（Windows 任务计划）**：精准一次性唤醒（`CodeletAutoWake`），自动合并用户定时任务与常驻插件（如 `quant-ops`）的最早到期时间，仅提前 60 秒注册单次计划任务并由 `--wake-check` 启动前置守卫核验；**无待执行任务时不注册、开机与退出后绝不空转拉起托盘**。
- **运行中发送消息**：选择 `排队` 或 `立即发送`。
- **输入预测引擎**：可切换 `L0/L1/L2` 输入预测开关与幽灵预测引擎（`aux` 轻量模型或 `cache_fork` 复用主对话前缀缓存）。

#### Agent、上下文压缩与 SubAgent 参数
- 可视化调整 `max_turns`、`auto_continue` / `auto_continue_max`、`max_tokens`、`context_window`、`max_context_messages`、模型目录缓存 TTL。
- **压缩策略一键预设**：提供 `省钱激进` / `均衡（推荐）` / `长记忆温和` 三档一键填充，也可细调阈值比例与保留尾部 Token 预算。
- **SubAgent 参数**：`subagent_max_turns`、`subagent_max_depth`、`subagent_max_summary_chars`、`subagent_reasoning_effort`（推荐 `low` 省花费）。

### 4.2 模型与接口（Models & API）

- 管理多套命名 Provider 配置（Profile），支持随时切换启用、从接口拉取模型列表或通过 AI 读文档自动发现模型；模型目录列表支持通过左侧 **`≡` 拖动手柄**排序，输入框内可自由框选文字。
- **花费来源 (`cost_source`)**：支持按 profile 切换「自动（优先中转站实付 `cost`）」或按本地价目表估算，精确对账。
- **花费与模型路由**：
  | 配置项 | 作用 | 默认与推荐 |
  | :--- | :--- | :--- |
  | **`compact_model`** | L2 历史压缩摘要专用模型 | **留空默认沿用当前主模型**（保证摘要质量不丢关键细节与对话记忆） |
  | **`subagent_model`** | `task` 子代理执行探索任务所用模型 | 性价比高的中/轻量模型 |
  | **`aux_model`** | 自动生成会话标题、L1/L2 输入预测等轻量辅助任务 | 最快最便宜的小模型 |
  | **`turn_cost_limit_usd`** | 单轮花费熔断上限（USD，`0` 表示不限） | 如设为 `0.5` 或 `1.0` 防止长循环失控烧费 |

### 4.3 安全与联网（Security & Web）与自主能力（Autonomy）

- **安全与联网**：集中管理原生沙盒后端（Docker / Windows Native ACL / Unix Native / WSL bwrap）以及 **联网搜索** 配置（DeepSeek Search & Fetch、博查 Bocha、Tavily、Perplexity、Exa、Serper、Brave、SearXNG 及零 Key 自动兜底），支持域名白/黑名单与一键在线测试，所有 API Key 经 DPAPI 加密保存。
- **自主能力**：集中管理自主目标运行（Goals）、检查点与验证策略、背景巡检（Watchers）等高级自治配置。

### 4.4 插件（Plugins）与关于（About）

- **插件页**：可视化启停所有内置及本地发现的插件，点击已声明 `settings_schema` 的插件即可展开专属配置表单（含密文 `secret` 字段加密保存与脱敏展示）；更新 app 级插件配置时会自动保留活跃托管会话状态。
- **关于页**：查看当前版本号、运行环境、开启/关闭**后台静默自动更新**（`autoUpdate`，新版本在后台下载完毕后于顶栏右上角提示「重启以更新」）与一键手动检查更新。

---

## 5. 快捷键与 Slash 命令速查

### 5.1 桌面端 / Web 全局快捷键

| 快捷键 | 作用 |
| :--- | :--- |
| **`Ctrl + K`** | 打开 / 关闭全局指令面板（模糊搜索几乎所有操作、模式、思考强度与 Slash 命令） |
| **`Ctrl + .`** | 立即中断（Stop）正在运行的 Agent 回合 |
| **`Ctrl + Shift + F`** | 在当前会话中全文搜索（含已折叠的历史天/周记录） |
| **`Enter` / `Shift + Enter`** | 发送消息 / 输入框换行 |
| **`Ctrl + Enter`** | 审批弹窗打开时：**立即批准**；Agent 运行中输入时：**临时切换排队/立即发送**；行内编辑或批注时：**提交保存** |
| **`Esc`** | **分层关闭**：每次仅关闭最顶层弹窗/大图预览/搜索条/下拉菜单（不会误关底层窗口） |
| **`↑` / `↓` + `Enter`** | 在 `/` 命令补全菜单、`Ctrl+K` 面板与模型选择器中上下选择并确认 |

### 5.2 内置 Slash 命令（Web & CLI 通用）

| 命令 | 说明 |
| :--- | :--- |
| `/models [关键词\|refresh]` · `/model [id]` | 搜索/刷新远程模型目录，或立即切换当前会话模型 |
| `/mode [normal\|ask\|plan\|auto]` | 查看或切换四档权限模式 |
| `/effort [auto\|off\|low\|medium\|high]` | 查看或切换五档思考强度 |
| `/plan [任务描述]` | 切入只读规划模式并开始规划 |
| `/btw <问题>` | 在隔离侧栏发起旁路提问（不污染主对话上下文） |
| `/compact [关注重点]` | 手动触发上下文摘要压缩（可指定务必保留的重点信息） |
| `/clear` · `/new` | 清空当前消息并开启新对话 |
| `/cockpit [refresh]` | 打开 Cockpit 监控面板（加 `refresh` 刷新中转站余额） |
| `/usage` · `/cost` | 查看当前会话及跨会话 Token / 费用统计 |
| `/diff` · `/todos` · `/export` | 查看 Git 变更 / 任务清单 / 导出当前对话为 Markdown |
| `/schedule` | 打开右侧 `Schedules` 定时任务面板 |
| `/install <github-url> [--global] [--plugin <pack>]` | 从 GitHub 拉取 Skill，经安全审计后热安装生效 |
| `/sessions` · `/resume <id>` · `/save` | 查看历史会话（本项目/全局两段）/ 恢复指定会话 / 手动存盘 |
| `/tools` · `/skills` · `/commands` · `/profile` | 查看当前已加载工具、技能、自定义命令及生效的 LLM profile |
| `/evolve [exp\|audit [N]\|reflect [N\|sid]]` | 查看自进化工具与经验卡、运行零成本会话审计或生成反思简报（需启用 `evolve` 插件） |
| `/help` · `/quit` | 显示命令帮助 / 退出 CLI |

### 5.3 自定义 Slash 命令

在 `.codelet/commands/<name>.md`（项目级）或 `~/.codelet/commands/<name>.md`（全局）新建 Markdown 文件，即可通过 `/<name> 参数` 展开为 Prompt，支持占位符 `{args}`（全部参数）、`{1}`、`{2}` 等位置参数。

---

## 6. 两层能力集：插件、技能、Hooks 与定时任务

### 6.1 七大内置插件一览

| 插件名 | 默认状态 | 捆绑能力 | 适用场景 |
| :--- | :---: | :--- | :--- |
| **`cockpit`** | ✅ 默认启用 | `cockpit_status` · `/cockpit` · 驾驶舱面板 | 实时监控上下文、缓存命中、速度与费用 |
| **`mcp`** | 按需开启 | `mcp__<server>__*` · `/mcp` · `MCP` 面板 | 零外部依赖连接 `stdio` 本地 MCP 服务或 `http`/SSE 远程服务，卸载自动清理子进程 |
| **`rag`** | 按需开启 | `search_docs` · `/rag` | 本地纯 Python BM25 全文文档检索（无需外部 Embedding API） |
| **`memory`** | 按需开启 | `memory` · `/memory` | 跨会话 Markdown 记忆（项目/用户两级），按 key 覆写并自动拒存密钥 |
| **`evolve`** | 按需开启 | `create_tool` · `create_plugin_pack` · `experience` · `/evolve` | 自进化工具、目录插件包热挂载、结构化经验库与会话审计反思（详见第 7 节） |
| **`sandbox`** | 按需开启 | `sandbox` | 在一次性无网络 Docker 容器中隔离执行高风险命令（挂载 `/workspace`） |
| **`router`** | 按需开启 | `TurnPolicy` | 意图路由：纯问答或规划回合自动收紧为只读策略，防止模型擅自改文件 |

### 6.2 程序级常驻与远程网关插件（Plugin API v4 / v5）

codelet 支持在 `.codelet/plugins/<name>/` 放置目录型插件包（含 `plugin.py` 与随包技能），并支持：
- **可逆热插拔**与 **`requires` 依赖拓扑管理**；
- **`type: "secret"` 加密配置项**：由系统 DPAPI / Keychain 托管，输出与通知自动 `[REDACTED]` 脱敏；
- **`setup_app(app)` 程序级常驻与专属后台值守会话（API v4）**：整个后端仅跑一份后台轮询实例，即使前端窗口关闭或最小化到托盘，也能照常巡检并在侧栏推送未读角标与 Toast 通知；通过 `app.register_schedule_view()` 注册的插件定时任务还会自动纳入 Windows 精准一次性唤醒；
- **`gateway` 远程通道桥接（API v5）**：允许可信出站插件（如 `codelet-remote`）在零端口暴露前提下桥接 WebSocket 与受内核白名单（`remote_guard.py`）约束的 HTTP 代理；
- 内置只读自省工具 **`plugin_info`** 与延迟发现工具 **`tool_search`**，按需激活低频或 MCP 工具以节省前缀 Token。

### 6.3 Skill 技能体系与 GitHub 安装

- **支持格式**：单文件 `*.md` 与目录包 `<name>/SKILL.md`（可附带参考文档与脚本）。
- **三路自动归类**：
  1. 放入 `.codelet/plugins/<pack>/skills/`（或 `/install ... --plugin <pack>`）→ 随插件一起启停。
  2. 在 YAML Frontmatter 声明 `plugin: <name>` 或 `category: <tag>` → 按插件或分类归档。
  3. 放入 `.codelet/skills/`（项目级）或 `~/.codelet/skills/`（全局）→ 独立加载，写完或安装后自动热重载。
- **内置创作技能**：直接向 codelet 描述需求，即可调用内置 `skill-creator` 或 `plugin-creator` 规范化生成并挂载。

### 6.4 Shell Hooks 与并行子代理（SubAgent）

- **Hooks**：在 `settings.json` 的 `"hooks"` 下配置 `PreToolUse`、`PostToolUse`、`UserPromptSubmit` 自定义脚本，用于强制代码风格检查、敏感命令拦截或审计日志。
- **SubAgent (`task`)**：内置 **`explore`**（严格只读探索）与 **`worker`**（可执行变更）预设，支持实时进度流式汇报、父级 Stop 级联中止、远程/权限硬隔离与独立遥测分账；步数耗尽时自动触发无工具汇总，防止空返回。

### 6.5 用户级与插件定时任务（Schedules）

- **创建方式**：在右侧 `Schedules` 面板点 **`+ 新建`**，或直接对 codelet 描述定时需求（模型会自动调用 `schedule_task` 工具）；启用了 `register_schedule_view` 的常驻插件（如 `quant-ops`）也会在此只读展示计划任务。
- **三种调度类型**：`cron`（5 段表达式，如 `0 9 * * 1-5`）、`interval`（固定间隔秒数）、`once`（一次性 ISO 时间戳）。
- **错点补跑宽限**：电脑休眠错过触发点时，若在宽限分钟数内恢复（默认 60 分钟），会自动补跑一次。
- **配合桌面端**：开启「开机静默启动」或精准一次性「系统级唤醒」（自动覆盖用户与插件计划任务，并将目标写入 `~/.codelet/wake_state.json`），即可实现无人值守且零空转自动执行。

---

## 7. 自进化经验库、会话审计与离线优化

借鉴 **Harness²**（递归 Agent Harness 优化）的核心机制，codelet 在 `evolve` 插件与 `evals/` 中内置了一套**低成本、透明、可审阅的自我进化闭环**：

```mermaid
flowchart LR
    A["日常真实会话<br/>sessions/*.json & tool_errors.jsonl"] -->|"0 LLM 成本"| B["会话过程审计<br/>/evolve audit & session_audit"]
    B -->|"发现重复/报错/漏验证"| C["INV / DOM 反思简报<br/>/evolve reflect"]
    C -->|"沉淀验证过的教训"| D["结构化经验库<br/>experience 工具 (inv / dom)"]
    D -->|"有界 INDEX.md 自动注入"| A
    E["离线评测报告<br/>evals/reports/*.json"] -->|"Propose-Probe-Compose"| F["离线 Harness 优化器<br/>python -m evals.harness_opt"]
    F -->|"审阅补丁 & 经验卡"| D
```

### 7.1 结构化经验库（`experience` 工具 & `/evolve exp`）

启用 `evolve` 插件后，Agent 获得 `experience` 工具，可将踩坑后验证有效的经验沉淀为标准卡片：

- **双层作用域**：
  - **`inv`（通用工程不变量）**：存于 `~/.codelet/experience/`，跨所有项目生效。
  - **`dom`（项目/领域专用知识）**：存于 `.codelet/experience/`，仅在当前项目生效。
- **强制字段校验**：每条经验卡必须包含 `cue`（触发线索）、`lesson`（具体做法）、`evidence`（验证依据）与 `confidence`（`low / medium / high`）。
- **安全与上下文预算护栏（`SurfaceSpec`）**：
  - 自动拒绝含疑似密钥/凭据或评测作弊特征（grader leakage）的内容；
  - 每次增删自动原子重建有界 `INDEX.md`（受 `always_on_max_chars` 上限约束），仅把精炼索引注入系统提示，详细正文按需 `view`，防止 Prompt 膨胀。
- **常用操作**：在对话中输入 **`/evolve exp`** 查看全部经验卡；排查完复杂问题后可让 Agent 将已验证的根因与对策记为 `dom` / `inv` 经验卡。

### 7.2 零 LLM 成本的真实会话审计（`/evolve audit` & `/evolve reflect`）

无需消耗任何大模型额度，即可对历史真实会话做过程健康度诊断：

- **在 Web / CLI 对话中直接运行**（需启用 `evolve` 插件）：
  - `/evolve audit` 或 `/evolve audit 20`：审计最近 10 / 20 个会话，输出 `read_before_edit`（改前先读率）、`verified_after_edit`（改后验证率）、重复工具调用次数、工具错误率、Cache 命中率与总费用。
  - `/evolve reflect` 或 `/evolve reflect <session_id>`：生成结构化 **INV / DOM 反思简报**，供 Agent 复盘并提炼为新的经验卡或工作流改进。
- **在终端独立运行 CLI**：
  ```powershell
  python -m evals.session_audit --recent 10
  python -m evals.session_audit --session <session_id> --reflect-brief
  python -m evals.session_audit --recent 20 --save   # 保存 JSON 到 evals/reports/
  ```

### 7.3 离线对比式 Harness 优化器（`evals/harness_opt.py`）

针对 `evals/runner.py` 产出的评测报告，自动筛选失败或高摩擦任务，按 **Propose-Probe-Compose** 提出两类正交改进——**INV（`CLAUDE.md` 通用指南）** 与 **DOM（`.codelet/skills/<name>/SKILL.md` 领域技能）**，通过 `SurfaceSpec` 与防作弊护栏校验，并将对比结果、补丁文件和候选经验卡写入 `evals/reports/harness_opt/<stamp>/` 供人工审阅（**绝不直接修改主仓库代码**）：

```powershell
# 零成本冒烟测试（不调 LLM，走完整流程）
python -m evals.harness_opt --dry-run --max-tasks 2

# 针对指定评测报告执行优化
python -m evals.harness_opt --report evals/reports/<stamp>.json --max-tasks 3
```

### 7.4 现场自建工具与插件包（带原子回滚）

- **`create_tool`**：将可复用的解析/转换逻辑写入 `.codelet/evolved/<name>.py` 并原地热挂载。
- **`create_plugin_pack`**：生成完整的 `.codelet/plugins/<pack>/` 目录插件包并热激活。
- **安全保障**：在 `ask` / `normal` 模式下先展示完整代码 Diff 等待人工审批；且若热挂载阶段发生语法或加载异常，自动**原子回滚**文件与目录，绝不留脏状态。

---

## 8. 上下文压缩与省钱实战技巧

### 8.1 四层上下文压缩机制（L0 – L3）

1. **L0 超长工具输出落盘**：单次超长输出自动截断并写入临时文件，只把摘要和路径放进上下文。
2. **L1 零 LLM 清理旧工具结果**：上下文接近水位时，优先清理早期已过时的工具大段输出，同时避开 Prompt Cache 热点区，**防止缓存频繁失效**。
3. **L2 七节结构化滚动摘要**：达到自动压缩阈值（或手动 `/compact [重点]`）时，把中段历史压缩为结构化摘要；完整原始对话归档到 `.archive.jsonl`，**界面上折叠保留，不会丢前文**。
4. **L3 硬上限兜底**：严格保持 `tool_use` / `tool_result` 配对完整性，达到消息条数上限（默认 400 条）时安全裁剪。

### 8.2 日常最有效的 5 条省钱习惯

1. **配置轻量路由模型**：在「设置 → 模型与接口 → 花费与模型路由」中把 `subagent_model`、`aux_model` 设为便宜快速的模型，并给 SubAgent 设 `subagent_reasoning_effort = low`；`compact_model` 建议留空以沿用当前主模型保证摘要完整度。
2. **善用 `/btw` 侧栏**：临时查概念、问语法或贴报错截图时用 `Side /btw`，绝不污染主会话上下文与 Prompt Cache。
3. **按任务切换思考强度**：简单修改/查找切 `low` 或 `off`，复杂架构与疑难排错再切 `medium` / `high`。
4. **长会话适时 `/compact` 或 Fork**：完成一个里程碑后执行 `/compact 保留接口契约与未完成清单`，或直接从某条回复 **Fork** 分支。
5. **常看 Cockpit 缓存命中率**：在右侧 `Cockpit` 关注 `Cache Read` 比例与每轮花费；开启 `router` 插件可防止纯问答时触发多余工具调用。

---

## 9. 配置文件、数据目录与 Windows 排坑

### 9.1 目录与文件速查

| 路径 | 作用域 | 用途说明 |
| :--- | :---: | :--- |
| `~/.codelet/settings.json` | 全局用户 | 通用设置、配色/语言偏好、Provider 元数据、压缩与路由参数（不含明文 Key） |
| `~/.codelet/secrets.dpapi.json` | 全局用户 | Windows DPAPI 加密后的 API Key 与插件密钥（**勿提交或外传**） |
| `~/.codelet/sessions/` | 全局用户 | 所有对话存档（`*.json` 与压缩归档 `*.archive.jsonl`） |
| `~/.codelet/schedules.json` | 全局用户 | 用户级定时任务定义 |
| `~/.codelet/wake_state.json` | 全局用户 | 精准一次性 Windows 唤醒目标清单（供桌面端 `--wake-check` 前置校验） |
| `~/.codelet/experience/` | 全局用户 | `inv` 跨项目通用经验库与 `INDEX.md` |
| `~/.codelet/skills/` · `commands/` | 全局用户 | 全局 Skill 与自定义 Slash 命令 |
| `~/.codelet/tool_errors.jsonl` · `cockpit_usage.jsonl` | 全局用户 | 过程错误日志与跨会话用量账单（供 Cockpit 与 `/evolve audit` 读取） |
| `<项目>/.codelet/settings.json` | 当前项目 | 项目级覆盖配置（如特定插件开关、Hooks） |
| `<项目>/.codelet/plugins/` · `skills/` · `commands/` | 当前项目 | 项目专属插件包、技能与 Slash 命令 |
| `<项目>/.codelet/experience/` · `evolved/` | 当前项目 | `dom` 项目领域经验库与自进化单工具 |
| `<项目>/CLAUDE.md` · `AGENTS.md` | 当前项目 | 项目级长期工程约定（自动注入系统提示） |

### 9.2 Windows 常见排坑

1. **避免用 `conda run` 跑含中文输出的命令**：conda 输出转发在 Windows 下容易触发 GBK `UnicodeEncodeError`。请先 `conda activate codelet` 并设 `$env:PYTHONUTF8="1"`（建议写入 PowerShell profile `Documents\PowerShell\profile.ps1`），再直接执行 `python -m codelet`。
2. **`conda activate` 没生效（终端无 `(codelet)` 前缀）**：运行一次 `conda init powershell`，然后**关闭并重新打开终端**。
3. **CLI 下的 `bash` 工具默认使用 `cmd.exe`**：若希望执行 PowerShell 命令或 Unix 工具，可让 Agent 调用 `powershell -Command "..."`，或将 Git 的 `usr\bin` 加入系统 `PATH`。
4. **桌面版与源码版同时存在**：两者默认读取同一套 `~/.codelet/` 配置与会话目录，升级桌面版时历史会话、DPAPI 密钥与定时任务均会自动保留。
