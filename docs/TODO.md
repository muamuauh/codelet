# Codelet 待办清单（TODO）

记录计划中但尚未启动的功能、实验与工程事项。按优先级与依赖分阶段推进，默认单人执行。

---

## 1. Agent 评测体系升级与主流 Harness 对标评测

**背景**：当前仓库已有本地自检任务套件（[evaluation.md](evaluation.md)）、4 套内部专项评测（压缩/记忆/意图路由/防乱改）及 SWE-bench Lite 宿主机适配器（[evals/swebench/README.md](../evals/swebench/README.md)，`kimi-k3` 实测 `42/50 = 84%`，剔除 TLS 抖动 `89.4%`）。但尚缺**真实容器内交互评测**与**同模型跨 Harness 横向对比**，难以量化 `codelet` 脚手架相比 Claude Code / Codex / Antigravity / Pi 的真实增益与 Harness Tax（Token/步数开销）。

### 调研参照（2026 主流评测与基线快照）

- **主流评测方向**：
  - **Terminal-Bench**（v2 → v4.0/4.1，由 Harbor 驱动）：真实 Docker 终端、编译/构建/环境排障，最能拉开 Agent Harness 差距。
  - **SWE-bench Verified / Pro / Multilingual**：仓库级缺陷修复；Verified 已近饱和，官方已区分 Custom Harness 与 Bash-only (`mini-swe-agent`)。
  - **SWE-rebench / SWE-bench Live**：滚动抓取新 Issue，防止预训练背题污染（SWE-rebench V2 覆盖 20+ 语言）。
  - **FeatureBench / WebDev Arena / OSWorld**：从零跨文件新功能开发 / 全栈 Web 盲测 Elo / 桌面 GUI 操作。
  - **Aider Polyglot / τ-bench**：多语言 diff 编辑命中率与二次自修；多轮模拟交互与 `pass^k` 稳定性。
- **主流 Agent 公开参考范围**（不同榜单版本与 `reasoning_effort` 会有波动，横向比较须固定同一榜单版本与同一底座模型）：
  - **Claude Code**：Terminal-Bench 4.1 约 `63.9%–65.8%`；SWE-bench Pro V2 顶配约 `99.1%–99.4%`；工具与上下文成熟，但系统前缀长、Harness Tax 偏高。
  - **Codex CLI**：Terminal-Bench 4.1 约 `60.9%–68.2%`；SWE-bench Pro V2 约 `95.5%–96.9%`；循环紧凑，单题解决成本往往更低。
  - **Antigravity / AGY**：Terminal-Bench 4.1 约 `56.4%–64.5%`；WebDev Arena `1,764–1,818 Elo`；OSWorld 子集 `69.2%–77.6%`；厂商 Harness 较极简 `mini-SWE` 提升显著。
  - **Pi (`pi-coding-agent`)**：极简基线（约 150 词系统提示 + `read/write/edit/bash` 4 工具），前缀开销约为重型框架的 1/10–1/15，适合作为低成本对照组。

### 执行待办

- [ ] **Step 1（最高 ROI）：接入 Harbor，跑通 Terminal-Bench**
  - [ ] 在 WSL2（`Ubuntu-24.04` + Docker Desktop）中安装 `harbor`，验证单个内置任务可启动并完成打分。
  - [ ] 新增 `evals/harbor/codelet_agent.py`，继承 `harbor.agents.base.BaseAgent`：
    - `setup(environment)`：在容器内准备轻量 `codelet` CLI 并注入 API Key 环境变量。
    - `run(instruction, environment, context)`：以非交互 AUTO 模式调用 `codelet` 执行任务，将轨迹、Token 与成本回传给 Harbor `context`。
  - [ ] 先跑 1 题冒烟验证，再抽样 15–20 题跑 Terminal-Bench，并用 `harbor view ./jobs` 检查失败轨迹。

- [ ] **Step 2（核心对照）：同模型 × 多套 Harness 控制变量对比**
  - [ ] 固定同一底座模型与同一批 20 题（Terminal-Bench 抽样子集），横向对比：
    1. `codelet`（默认配置）
    2. 极简基线：`pi` 或 `mini-swe-agent` / Harbor `terminus`
    3. 商业标杆（可选）：`Claude Code` 或 `Codex CLI`
  - [ ] 汇总 4 项指标：**解决率（Resolved %）**、**单题解决成本（USD/solved）**、**输入 Token / 缓存命中率（Harness Tax）**、**平均轮次与耗时**，记录结论到 [evaluation.md](evaluation.md)。

- [ ] **Step 3：升级现有 SWE-bench 适配器（Verified / SWE-rebench + 容器内执行）**
  - [ ] 给 [evals/swebench/run_swebench.py](../evals/swebench/run_swebench.py) 增加 `--dataset` 参数，支持直接切换 `princeton-nlp/SWE-bench_Verified` 与 `SWE-rebench`。
  - [ ] 增加可选的**容器内执行模式**：直接拉起 `swebench/sweb.eval.x86_64.<instance>` 预建镜像并在容器内跑 `codelet`，允许 Agent 边改边跑仓库 `pytest` 验证，对齐主流榜单条件。

