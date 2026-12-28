# 文档索引

| 文档 | 适合谁读 | 内容 |
|---|---|---|
| [TODO.md](TODO.md) | 后续迭代与实验计划 | 待办事项清单（含 Agent 评测体系升级与主流 Harness 对标评测等） |
| [optimization-roadmap.md](optimization-roadmap.md) | 产品和工程迭代 | P0 至 P5 优化路线、拓展优先级与验收方式 |
| [user-manual.md](user-manual.md) | 所有日常使用者 | 完整使用手册：桌面端 / Web 三栏工作台（Plan A / 2A + 6 分区设置中心）/ CLI、三层输入预测、原生联网搜索、静默更新与精准系统唤醒、插件/技能/定时任务与自进化经验库 |
| [architecture.md](architecture.md) | 想看整体设计 | 全栈系统架构图（CLI / Web / Electron 桌面端）、核心模块清单（TurnState / Knowledge / SubAgent / 沙盒 / 精准唤醒）与扩展点 |
| [flow-diagrams.md](flow-diagrams.md) | 想理解运行时行为 | 13 个 mermaid 时序图：启动、并行工具、SubAgent 预设、Hooks、压缩、resume/增量重连、Electron 并行冷启动与秒退、Windows 精准唤醒与 `--wake-check`、延迟工具加载 |
| [technical-details.md](technical-details.md) | 想知道实现细节为什么这么写 | 18 个深入主题：顺序保持、SubAgent 预设与隔离、`TurnState`/`/btw`、`tool_search`、`UnifiedKnowledgeIndex`、压缩安全、原子写、精准 XML 唤醒与桌面端冷启/秒退/静默更新 |
| [evaluation.md](evaluation.md) | 关注评测与持续进化 | 轨迹记录、过程指标、自验证任务套件、零成本真实会话审计（`session_audit`）与离线 Harness 优化器（`harness_opt`） |
| [context-policy-evolution.md](context-policy-evolution.md) | 关注上下文优化与自进化规划 | 结合 CLM 论文（arXiv:2609.37725）设计的缓存友好上下文策略自进化方案（观测层 / `manage_context` 原语 / 经验闭环 / 归因验证） |
| [interview-qa.md](interview-qa.md) | 想看设计权衡 / 准备讲项目 | 30 个 Q&A：架构决策、实现陷阱、未做的事、性能、可靠性、协作 |
| [plugin-architecture.md](plugin-architecture.md) | 想扩展功能 / 写插件 | Plugin API v2–v5（后台任务、UI 定制、DPAPI 密钥、程序级常驻与唤醒集成、`gateway` 远程网关与 `remote_guard`）、两层能力集、七大内置插件与自进化（`evolve`） |
| [releasing.md](releasing.md) | 要发版 / 维护 CI | 版本号脚本、打 tag 发版、发布说明生成规则、手动触发与出错处理 |
| [implementation-plan.md](implementation-plan.md) | 想看历史 | P1 → P5 的原始实现计划 |

## 推荐阅读顺序

**新接手项目** → architecture → flow-diagrams → 主代码（[agent_loop.py](../codelet/agent_loop.py)）→ technical-details 挑感兴趣的章节

**面试 / 讲解项目** → interview-qa → 配合 architecture / technical-details 找细节

**写新功能** → architecture 找扩展点 → 对应 phase 在 implementation-plan 里有什么承诺 → 模仿同类型现有实现

**加一个能力又不想动核心** → plugin-architecture（插件能贡献什么 → 最小可用插件 → 照着内置的 sandbox / rag 抄）

**调 bug** → flow-diagrams 看相关流程 → technical-details 找已知的 invariant → 测试文件的 docstring 说明了"在防御什么"
