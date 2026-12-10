# 上下文管理策略自进化设计（CLM × Codelet 启发 3）

> **状态**：设计方案（待后续分步实施）  
> **参考论文**：*Context Language Models*（Rulin Shao, Pang Wei Koh, Luke Zettlemoyer 等，UW / Meta Superintelligence Labs / MIT / Trillium Labs，arXiv:2609.37725，2026-09）  
> **关联模块**：`codelet/context.py`、`codelet/session_audit.py`、`codelet/experience.py`、`codelet/plugins/builtin/evolve.py`、`codelet/autonomy/reflector.py`、`evals/harness_opt.py`

---

## 1. 背景与论文核心思想

### 1.1 Context Language Models（CLMs）的核心突破

传统 Coding Agent（包括当前 `codelet` 的 L0–L3 压缩机制）采用的是**外部框架硬编码管理上下文（Harness-Controlled Context）**：对话历史只能追加（append-only），当达到 token 或消息条数阈值时，由外部脚本按固定规则做盲删或摘要。模型本身虽然最清楚“哪份搜索结果是死胡同、哪条报错堆栈必须保留”，却无权整理自己的工作记忆。

CLM 论文提出了 **Context as a File（上下文即文件）** 范式，并证明了**上下文管理策略可以通过自然语言技能优化循环（类 GEPA 反思进化）持续变强**：

1. **执行原语层（固定、极简）**：将实时上下文暴露为可编辑原语，允许模型自主折叠/删除冗余输出、把大段材料卸载到文件仅保留指针、或维护活态工作板。
2. **自然语言策略层（可进化）**：用自然语言规则指导模型“何时清理、保留哪类证据、哪些输出必须先提炼再丢弃”，取代写死的魔法阈值。
3. **反思优化闭环（数据驱动）**：基于真实长程轨迹中的失误与算力消耗做反思，迭代更新上下文策略文本，并在留出任务上验证“准确率提升 + 计算开销下降”。

> **附注（区分同缩写论文）**：2026 年另有一篇斯坦福 Hazy Research & NVIDIA 的 *Contrastive Language Models*（System-1 对比式决策模型，通过状态-动作向量点积做毫秒级有界决策），其方向与 `codelet/llm/decision.py` 及 `codelet/autonomy/supervisor.py` 对应；本文档聚焦 **Context Language Models** 的“上下文管理策略自进化”。

### 1.2 云端 API 下的关键工程前提（避坑点）

CLM 原论文敢于随时改写上下文中间内容，前提是在自托管引擎（SGLang / vLLM）中配套实现了 **Suffix Cache Reuse（后缀缓存复用）**。

而 `codelet` 日常调用商用云端 API（Anthropic / DeepSeek / ZenMux 等），云端只支持 **Prefix Cache（前缀缓存）**：若每轮都即时改写历史前缀，KV Cache 命中率会从 85–95% 断崖跌至接近 0%，费用反而暴涨。  
因此，将 CLM 思想落地到 `codelet` 时，**必须采用缓存友好的延迟批量提交（Cache-Aware Deferred Batching）设计**。

---

## 2. 对照 `codelet` 现有架构与三大缺口

`codelet` 已经具备约 70% 的基础设施：

- **上下文分层压缩**：`codelet/context.py` 已实现 L0 溢写、L1 热缓存感知清理（`compact_cache_ttl_seconds`）、L2 7 段式滚动摘要、L3 硬上限。
- **零成本会话审计**：`codelet/session_audit.py` 已支持离线扫描真实会话 JSON，计算 `read_before_edit`、`repeat_calls`、`tool_error_rate`、`cache_hit_ratio` 并输出 `/evolve audit` 报告。
- **经验库与静默复盘**：`codelet/experience.py` + `codelet/plugins/builtin/evolve.py` + `codelet/autonomy/reflector.py` 已具备 `INV`（跨仓库通用）/ `DOM`（项目专属）经验卡体系与会话后静默提案卡片。
- **离线 Propose-Probe-Compose 优化器**：`evals/harness_opt.py` 已具备从失败/高摩擦轨迹提议 `INV` / `DOM` 修改并独立探针评测的骨架。

当前缺失的 **3 块关键拼图**：

| 环节 | 现状 | 缺口 |
| :--- | :--- | :--- |
| **观测指标** | 只统计工具错误、重复调用、先读后改 | 缺少**上下文卫生指标**：无法定位谁是上下文膨胀大户、是否存在压缩后误删返工、以及哪些清理打崩了缓存 |
| **执行原语** | 完全由外部 L1/L2 按阈值盲删 | 模型没有缓存友好的主动折叠（`fold`）、证据钉选（`pin`）与卸载（`offload`）动作 |
| **策略进化与归因** | 经验卡只增不评，无 `context` 专项维度 | 缺少生效前后 token/炸弹次数对比归因，且 `evals/harness_opt.py` 尚未纳入上下文维度 `CTX` |