- [ ] **Step 4：扩充本地高难防回归集（日常低成本门禁）**
  - [ ] 基于真实使用中的高频故障（压缩后约束遗忘、只读回合后继续执行误判、跨文件重构、多步工具报错自愈、重复经验卡过滤等），补充 10–15 道带 `hidden_files` 与 `solution` 的 `hard` 题到 [evals/tasks/](../evals/tasks/)。
  - [ ] 每次大改 prompt / router / context 后，用便宜模型跑 `--repeat 3`（预算约 $1–$3）盯住 `pass^3` 与过程指标，防止回归。

---

## 2. 消息通知与远程双向通道（含公网服务器扩展方案）

**背景**：当前 `codelet` 的交互、定时任务、`quant-ops` 告警和复盘主要绑定在本地桌面端/Web UI。希望实现“离开电脑也能收告警/日报、手机端远程触发复盘或审批”，且已有个人公网服务器（VPS）可利用。

### 候选渠道与架构方案

#### A. 免公网直连方案（本机主动向外建连，无端口暴露）
- **双向主力**：
  - **飞书自建应用（`lark-oapi` WebSocket 长连接）**：国内直连极稳，支持交互卡片按钮（远程批准/拒绝），3 秒内 ACK + 异步回复。
  - **企业微信智能机器人（WSS 长连接）**：原生支持流式推送，可直连个人微信接收。
  - **钉钉内部机器人（`dingtalk-stream`）**：Stream 长连接，能力接近飞书。
  - **Telegram Bot（Long Polling） / Discord Gateway**：零审核、接入最快，适合搭配代理使用。
- **轻量单向通知**：Bark（iOS 秒到免费）、Server酱 Turbo / Server酱³、PushPlus、通用 Webhook / SMTP。

#### B. 依托个人公网服务器（VPS）的进阶方案
1. **私密远程访问完整 Web 工作台（零公网暴露推荐）**：
   - 使用 **Tailscale / Headscale（VPS 自建协调节点）** 或 **WireGuard / FRP + Caddy + Authelia/BasicAuth**，让手机浏览器直接访问家里 Windows 本机 `codelet` Web UI（现已适配 320px/390px 窄屏抽屉），无需重写一套聊天前端，审批、看板、时间线全部原汁原味可用。
2. **VPS 固定公网 IP 赋能企业微信自建应用（直达微信、无条数限制）**：
   - 将 VPS 固定公网 IP 加入企业微信应用可信 IP 白名单，在 VPS 部署极简 HTTPS 转发器（带签名校验），即可免费突破 Server酱 每日 5 条限制，直接推送到个人微信并接收回调回复。
3. **VPS 自建零隐私泄露推送服务（`ntfy` / 自建 `Bark Server`）**：
   - Docker 1 分钟部署，量化告警、日志与代码信息不经第三方中转；`ntfy` 支持 Action Buttons 直接回调触发审批/重试。
4. **VPS 做 24/7 中转网关 + 离线消息队列 / 无头常驻 `codelet`**：
   - **中转网关模式**：飞书/企微/GitHub Webhook 与告警先发到 VPS，本机 Windows 休眠时消息排队缓存，唤醒后通过加密 WebSocket 同步执行与回执。
   - **无头常驻模式**：在 VPS（Linux + Docker/bwrap 沙盒）直接部署一套轻量无头 `codelet`，承担 24/7 定时巡检、行情/公告监控、外部评测（Terminal-Bench / SWE-bench）等长周期任务。

### 分阶段实施待办

- [x] **基础底座（已完成）**：`codelet` 内核已落地 **Plugin API v5 (`gateway`)** 与内核级远程路由白名单 [remote_guard.py](../codelet/web/remote_guard.py)，并已通过独立配套仓库（`codelet-relay` + `codelet-remote` 主动出站 WSS 隧道插件）打通零端口暴露的 VPS 远程控制、双向 Memory 同步与离线待办队列。
- [ ] **Phase 1：插件化单向通知抽象（`notify` 插件）**
  - [ ] 定义统一 `ChannelAdapter.send(title, text, level, actions?)`，凭据全部走 DPAPI `secret_store`。
  - [ ] 首批支持：通用 Webhook（兼容飞书/钉钉/企微群机器人）+ 自建 Bark / `ntfy` + Telegram Bot + 按严重级别分流（日报 vs 强告警）。
  - [ ] 对接 `WatcherManager`、定时任务结果、`Goal Runs` 完成/失败事件。
- [ ] **Phase 2：双向远程指令与安全审批**
  - [ ] 选定 1–2 个主力双向通道（如 **飞书 WebSocket** / **企微自建应用 via VPS** / **Telegram**），做单人白名单鉴权（严格校验 `user_id`/`chat_id`）。
  - [ ] 远程指令默认 `read-only` 或 `ask` 模式，写操作/敏感命令通过交互按钮或一次性确认码审批；对 `quant-trading` 实盘路径物理禁用远程执行。
- [ ] **Phase 3（可选）：VPS 远程工作台与 24/7 中转**
  - [ ] 用 Tailscale / WireGuard 或 Caddy + 认证打通手机端直连本机 Web UI，或在 VPS 部署轻量中转网关/无头常驻实例。

---

## 3. 其他已归档的长线规划

- [ ] **缓存友好上下文策略自进化（CLM 启发）**：详细设计见 [context-policy-evolution.md](context-policy-evolution.md)。