---

## 3. 整体闭环设计

```mermaid
flowchart LR
    A["真实会话轨迹\n(sessions/*.json + usage)"] --> B["1. 观测层\nsession_audit 上下文卫生体检"]
    B --> C["3. 进化层\nAuto-Reflect + Evolve 提炼 context 经验卡"]
    C --> D["注入精简 <context_policy>\n(严格受 always_on_max_chars 约束)"]
    D --> E["2. 执行层\nmanage_context (fold / pin / offload)\n+ context.py 延迟批量提交"]
    E --> A
    C --> F["4. 验证与淘汰层\n在线前后对比 + harness_opt CTX 离线探针"]
    F --> C
```

### 3.1 第一层 · 观测层（`codelet/session_audit.py`）—— 零 LLM 成本发现浪费源

在 `analyze_session_snapshot()` 与 `audit_recent_sessions()` 中新增 4 项上下文健康度指标，并直接展示在 `/evolve audit` 与 `/evolve reflect` 输入简报中：

1. **上下文膨胀大户（`bloat_hotspots`）**
   - 扫描所有 `tool_result`，将长度超过阈值（默认 `8,000` 字符）的记为“上下文炸弹”。
   - 按 `(tool_name, 规范化命令前缀或目标目录)` 聚类，输出 Top-5 贡献源的触发次数、累计字符数及占本会话全部工具输出体积的百分比。
2. **压缩/清理后返工率（`re_read_after_compact`）**
   - 检测在出现 `[cleared to save context:...]` 或 `<conversation_summary>` 之后，紧接着的若干轮内模型再次对同一路径执行 `read_file` 或重跑相同只读命令的次数。
   - 该指标过高说明清理策略过激，或摘要丢失了关键证据。
3. **死胡同残留税（`dead_end_tax`）**
   - 识别连续失败（`is_error=True`）的工具排查段，估算其报错与中间输出在问题解决后继续跟随后续 N 轮 LLM 调用造成的额外字符乘数。
4. **缓存抖动定位（`cache_thrash`）**
   - 标记 `compactions >= 2` 且 `cache_hit_ratio < 0.55` 的会话，辅助区分是自然冷却还是频繁重写前缀导致的缓存失效。

### 3.2 第二层 · 执行层（`codelet/context.py` + `manage_context` 工具）—— 缓存友好的模型整理原语

在 **设置中心 → 自主与主动** 提供独立开关 `context_editing_enabled`（默认 `False`），开启后向模型注册轻量工具 `manage_context`：

#### 原语接口设计

1. **`fold(tool_use_id: str, summary: str)`（主动折叠旧输出）**
   - 适用场景：模型刚消化完一份超长日志/检索结果，或刚结束一条死胡同排查。
   - **缓存防抖机制（核心）**：
     - 在 `ConversationContext` 中维护 `pending_folds: dict[str, str]`（`tool_use_id -> 模型自写的一句话高保真摘要`）。
     - 若当前 Prefix Cache 处于热窗口内（`time.time() - _last_llm_call_ts < compact_cache_ttl_seconds`）且当前窗口占用未超过热缓存安全线（`compact_hot_clear_ratio`），**仅入队不立即改写 `messages` 前缀**。
     - 当缓存自然冷却、触发 L1 清理、或窗口触及警戒线时，优先按 `pending_folds` 批量替换对应 `tool_result`（原全文仍由 `spill()` 落盘保留可回查路径），用模型的高保真结论替代外部冷冰冰的 `[cleared to save context]`。
2. **`pin(tool_use_id: str, reason: str)`（关键证据钉选）**
   - 在 `ConversationContext` 中维护 `pinned_tool_ids: dict[str, str]`（上限如 8 条，防止滥用）。
   - L1 清理严格跳过 `pinned_tool_ids`；L2 生成 `<conversation_summary>` 时将钉选条目作为必保证据段传入摘要器，根治误删返工。
3. **`offload(name: str, content: str)`（阶段结论卸载与工作板）**
   - 将长篇阶段性调研笔记写入会话私有 scratch 目录，并在上下文尾部维护紧凑指针（不改前缀，零缓存破坏），支持跨压缩或子 Agent 读取。

### 3.3 第三层 · 进化层（`experience.py` + `evolve.py` + `reflector.py`）—— 自动长出 `<context_policy>`

1. **新增一等经验分类 `category="context"`**
   - `scope="inv"`：跨仓库通用的上下文管理习惯（如 `pytest` 必加 `-q`、大文件先 `grep` 定位行号再分段读、日志排查完毕立即 `fold`）。
   - `scope="dom"`：项目专属的上下文策略（如某个仓库里哪些目录禁止全量扫描、哪类运行日志只看末尾 30 行、哪些配置文件属于关键证据应 `pin`）。
2. **上下文专项静默复盘（扩展 `codelet/autonomy/reflector.py`）**
   - 当本轮出现任一上下文异常信号（单条工具输出 > `10,000` chars、触发 L1/L2 后出现同文件重读、或单轮消耗显著异常）时，即使总工具调用数未达到普通复盘阈值，也可触发一次轻量上下文复盘。
   - 复用现有前端 `reflect_proposal` 提案卡片，用户可一键 **【采纳并入库】** 或 **【忽略】**，且严格经过 `contains_secret()` 过滤。
3. **预算受控的 `<context_policy>` 注入**
   - `EvolvePlugin.setup()` 将高置信度的 `context` 经验卡单独归组渲染在经验索引的 `<context_policy>` 段落中，严格受 `always_on_max_chars` 总预算限制。

### 3.4 第四层 · 验证与淘汰层（在线归因 + `evals/harness_opt.py`）

1. **在线效果前后归因（单人零负担）**
   - 每张 `context` 经验卡已有 `updated` / 创建时间戳；`/evolve audit` 统计同工作区在卡片生效前 vs 生效后的：
     - 平均每会话上下文炸弹次数
     - 平均单轮新输入 token 与缓存命中率
     - 压缩后返工次数
   - 若某张卡生效满 N 个会话后无改善、甚至导致返工上升，在审计报告里标记为 `stale / review`，提示人工淘汰或合并。
2. **离线 Propose-Probe-Compose 扩展（`evals/harness_opt.py`）**
   - 在现有 `INV`、`DOM` 两个正交优化维度基础上，增加第 3 维度 **`CTX`（Context Policy）**。
   - 扩展 `ProbeScore` 增加 `avg_input_tokens`、`cache_hit_ratio`、`bloat_events`。
   - 准入准则：**任务通过率不下降（`pass_rate >= baseline`）且 `avg_input_tokens` 或 `bloat_events` 显著下降**，才将候选 `<context_policy>` 写入推荐补丁。

---

## 4. 必须守住的 3 条设计防线

1. **控制元认知税（Meta-Cognition Tax）**
   - 严禁诱导模型每轮都调用 `manage_context`。系统指引应明确：**仅在消化超大输出、结束死胡同排查、或遇到必须保护的关键证据时才调用；常规短对话零介入**。
2. **绝不在热缓存期无故打碎 Prefix Cache**
   - 所有 `fold` 默认进入 `pending_folds` 延迟队列，只在缓存冷却或触达压缩阈值时批量落盘，确保不为省几千 token 牺牲几十万 token 的热缓存。
3. **防止策略本身反向膨胀（Policy Bloat）**
   - `<context_policy>` 严格共享 `ExperienceLibrary` 字符上限，定期按审计归因淘汰低效卡片；`dom` 规则不跨项目污染，`inv` 规则需有跨会话证据才升级。

---

## 5. 分步实施路线（后续推进清单）

所有新增能力均在 `AutonomyConfig`（**设置中心 → 自主与主动**）下提供独立开关，默认保守关闭：

- **Step 1 · 上下文卫生审计 + 自动提炼闭环（零风险、最快见效）**
  - [ ] 扩展 `codelet/session_audit.py`：实现 `bloat_hotspots`、`re_read_after_compact`、`dead_end_tax`、`cache_thrash` 并在 `/evolve audit` Markdown 报告中展示。
  - [ ] 扩展 `codelet/autonomy/reflector.py`：支持由上下文炸弹/返工信号触发 `category="context"` 候选经验卡提议。
  - [ ] 补齐单元测试（`tests/test_session_audit.py`、`tests/test_autonomy_phase4.py`）。
- **Step 2 · 缓存友好型 `manage_context` 执行原语**
  - [ ] 扩展 `codelet/context.py`：支持 `pending_folds` 延迟批量折叠与 `pinned_tool_ids` 清理/摘要保护（并确保 `persistence/session.py` 快照兼容持久化）。
  - [ ] 新增 `manage_context` 工具（`fold` / `pin` / `offload`），受 `AutonomyConfig.context_editing_enabled` 开关控制。
  - [ ] 补齐缓存防抖与压缩保护单测。
- **Step 3 · 效果归因与离线 `CTX` 探针优化**
  - [ ] 在 `codelet/session_audit.py` 中增加 `context` 经验卡生效前后指标归因与过期提示。
  - [ ] 扩展 `evals/harness_opt.py` 支持 `CTX` 维度与 token/bloat 联合评分。
