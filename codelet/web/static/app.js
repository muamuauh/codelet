"use strict";
// codelet web GUI client: 3-pane Agent Workbench (Cockpit + Side /btw + Tasks + Changes + Ctrl+K).

const $ = (id) => document.getElementById(id);
const transcript = $("transcript");
const scroller = $("scroller");

let ws = null, current = null, busy = false, activeSession = null, attachments = [], btwAttachments = [];
let autoResumeDone = false, wsHandshakeReady = false, lastSessionsPayload = null;
let connectionId = "", activeWorkspace = "", resumingId = "";
function workspaceFetch(url, init = {}) {
  if (!connectionId || !String(url).startsWith("/api/")) return fetch(url, init);
  const headers = new Headers(init.headers);
  headers.set("X-Codelet-Connection", connectionId);
  if (activeSession) headers.set("X-Codelet-Session", activeSession);
  return fetch(url, { ...init, headers });
}

function rememberLastSession(id) {
  try {
    if (id) localStorage.setItem("codelet_last_session", String(id));
    else localStorage.removeItem("codelet_last_session");
  } catch (_) {}
}
function tryAutoResumeLastSession() {
  if (autoResumeDone || !wsHandshakeReady || !lastSessionsPayload) return;
  // Don't let onCockpit's empty brand-new session_id block auto-resume; only
  // skip if the user already has rendered messages or an active turn running.
  if (busy || transcript.children.length > 0) {
    autoResumeDone = true;
    return;
  }
  autoResumeDone = true;
  const s = lastSessionsPayload;
  if (s.startup_view === "home") return;

  const available = new Set();
  if (Array.isArray(s.groups)) {
    s.groups.forEach((g) => (g.sessions || []).forEach((x) => { if (x && x.id) available.add(x.id); }));
  }
  (s.project || []).forEach((x) => { if (x && x.id) available.add(x.id); });
  (s.global || []).forEach((x) => { if (x && x.id) available.add(x.id); });
  (s.managed || []).forEach((x) => { if (x && x.id) available.add(x.id); });
  if (!available.size) return;

  let targetId = null;
  let localSaved = null;
  try { localSaved = localStorage.getItem("codelet_last_session"); } catch (_) {}

  if (s.last_session_id && available.has(s.last_session_id)) {
    targetId = s.last_session_id;
  } else if (localSaved && available.has(localSaved)) {
    targetId = localSaved;
  } else if (Array.isArray(s.global) && s.global[0] && s.global[0].id && available.has(s.global[0].id)) {
    targetId = s.global[0].id;
  } else if (Array.isArray(s.project) && s.project[0] && s.project[0].id && available.has(s.project[0].id)) {
    targetId = s.project[0].id;
  } else if (Array.isArray(s.managed) && s.managed[0] && s.managed[0].id && available.has(s.managed[0].id)) {
    targetId = s.managed[0].id;
  }
  if (targetId) {
    rememberLastSession(targetId);
    send({ type: "resume", id: targetId });
    highlight();
  }
}
const btwLocalUrls = new Map();
let runningSessions = new Set();
let activeModel = "", activeMode = "ask", activeEffort = "auto", modelCatalog = [], modelsMeta = {}, activeVendor = "all", refreshingModels = false;
let availableCommands = [], slashIdx = 0;
let cockpitData = null, cockpitChartTab = "speed", cockpitSpendUnit = "usd";
let activeInspectorTab = "changes", btwItems = new Map(), cmdIdx = 0, activeDiffPath = "";

// Crisp Lucide-style SVG icons
const SVG_PENCIL = '<svg class="ic" viewBox="0 0 24 24"><path d="M17 3a2.83 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/><path d="m15 5 4 4"/></svg>';
const SVG_TRASH = '<svg class="ic" viewBox="0 0 24 24"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg>';
const SVG_COPY = '<svg class="ic" viewBox="0 0 24 24"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
const SVG_CHECK = '<svg class="ic" viewBox="0 0 24 24"><polyline points="20 6 9 17 4 12"/></svg>';
const SVG_CHEV_R = '<svg class="ic t-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg>';
const SVG_SUN = '<svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>';
const SVG_MOON = '<svg class="ic" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
const SVG_SEND = '<svg class="ic" viewBox="0 0 24 24"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>';
const SVG_STOP = '<svg class="ic" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" stroke="none"/></svg>';
const SVG_BRAIN = '<svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 8v4l2.5 2.5"/></svg>';
const MODE_ICONS = {
  normal: '<svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9 12l2 2 4-4"/></svg>',
  ask: '<svg class="ic" viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9.5 12l1.8 1.8L15 10"/></svg>',
  plan: '<svg class="ic" viewBox="0 0 24 24"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
  auto: '<svg class="ic" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
};
const MODE_DESC_I18N = {
  zh: {
    normal: "标准协同：写文件前预览 Diff 确认，白名单常用开发命令自动放行。",
    ask: "步步确认：写文件预览 Diff 且所有非只读终端命令均弹窗确认。",
    plan: "只读规划：仅允许只读分析与规划，所有写入类工具硬拦截。",
    auto: "全自动执行：写文件与常规命令免确认直接执行（仍受高危红线保护）。",
  },
  en: {
    normal: "Standard: preview diffs before edits; safe dev commands auto-approved.",
    ask: "Ask every time: confirm all file edits and non-read-only commands.",
    plan: "Read-only planning: analysis & planning only; all write tools blocked.",
    auto: "Auto-execute: auto-approve edits and routine commands (danger guard stays on).",
  },
};
const EFFORT_DESC_I18N = {
  zh: {
    auto: "跟随当前模型默认思考策略",
    off: "关闭思考链（最低延迟与成本）",
    low: "轻度思考，适合简单修改与问答",
    medium: "中度思考，平衡推理质量与速度",
    high: "深度思考，适合架构设计与疑难排查",
  },
  en: {
    auto: "Follow the model's default reasoning policy",
    off: "Disable reasoning chain (lowest latency & cost)",
    low: "Light reasoning for quick edits & Q&A",
    medium: "Balanced reasoning quality and speed",
    high: "Deep reasoning for architecture & tricky debugging",
  },
};
const MODE_DESC = { ...MODE_DESC_I18N.zh };
const EFFORT_DESC = { ...EFFORT_DESC_I18N.zh };

let currentLang = "zh";
const I18N = {
  zh: {
    "side.activity": "工作台记录",
    "side.automations": "自动化",
    "side.new_chat": "新建对话",
    "side.conversations": "对话",
    "side.plugins_packs": "插件扩展",
    "side.plugins": "插件",
    "side.base_caps": "基础能力",
    "side.tools": "工具",
    "side.skills": "技能",
    "top.commands": "命令",
    "empty.sub": "向 codelet 提问代码架构或让它动手修改 — 用 /btw 发起侧栏旁枝提问，按 Ctrl+K 打开快捷指令面板。",
    "starter.1.label": "梳理项目架构",
    "starter.1.prompt": "帮我梳理当前工作区的整体目录结构与核心模块职责",
    "starter.2.label": "检查 TODO 与隐患",
    "starter.2.prompt": "找出当前项目中的 TODO 注释和潜在的代码隐患，按优先级列出",
    "starter.3.label": "运行测试并汇报",
    "starter.3.prompt": "运行当前项目的测试套，并汇报结果与任何失败原因",
    "composer.ph": "给 codelet 发消息…  (/ 指令 · 支持粘贴或拖入图片)",
    "tp.ctx_section": "上下文窗口",
    "tp.seg_sys": "指令与工具",
    "tp.seg_conv": "对话内容",
    "tp.seg_free": "剩余空间",
    "tp.usage_section": "用量统计",
    "tp.open_cockpit": "Cockpit →",
    "tp.grp_session": "当前会话",
    "tp.cache": "缓存命中率",
    "tp.session_spend": "会话 Token · 花费",
    "tp.turn": "本轮 Turn",
    "tp.grp_account": "近期累计",
    "tp.today": "今日用量",
    "tp.week": "近 7 天",
    "tp.compact": "一键压缩上下文 (/compact)",
    "model.effort": "思考强度",
    "ck.ctx_title": "上下文窗口",
    "ck.cur_win": "当前窗口",
    "ck.cache_hit": "缓存命中率",
    "ck.turn_in": "本轮新输入",
    "ck.turn_out": "本轮输出",
    "ck.tot_in": "累计新入",
    "ck.tot_cache": "缓存读",
    "ck.tot_out": "累计输出",
    "ck.tot_calls": "调用/工具",
    "ck.mode_title": "执行模式控制",
    "ck.perf_title": "延迟与生成速度",
    "ck.lat_latest": "首个增量 / 总耗时",
    "ck.spd_latest": "最近速度",
    "ck.lat_avg": "平均 / P95",
    "ck.spd_avg": "均值 / 峰值",
    "ck.trend_title": "近 24 轮趋势",
    "ck.tab_speed": "速度",
    "ck.tab_latency": "耗时",
    "ck.tab_context": "上下文",
    "ck.spend_title": "按量花费与用量",
    "ck.today_spend": "今日花费",
    "ck.week_spend": "近 7 天花费",
    "ck.daily_spend": "近 7 天每日消耗",
    "ck.model_dist": "近 7 天模型分布",
    "btw.include_ctx": "参考主对话背景",
    "btw.clear": "清空",
    "btw.empty_title": "/btw 独立侧栏提问",
    "btw.empty_desc": "随时顺嘴问旁枝问题，绝不污染主对话上下文；即使主任务正在运行中也可以并发提问。",
    "btw.ph": "顺便问一句… (Enter 发送)",
    "tasks.complete_all": "全部完成",
    "tasks.clear": "清空",
    "st.title": "设置",
    "st.nav.general": "通用",
    "st.nav.models": "模型与接口",
    "st.nav.security": "安全与联网",
    "st.nav.plugins": "插件",
    "st.nav.autonomy": "自主能力",
    "st.nav.about": "关于",
    "st.storage": "存储管理", "st.rescan": "重新扫描", "st.recycle": "移入回收区",
    "st.restore": "全部恢复", "st.purge": "清空回收区",
    "st.storage_help": "仅处理已移除或原连接断开且上传超过 7 天的未发送附件。已发送附件、旧版上传和会话记录保留。清空回收区后才会释放磁盘空间。",
    "st.gen.appearance": "外观与窗口行为",
    "st.gen.theme": "主题外观",
    "st.gen.theme_desc": "切换浅色、深色或跟随操作系统",
    "st.gen.theme_sys": "跟随系统",
    "st.gen.theme_light": "浅色 (Light)",
    "st.gen.theme_dark": "深色 (Dark)",
    "st.gen.lang": "语言 (Language)",
    "st.gen.lang_desc": "切换界面显示语言（立即生效）",
    "st.gen.close": "关闭主窗口时",
    "st.gen.close_desc": "桌面端点击右上角 × 关闭按钮时的行为（最小化到托盘或直接退出）",
    "st.gen.close_ask": "每次询问（推荐）",
    "st.gen.close_tray": "最小化到系统托盘",
    "st.gen.close_quit": "直接退出应用",
    "st.gen.queue_title": "运行中发送消息",
    "st.gen.queue_desc": "配置 Agent 回复期间按 Enter 发送后续消息时的行为（Ctrl+Enter 可临时切换）",
    "st.gen.queue_mode_queue": "排队",
    "st.gen.queue_mode_immediate": "立即发送",
    "st.gen.agent_sec": "Agent 与上下文运行参数",
    "st.gen.max_turns": "单轮最大工具步数",
    "st.gen.max_tokens": "单次最大输出 Token (max_tokens)",
    "st.gen.ctx_win": "默认上下文窗口 (context_window)",
    "st.mod.cost_source": "花费来源",
    "st.mod.cost_auto": "自动：优先用中转站返回的计费，没有则按价格表估算",
    "st.mod.cost_estimate": "始终按价格表估算（中转站按人民币 / 积分计费时选这个）",
    "st.mod.cost_provider": "只用中转站返回的计费，没有就不计",
    "st.mod.cost_hint": "Anthropic / OpenAI 官方 API 不返回金额，会按价格表估算；订阅账号不按 token 计费，显示的金额仅为按 API 价格折算。",
    "st.gen.compact_ratio": "自动压缩阈值比例 (0.30 ~ 0.95)",
    "st.gen.keep_recent": "压缩保留最近消息数 (compact_keep_recent)",
    "st.gen.max_ctx_msgs": "上下文消息条数上限 (max_context_messages)",
    "st.gen.cache_ttl": "模型目录缓存时间（秒）",
    "st.gen.auto_refresh": "启动及缓存过期后自动拉取模型列表",
    "st.gen.subagent_sec": "子代理运行参数",
    "st.gen.sub_turns": "子代理最大工具步数 (subagent_max_turns)",
    "st.gen.sub_depth": "子代理最大嵌套深度 (subagent_max_depth)",
    "st.gen.sub_summary": "子代理返回摘要上限字符数 (subagent_max_summary_chars)",
    "st.gen.app_sec": "应用与服务",
    "st.gen.quit_app": "停止服务 / 退出应用",
    "st.gen.save": "保存通用设置",
    "st.mod.intro": "填入各提供商的 API 密钥即可使用其模型。",
    "st.mod.tab_builtin": "第三方模型提供商",
    "st.mod.tab_custom": "自定义模型 API",
    "st.mod.provider": "提供商",
    "st.mod.api_key": "API 密钥",
    "st.mod.show": "显示",
    "st.mod.hide": "隐藏",
    "st.mod.clear": "清除",
    "st.mod.advanced": "自定义设置",
    "st.mod.profile_name": "配置名称",
    "st.mod.protocol": "接口协议",
    "st.mod.proto_openai": "OpenAI 兼容（含各大中转站 / DeepSeek / Ollama）",
    "st.mod.proto_anthropic": "Anthropic 原生（Claude API）",
    "st.mod.default_model": "默认模型",
    "st.mod.key_env": "密钥环境变量名",
    "st.mod.catalog": "模型目录",
    "st.mod.fetch": "从接口拉取",
    "st.mod.discover": "AI 读文档发现",
    "st.mod.col_id": "API 模型 ID",
    "st.mod.col_name": "显示名称",
    "st.mod.add_model": "+ 添加模型",
    "st.mod.test": "测试连接",
    "st.mod.delete": "删除",
    "st.mod.add_provider": "+ 添加模型提供商",
    "st.pl.back": "← 全部插件",
    "st.pl.reset": "恢复默认",
    "st.pl.save": "保存插件设置",
    "st.about.sub": "本地 AI 编程工作台 · 支持 CLI / Web / Windows 桌面端",
    "st.about.check_update": "检查更新",
    "st.about.update_sec": "更新设置",
    "st.about.auto_update": "后台自动更新",
    "st.about.auto_update_desc": "开启后将在后台静默检查并下载新版本，就绪后在右上角提示「重启以更新」；关闭后仅手动检查",
    "st.about.releases": "更新日志",
    "st.about.repo": "GitHub 仓库",
    "st.about.info_sec": "应用信息",
    "st.about.version": "当前版本",
    "st.about.runtime": "运行模式",
    "st.about.config_file": "配置文件",
    "st.about.license": "开源协议",
    "common.cancel": "取消",
    "common.save": "保存",
    "plan.badge": "Plan 审阅",
    "plan.approved": "已批准执行",
    "plan.sel_add": "添加划线评论",
    "plan.pop_title": "添加划线批注",
    "plan.pop_ph": "输入对该片段的修改意见或补充说明… (Ctrl+Enter 添加)",
    "plan.add_btn": "添加评论",
    "plan.add_general": "+ 整体评论",
    "plan.gen_ph": "对整个计划提出补充要求、约束或调整方向… (Ctrl+Enter 添加)",
    "plan.tip": "划选上方正文任意文字可添加划线批注",
    "plan.pending_cnt": "{n} 条待提交评论",
    "plan.kind_inline": "划线批注",
    "plan.kind_general": "整体评论",
    "plan.submitted": "已提交",
    "plan.revise_btn": "提交评论并修订",
    "plan.approve_btn": "批准并执行",
    "plan.approve_auto": "Auto 执行",
    "plan.edit": "编辑",
    "plan.delete": "删除",
    "plan.open_side": "在右侧查看",
    "plan.pane_empty_title": "暂无计划或产物",
    "plan.pane_empty_desc": "实施计划、调研报告（.md）、生成网页（.html）、图表（.svg/.png）与数据表（.csv）都会自动汇总在这里预览；也可点击对话或代码改动中的文件直接打开。",
    "plan.pane_enter_mode": "切换到 Plan 模式",
    "plan.pane_draft": "草稿",
    "plan.pane_approved": "已批准",
    "plan.pane_completed": "已完成",
    "plan.pane_collapse": "折叠",
    "plan.pane_expand": "展开",
    "plan.pane_mark_done": "标记完成",
    "plan.pane_collapsed_hint": "已折叠 · 点击展开查看完整计划",
    "plan.pane_copy": "复制",
    "plan.pane_copied": "已复制",
    "plan.pane_download": "下载 .md",
    "plan.pane_export_ws": "存到工作区",
    "plan.pane_saved_ws": "已导出到工作区",
    "turn.max_turns_msg": "已达到单轮最大工具步数上限（{n} 步），任务已暂停。",
    "turn.continue_btn": "继续执行",
    "turn.pause.needs_input": "模型在等你回复（任务清单还有 {n} 项未完成）。回答它的问题，或直接继续。",
    "turn.pause.manual_mode": "本轮已结束，任务清单还有 {n} 项未完成。当前不是 AUTO 模式，不会自动继续。",
    "turn.pause.read_only": "这是只读的问答回合，任务清单还有 {n} 项未完成。",
    "turn.pause.auto_continue_off": "本轮已结束，任务清单还有 {n} 项未完成（自动继续已关闭）。",
    "turn.pause.auto_continue_limit": "已自动继续 {k} 次（达到上限），任务清单还有 {n} 项未完成。",
    "turn.pause.stalled": "自动继续后模型没有新进展，已暂停。任务清单还有 {n} 项未完成。",
    "turn.switch_auto_btn": "切到 AUTO 并继续",
    "turn.auto_continue_note": "自动继续 {k}/{max}：任务清单还有 {n} 项未完成",
    "turn.auto_continue_marker": "自动继续 {x}",
    "st.gen.auto_continue": "AUTO 模式下，任务清单未完成时自动继续执行 (auto_continue)",
    "st.gen.auto_continue_max": "每轮最多自动继续次数 (auto_continue_max)",
    "st.gen.sub_effort": "子代理思考深度 (subagent_reasoning_effort)",
    "st.gen.effort_low": "Low（推荐，省花费）",
    "st.gen.effort_off": "Off（关闭思考）",
    "st.gen.effort_auto": "Auto（模型默认）",
    "st.gen.cost_sec": "花费与模型路由",
    "st.gen.compact_model": "压缩摘要模型 (compact_model)",
    "st.gen.compact_model_ph": "留空则沿用主模型",
    "st.gen.sub_model": "子代理模型 (subagent_model)",
    "st.gen.aux_model": "辅助轻量模型 (aux_model)",
    "st.gen.cost_limit": "单轮花费保护上限 USD (0 = 不限)",
    "st.gen.cost_hint": "为辅助任务（标题、输入预测、网页提炼）或子代理指定便宜快速的模型可显著降低花费；压缩摘要留空时默认沿用主模型以保留完整记忆。",
    "turn.cost_limit_msg": "本轮花费已达到保护上限（${cost} / 上限 ${limit}），已暂停自动执行。",
    "turn.continue_prompt": "继续",
    "turn.open_settings": "调整上限",
    "turn.resumed": "已继续执行",
    "ms.auto.title": "自动化工作台",
  },
  en: {
    "side.activity": "Activity",
    "side.automations": "Automations",
    "side.new_chat": "New chat",
    "side.conversations": "Conversations",
    "side.plugins_packs": "Plugins · Packs",
    "side.plugins": "Plugins",
    "side.base_caps": "Base Capabilities",
    "side.tools": "Tools",
    "side.skills": "Skills",
    "top.commands": "Commands",
    "empty.sub": "Ask about the code, or tell codelet what to build — use /btw for side questions or Ctrl+K for quick actions.",
    "starter.1.label": "Map project architecture",
    "starter.1.prompt": "Summarize the directory structure and core module responsibilities of this workspace",
    "starter.2.label": "Audit TODOs & risks",
    "starter.2.prompt": "Find TODO comments and potential code risks in this repository, ranked by priority",
    "starter.3.label": "Run test suite",
    "starter.3.prompt": "Run this project's test suite and summarize the results and any failures",
    "composer.ph": "Message codelet…  (/ commands · paste or drop images)",
    "tp.ctx_section": "Context Window",
    "tp.seg_sys": "Instructions and tools",
    "tp.seg_conv": "Conversation",
    "tp.seg_free": "Free",
    "tp.usage_section": "Usage",
    "tp.open_cockpit": "Cockpit →",
    "tp.grp_session": "Current Session",
    "tp.cache": "Prompt Cache Hit",
    "tp.session_spend": "Session Tokens · Spend",
    "tp.turn": "This Turn",
    "tp.grp_account": "Recent Totals",
    "tp.today": "Today",
    "tp.week": "Last 7 Days",
    "tp.compact": "Compact Context (/compact)",
    "model.effort": "Thinking",
    "ck.ctx_title": "Context Window",
    "ck.cur_win": "Current Window",
    "ck.cache_hit": "Cache Hit Rate",
    "ck.turn_in": "Turn Input",
    "ck.turn_out": "Turn Output",
    "ck.tot_in": "Total Input",
    "ck.tot_cache": "Cache Read",
    "ck.tot_out": "Total Output",
    "ck.tot_calls": "Calls / Tools",
    "ck.mode_title": "Execution Mode",
    "ck.perf_title": "Latency & Speed",
    "ck.lat_latest": "First delta / Total",
    "ck.spd_latest": "Latest Speed",
    "ck.lat_avg": "Avg / P95",
    "ck.spd_avg": "Avg / Peak",
    "ck.trend_title": "Last 24 Turns Trend",
    "ck.tab_speed": "Speed",
    "ck.tab_latency": "Latency",
    "ck.tab_context": "Context",
    "ck.spend_title": "Usage & Spend",
    "ck.today_spend": "Today",
    "ck.week_spend": "Last 7 Days",
    "ck.daily_spend": "Daily Spend (7d)",
    "ck.model_dist": "Models (7d)",
    "btw.include_ctx": "Include main chat context",
    "btw.clear": "Clear",
    "btw.empty_title": "/btw Isolated Side Chat",
    "btw.empty_desc": "Ask side questions anytime without polluting the main conversation — even while a task is running.",
    "btw.ph": "Ask a side question…",
    "tasks.complete_all": "Mark all done",
    "tasks.clear": "Clear",
    "st.title": "Settings",
    "st.nav.general": "General",
    "st.nav.models": "Models & API",
    "st.nav.security": "Security & Network",
    "st.nav.plugins": "Plugins",
    "st.nav.autonomy": "Autonomy",
    "st.nav.about": "About",
    "st.storage": "Storage", "st.rescan": "Refresh", "st.recycle": "Move to trash",
    "st.restore": "Restore all", "st.purge": "Empty trash",
    "st.storage_help": "Only discarded drafts and unsubmitted uploads older than 7 days from disconnected clients qualify. Sent files, legacy uploads and conversations stay intact. Empty trash to free disk space.",
    "st.gen.appearance": "Appearance & Window",
    "st.gen.theme": "Theme",
    "st.gen.theme_desc": "Switch between light, dark, or system default",
    "st.gen.theme_sys": "System",
    "st.gen.theme_light": "Light",
    "st.gen.theme_dark": "Dark",
    "st.gen.lang": "Language",
    "st.gen.lang_desc": "Switch interface display language (applies immediately)",
    "st.gen.close": "When closing window",
    "st.gen.close_desc": "Action when clicking the desktop window × button (minimize to tray or quit)",
    "st.gen.close_ask": "Ask every time (Recommended)",
    "st.gen.close_tray": "Minimize to system tray",
    "st.gen.close_quit": "Quit immediately",
    "st.gen.queue_title": "Queued messages",
    "st.gen.queue_desc": "Configure when follow-up messages are sent while busy (Ctrl+Enter toggles temporarily)",
    "st.gen.queue_mode_queue": "Queue",
    "st.gen.queue_mode_immediate": "Send Immediately",
    "st.gen.agent_sec": "Agent & Context Parameters",
    "st.gen.max_turns": "Max tool steps per turn (max_turns)",
    "st.gen.max_tokens": "Max output tokens (max_tokens)",
    "st.gen.ctx_win": "Default context window (context_window)",
    "st.mod.cost_source": "Spend source",
    "st.mod.cost_auto": "Auto: provider-reported cost when available, else estimate",
    "st.mod.cost_estimate": "Always estimate from the price table (use for relays billing in CNY / credits)",
    "st.mod.cost_provider": "Only provider-reported cost; leave unpriced otherwise",
    "st.mod.cost_hint": "Official Anthropic / OpenAI APIs don't return a cost, so it is estimated. Subscriptions aren't billed per token; amounts are API-price equivalents.",
    "st.gen.compact_ratio": "Auto-compact threshold (0.30 ~ 0.95)",
    "st.gen.keep_recent": "Keep recent messages on compact (compact_keep_recent)",
    "st.gen.max_ctx_msgs": "Max context messages ceiling (max_context_messages)",
    "st.gen.cache_ttl": "Model catalog cache TTL (seconds)",
    "st.gen.auto_refresh": "Auto-refresh model list on startup and cache expiry (models_auto_refresh)",
    "st.gen.subagent_sec": "SubAgent Parameters",
    "st.gen.sub_turns": "SubAgent max tool steps (subagent_max_turns)",
    "st.gen.sub_depth": "SubAgent max nesting depth (subagent_max_depth)",
    "st.gen.sub_summary": "SubAgent summary char limit (subagent_max_summary_chars)",
    "st.gen.app_sec": "Application & Service",
    "st.gen.quit_app": "Stop Server / Quit App",
    "st.gen.save": "Save General Settings",
    "st.mod.intro": "Enter API keys for each provider to use their models.",
    "st.mod.tab_builtin": "Built-in Providers",
    "st.mod.tab_custom": "Custom Model API",
    "st.mod.provider": "Provider",
    "st.mod.api_key": "API Key",
    "st.mod.show": "Show",
    "st.mod.hide": "Hide",
    "st.mod.clear": "Clear",
    "st.mod.advanced": "Custom Settings",
    "st.mod.profile_name": "Profile Name",
    "st.mod.protocol": "API Protocol",
    "st.mod.proto_openai": "OpenAI-compatible (relays / DeepSeek / Ollama)",
    "st.mod.proto_anthropic": "Anthropic Native (Claude API)",
    "st.mod.default_model": "Default Model",
    "st.mod.key_env": "API Key Env Var",
    "st.mod.catalog": "Model Directory",
    "st.mod.fetch": "Fetch /models",
    "st.mod.discover": "AI Discover Docs",
    "st.mod.col_id": "API Model ID",
    "st.mod.col_name": "Display Name",
    "st.mod.add_model": "+ Add Model",
    "st.mod.test": "Test Connection",
    "st.mod.delete": "Delete",
    "st.mod.add_provider": "+ Add Model Provider",
    "st.pl.back": "← All Plugins",
    "st.pl.reset": "Reset Defaults",
    "st.pl.save": "Save Plugin Settings",
    "st.about.sub": "Local AI Coding Workbench · CLI / Web / Windows Desktop",
    "st.about.check_update": "Check for Updates",
    "st.about.update_sec": "Updates",
    "st.about.auto_update": "Automatic background updates",
    "st.about.auto_update_desc": "Silently check and download new versions in the background, then show a Restart to Update button in the top-right bar",
    "st.about.releases": "Release Notes",
    "st.about.repo": "GitHub Repository",
    "st.about.info_sec": "Application Info",
    "st.about.version": "Version",
    "st.about.runtime": "Runtime",
    "st.about.config_file": "Config File",
    "st.about.license": "License",
    "common.cancel": "Cancel",
    "common.save": "Save",
    "plan.badge": "Plan Review",
    "plan.approved": "Approved",
    "plan.sel_add": "Comment",
    "plan.pop_title": "Add Inline Comment",
    "plan.pop_ph": "Suggest a change or clarification for this excerpt… (Ctrl+Enter to add)",
    "plan.add_btn": "Add Comment",
    "plan.add_general": "+ Plan Comment",
    "plan.gen_ph": "Add an overall comment, constraint, or revision note for the plan… (Ctrl+Enter)",
    "plan.tip": "Select any text above to add an inline comment",
    "plan.pending_cnt": "{n} pending comment(s)",
    "plan.kind_inline": "Inline",
    "plan.kind_general": "Overall",
    "plan.submitted": "Submitted",
    "plan.revise_btn": "Submit & Revise",
    "plan.approve_btn": "Approve & Execute",
    "plan.approve_auto": "Approve (Auto)",
    "plan.edit": "Edit",
    "plan.delete": "Delete",
    "plan.open_side": "View in sidebar",
    "plan.pane_empty_title": "No plans or artifacts yet",
    "plan.pane_empty_desc": "Plans, research reports (.md), generated webpages (.html), diagrams (.svg/.png), and tables (.csv) appear here automatically. Click any previewable file in chat or Changes to open it.",
    "plan.pane_enter_mode": "Switch to Plan mode",
    "plan.pane_draft": "Draft",
    "plan.pane_approved": "Approved",
    "plan.pane_completed": "Completed",
    "plan.pane_collapse": "Collapse",
    "plan.pane_expand": "Expand",
    "plan.pane_mark_done": "Mark done",
    "plan.pane_collapsed_hint": "Collapsed · click to expand full plan",
    "plan.pane_copy": "Copy",
    "plan.pane_copied": "Copied",
    "plan.pane_download": "Download .md",
    "plan.pane_export_ws": "Save to workspace",
    "plan.pane_saved_ws": "Exported to workspace",
    "turn.max_turns_msg": "Reached the per-turn tool step limit ({n} steps); execution paused.",
    "turn.continue_btn": "Continue",
    "turn.pause.needs_input": "The model is waiting for your reply ({n} todo item(s) still open). Answer it, or just continue.",
    "turn.pause.manual_mode": "Turn ended with {n} todo item(s) still open. Not in AUTO mode, so it won't continue by itself.",
    "turn.pause.read_only": "This was a read-only Q&A turn; {n} todo item(s) are still open.",
    "turn.pause.auto_continue_off": "Turn ended with {n} todo item(s) still open (auto-continue is off).",
    "turn.pause.auto_continue_limit": "Auto-continued {k} times (the limit); {n} todo item(s) still open.",
    "turn.pause.stalled": "Paused: no progress after auto-continue. {n} todo item(s) still open.",
    "turn.switch_auto_btn": "Switch to AUTO & continue",
    "turn.auto_continue_note": "Auto-continue {k}/{max}: {n} todo item(s) still open",
    "turn.auto_continue_marker": "Auto-continue {x}",
    "st.gen.auto_continue": "In AUTO mode, keep going automatically while the todo list has open items (auto_continue)",
    "st.gen.auto_continue_max": "Max auto-continues per turn (auto_continue_max)",
    "st.gen.sub_effort": "SubAgent reasoning effort (subagent_reasoning_effort)",
    "st.gen.effort_low": "Low (Recommended, lower cost)",
    "st.gen.effort_off": "Off (Disable thinking)",
    "st.gen.effort_auto": "Auto (Model default)",
    "st.gen.cost_sec": "Cost & Model Routing",
    "st.gen.compact_model": "Compaction summary model (compact_model)",
    "st.gen.compact_model_ph": "Leave blank to use main model",
    "st.gen.sub_model": "SubAgent model (subagent_model)",
    "st.gen.aux_model": "Auxiliary lightweight model (aux_model)",
    "st.gen.cost_limit": "Per-turn cost guard USD (0 = unlimited)",
    "st.gen.cost_hint": "Route auxiliary tasks (titles, input prediction, web distillation) or subagents to a fast, low-cost model to cut spend; compaction defaults to the main model when left blank to preserve detail.",
    "turn.cost_limit_msg": "Turn spend reached the budget guard (${cost} / limit ${limit}); autonomous execution paused.",
    "turn.continue_prompt": "Continue",
    "turn.open_settings": "Adjust limit",
    "turn.resumed": "Resumed",
    "ms.auto.title": "Automations",
  },
};

// ---------- plugin UI overrides: branding state (declared early; t() depends on it) ----------
const BRAND_DEFAULTS = {
  app_name: "codelet", assistant_name: "", logo_text: "◆", logo_url: "",
  tagline: "", composer_placeholder: "", window_title: "",
};
let brand = { ...BRAND_DEFAULTS };
let lastWorkspaceName = "";
// Replace the product word in UI copy, but never inside paths like ~/.codelet/ or codelet-backend.
const BRAND_WORD_RE = /(?<![\w./~-])codelet(?![\w/-])/g;
function brandText(s) {
  if (typeof s !== "string" || !brand.app_name || brand.app_name === "codelet") return s;
  return s.replace(BRAND_WORD_RE, brand.app_name);
}
function assistantName() { return brand.assistant_name || brand.app_name || "codelet"; }

function hasI18nKey(key) {
  return Boolean(
    key && (
      (I18N[currentLang] && Object.prototype.hasOwnProperty.call(I18N[currentLang], key)) ||
      (I18N.zh && Object.prototype.hasOwnProperty.call(I18N.zh, key))
    )
  );
}

function t(key) {
  const raw = (I18N[currentLang] && I18N[currentLang][key]) || (I18N.zh && I18N.zh[key]) || key;
  return brandText(raw);
}

function applyLanguage(lang) {
  currentLang = lang === "en" ? "en" : "zh";
  document.documentElement.lang = currentLang === "en" ? "en" : "zh-CN";
  Object.assign(MODE_DESC, MODE_DESC_I18N[currentLang]);
  Object.assign(EFFORT_DESC, EFFORT_DESC_I18N[currentLang]);

  document.querySelectorAll("[data-i18n]").forEach((node) => {
    const key = node.getAttribute("data-i18n");
    if (key && hasI18nKey(key)) node.textContent = t(key);
  });
  document.querySelectorAll("[data-i18n-ph]").forEach((node) => {
    const key = node.getAttribute("data-i18n-ph");
    if (key && hasI18nKey(key)) node.placeholder = t(key);
  });
  document.querySelectorAll("[data-i18n-prompt]").forEach((node) => {
    const key = node.getAttribute("data-i18n-prompt");
    if (key && hasI18nKey(key)) node.dataset.prompt = t(key);
  });
  applyBrandCopy();

  const langSel = $("st-gen-lang");
  if (langSel) langSel.value = currentLang;
  if (typeof updateModeUI === "function" && activeMode) updateModeUI(activeMode);
  if (typeof updateEffortUI === "function" && activeEffort) updateEffortUI(activeEffort);
  if ($("settings-modal") && !$("settings-modal").classList.contains("hidden")) {
    updateSettingsPaneTitle();
    if (activeSettingsTab === "models") renderSettingsProfiles();
    else if (activeSettingsTab === "plugins" && !activeSettingsPlugin) renderSettingsPluginsOverview();
    else if (activeSettingsTab === "about") populateAboutSection();
  }
  if (typeof refreshAllPlanCardsI18n === "function") refreshAllPlanCardsI18n();
}

// ---------- helpers ----------
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
const fmt = (n) => (n || 0).toLocaleString();
const fmtCompact = (n) => {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 1 : 2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e5 ? 0 : 1) + "K";
  return String(Math.round(n));
};
function fmtMs(ms) {
  if (ms == null) return "—";
  const v = Number(ms);
  if (!Number.isFinite(v)) return "—";
  const clamped = Math.max(0, v);
  if (Math.round(clamped) < 1000) return Math.round(clamped) + "ms";
  const sec = clamped / 1000;
  if (sec < 59.95) return sec.toFixed(1) + "s";
  const totalSec = Math.round(sec);
  if (totalSec < 3600) {
    const m = Math.floor(totalSec / 60);
    const s = totalSec % 60;
    return `${m}m ${String(s).padStart(2, "0")}s`;
  }
  const totalMin = Math.round(totalSec / 60);
  if (totalMin < 1440) {
    const h = Math.floor(totalMin / 60);
    const m = totalMin % 60;
    return `${h}h ${String(m).padStart(2, "0")}m`;
  }
  const totalHours = Math.round(totalMin / 60);
  const d = Math.floor(totalHours / 24);
  const h = totalHours % 24;
  return `${d}d ${String(h).padStart(2, "0")}h`;
}
const fmtUsd = (v) => (v == null ? "n/a" : "$" + Number(v).toFixed(v >= 1 ? 2 : 4));
const atBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= 24;
let autoFollow = true;
let unreadSteps = 0;
function countUnreadStep() {
  if (autoFollow) return;
  unreadSteps++;
  updateScrollBottomBtn(scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight);
}
let scrollRaf = 0;
let _lastScrollTop = 0;
let _userScrollLockUntil = 0;
let _programmaticScroll = false;

function _cancelScrollRaf() {
  if (scrollRaf) {
    cancelAnimationFrame(scrollRaf);
    scrollRaf = 0;
  }
}

function _pauseAutoFollow(lockMs = 450) {
  autoFollow = false;
  _userScrollLockUntil = Math.max(_userScrollLockUntil, Date.now() + lockMs);
  _cancelScrollRaf();
}

function scroll(force = false) {
  if (force) {
    unreadSteps = 0;
    autoFollow = true;
    _userScrollLockUntil = 0;
  }
  if (!autoFollow || (!force && Date.now() < _userScrollLockUntil)) return;
  const apply = () => {
    if (!autoFollow || (!force && Date.now() < _userScrollLockUntil)) return;
    _programmaticScroll = true;
    scroller.scrollTop = scroller.scrollHeight;
    _lastScrollTop = scroller.scrollTop;
    $("scroll-bottom")?.classList.add("hidden");
    requestAnimationFrame(() => { _programmaticScroll = false; });
  };
  apply();
  if (!scrollRaf) {
    scrollRaf = requestAnimationFrame(() => {
      scrollRaf = 0;
      if (autoFollow && (force || Date.now() >= _userScrollLockUntil)) apply();
    });
  }
}
function toggleEmpty() {
  const isEmpty = transcript.children.length === 0;
  $("empty").classList.toggle("hidden", !isEmpty);
  if (isEmpty && typeof loadWorkspacePulse === "function") loadWorkspacePulse();
}

async function copyText(text, btn, withLabel) {
  try { await navigator.clipboard.writeText(text); }
  catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); } catch (__) {}
    ta.remove();
  }
  btn.classList.add("copied");
  const prev = btn.innerHTML;
  btn.innerHTML = SVG_CHECK + (withLabel ? "<span>Copied</span>" : "");
  setTimeout(() => { btn.classList.remove("copied"); btn.innerHTML = prev; }, 1300);
}

// ---------- safe zero-dep Markdown renderer & lightweight syntax highlighter ----------
function escHtml(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
function safeHref(url) {
  const u = (url || "").trim();
  return /^(https?:\/\/|mailto:)/i.test(u) ? escHtml(u) : "";
}
const _HL_KW = new Set([
  "def","class","return","if","elif","else","for","while","try","except","finally","with","as","import","from",
  "pass","break","continue","raise","yield","lambda","async","await","and","or","not","in","is","None","True","False",
  "function","const","let","var","new","this","super","extends","implements","interface","type","export","default",
  "switch","case","throw","catch","typeof","instanceof","void","null","undefined","true","false","of",
  "func","package","struct","chan","go","defer","select","map","range","fn","pub","mut","impl","trait","enum","match","use","mod",
  "SELECT","FROM","WHERE","INSERT","UPDATE","DELETE","JOIN","LEFT","RIGHT","GROUP","ORDER","BY","LIMIT","AS","CREATE","TABLE","DROP",
]);
function highlightCode(rawCode, lang) {
  const l = String(lang || "").toLowerCase();
  if (!rawCode || rawCode.length > 40000 || l === "text" || l === "txt" || l === "plain" || l === "diff") {
    return escHtml(rawCode);
  }
  const src = String(rawCode);
  const isHashCmt = /^(py|python|sh|bash|zsh|shell|powershell|ps1|pwsh|yaml|yml|toml|ruby|rb|r|dockerfile|makefile)$/.test(l);
  const re = isHashCmt
    ? /(#[^\n]*)|("""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|(@[A-Za-z_]\w*)|(\b\d+(?:\.\d+)?(?:e[+-]?\d+)?\b)|(\b[A-Za-z_]\w*\b)/g
    : /(\/\/[^\n]*|\/\*[\s\S]*?\*\/)|(`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|(@[A-Za-z_]\w*)|(\b\d+(?:\.\d+)?(?:e[+-]?\d+)?\b)|(\b[A-Za-z_]\w*\b)/g;
  let out = "";
  let last = 0;
  let m;
  while ((m = re.exec(src)) !== null) {
    if (m.index > last) out += escHtml(src.slice(last, m.index));
    const [full, cmt, str, dec, num, ident] = m;
    if (cmt) out += `<span class="hl-cmt">${escHtml(cmt)}</span>`;
    else if (str) out += `<span class="hl-str">${escHtml(str)}</span>`;
    else if (dec) out += `<span class="hl-dec">${escHtml(dec)}</span>`;
    else if (num) out += `<span class="hl-num">${escHtml(num)}</span>`;
    else if (ident) {
      if (_HL_KW.has(ident)) out += `<span class="hl-kw">${escHtml(ident)}</span>`;
      else if (src[re.lastIndex] === "(") out += `<span class="hl-fn">${escHtml(ident)}</span>`;
      else if (/^[A-Z][A-Za-z0-9_]*$/.test(ident) && ident.length > 1) out += `<span class="hl-cls">${escHtml(ident)}</span>`;
      else out += escHtml(ident);
    } else {
      out += escHtml(full);
    }
    last = re.lastIndex;
  }
  if (last < src.length) out += escHtml(src.slice(last));
  return out;
}
function renderInline(src) {
  const codes = [];
  let s = escHtml(src).replace(/`([^`\n]+)`/g, (_, c) => {
    codes.push(`<code>${c}</code>`);
    return `\x00C${codes.length - 1}\x00`;
  });
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, escapedUrl) => {
    // `src` was already HTML-escaped above, so decode `&amp;` before checking/encoding the href
    // and stash the `<a>` tag as a placeholder so bold/strike regexes never corrupt URLs.
    const rawUrl = escapedUrl.replace(/&amp;/g, "&");
    const href = safeHref(rawUrl);
    if (!href) return label;
    codes.push(`<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`);
    return `\x00C${codes.length - 1}\x00`;
  });
  s = s.replace(/\*\*((?:[^*]|\*(?!\*))+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
  s = s.replace(/(^|[\s(\u4e00-\u9fff，。！？；：、])\*([^*\n]+)\*(?=[\s).,!?;:\u4e00-\u9fff，。！？；：、]|$)/g, "$1<em>$2</em>");
  s = s.replace(/(^|[\s(\u4e00-\u9fff，。！？；：、])_([^_\n]+)_(?=[\s).,!?;:\u4e00-\u9fff，。！？；：、]|$)/g, "$1<em>$2</em>");
  return s.replace(/\x00C(\d+)\x00/g, (_, i) => codes[Number(i)]);
}
function _splitTableRow(row) {
  const saved = [];
  const masked = String(row || "").replace(/`[^`\n]+`/g, (m) => {
    saved.push(m);
    return `\x01T${saved.length - 1}\x01`;
  }).replace(/\\\|/g, "\x01PIPE\x01");
  return masked.trim().replace(/^\||\|$/g, "").split("|").map((c) =>
    c.trim().replace(/\x01PIPE\x01/g, "|").replace(/\x01T(\d+)\x01/g, (_, i) => saved[Number(i)])
  );
}
function _matchFenceOpen(line) {
  const m = /^([ \t]*)(`{3,}|~{3,})(.*)$/.exec(line);
  if (!m) return null;
  const fence = m[2];
  const fenceChar = fence[0];
  const info = m[3] || "";
  if (fenceChar === "`" && info.includes("`")) return null;
  const langMatch = /^\s*([A-Za-z0-9_+#.-]*)/.exec(info);
  return {
    indent: m[1].length,
    fence,
    fenceChar,
    fenceLen: fence.length,
    lang: langMatch ? langMatch[1] : "",
  };
}
function _matchFenceClose(line, fenceChar, fenceLen) {
  const trimmed = line.replace(/^[ \t]+/, "").replace(/[ \t]+$/, "");
  if (trimmed.length < fenceLen) return false;
  for (let k = 0; k < trimmed.length; k++) {
    if (trimmed[k] !== fenceChar) return false;
  }
  return true;
}
function _dedentCodeLine(line, maxIndent) {
  if (!maxIndent || !line) return line;
  let removed = 0;
  while (removed < maxIndent && removed < line.length && (line[removed] === " " || line[removed] === "\t")) {
    removed++;
  }
  return removed > 0 ? line.slice(removed) : line;
}
const _SVG_CODE_ZOOM = `<svg class="ic" viewBox="0 0 24 24"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>`;

function _displayLineWidth(line) {
  let w = 0;
  for (let i = 0; i < line.length; i++) {
    const cp = line.charCodeAt(i);
    if (
      (cp >= 0x1100 && cp <= 0x115f) ||
      (cp >= 0x2e80 && cp <= 0xa4cf && cp !== 0x303f) ||
      (cp >= 0xac00 && cp <= 0xd7a3) ||
      (cp >= 0xf900 && cp <= 0xfaff) ||
      (cp >= 0xfe10 && cp <= 0xfe6f) ||
      (cp >= 0xff00 && cp <= 0xff60) ||
      (cp >= 0xffe0 && cp <= 0xffe6)
    ) {
      w += 2;
    } else {
      w += 1;
    }
  }
  return w;
}

function _classifyCodeBlock(code, lang) {
  const l = String(lang || "").trim().toLowerCase();
  if (/^(ascii|art|diagram|wireframe|tree|box)$/.test(l)) return "diagram";
  const isPlain = !l || /^(text|txt|plain|plaintext|none|output|log)$/.test(l);
  if (!isPlain) return "code";
  const src = String(code || "");
  if (!src.trim()) return "code";
  const nonEmpty = src.split("\n").filter((s) => s.trim().length > 0);
  if (!nonEmpty.length) return "code";

  // Box-drawing, block elements, geometric chart shapes (─ ═ │ ┌ ┐ └ ┘ ■ █ ▀ ▄)
  if (/[\u2500-\u257F\u2580-\u259F\u25A0-\u25FF]/.test(src)) {
    return "diagram";
  }
  let asciiArtLines = 0;
  let alignedColLines = 0;
  let pipeColLines = 0;
  let maxCols = 0;
  for (const line of nonEmpty) {
    const w = _displayLineWidth(line);
    if (w > maxCols) maxCols = w;
    if (/(?:\+[-=]{2,}\+|[-=]{5,}|[-=]{2,}>|<[-=]{2,}|^\s*\|.*\|\s*$)/.test(line)) {
      asciiArtLines++;
    }
    if (/\S[ ]{2,}\S/.test(line)) {
      alignedColLines++;
    }
    if (/\s\|\s/.test(line)) {
      pipeColLines++;
    }
  }
  if (asciiArtLines >= 2 || (asciiArtLines >= 1 && (alignedColLines >= 1 || pipeColLines >= 1))) {
    return "diagram";
  }
  if ((alignedColLines >= 2 || pipeColLines >= 2) && nonEmpty.length >= 2 && maxCols <= 120) {
    return "diagram";
  }
  if (maxCols >= 72 && l !== "log" && l !== "output") {
    return "prose";
  }
  return "code";
}

function _extractFencedBlocks(md, blocks) {
  const rawLines = String(md).replace(/\r\n/g, "\n").split("\n");
  const outLines = [];
  let i = 0;
  while (i < rawLines.length) {
    const open = i + 1 < rawLines.length ? _matchFenceOpen(rawLines[i]) : null;
    if (!open) {
      outLines.push(rawLines[i]);
      i++;
      continue;
    }
    i++;
    const codeLines = [];
    while (i < rawLines.length) {
      if (_matchFenceClose(rawLines[i], open.fenceChar, open.fenceLen)) {
        i++;
        break;
      }
      codeLines.push(_dedentCodeLine(rawLines[i], open.indent));
      i++;
    }
    const code = codeLines.join("\n");
    const idx = blocks.length;
    const lineCount = code ? code.split("\n").length : 0;
    const isLong = lineCount > 25;
    const blockKind = _classifyCodeBlock(code, open.lang);
    const clsList = ["code-block"];
    if (blockKind === "diagram") clsList.push("is-diagram");
    else if (blockKind === "prose") clsList.push("is-text-prose", "wrapped");
    if (isLong) clsList.push("collapsible");
    const fitBtnHtml = blockKind === "diagram"
      ? `<button class="code-fit" type="button" title="按容器宽度等比缩放，完整显示示意图">Fit</button>`
      : "";
    blocks.push(
      `<div class="${clsList.join(" ")}"><div class="code-head">` +
      `<span class="code-lang">${escHtml(open.lang || "text")}${lineCount > 1 ? `<span class="code-lines">${lineCount}L</span>` : ""}</span>` +
      `<div class="code-head-acts">` +
      fitBtnHtml +
      `<button class="code-wrap${blockKind === "prose" ? " active" : ""}" type="button" title="切换自动换行">Wrap</button>` +
      `<button class="code-zoom" type="button" title="在大窗口中查看">${_SVG_CODE_ZOOM}</button>` +
      `<button class="code-copy" type="button">${SVG_COPY}<span>Copy</span></button></div></div>` +
      `<pre><code>${highlightCode(code, open.lang)}</code></pre>` +
      (isLong ? `<button class="code-expand-btn" type="button" data-lines="${lineCount}">展开全部 (${lineCount} 行)</button>` : "") +
      `</div>`
    );
    outLines.push(`\x00B${idx}\x00`);
  }
  return outLines;
}
function renderMarkdown(md, depth = 0) {
  if (!md) return "";
  const blocks = [];
  const lines = _extractFencedBlocks(md, blocks), out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    const bMatch = line.trim().match(/^\x00B(\d+)\x00$/);
    if (bMatch) { out.push(blocks[Number(bMatch[1])]); i++; continue; }
    const h = line.match(/^(#{1,6})\s+(.*)$/);
    if (h) {
      const htxt = h[2].trim();
      out.push(htxt ? `<h${Math.min(h[1].length, 4)}>${renderInline(htxt)}</h${Math.min(h[1].length, 4)}>` : `<p>${escHtml(h[1])}</p>`);
      i++;
      continue;
    }
    if (/^\s*(?:---|\*\*\*|___)\s*$/.test(line)) { out.push("<hr />"); i++; continue; }
    if (/^>\s?/.test(line)) {
      const q = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) { q.push(lines[i].replace(/^>\s?/, "")); i++; }
      const inner = depth < 4 ? renderMarkdown(q.join("\n"), depth + 1) : q.map((l) => renderInline(l)).join("<br />");
      out.push(`<blockquote>${inner}</blockquote>`);
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[i + 1])) {
      const head = _splitTableRow(line); i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) { rows.push(_splitTableRow(lines[i])); i++; }
      out.push(`<div class="md-table-wrap"><table><thead><tr>${head.map((c) => `<th>${renderInline(c)}</th>`).join("")}</tr></thead>` +
        `<tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${renderInline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        const rawItem = lines[i].replace(/^\s*[-*+]\s+/, "");
        const taskM = rawItem.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskM) {
          const checked = taskM[1].toLowerCase() === "x" ? " checked" : "";
          items.push(`<li class="md-task"><input type="checkbox" disabled${checked} /><span>${renderInline(taskM[2])}</span></li>`);
        } else {
          items.push(`<li>${renderInline(rawItem)}</li>`);
        }
        i++;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const startNum = Number(line.match(/^\s*(\d+)\.\s+/)[1]);
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) { items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`); i++; }
      out.push(startNum !== 1 ? `<ol start="${startNum}">${items.join("")}</ol>` : `<ol>${items.join("")}</ol>`);
      continue;
    }
    const p = [];
    while (
      i < lines.length && lines[i].trim() &&
      !/^\x00B\d+\x00$/.test(lines[i].trim()) && !/^(#{1,6})\s+/.test(lines[i]) &&
      !/^>\s?/.test(lines[i]) && !/^\s*[-*+]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) && !/^\s*(?:---|\*\*\*|___)\s*$/.test(lines[i])
    ) { p.push(renderInline(lines[i])); i++; }
    if (!p.length) {
      // Defensive guarantee: always advance `i` so partial streaming tokens can never loop forever.
      out.push(`<p>${renderInline(lines[i])}</p>`);
      i++;
    } else {
      out.push(`<p>${p.join("<br />")}</p>`);
    }
  }
  return out.join("");
}
// Scan only complete new lines. Offsets refer to the original string so a CRLF
// split between chunks doesn't shift a previously committed boundary.
function advanceMarkdown(state, text) {
  let end;
  while ((end = text.indexOf("\n", state.scanned)) !== -1) {
    const line = text.slice(state.lineStart, end).replace(/\r$/, "");
    state.scanned = state.lineStart = end + 1;
    if (state.fence) {
      if (_matchFenceClose(line, state.fence[0], state.fence.length)) {
        state.fence = "";
        state.stable = end + 1;
      }
    } else {
      const open = _matchFenceOpen(line);
      if (open) {
        state.fence = open.fence;
        state.body = end + 1;
      } else if (!line.trim()) {
        state.stable = end + 1;
      }
    }
  }
  state.scanned = text.length;
}
function wireCodeCopies(container) {
  if (!container) return;
  scheduleEnhanceCodeBlocks(container);
  if (container._codeCopyDelegated) return;
  container._codeCopyDelegated = true;
  container.addEventListener("click", (e) => {
    const btn = e.target && e.target.closest ? e.target.closest(".code-copy") : null;
    if (!btn || !container.contains(btn)) return;
    const codeEl = btn.closest(".code-block")?.querySelector("pre code");
    if (codeEl) copyText(codeEl.textContent || "", btn, true);
  });
}
const _pendingCodeEnhance = new Set();
let _codeEnhanceRaf = 0;
const _codeBlockRO = typeof ResizeObserver !== "undefined"
  ? new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.target) _pendingCodeEnhance.add(entry.target);
      }
      _flushCodeEnhanceSoon();
    })
  : null;

function _updateCodeOverflow(blk) {
  if (!blk || !blk.isConnected) return;
  const pre = blk.querySelector("pre");
  if (!pre) return;
  const hasRight = pre.scrollWidth > pre.clientWidth + 2 && (pre.scrollLeft + pre.clientWidth < pre.scrollWidth - 2);
  blk.classList.toggle("has-overflow-right", hasRight);
}

function _measureAndFitCodeBlockBatch(blocks) {
  // Phase 1: bind listeners/observers and collect layout measurements (READS ONLY)
  // to avoid interleaved forced synchronous reflows when dragging pane resizers.
  const plans = [];
  for (const blk of blocks) {
    if (!blk || !blk.isConnected) {
      if (_codeBlockRO && blk && blk._codeRoBound) {
        _codeBlockRO.unobserve(blk);
        blk._codeRoBound = false;
      }
      continue;
    }
    const pre = blk.querySelector("pre");
    const code = pre && pre.querySelector("code");
    if (!pre || !code) continue;

    if (!pre._codeOverflowBound) {
      pre._codeOverflowBound = true;
      pre.addEventListener("scroll", () => _updateCodeOverflow(blk), { passive: true });
    }
    if (_codeBlockRO && !blk._codeRoBound) {
      blk._codeRoBound = true;
      _codeBlockRO.observe(blk);
    }

    const fitBtn = blk.querySelector(".code-fit");
    if (blk.classList.contains("wrapped")) {
      plans.push({ blk, pre, fitBtn, mode: "wrapped" });
      continue;
    }

    const cs = getComputedStyle(pre);
    const padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
    const availW = pre.clientWidth - padX;
    if (availW <= 40) continue;

    const isDiagram = blk.classList.contains("is-diagram");
    if (!isDiagram) {
      const hasRight = pre.scrollWidth > pre.clientWidth + 2 && (pre.scrollLeft + pre.clientWidth < pre.scrollWidth - 2);
      plans.push({ blk, pre, fitBtn, mode: "overflow", hasRight });
    } else {
      plans.push({ blk, pre, code, fitBtn, mode: "diagram", availW });
    }
  }

  // Diagram reset + measure pass (only for diagram blocks, batched)
  const diagrams = plans.filter((p) => p.mode === "diagram");
  for (const p of diagrams) {
    p.pre.style.fontSize = "";
    p.prevMinW = p.code.style.minWidth;
    p.code.style.minWidth = "0";
  }
  for (const p of diagrams) {
    p.basePx = parseFloat(getComputedStyle(p.pre).fontSize) || 12.5;
    p.contentW = p.code.scrollWidth;
  }

  // Phase 2: apply all DOM writes in one pass
  for (const p of plans) {
    if (p.mode === "wrapped") {
      p.pre.style.fontSize = "";
      p.blk.classList.remove("is-fitted");
      p.fitBtn?.classList.remove("active");
    } else if (p.mode === "overflow") {
      p.blk.classList.toggle("has-overflow-right", p.hasRight);
    } else if (p.mode === "diagram") {
      p.code.style.minWidth = p.prevMinW;
      const needsFit = p.contentW > p.availW + 2;
      if (p.fitBtn) {
        p.fitBtn.classList.toggle("is-needed", needsFit || p.blk.dataset.fitManual === "on");
      }
      const wantFit = p.blk.dataset.fitManual === "on"
        || (p.blk.dataset.fitManual !== "off" && needsFit && !p.blk.closest("#md-reader-body"));
      if (wantFit && needsFit) {
        const targetPx = Math.max(8.5, Math.floor(p.basePx * (p.availW / p.contentW) * 2) / 2);
        if (targetPx < p.basePx) {
          p.pre.style.fontSize = `${targetPx}px`;
          p.blk.classList.add("is-fitted");
          p.fitBtn?.classList.add("active");
        } else {
          p.blk.classList.remove("is-fitted");
          p.fitBtn?.classList.remove("active");
        }
      } else {
        p.blk.classList.remove("is-fitted");
        p.fitBtn?.classList.remove("active");
      }
    }
  }

  // Final overflow indicator sync for blocks whose font-size/wrap changed
  for (const p of plans) {
    if (p.mode !== "overflow") _updateCodeOverflow(p.blk);
  }
}

function _measureAndFitCodeBlock(blk) {
  _measureAndFitCodeBlockBatch([blk]);
}

function _flushCodeEnhanceSoon() {
  if (_codeEnhanceRaf) return;
  _codeEnhanceRaf = requestAnimationFrame(() => {
    _codeEnhanceRaf = 0;
    const targets = Array.from(_pendingCodeEnhance);
    _pendingCodeEnhance.clear();
    const blocks = [];
    const seen = new Set();
    for (const target of targets) {
      if (!target) continue;
      if (!target.isConnected) {
        if (_codeBlockRO && target._codeRoBound) {
          _codeBlockRO.unobserve(target);
          target._codeRoBound = false;
        }
        continue;
      }
      if (target.classList && target.classList.contains("code-block")) {
        if (!seen.has(target)) { seen.add(target); blocks.push(target); }
      } else if (target.querySelectorAll) {
        target.querySelectorAll(".code-block").forEach((b) => {
          if (!seen.has(b)) { seen.add(b); blocks.push(b); }
        });
      }
    }
    if (blocks.length) _measureAndFitCodeBlockBatch(blocks);
  });
}

function scheduleEnhanceCodeBlocks(container) {
  if (!container) return;
  _pendingCodeEnhance.add(container);
  _flushCodeEnhanceSoon();
}
function setAssistantMarkdown(a) {
  if (a._mdRaf) { cancelAnimationFrame(a._mdRaf); a._mdRaf = 0; }
  a._mdDirty = false;
  wireCodeCopies(a.bubble);
  const text = a.text || "";
  if (a.finalized || text.length <= 400) {
    a._md = null;
    a.bubble.innerHTML = renderMarkdown(text);
    scheduleEnhanceCodeBlocks(a.bubble);
    return;
  }
  if (!a._md || text.length < a._md.scanned) {
    const stableEl = el("div", "md-stable"), tailEl = el("div", "md-tail");
    a.bubble.replaceChildren(stableEl, tailEl);
    a._md = { stableEl, tailEl, scanned: 0, stable: 0, lineStart: 0, fence: "" };
  }
  const state = a._md;
  const previous = state.stable;
  advanceMarkdown(state, text);
  if (state.stable > previous) {
    state.stableEl.insertAdjacentHTML("beforeend", renderMarkdown(text.slice(previous, state.stable)));
    state.preview = null;
    scheduleEnhanceCodeBlocks(state.stableEl);
  }
  if (!state.fence) {
    state.tailEl.innerHTML = renderMarkdown(text.slice(state.stable));
    scheduleEnhanceCodeBlocks(state.tailEl);
    return;
  }
  // Keep the code element alive while streaming. Syntax highlighting runs
  // once on closing the fence (or on finalization of an incomplete block).
  if (!state.preview) {
    state.tailEl.innerHTML = renderMarkdown(text.slice(state.stable, state.body));
    const code = state.tailEl.lastElementChild?.querySelector("pre code");
    if (!code) {
      state.tailEl.innerHTML = renderMarkdown(text.slice(state.stable));
      return;
    }
    state.preview = code.appendChild(document.createTextNode(""));
    state.rendered = state.body;
  }
  const end = text.endsWith("\r") ? text.length - 1 : text.length;
  state.preview.appendData(text.slice(state.rendered, end).replace(/\r\n/g, "\n"));
  state.rendered = end;
}
function scheduleAssistantMarkdown(a) {
  a._mdDirty = true;
  if (a._mdRaf || a._mdTimer) return;
  // Throttle tail rendering on long streaming replies (>1200 chars)
  // to ~65ms so the main thread stays smooth without 16ms frame jank.
  const len = (a.text || "").length;
  const delay = len > 1200 ? 65 : 0;
  const run = () => {
    a._mdRaf = 0;
    a._mdTimer = 0;
    if (!a._mdDirty) return;
    const follow = atBottom();
    setAssistantMarkdown(a);
    if (follow) scroll();
  };
  if (delay > 0) {
    a._mdTimer = setTimeout(() => {
      a._mdTimer = 0;
      a._mdRaf = requestAnimationFrame(run);
    }, delay);
  } else {
    a._mdRaf = requestAnimationFrame(run);
  }
}
function flushAssistantMarkdown(a) {
  if (!a) return;
  if (a._mdTimer) { clearTimeout(a._mdTimer); a._mdTimer = 0; }
  if (a._mdRaf) { cancelAnimationFrame(a._mdRaf); a._mdRaf = 0; }
  if (a._mdDirty) setAssistantMarkdown(a);
}

// ---------- tool summary ----------
function summarizeToolInput(name, input) {
  if (!input || typeof input !== "object") return "";
  const pick = (...keys) => {
    for (const k of keys) if (input[k] != null && String(input[k]).trim()) return String(input[k]).trim();
    return "";
  };
  let s = "";
  if (name === "bash" || name === "sandbox") s = pick("command", "cmd");
  else if (name === "read_file" || name === "write_file" || name === "edit_file") s = pick("path", "file_path");
  else if (name === "glob" || name === "grep") s = pick("pattern", "query");
  else if (name === "search_docs") s = pick("query");
  else if (name === "web_fetch") s = pick("url");
  else if (name === "task") s = pick("description", "prompt");
  else if (name === "skill") s = pick("name");
  else if (name === "memory") s = [pick("action"), pick("key")].filter(Boolean).join(" ");
  else if (name === "create_tool") s = pick("name");
  else {
    const first = Object.values(input).find((v) => typeof v === "string" && v.trim());
    if (first) s = first.trim();
  }
  s = s.replace(/\s+/g, " ");
  return s.length > 72 ? s.slice(0, 71) + "…" : s;
}

// ---------- messages & collapsible turn trace ----------
function formatUserBubbleHtml(text) {
  const raw = String(text || "");
  if (!raw) return "";
  const fmtMentions = (s) => escHtml(s).replace(
    /(^|[\s(（【\[])(@[A-Za-z0-9_./:-]{2,})/g,
    '$1<span class="u-mention-chip mono">$2</span>'
  );
  const m = /^(\/[a-zA-Z0-9_-]+)([\s\S]*)$/.exec(raw.trimStart());
  if (m && (!m[2] || /^\s/.test(m[2]))) {
    const rest = m[2].replace(/^\s+/, "");
    return `<span class="u-cmd-chip mono"><span class="u-cmd-ic">⚡</span>${escHtml(m[1])}</span>${rest ? fmtMentions(rest) : ""}`;
  }
  return fmtMentions(raw);
}
function renderUserBubbleText(entry, text) {
  const clean = String(text || "");
  entry.text = clean;
  if (!entry.bubble) return;
  if (/^\/[a-zA-Z0-9_-]+(?:\s|$)/.test(clean.trimStart()) || /(?:^|[\s(（【\[])@[A-Za-z0-9_./:-]{2,}/.test(clean)) {
    entry.bubble.innerHTML = formatUserBubbleHtml(clean);
  } else {
    entry.bubble.textContent = clean;
  }
}
function addMessage(role, { ts = null, container = null } = {}) {
  const msg = el("div", `msg ${role}`);
  const avatar = el("div", "avatar", role === "assistant" ? "" : "U");
  if (role === "assistant") setLogo(avatar);
  msg.appendChild(avatar);
  const body = el("div", "body");
  const head = el("div", "msg-head");
  head.appendChild(el("div", "who", role === "assistant" ? assistantName() : (currentLang === "en" ? "You" : "你")));
  const tsSec = ts === null ? Date.now() / 1000 : Number(ts || 0);
  const timeEl = el("span", "msg-time mono");
  if (tsSec > 0) {
    timeEl.textContent = fmtClockTime(tsSec);
    timeEl.title = fmtFullDateTime(tsSec);
  } else {
    timeEl.classList.add("hidden");
  }
  head.appendChild(timeEl);
  const entry = {
    msg, body, head, timeEl, bubble: null, text: "", fallbackNotes: [],
    traceEl: null, traceSteps: null, traceLabel: null, traceMeta: null,
    activeThinkBox: null, activeThinkBody: null, activeThinkText: "", activeThinkStartedAt: 0,
    toolCount: 0, toolNames: [], errCount: 0, thinkCount: 0,
    startedAt: tsSec > 0 ? tsSec * 1000 : Date.now(), finalized: false,
    isPlan: false, planApproved: false, planComments: [], planUi: null,
  };
  if (typeof msgEntryMap !== "undefined") msgEntryMap.set(msg, entry);
  const acts = el("div", "msg-acts");
  const copyLbl = currentLang === "en" ? "Copy" : "复制";
  if (role === "assistant") {
    const copyBtn = el("button", "msg-copy");
    copyBtn.type = "button";
    copyBtn.innerHTML = SVG_COPY + `<span>${copyLbl}</span>`;
    copyBtn.onclick = () => copyText(entry.text || entry.fallbackNotes.join("\n\n"), copyBtn, true);
    acts.appendChild(copyBtn);
    const forkBtn = el("button", "msg-act-btn", currentLang === "en" ? "Fork" : "分叉");
    forkBtn.type = "button";
    forkBtn.title = currentLang === "en" ? "Fork conversation" : "分叉当前会话";
    forkBtn.onclick = () => { if (typeof forkActiveSession === "function") forkActiveSession(); };
    acts.appendChild(forkBtn);
  } else {
    const copyBtn = el("button", "msg-copy");
    copyBtn.type = "button";
    copyBtn.innerHTML = SVG_COPY + `<span>${copyLbl}</span>`;
    copyBtn.onclick = () => copyText(entry.text || (entry.bubble ? (entry.bubble.textContent || "") : ""), copyBtn, true);
    acts.appendChild(copyBtn);
    const editBtn = el("button", "msg-act-btn", currentLang === "en" ? "Edit" : "编辑重发");
    editBtn.type = "button";
    editBtn.title = currentLang === "en" ? "Load into composer to edit & resend" : "填回输入框编辑并重发";
    editBtn.onclick = () => {
      if (getComposedInputText().trim() || attachments.length) {
        showToast(currentLang === "en" ? "Save your current draft first" : "请先处理当前草稿", { level: "warn" });
        return;
      }
      const inp = $("input");
      if (!inp) return;
      const rawTxt = entry.text || (entry.bubble ? entry.bubble.textContent : "");
      if (typeof loadComposerText === "function") loadComposerText((rawTxt || "").trim());
      else { inp.value = (rawTxt || "").trim(); inp.dispatchEvent(new Event("input")); }
      inp.focus();
    };
    acts.appendChild(editBtn);
  }
  head.appendChild(acts);
  body.appendChild(head);
  const bubble = el("div", role === "assistant" ? "bubble md" : "bubble");
  entry.bubble = bubble;
  body.appendChild(bubble);
  msg.appendChild(body);
  if (container) {
    container.appendChild(msg);
  } else {
    appendLiveHistory(msg, ts, "msg_count", role);
    toggleEmpty(); scroll();
  }
  return entry;
}
function ensureAssistant() { return current || (current = addMessage("assistant")); }
function fmtLiveTokens(n) {
  const v = Math.max(0, Math.round(Number(n) || 0));
  if (v < 1000) return String(v);
  if (v < 100_000) return (v / 1000).toFixed(1).replace(/\.0$/, "") + "k";
  if (v < 1_000_000) return Math.round(v / 1000) + "k";
  return (v / 1_000_000).toFixed(1).replace(/\.0$/, "") + "M";
}

function estimateDeltaTokens(text) {
  if (!text) return 0;
  let cjk = 0;
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code >= 0x2e80 && code <= 0x9fff) cjk++;
  }
  return cjk * 0.75 + (text.length - cjk) * 0.25;
}

function _bumpLiveTokens(a, text) {
  if (!a || !text) return;
  a.liveOutTokensFloat = (a.liveOutTokensFloat || 0) + estimateDeltaTokens(text);
  a.lastTokenAt = Date.now();
  _refreshLiveThinkingStats(a);
}

function _liveStatsText(a) {
  if (!a) return "";
  const parts = [];
  const baseTs = a.startedAt || a._thinkStartedAt || 0;
  if (baseTs) parts.push(fmtLiveElapsed(baseTs));
  const estOut = Math.round(a.liveOutTokensFloat || 0);
  const outTok = Math.max(estOut, Number(a.liveOutTokensReal || 0));
  const inTok = Number(a.liveInTokensReal || 0);
  if (outTok > 0) {
    parts.push(`↓ ${fmtLiveTokens(outTok)} tok`);
  } else if (inTok > 0) {
    parts.push(`${fmtLiveTokens(inTok)} tok`);
  }
  // If waiting on upstream with no new tokens for >15s while thinking, show a subtle hint.
  const quietMs = a.lastTokenAt ? (Date.now() - a.lastTokenAt) : (baseTs ? Date.now() - baseTs : 0);
  if (quietMs >= 15000 && a.body && a.body.querySelector(".thinking")) {
    parts.push(currentLang === "en" ? "waiting…" : "等待响应…");
  }
  return parts.join(" · ");
}

let _turnLiveStartedAt = 0;
let _busyElapsedTimer = 0;

function _refreshTurnElapsedBar(a = null) {
  const elNode = typeof $ === "function" ? $("turn-elapsed") : null;
  if (!elNode) return;
  const baseTs = (a && !a.finalized && (a.startedAt || a._thinkStartedAt)) || _turnLiveStartedAt || 0;
  if (!busy || !baseTs) {
    elNode.hidden = true;
    elNode.textContent = "";
    return;
  }
  const txt = fmtLiveElapsed(baseTs);
  elNode.hidden = !txt;
  if (elNode.textContent !== txt) elNode.textContent = txt;
}

function updateMsgDurationBadge(a, { running = true, finalMs = null } = {}) {
  if (!a || !a.head) return;
  let badge = a.head.querySelector(":scope > .msg-dur");
  const baseTs = a.startedAt || a._thinkStartedAt || _turnLiveStartedAt || 0;
  const durMs = finalMs != null ? Math.max(0, Number(finalMs)) : (baseTs ? Math.max(0, Date.now() - baseTs) : 0);
  if (!running && durMs < 100) {
    if (badge) badge.remove();
    return;
  }
  const txt = running ? fmtLiveElapsed(baseTs || Date.now()) : fmtDurationMs(durMs);
  if (!txt) return;
  if (!badge) {
    badge = el("span", "msg-dur mono", txt);
    badge.title = currentLang === "en" ? "Turn elapsed time" : "本轮耗时";
    const costAnchor = a.head.querySelector(":scope > .msg-cost");
    if (costAnchor && costAnchor.parentNode === a.head) a.head.insertBefore(badge, costAnchor);
    else _insertBeforeMsgActs(a.head, badge);
  } else if (badge.textContent !== txt) {
    badge.textContent = txt;
  }
  badge.classList.toggle("is-live", running);
}

function _refreshLiveThinkingStats(a) {
  if (!a) return;
  const stats = _liveStatsText(a);
  const thinkSpan = a.body?.querySelector(".thinking-stats");
  const nextThink = stats ? ` ${stats}` : "";
  if (thinkSpan && thinkSpan.textContent !== nextThink) {
    thinkSpan.textContent = nextThink;
  }
  if (a.traceEl && a.traceEl.classList.contains("running") && a.traceMeta) {
    const nextMeta = stats || fmtLiveElapsed(a.startedAt);
    if (a.traceMeta.textContent !== nextMeta) {
      a.traceMeta.textContent = nextMeta;
    }
  }
  // Plan 1: live elapsed stopwatch beside #turn-phase above composer
  _refreshTurnElapsedBar(a);
  // Plan 2: live elapsed badge on assistant message header
  if (!a.finalized) updateMsgDurationBadge(a, { running: true });
  // Plan 3: live ticking timer on every currently running tool card
  const nowMs = Date.now();
  for (const card of a._openTools?.cards() || []) {
    if (card && card._ttime && card._startedMs > 0) {
      const nextToolTime = fmtDurationMs(Math.max(0, nowMs - card._startedMs), true);
      if (card._ttime.textContent !== nextToolTime) {
        card._ttime.textContent = nextToolTime;
        card._ttime.classList.remove("hidden");
      }
    }
  }
}

function _ensureLiveThinkTicker(a) {
  if (!a || a._thinkTimer) return;
  if (!a._thinkStartedAt) a._thinkStartedAt = Date.now();
  a._thinkTimer = setInterval(() => {
    if (!a || a.finalized || current !== a) {
      clearInterval(a._thinkTimer);
      a._thinkTimer = 0;
      return;
    }
    if (!document.hidden) _refreshLiveThinkingStats(a);
  }, 500);
}

function _stopLiveThinkTicker(a) {
  if (a && a._thinkTimer) {
    clearInterval(a._thinkTimer);
    a._thinkTimer = 0;
  }
}

function clearThinking(a) {
  const t = a.body.querySelector(".thinking");
  if (t) t.remove();
}

function _updateTraceScrollCue(a) {
  if (!a || !a.traceSteps || !a.traceWrap) return;
  const box = a.traceSteps;
  const isRunning = Boolean(a.traceEl && a.traceEl.classList.contains("running") && a.traceEl.open);
  const overflowing = isRunning && (box.scrollHeight > box.clientHeight + 4);
  const scrolledDown = overflowing && box.scrollTop > 8;
  a.traceWrap.classList.toggle("has-top-fade", scrolledDown);
  if (a.traceJumpBtn) {
    const nearBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 20;
    a.traceJumpBtn.classList.toggle("hidden", !overflowing || nearBottom);
  }
}

function _syncTraceAutoScroll(a) {
  if (!a || !a.traceSteps || !a.traceEl) return;
  if (!a.traceEl.classList.contains("running") || !a.traceEl.open) return;
  const scrollToEnd = () => {
    if (!a.traceSteps) return;
    if (!a._traceUserScrolledUp) {
      a._traceProgScrollUntil = Date.now() + 180;
      a.traceSteps.scrollTop = a.traceSteps.scrollHeight;
      a._traceLastScrollTop = a.traceSteps.scrollTop;
    }
    _updateTraceScrollCue(a);
  };
  scrollToEnd();
  if (typeof requestAnimationFrame === "function") {
    if (a._traceScrollRaf && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(a._traceScrollRaf);
    }
    a._traceScrollRaf = requestAnimationFrame(() => {
      a._traceScrollRaf = 0;
      scrollToEnd();
    });
  }
}

function _handleTraceScroll(a) {
  if (!a || !a.traceSteps) return;
  const steps = a.traceSteps;
  const curTop = Number(steps.scrollTop || 0);
  const prevTop = Number(a._traceLastScrollTop || 0);
  const nearBottom = (steps.scrollHeight - curTop - steps.clientHeight) < 24;
  if (nearBottom) {
    a._traceUserScrolledUp = false;
  } else {
    const movedUp = curTop < prevTop - 2;
    const inProgWindow = Date.now() < Number(a._traceProgScrollUntil || 0);
    // Only pause auto-follow when the viewport actually moved upward (user scroll / drag),
    // never when new rows append at the bottom and increase scrollHeight while scrollTop stays put.
    if (movedUp && !inProgWindow) {
      a._traceUserScrolledUp = true;
    }
  }
  a._traceLastScrollTop = curTop;
  _updateTraceScrollCue(a);
}

function ensureTrace(a, { open = true, running = true } = {}) {
  if (a.traceEl) return a.traceEl;
  const d = document.createElement("details");
  d.className = "turn-trace" + (running ? " running" : "");
  d.open = open;
  const sum = document.createElement("summary");
  sum.className = "trace-summary";
  sum.innerHTML = '<svg class="ic trace-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg><span class="trace-dot"></span>';
  const lbl = el("span", "trace-label", running ? "思考与执行中…" : "执行过程");
  const meta = el("span", "trace-meta mono", "");
  sum.appendChild(lbl);
  sum.appendChild(meta);
  const wrap = el("div", "trace-steps-wrap");
  const fadeTop = el("div", "trace-fade-top");
  const steps = el("div", "trace-steps");
  const jumpBtn = el("button", "trace-jump-bottom hidden", currentLang === "en" ? "↓ Latest" : "↓ 最新步骤");
  jumpBtn.type = "button";
  jumpBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    a._traceUserScrolledUp = false;
    a._traceProgScrollUntil = Date.now() + 180;
    steps.scrollTop = steps.scrollHeight;
    a._traceLastScrollTop = steps.scrollTop;
    _updateTraceScrollCue(a);
  });
  steps.addEventListener("wheel", (ev) => {
    if (ev && ev.deltaY < 0 && steps.scrollHeight > steps.clientHeight + 4) {
      a._traceUserScrolledUp = true;
      a._traceProgScrollUntil = 0;
      _updateTraceScrollCue(a);
    }
  }, { passive: true });
  steps.addEventListener("scroll", () => _handleTraceScroll(a), { passive: true });
  wrap.appendChild(fadeTop);
  wrap.appendChild(steps);
  wrap.appendChild(jumpBtn);
  d.appendChild(sum);
  d.appendChild(wrap);
  // Always place the execution trace ABOVE the final answer bubble.
  a.body.insertBefore(d, a.bubble);
  a.traceEl = d;
  sum.addEventListener("click", () => {
    a.traceTouched = true;
    a.keepTrace = !d.open;
  });
  a.traceWrap = wrap;
  a.traceSteps = steps;
  a.traceJumpBtn = jumpBtn;
  a._traceUserScrolledUp = false;
  a.traceLabel = lbl;
  a.traceMeta = meta;
  return d;
}

function summarizeToolCounts(names) {
  if (!names || !names.length) return "";
  const counts = new Map();
  names.forEach((n) => counts.set(n, (counts.get(n) || 0) + 1));
  const pairs = [...counts.entries()].sort((a, b) => b[1] - a[1]);
  const top = pairs.slice(0, 3).map(([k, v]) => (v > 1 ? `${k} ×${v}` : k));
  if (pairs.length > 3) top.push(`+${pairs.length - 3}`);
  return top.join(", ");
}

function updateTraceSummary(a, { done = false, cancelled = false, showDuration = true } = {}) {
  if (!a || !a.traceEl) return;
  a.traceEl.classList.toggle("running", !done);
  a.traceEl.classList.toggle("has-err", a.errCount > 0);
  const toolsSummary = summarizeToolCounts(a.toolNames);
  const parts = [];
  if (!done) {
    if (a.toolCount > 0) {
      const running = a._openTools?.size || 0;
      parts.push((currentLang === "en" ? "Tools finished " : "工具已结束 ") + (a.toolCount - running) + "/" + a.toolCount);
      if (toolsSummary) parts.push(`(${toolsSummary})`);
    } else if (a.thinkCount > 0) {
      parts.push("正在思考…");
    } else {
      parts.push("执行中…");
    }
    if (a.turnPolicy && a.turnPolicy.read_only) {
      const pLbl = a.turnPolicy.label ? ` · ${a.turnPolicy.label}` : "";
      parts.push(`[仅本轮只读${pLbl}]`);
    }
    a.traceLabel.textContent = parts.join(" ");
    a.traceMeta.textContent = _liveStatsText(a) || fmtLiveElapsed(a.startedAt);
    _ensureLiveThinkTicker(a);
    return;
  }
  _stopLiveThinkTicker(a);

  if (a.thinkCount > 0 && a.toolCount > 0) {
    parts.push(`已完成思考 · 调用 ${a.toolCount} 个工具`);
  } else if (a.toolCount > 0) {
    parts.push(`调用 ${a.toolCount} 个工具`);
  } else if (a.thinkCount > 0) {
    parts.push("已完成思考");
  } else {
    parts.push("执行过程");
  }
  if (toolsSummary) parts.push(`(${toolsSummary})`);
  if (a.turnPolicy && a.turnPolicy.read_only) {
    const pLbl = a.turnPolicy.label ? ` · ${a.turnPolicy.label}` : "";
    parts.push(`[仅本轮只读${pLbl}]`);
  }
  if (a.errCount > 0) parts.push(`· ${a.errCount} 失败`);
  if (cancelled) parts.push("· 已中断");
  a.traceLabel.textContent = parts.join(" ");
  if (showDuration && a.startedAt) {
    a.traceMeta.textContent = fmtDurationMs(Math.max(100, Date.now() - a.startedAt));
  } else {
    a.traceMeta.textContent = "";
  }
}

function appendTraceNote(a, text) {
  const clean = (text || "").trim();
  if (!clean) return;
  ensureTrace(a, { open: !a.finalized, running: !a.finalized });
  a.fallbackNotes.push(clean);
  const note = el("div", "trace-note md");
  note.innerHTML = renderMarkdown(clean);
  wireCodeCopies(note);
  a.traceSteps.appendChild(note);
  if (typeof _syncTraceAutoScroll === "function") _syncTraceAutoScroll(a);
}

function appendTraceEvent(a, text, tsSec = 0) {
  const clean = (text || "").trim();
  if (!clean) return;
  ensureTrace(a, { open: !a.finalized, running: !a.finalized });
  const row = el("div", "trace-event");
  row.appendChild(el("span", "te-dot"));
  row.appendChild(el("span", "te-text", clean));
  const tVal = tsSec > 0 ? tsSec : (Date.now() / 1000);
  const timeEl = el("span", "te-time mono", fmtClockTime(tVal));
  timeEl.title = fmtFullDateTime(tVal);
  row.appendChild(timeEl);
  a.traceSteps.appendChild(row);
  if (typeof _syncTraceAutoScroll === "function") _syncTraceAutoScroll(a);
}

function formatThinkingPreview(text) {
  const flat = String(text || "")
    .replace(/^\s*#{1,6}\s+/gm, "")
    .replace(/(\*\*|__|~~|`+)/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!flat) return "";
  return flat.length > 140 ? flat.slice(0, 140) + "…" : flat;
}

function formatThinkingMeta(text, durationMs = 0) {
  const len = String(text || "").trim().length;
  const parts = [];
  if (durationMs >= 200) parts.push(fmtDurationMs(durationMs));
  if (len > 0) parts.push(currentLang === "en" ? `${len} chars` : `${len} 字`);
  return parts.join(" · ");
}

function _clearThinkFlushHandle(a) {
  if (!a) return;
  if (a._thinkRaf) { cancelAnimationFrame(a._thinkRaf); a._thinkRaf = 0; }
  if (a._thinkTimeout) { clearTimeout(a._thinkTimeout); a._thinkTimeout = 0; }
}

function flushTraceThinking(a) {
  if (!a) return;
  _clearThinkFlushHandle(a);
  if (a._thinkPending && a.activeThinkBody) {
    const body = a.activeThinkBody;
    const stickBody = a.activeThinkBox && a.activeThinkBox.open
      && (body.scrollHeight - body.scrollTop - body.clientHeight <= 24);
    body.appendChild(document.createTextNode(a._thinkPending));
    a._thinkPending = "";
    if (a.activeThinkBox) {
      if (a.activeThinkBox._previewEl) {
        a.activeThinkBox._previewEl.textContent = formatThinkingPreview(a.activeThinkText);
      }
      if (a.activeThinkBox._metaEl) {
        a.activeThinkBox._metaEl.textContent = formatThinkingMeta(a.activeThinkText);
      }
    }
    if (stickBody) body.scrollTop = body.scrollHeight;
    if (typeof _syncTraceAutoScroll === "function" && !a._traceUserScrolledUp) _syncTraceAutoScroll(a);
    updateTraceSummary(a, { done: false });
    if (atBottom()) scroll();
  }
}

function finishActiveThinking(a) {
  if (!a) return;
  flushTraceThinking(a);
  const box = a.activeThinkBox;
  if (box) {
    box.classList.remove("is-streaming");
    if (box._titleEl) {
      box._titleEl.textContent = currentLang === "en" ? "Thought process" : "思考过程";
    }
    const durMs = a.activeThinkStartedAt ? Math.max(0, Date.now() - a.activeThinkStartedAt) : 0;
    if (box._previewEl) box._previewEl.textContent = formatThinkingPreview(a.activeThinkText);
    if (box._metaEl) box._metaEl.textContent = formatThinkingMeta(a.activeThinkText, durMs);
  }
  a.activeThinkBox = null;
  a.activeThinkBody = null;
  a.activeThinkText = "";
  a.activeThinkStartedAt = 0;
}

function appendTraceThinking(a, text, { streaming = false } = {}) {
  ensureTrace(a, { open: !a.finalized, running: !a.finalized });
  if (streaming && a.activeThinkBody) {
    a.activeThinkText += text;
    a._thinkPending = (a._thinkPending || "") + text;
    const now = performance.now();
    if (!a._thinkRaf && !a._thinkTimeout) {
      const delay = Math.max(0, 65 - (now - (a._thinkLastFlush || 0)));
      if (delay <= 8) {
        a._thinkRaf = requestAnimationFrame(() => {
          a._thinkRaf = 0;
          a._thinkLastFlush = performance.now();
          flushTraceThinking(a);
        });
      } else {
        a._thinkTimeout = setTimeout(() => {
          a._thinkTimeout = 0;
          a._thinkLastFlush = performance.now();
          flushTraceThinking(a);
        }, delay);
      }
    }
    return;
  }
  const box = document.createElement("details");
  box.className = "trace-think" + (streaming ? " is-streaming" : "");
  box.open = false;
  const head = document.createElement("summary");
  head.className = "trace-think-head";
  head.innerHTML = '<svg class="ic trace-think-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg>'
    + SVG_BRAIN.replace('class="ic"', 'class="ic trace-think-ic"');
  const titleEl = el(
    "span",
    "trace-think-title",
    streaming
      ? (currentLang === "en" ? "Thinking…" : "正在思考…")
      : (currentLang === "en" ? "Thought process" : "思考过程"),
  );
  const previewEl = el("span", "trace-think-preview", formatThinkingPreview(text));
  const metaEl = el("span", "trace-think-meta mono", formatThinkingMeta(text));
  head.appendChild(titleEl);
  head.appendChild(previewEl);
  head.appendChild(metaEl);
  const body = el("div", "trace-think-body", text || "");
  box.appendChild(head);
  box.appendChild(body);
  box._titleEl = titleEl;
  box._previewEl = previewEl;
  box._metaEl = metaEl;
  box.addEventListener("toggle", () => {
    if (box.open) a.keepTrace = true;
  });
  a.traceSteps.appendChild(box);
  a.thinkCount += 1;
  if (typeof _syncTraceAutoScroll === "function") _syncTraceAutoScroll(a);
  if (streaming) {
    a.activeThinkBox = box;
    a.activeThinkBody = body;
    a.activeThinkText = text || "";
    a.activeThinkStartedAt = Date.now();
    a._thinkPending = "";
    a._thinkLastFlush = performance.now();
    updateTraceSummary(a, { done: false });
  }
}

const _RO_EXPLORE_TOOLS = new Set(["read_file", "glob", "grep"]);

function _updateReadOnlyGroupLabel(grp) {
  if (!grp) return;
  const body = grp.querySelector(":scope > .ro-tool-group-body");
  const lbl = grp.querySelector(":scope > summary .ro-grp-lbl");
  if (!body || !lbl) return;
  const cards = [...body.querySelectorAll(":scope > .tool")];
  const counts = new Map();
  cards.forEach((c) => {
    const nm = c._name || c.querySelector(".tname")?.textContent || "tool";
    counts.set(nm, (counts.get(nm) || 0) + 1);
  });
  const detail = [...counts.entries()].map(([k, v]) => `${k}×${v}`).join(" · ");
  lbl.textContent = currentLang === "en"
    ? `Explored ${cards.length} steps (${detail})`
    : `已探查 ${cards.length} 步（${detail}）`;
}

function _compactTrailingReadOnlyTools(a) {
  if (!a || !a.traceSteps) return;
  const isCompletedRoCard = (node) => (
    node && node.classList && node.classList.contains("tool")
    && !node.classList.contains("is-running")
    && !node.classList.contains("open")
    && _RO_EXPLORE_TOOLS.has(node._name || "")
  );
  const children = [...a.traceSteps.children];
  const run = [];
  let idx = children.length - 1;
  while (idx >= 0 && isCompletedRoCard(children[idx])) {
    run.unshift(children[idx]);
    idx -= 1;
  }
  if (!run.length) return;
  const prev = idx >= 0 ? children[idx] : null;
  if (prev && prev.classList && prev.classList.contains("ro-tool-group")) {
    const body = prev.querySelector(":scope > .ro-tool-group-body");
    if (body) {
      run.forEach((c) => body.appendChild(c));
      _updateReadOnlyGroupLabel(prev);
      return;
    }
  }
  if (run.length < 4) return;
  const grp = el("details", "ro-tool-group");
  const sum = el("summary", "ro-tool-group-sum");
  sum.innerHTML = SVG_CHEV_R;
  sum.appendChild(el("span", "ro-grp-lbl", ""));
  const body = el("div", "ro-tool-group-body");
  grp.appendChild(sum);
  grp.appendChild(body);
  a.traceSteps.insertBefore(grp, run[0]);
  run.forEach((c) => body.appendChild(c));
  _updateReadOnlyGroupLabel(grp);
}

function _parseSubagentMeta(output) {
  const txt = String(output || "");
  const idx = txt.lastIndexOf("[subagent metadata]");
  if (idx < 0) return null;
  const line = txt.slice(idx);
  const pick = (re) => {
    const m = line.match(re);
    return m ? m[1] : "";
  };
  return {
    agent_type: pick(/\bagent_type=([a-zA-Z0-9_-]+)/),
    agent_id: pick(/\bagent_id=(sub_[a-zA-Z0-9]+)/),
    turns: Number(pick(/\bturns=(\d+)/) || 0),
    resumed: /\bresumed=True\b/.test(line),
    worktree_path: pick(/\bworktree='([^']+)'/) || pick(/\bworktree="([^"]+)"/),
    timed_out: /\btimed_out=True\b/.test(line),
    max_turns_hit: /\bmax_turns_hit=True\b/.test(line),
  };
}

function _applySubagentHeaderChip(card, meta) {
  if (!card || !meta) return;
  const head = card.querySelector(":scope > .head");
  if (!head) return;
  let chip = head.querySelector(":scope > .tsub-chip");
  const parts = [];
  if (meta.agent_type) parts.push(meta.agent_type);
  if (meta.resumed) parts.push(currentLang === "en" ? "resumed" : "续接");
  if (meta.isolation === "worktree" || meta.worktree_path) parts.push("worktree");
  if (!parts.length) return;
  if (!chip) {
    chip = el("span", "tsub-chip mono");
    const anchor = head.querySelector(":scope > .ttime") || head.querySelector(":scope > .badge");
    if (anchor) head.insertBefore(chip, anchor);
    else head.appendChild(chip);
  }
  chip.textContent = parts.join(" · ");
  if (meta.agent_id) chip.title = `agent_id: ${meta.agent_id}`;
}

function _renderSubagentTrace(card) {
  if (!card || !card._tbody) return;
  const steps = Array.isArray(card._subTrace) ? card._subTrace : [];
  const meta = card._subMeta || {};
  if (!steps.length) return;

  let det = card._tbody.querySelector(":scope > .tsubtrace");
  if (!det) {
    det = el("details", "tsubtrace");
    const sum = el("summary", "tsubtrace-sum");
    sum.innerHTML = SVG_CHEV_R;
    sum.appendChild(el("span", "tsubtrace-lbl", ""));
    det.appendChild(sum);
    det.appendChild(el("div", "tsubtrace-list mono"));
    const outAnchor = card._tbody.querySelector(":scope > .t-sec-head");
    if (outAnchor) card._tbody.insertBefore(det, outAnchor);
    else card._tbody.appendChild(det);
  }

  const totalSteps = Number(meta.total_steps || steps.length);
  const lbl = det.querySelector(".tsubtrace-lbl");
  if (lbl) {
    const base = currentLang === "en"
      ? `SubAgent trace · ${totalSteps} step${totalSteps === 1 ? "" : "s"}`
      : `子代理执行轨迹 · ${totalSteps} 步`;
    const extras = [];
    if (meta.agent_id) extras.push(meta.agent_id);
    if (meta.worktree_path) extras.push("worktree");
    if (meta.timed_out) extras.push(currentLang === "en" ? "timeout" : "超时");
    else if (meta.max_turns_hit) extras.push(currentLang === "en" ? "step cap" : "步数上限");
    lbl.textContent = extras.length ? `${base} · ${extras.join(" · ")}` : base;
  }

  const list = det.querySelector(".tsubtrace-list");
  if (!list) return;
  list.innerHTML = "";
  for (const s of steps) {
    const row = el("div", `tsubtrace-row st-${s.status || "ok"}`);
    row.appendChild(el("span", "tsubtrace-num", `#${s.step || ""}`));
    row.appendChild(el("span", "tsubtrace-tool", String(s.tool || "?")));
    row.appendChild(el("span", "tsubtrace-prev", String(s.preview || "")));
    const durTxt = s.duration_ms != null && Number.isFinite(Number(s.duration_ms))
      ? fmtDurationMs(Number(s.duration_ms))
      : (s.status === "running" ? "…" : "");
    row.appendChild(el("span", "tsubtrace-dur", durTxt));
    const glyph = s.status === "error" ? "✕" : (s.status === "running" ? "…" : "✓");
    row.appendChild(el("span", `tsubtrace-st st-${s.status || "ok"}`, glyph));
    list.appendChild(row);
  }
  if (meta.truncated_steps) {
    const more = el(
      "div",
      "tsubtrace-more",
      currentLang === "en"
        ? `Showing first ${steps.length} of ${totalSteps} steps`
        : `仅展示前 ${steps.length} / ${totalSteps} 步`,
    );
    list.appendChild(more);
  }
}

function updateSubagentCardProgress(a, ev) {
  if (!a || !ev) return;
  const tid = String(ev.tool_use_id || "");
  let card = null;
  if (tid && a.traceSteps) {
    card = a.traceSteps.querySelector(`.tool[data-tool-use-id="${CSS.escape(tid)}"]`);
  }
  if (!card && a._openTools) {
    for (const c of a._openTools.cards()) {
      if (c._name === "task") { card = c; break; }
    }
  }
  if (!card) return;

  card._subMeta = Object.assign(card._subMeta || {}, {
    agent_id: ev.agent_id || card._subMeta?.agent_id || "",
    agent_type: ev.agent_type || card._subMeta?.agent_type || "",
    resumed: Boolean(ev.resumed ?? card._subMeta?.resumed),
    isolation: ev.isolation || card._subMeta?.isolation || "shared",
    total_steps: ev.total_steps != null ? Number(ev.total_steps) : (ev.step != null ? Number(ev.step) : card._subMeta?.total_steps),
    truncated_steps: Boolean(ev.truncated_steps ?? card._subMeta?.truncated_steps),
    worktree_path: ev.worktree_path || card._subMeta?.worktree_path || "",
    timed_out: Boolean(ev.timed_out ?? card._subMeta?.timed_out),
    max_turns_hit: Boolean(ev.max_turns_hit ?? card._subMeta?.max_turns_hit),
  });
  _applySubagentHeaderChip(card, card._subMeta);

  if (ev.final && Array.isArray(ev.steps)) {
    card._subTrace = ev.steps.slice();
    _renderSubagentTrace(card);
    return;
  }

  let bar = card.querySelector(":scope > .tsubprog");
  if (!bar) {
    bar = el("div", "tsubprog mono");
    const tbody = card.querySelector(":scope > .tbody");
    if (tbody) card.insertBefore(bar, tbody);
    else card.appendChild(bar);
  }
  const step = Number(ev.step || 0);
  const maxT = Number(ev.max_turns || 0);
  const roleTag = ev.agent_type ? `[${ev.agent_type}${ev.resumed ? " ↺" : ""}] ` : "";
  const stepTag = maxT > 0 ? `${step}/${maxT}` : `#${step}`;
  const toolPart = ev.tool ? `${ev.tool}${ev.preview ? ` ${ev.preview}` : ""}` : "";
  bar.textContent = `${roleTag}Step ${stepTag}${toolPart ? ` · ${toolPart}` : ""}`;

  if (step > 0 && ev.tool) {
    if (!Array.isArray(card._subTrace)) card._subTrace = [];
    const idx = card._subTrace.findIndex((s) => Number(s.step) === step);
    const entry = {
      step,
      tool: String(ev.tool || "?"),
      preview: String(ev.preview || ""),
      status: String(ev.status || "running"),
      duration_ms: ev.duration_ms != null ? Number(ev.duration_ms) : null,
    };
    if (idx >= 0) card._subTrace[idx] = Object.assign(card._subTrace[idx], entry);
    else if (card._subTrace.length < 40) card._subTrace.push(entry);
    _renderSubagentTrace(card);
  }
}

function appendToolCard(a, { name, input, tool_use_id = "", output = "", is_error = false, status = "running", startedAt = 0, durationMs = null }) {
  ensureTrace(a, { open: !a.finalized, running: !a.finalized });
  const isRunning = status === "running";
  const card = el("div", "tool" + (isRunning ? " is-running" : ""));
  const head = el("button", "head");
  head.type = "button";
  head.innerHTML = SVG_CHEV_R;
  head.appendChild(el("span", "tname", name || "?"));
  const summary = summarizeToolInput(name, input);
  if (summary) head.appendChild(el("span", "tsum", summary));

  const startedMs = startedAt > 0
    ? (startedAt > 1e12 ? startedAt : startedAt * 1000)
    : (isRunning ? Date.now() : 0);
  const ttime = el("span", "ttime mono");
  if (startedMs > 0) {
    ttime.title = fmtFullDateTime(startedMs / 1000);
    if (isRunning) {
      ttime.textContent = fmtDurationMs(Math.max(0, Date.now() - startedMs), true);
    } else if (durationMs != null && Number.isFinite(Number(durationMs))) {
      ttime.textContent = fmtDurationMs(Number(durationMs));
    } else {
      ttime.classList.add("hidden");
    }
  } else {
    ttime.classList.add("hidden");
  }
  head.appendChild(ttime);

  const badgeCls = isRunning ? "run" : (is_error ? "err" : "ok");
  const badgeTxt = toolBadge(isRunning, is_error);
  head.appendChild(el("span", `badge ${badgeCls}`, badgeTxt));
  head.setAttribute("role", "button");
  head.tabIndex = 0;
  head.setAttribute("aria-expanded", String(is_error));
  head.onclick = () => {
    const expanded = card.classList.toggle("open");
    head.setAttribute("aria-expanded", String(expanded));
    if (expanded) a.keepTrace = true;
  };
  head.onkeydown = e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); head.click(); }
  };
  const tbody = el("div", "tbody");
  if (input && typeof input === "object" && Object.keys(input).length > 0) {
    tbody.appendChild(el("div", "t-sec-lbl", currentLang === "en" ? "Input" : "输入"));
    tbody.appendChild(el("div", "args", JSON.stringify(input, null, 2)));
  }
  if (output) {
    const outHead = el("div", "t-sec-head");
    outHead.appendChild(el("div", "t-sec-lbl", currentLang === "en" ? "Output" : "输出"));
    const outCopy = el("button", "t-copy-btn", currentLang === "en" ? "Copy" : "复制");
    outCopy.type = "button";
    outCopy.onclick = (e) => { e.stopPropagation(); copyText(output, outCopy, false); };
    outHead.appendChild(outCopy);
    tbody.appendChild(outHead);
    tbody.appendChild(el("div", "out", output));
  }
  card.appendChild(head);
  card.appendChild(tbody);
  card._name = name;
  if (tool_use_id) card.dataset.toolUseId = tool_use_id;
  card._tbody = tbody;
  card._startedMs = startedMs;
  card._ttime = ttime;
  if (name === "task") {
    const parsedMeta = _parseSubagentMeta(output) || (input && typeof input === "object" ? {
      agent_type: input.agent_type || "",
      resumed: Boolean(input.resume),
      isolation: input.isolation || "shared",
    } : null);
    if (parsedMeta) _applySubagentHeaderChip(card, parsedMeta);
  }
  if (is_error) card.classList.add("open");
  a.traceSteps.appendChild(card);
  a.toolCount += 1;
  a.toolNames.push(name || "?");
  if (isRunning) {
    if (!a._openTools) a._openTools = new OpenTools();
    a._openTools.start({ tool_use_id, name }, card);
  }
  if (is_error) a.errCount += 1;
  if (!isRunning && !is_error && _RO_EXPLORE_TOOLS.has(name || "")) {
    _compactTrailingReadOnlyTools(a);
  }
  if (typeof _syncTraceAutoScroll === "function") _syncTraceAutoScroll(a);
  return card;
}

function _insertBeforeMsgActs(head, node) {
  if (!head || !node) return;
  const anchor = head.querySelector(":scope > .msg-acts") || head.querySelector(":scope > .msg-copy");
  if (anchor && anchor.parentNode === head) head.insertBefore(node, anchor);
  else head.appendChild(node);
}

function appendMsgCostBadge(a, turnCost) {
  const c = Number(turnCost || 0);
  if (!a || c <= 0 || !a.head || a.head.querySelector(".msg-cost")) return;
  const costLabel = c >= 0.01 ? `$${c.toFixed(3)}` : `$${c.toFixed(4)}`;
  const costEl = el("span", "msg-cost", costLabel);
  costEl.title = currentLang === "en" ? "This turn spend" : "本轮花费";
  _insertBeforeMsgActs(a.head, costEl);
}

function finalizeAssistantTurn(a, { cancelled = false, mode = "", turnCost = 0, turnDurationMs = 0 } = {}) {
  if (!a || a.finalized) return;
  a.finalized = true;
  if (a._md) {
    if (a._md.fence) a._md.tailEl.innerHTML = renderMarkdown(a.text.slice(a._md.stable));
    // Unwrap streaming `.md-stable` / `.md-tail` containers so collapsed code blocks
    // and `.md > :first-child` / `:last-child` spacing match reloaded history exactly.
    for (const wrapper of [a._md.stableEl, a._md.tailEl]) {
      if (wrapper && wrapper.parentNode === a.bubble) {
        while (wrapper.firstChild) a.bubble.insertBefore(wrapper.firstChild, wrapper);
        wrapper.remove();
      }
    }
  }
  a._md = null;
  scheduleEnhanceCodeBlocks(a.bubble);
  for (const card of a._openTools?.cards() || []) {
    card.classList.remove("is-running");
    const badge = card.querySelector(".badge");
    badge.className = "badge";
    badge.textContent = currentLang === "en" ? "Stopped" : "已停止";
  }
  a._openTools?.clear();
  _stopLiveThinkTicker(a);
  finishActiveThinking(a);
  clearThinking(a);
  const baseTs = a.startedAt || a._thinkStartedAt || _turnLiveStartedAt || 0;
  const finalMs = turnDurationMs >= 100
    ? turnDurationMs
    : (baseTs ? Math.max(100, Date.now() - baseTs) : 0);
  if (finalMs >= 100) {
    updateMsgDurationBadge(a, { running: false, finalMs });
  }
  _refreshTurnElapsedBar(null);
  const hasFinalText = Boolean((a.text || "").trim());
  a.bubble.classList.toggle("empty-bubble", !hasFinalText);
  if (a.traceEl) {
    updateTraceSummary(a, { done: true, cancelled, showDuration: true });
    a._traceUserScrolledUp = false;
    if (a.traceWrap) a.traceWrap.classList.remove("has-top-fade");
    if (a.traceJumpBtn) a.traceJumpBtn.classList.add("hidden");
    // Collapse thinking & tool calls automatically once the final answer is ready
    // (keep expanded only if cancelled, empty answer, or user explicitly pinned/selected it;
    // intermediate tool errors remain indicated by the red dot + "· N 失败" badge on summary).
    const selected = window.getSelection();
    const reading = selected && !selected.isCollapsed && a.traceEl.contains(selected.anchorNode);
    if (cancelled) a.traceEl.open = true;
    else if (!a.traceTouched && !a.keepTrace && !reading) a.traceEl.open = !hasFinalText;
  }
  if (!cancelled && turnCost > 0) {
    appendMsgCostBadge(a, turnCost);
  }
  const effectiveMode = mode || activeMode;
  if (!cancelled && hasFinalText && effectiveMode === "plan" && typeof attachPlanReview === "function") {
    attachPlanReview(a);
  }
}

globalThis._bucketBuffer = null; // { sid, gen, events: [] } while async loadBucketedHistory awaits /buckets
const _LIVE_STREAM_TYPES = new Set([
  "text_delta", "stream_end", "text_block", "reasoning_delta",
  "tool_start", "tool_result", "subagent_progress", "phase", "turn_done", "turn_cancelled",
  "turn_policy", "mode_changed", "plan_approval_request", "plan_approval_resolved",
  "checkpoint", "external_prompt", "plan", "artifacts", "error",
]);

// ---------- incoming WS frames ----------
function render(ev) {
  if (globalThis._bucketBuffer && globalThis._bucketBuffer.sid === activeSession && _LIVE_STREAM_TYPES.has(ev?.type)) {
    globalThis._bucketBuffer.events.push(ev);
    return;
  }
  switch (ev.type) {
    case "profile": return onProfile(ev);
    case "sandbox_status": return updateSandboxUI(ev);
    case "workspace": return onWorkspace(ev);
    case "cleared":
      setCompactingState(false);
      _lastEventSeq = 0;
      transcript.innerHTML = ""; current = null;
      transcript.classList?.toggle?.("is-bucketed", false);
      if (typeof clearNextStepSuggestions === "function") clearNextStepSuggestions();
      saveDraft();
      if (activeSession && attachments.length) stagedFiles.set(activeSession, attachments);
      if (activeSession && btwAttachments.length) stagedBtwFiles.set(activeSession, btwAttachments);
      btwAttachments = [];
      clearBtwUI();
      renderBtwAttachments();
      activeSession = null;
      if (typeof updateTopSessionTitle === "function") updateTopSessionTitle();
      $("input").value = ""; attachments = [];
      if (typeof updateComposerTokens === "function") updateComposerTokens();
      revokeAllBlobUrls();
      if (typeof activeQuestionCards !== "undefined") activeQuestionCards.clear();
      historyViewMode = "flat";
      resetHistoryDays();
      historySessionMeta = { isManaged: false, multiDay: false, totalMessages: 0 };
      renderHistoryModeBar();
      historyBucketCache.clear();
      historyBucketsGen += 1;
      rememberLastSession(null);
      cockpitViewSession = "__live__";
      setBusy(false);
      if (Array.isArray(ev.running_sessions)) syncRunningSessions(ev.running_sessions);
      if (typeof resetPlanReviewState === "function") resetPlanReviewState();
      sessionArtifacts = [];
      selectedArtifactId = null;
      _loadedArtifactData = null;
      if (typeof renderPlanPane === "function") renderPlanPane(ev.plan || null);
      if (typeof renderQueueTray === "function") renderQueueTray();
      toggleEmpty(); highlight(); renderCockpitToolbar();
      return;
    case "plan": return onPlanFrame(ev);
    case "artifacts": return onArtifactsFrame(ev);
    case "message_rejected":
    case "message_ack": {
      const item = delivery.settle(ev);
      if (ev.reason === "attachment_unavailable") {
        showAppToast(currentLang === "en" ? "Restore the file from Storage or reattach it." : "附件不可用，请在存储管理中恢复或重新添加", "warn");
      }
      if (!item) {
        if (ev.type === "message_rejected" && ev.reason !== "attachment_unavailable") showToast(currentLang === "en" ? "Session changed" : "会话已切换，请重试", { level: "warn" });
        return;
      }
      if (ev.type === "message_ack" && activeSession === item.sessionId && !item.text.startsWith("/")) unsavedChat = false;
      if (ev.type === "message_rejected") {
        item.preview?.remove();
        item.preview = null;
        showToast(currentLang === "en" ? "Message unconfirmed. Kept in its queue." : "消息未确认，已保留在原会话队列", { level: "warn" });
        if (activeSession === item.sessionId && ev.reason !== "busy") setBusy(false);
      } else if (item.draftKey) {
        try {
          if (localStorage.getItem(item.draftKey) === item.draftText) localStorage.removeItem(item.draftKey);
        } catch (_) {}
      }
      renderQueueTray();
      return;
    }
    case "sessions_changed":
      if (ev.active_session_id && !resumingId) {
        if (!activeSession) {
          selectConversation(ev.active_session_id, activeWorkspace);
          rememberLastSession(activeSession);
        } else if (activeSession === ev.active_session_id) {
          rememberLastSession(activeSession);
        }
      }
      if (Array.isArray(ev.running_sessions)) syncRunningSessions(ev.running_sessions);
      return loadSessions();
    case "tools": return renderToolsList(ev.tools);
    case "skills": return renderSkillsList(ev.skills);
    case "plugins":
      if (ev.ui_overrides) applyUiOverrides(ev.ui_overrides);
      return renderPluginsList(ev.plugins);
    case "commands": availableCommands = Array.isArray(ev.commands) ? ev.commands : []; return;
    case "todos": return renderTodos(ev.todos || [], ev.completed_todos, ev.just_completed || 0);
    case "cockpit": return onCockpit(ev);
    case "panels": return syncPluginPanels(ev.panels || []);
    case "managed_sessions": return onManagedSessions(ev);
    case "schedules_changed": {
      if (typeof loadSchedules === "function") loadSchedules();
      return;
    }
    case "plugin_note": return addPluginNote(ev);
    case "external_prompt": return onExternalPrompt(ev);
    case "panel_data": return renderPluginPanelData(ev);
    case "panel_refresh": {
      const pid = String(ev.id || "").trim();
      if (!pid || pluginPanelRefreshDefault(pid)) return;
      if (!document.hidden && isPluginPanelVisible(pid)) {
        requestPluginPanel(pid);
      } else {
        // Sleep while tab is closed/backgrounded; hydrate lazily on next view.
        dirtyPluginPanels.add(pid);
      }
      return;
    }
    case "ui_action": return onUiAction(ev);
    case "export_markdown": return downloadMarkdown(ev.filename || "codelet.md", ev.content || "");
    case "btw_start": return onBtwStart(ev);
    case "btw_delta": return onBtwDelta(ev);
    case "btw_done": return onBtwDone(ev);
    case "btw_error": return onBtwError(ev);
    case "btw_cleared": return clearBtwUI();
    case "turn_policy": {
      const a = ensureAssistant();
      a.turnPolicy = {
        label: String(ev.label || ""),
        read_only: Boolean(ev.read_only),
        source: String(ev.source || ""),
      };
      if (a.turnPolicy.read_only) {
        ensureTrace(a, { open: true, running: true });
        updateTraceSummary(a, { done: false });
      } else if (a.traceEl) {
        updateTraceSummary(a, { done: false });
      }
      return;
    }
    case "thinking": return onThinking(ev.on);
    case "reasoning_delta": {
      setTurnPhase("thinking");
      const a = ensureAssistant(); clearThinking(a);
      _bumpLiveTokens(a, ev.text || "");
      appendTraceThinking(a, ev.text || "", { streaming: true });
      return;
    }
    case "text_delta": {
      setTurnPhase("writing");
      const a = ensureAssistant(); clearThinking(a);
      _ensureLiveThinkTicker(a);
      finishActiveThinking(a);
      _bumpLiveTokens(a, ev.text || "");
      a.text += ev.text;
      if (a.text === ev.text) countUnreadStep();
      a.bubble.classList.remove("empty-bubble");
      scheduleAssistantMarkdown(a);
      return;
    }
    case "stream_end": {
      if (current) { finishActiveThinking(current); flushAssistantMarkdown(current); }
      if (atBottom()) scroll();
      return;
    }
    case "tool_start": {
      clearInterruptedTurnBanner();
      countUnreadStep();
      setTurnPhase("tools");
      const a = ensureAssistant(); clearThinking(a);
      finishActiveThinking(a);
      flushAssistantMarkdown(a);
      // Any text emitted before a tool call is intermediate narration -> move it into the trace above the final answer.
      if (a.text.trim()) {
        appendTraceNote(a, a.text);
        a.text = "";
        a._md = null;
        a.bubble.innerHTML = "";
        a.bubble.classList.add("empty-bubble");
      }
      appendToolCard(a, { name: ev.name, tool_use_id: ev.tool_use_id, input: ev.input || {}, status: "running", startedAt: ev.ts || 0 });
      if (a.traceEl && !a.traceTouched) a.traceEl.open = true;
      updateTraceSummary(a, { done: false });
      if (atBottom()) scroll();
      return;
    }
    case "subagent_progress": {
      const a = ensureAssistant();
      updateSubagentCardProgress(a, ev);
      return;
    }
    case "tool_result": {
      const a = ensureAssistant();
      const card = a._openTools?.finish(ev);
      if (card) {
        card.classList.remove("is-running");
        card.querySelector(":scope > .tsubprog")?.remove();
        if (card._ttime && card._startedMs > 0) {
          const endMs = ev.ts ? (ev.ts > 1e12 ? ev.ts : ev.ts * 1000) : Date.now();
          const durMs = Math.max(0, endMs - card._startedMs);
          card._ttime.textContent = fmtDurationMs(durMs);
          card._ttime.classList.remove("hidden");
        }
        const badge = card.querySelector(".badge");
        badge.className = "badge " + (ev.is_error ? "err" : "ok");
        badge.textContent = toolBadge(false, ev.is_error);
        badge.classList.add("just-done");
        if (ev.output) {
          if (ev.name === "task") {
            const parsedMeta = _parseSubagentMeta(ev.output);
            if (parsedMeta) {
              card._subMeta = Object.assign(card._subMeta || {}, parsedMeta);
              _applySubagentHeaderChip(card, card._subMeta);
            }
            if (Array.isArray(card._subTrace) && card._subTrace.length) {
              _renderSubagentTrace(card);
              if (ev.is_error) {
                const det = card._tbody.querySelector(":scope > .tsubtrace");
                if (det) det.open = true;
              }
            }
          }
          const outHead = el("div", "t-sec-head");
          outHead.appendChild(el("div", "t-sec-lbl", currentLang === "en" ? "Output" : "输出"));
          const outCopy = el("button", "t-copy-btn", currentLang === "en" ? "Copy" : "复制");
          outCopy.type = "button";
          outCopy.onclick = (e) => { e.stopPropagation(); copyText(ev.output, outCopy, false); };
          outHead.appendChild(outCopy);
          card._tbody.appendChild(outHead);
          card._tbody.appendChild(el("div", "out", ev.output));
        }
        if (ev.is_error) {
          card.classList.add("open");
          card.querySelector('[role="button"]')?.setAttribute("aria-expanded", "true");
          if (a.traceEl) a.traceEl.open = true;
          a.errCount += 1;
        } else if (_RO_EXPLORE_TOOLS.has(ev.name || "")) {
          _compactTrailingReadOnlyTools(a);
        }
      }
      updateTraceSummary(a, { done: false });
      if (["write_file", "edit_file", "bash", "task"].includes(ev.name) && activeInspectorTab === "changes" && $("app").classList.contains("insp-open")) {
        scheduleGitChangesRefresh();
      }
      if (atBottom()) scroll();
      return;
    }
    case "compact_start":
      setCompactingState(true, ev);
      setBusy(true);
      setTurnPhase("compacting");
      return;
    case "compact_done":
      onCompactDone(ev);
      return;
    case "notice": {
      const lvl = ev.level || "info";
      const acm = /^auto-continue (\d+)\/(\d+): (\d+) open/.exec(ev.message || "");
      if (acm) ev = { ...ev, message: "↻ " + t("turn.auto_continue_note").replace("{k}", acm[1]).replace("{max}", acm[2]).replace("{n}", acm[3]) };
      if (lvl === "dim" && (busy || (current && !current.finalized))) {
        const a = ensureAssistant();
        appendTraceEvent(a, ev.message || "", ev.ts || 0);
        updateTraceSummary(a, { done: false });
        if (atBottom()) scroll();
        return;
      }
      let node;
      if (shouldRenderNoticeMarkdown(ev)) {
        node = el("div", `note ${lvl} note-md md`);
        node.innerHTML = renderMarkdown(ev.message || "");
        wireCodeCopies(node);
      } else {
        node = el("div", `note ${lvl}`, ev.message);
      }
      appendTransientNote(node);
      toggleEmpty();
      if (atBottom()) scroll();
      return;
    }
    case "permission_request": setTurnPhase("waiting"); return showDiff(ev);
    case "permission_resolved": return onPermissionResolved(ev);
    case "resumed_delta": {
      if (ev.id && resumingId === ev.id) resumingId = "";
      transcript?.classList?.remove("is-switching");
      if (typeof ev.latest_seq === "number") _lastEventSeq = ev.latest_seq;
      if (typeof ev.busy === "boolean") setBusy(ev.busy);
      if (Array.isArray(ev.events)) {
        for (const item of ev.events) render(item);
      }
      return;
    }
    case "bg_permission_request": {
      if (typeof _enqueueBgApproval === "function") _enqueueBgApproval(ev);
      return;
    }
    case "supervisor_denied": {
      if (typeof renderSupervisorDeniedCard === "function") renderSupervisorDeniedCard(ev);
      return;
    }
    case "suggestions": {
      if (ev.session_id && activeSession && ev.session_id !== activeSession) return;
      if (busy) return;
      return renderNextStepSuggestions(ev.items || []);
    }
    case "input_prediction": {
      if (!ev || !ev.text) return;
      if (ev.session_id && activeSession && ev.session_id !== activeSession) return;
      if (busy) return;
      setGhostSuggestion(ev.text, "pred");
      return;
    }
    case "inline_nudges": return renderInlineNudges(ev.items || []);
    case "reflect_proposal": return renderReflectProposal(ev.proposal);
    case "watcher_alert": {
      renderWatcherAlert(ev.alert);
      if (typeof refreshAutonomyInbox === "function") refreshAutonomyInbox({ silent: true });
      return;
    }
    case "checkpoint_created": {
      if (typeof attachInlineCheckpoint === "function") attachInlineCheckpoint(ev.checkpoint || ev);
      return;
    }
    case "mode_changed": {
      const m = String(ev.mode || "").trim().toLowerCase();
      if (m && MODE_ICONS[m]) {
        updateModeUI(m);
        if (m !== "plan" && current && current.body) {
          current.body.querySelectorAll(':scope > .pa-card.is-resolved[data-inferred="1"]').forEach((c) => {
            const b = c.querySelector(":scope > .pa-head > .pa-badge");
            const ver = c.dataset.version || "1";
            if (b) {
              b.className = "pa-badge is-approved";
              b.textContent = currentLang === "en"
                ? `✓ Plan v${ver} approved · ${m.toUpperCase()}`
                : `✓ 方案 v${ver} 已批准 · 切至 ${m.toUpperCase()} 执行`;
            }
            delete c.dataset.inferred;
          });
        }
        const chip = $("mode-chip");
        if (chip) {
          chip.classList.remove("is-pulsing");
          void chip.offsetWidth;
          chip.classList.add("is-pulsing");
          setTimeout(() => chip.classList.remove("is-pulsing"), 700);
        }
      }
      return;
    }
    case "user_question": setTurnPhase("waiting"); return showUserQuestion(ev);
    case "user_question_resolved": if (busy) setTurnPhase("tools"); return onUserQuestionResolved(ev);
    case "question_expired": return onQuestionExpired(ev);
    case "plan_approval_request": setTurnPhase("waiting"); return showPlanApprovalCard(ev);
    case "plan_approval_resolved": if (busy) setTurnPhase("tools"); return onPlanApprovalResolved(ev);
    case "plan_approval_expired": return onPlanApprovalExpired(ev);
    case "pong": return;
    case "telemetry": return onTelemetry(ev);
    case "turn_cancelled":
    case "turn_done": {
      const outcome = turnOutcome(ev);
      const lastAssistantText = String(current?.text || "");
      if (current) {
        flushAssistantMarkdown(current);
        finalizeAssistantTurn(current, outcome);
      }
      current = null; if (isCompacting) setCompactingState(false); setBusy(false);
      if (ev.type === "turn_done" && !outcome.cancelled && !outcome.failed) {
        const replySug = extractReplySuggestion(lastAssistantText);
        if (replySug) setGhostSuggestion(replySug, "reply");
      }
      if (outcome.banner === "cost") {
        appendCostLimitBanner(outcome.turnCost, Number(ev.cost_limit_usd || 0));
      } else if (outcome.banner === "limit") {
        appendMaxTurnsBanner(ev.max_turns || 60);
      } else if (outcome.banner === "pause") {
        appendPauseBanner(ev);
      }
      Activity.showSummary(ev.report);
      if (atBottom()) scroll();
      if (ev.type === "turn_done") Activity.afterTurn(outcome.advance);
      return;
    }
    case "phase":
      setTurnPhase(ev.name);
      return;
    case "resume_finished": {
      const wasTarget = resumingId === ev.target;
      if (wasTarget) resumingId = "";
      // If resume failed (e.g. unsaved or deleted session), the backend stayed on `ev.session_id`.
      // Re-sync `activeSession` so subsequent WS prompts and `/api/*` calls never deadlock on 409.
      if (ev.session_id && ev.session_id !== activeSession) {
        selectConversation(ev.session_id, activeWorkspace);
        if (ev.target && ev.target !== ev.session_id) unsavedChat = true;
        renderQueueTray();
        highlight();
        renderCockpitToolbar();
      }
      return;
    }
    case "resumed": return onResumed(ev);
    case "error": {
      resumingId = "";
      transcript?.classList?.remove("is-switching");
      if (current) { flushAssistantMarkdown(current); finalizeAssistantTurn(current, { cancelled: true }); }
      if (isCompacting) setCompactingState(false);
      Activity.failure(ev);
      current = null; setBusy(false); toggleEmpty(); scroll();
      return;
    }
  }
}

function appendPauseBanner(ev) {
  const reason = ev.stop_reason;
  const tmpl = t("turn.pause." + reason);
  if (!tmpl || tmpl === "turn.pause." + reason) return;
  const card = el("div", "max-turns-banner pause-banner");
  const text = tmpl.replace("{n}", String(ev.open_todos || 0)).replace("{k}", String(ev.auto_continues || 0));
  card.appendChild(el("div", "mt-msg", "⏸ " + text));
  const acts = el("div", "mt-acts");
  const mkBtn = (label, cls, onClick) => {
    const b = el("button", "plan-btn " + cls, label);
    b.type = "button";
    b.onclick = () => {
      if (busy) return;
      if (onClick() === false) return;
      card.classList.add("resumed");
      acts.querySelectorAll("button").forEach((x) => { x.disabled = true; });
    };
    return b;
  };
  if (reason === "auto_continue_limit" || reason === "auto_continue_off") {
    acts.appendChild(mkBtn(t("turn.open_settings"), "ghost", () => { openSettingsModal("general"); return false; }));
  }
  if (reason === "manual_mode") {
    acts.appendChild(mkBtn(t("turn.switch_auto_btn"), "ghost", () => dispatchPlanPrompt(t("turn.continue_prompt"), { switchMode: "auto" })));
  }
  acts.appendChild(mkBtn(t("turn.continue_btn"), "primary", () => dispatchPlanPrompt(t("turn.continue_prompt"))));
  card.appendChild(acts);
  appendLiveHistory(card);
  toggleEmpty();
}

function appendMaxTurnsBanner(limit) {
  const card = el("div", "max-turns-banner");
  const msg = el("div", "mt-msg", t("turn.max_turns_msg").replace("{n}", String(limit)));
  const acts = el("div", "mt-acts");
  const contBtn = el("button", "plan-btn primary", t("turn.continue_btn"));
  contBtn.type = "button";
  contBtn.onclick = () => {
    if (busy) return;
    contBtn.disabled = true;
    contBtn.textContent = t("turn.resumed");
    card.classList.add("resumed");
    dispatchPlanPrompt(t("turn.continue_prompt"));
  };
  const cfgBtn = el("button", "plan-btn ghost", t("turn.open_settings"));
  cfgBtn.type = "button";
  cfgBtn.onclick = () => openSettingsModal("general");
  acts.appendChild(cfgBtn);
  acts.appendChild(contBtn);
  card.appendChild(msg);
  card.appendChild(acts);
  appendLiveHistory(card);
  toggleEmpty();
}

function appendCostLimitBanner(turnCost, limitUsd) {
  const card = el("div", "max-turns-banner");
  const msgText = t("turn.cost_limit_msg")
    .replace("${cost}", `$${Number(turnCost || 0).toFixed(3)}`)
    .replace("${limit}", `$${Number(limitUsd || 0).toFixed(2)}`);
  const msg = el("div", "mt-msg", "💰 " + msgText);
  const acts = el("div", "mt-acts");
  const contBtn = el("button", "plan-btn primary", t("turn.continue_btn"));
  contBtn.type = "button";
  contBtn.onclick = () => {
    if (busy) return;
    contBtn.disabled = true;
    contBtn.textContent = t("turn.resumed");
    card.classList.add("resumed");
    dispatchPlanPrompt(t("turn.continue_prompt"));
  };
  const cfgBtn = el("button", "plan-btn ghost", t("turn.open_settings"));
  cfgBtn.type = "button";
  cfgBtn.onclick = () => openSettingsModal("general");
  acts.appendChild(cfgBtn);
  acts.appendChild(contBtn);
  card.appendChild(msg);
  card.appendChild(acts);
  appendLiveHistory(card);
  toggleEmpty();
}

function onThinking(on) {
  if (on) setTurnPhase("pending");
  const a = ensureAssistant();
  if (on) {
    if (!a.startedAt) a.startedAt = Date.now();
    let row = a.body.querySelector(".thinking");
    if (!row) {
      row = el("div", "thinking");
      row.appendChild(el("span", "thinking-lbl", "thinking"));
      row.appendChild(el("span", "thinking-stats mono", ""));
      a.body.appendChild(row);
    }
    _ensureLiveThinkTicker(a);
    _refreshLiveThinkingStats(a);
  } else {
    clearThinking(a);
  }
}
function onTelemetry(ev) {
  const t = ev.turn || {}, s = ev.session || {};
  if (current && !current.finalized) {
    if (Number(t.output_tokens || 0) > 0) {
      current.liveOutTokensReal = Math.max(Number(current.liveOutTokensReal || 0), Number(t.output_tokens || 0));
      current.liveOutTokensFloat = Math.max(current.liveOutTokensFloat || 0, current.liveOutTokensReal);
      current.lastTokenAt = Date.now();
    }
    if (Number(t.input_tokens || 0) > 0) {
      current.liveInTokensReal = Number(t.input_tokens || 0);
    }
    _refreshLiveThinkingStats(current);
  }
  const costText = fmtCostWithBasis(s.cost_usd, s.cost_basis);
  // Compact K/M numbers in the expandable context & usage popover (exact comma-formatted value on hover)
  const setTpNum = (id, val) => {
    const node = $(id);
    if (!node) return;
    node.textContent = fmtCompact(val);
    node.title = fmt(val);
  };
  setTpNum("tp-turn-in", t.input_tokens);
  setTpNum("tp-turn-out", t.output_tokens);
  setTpNum("tp-sess-in", s.input_tokens);
  setTpNum("tp-sess-out", s.output_tokens);
  if ($("tp-cost")) {
    $("tp-cost").textContent = costText;
    $("tp-cost").title = costBasisLabel(s.cost_basis, true);
  }
}
function onUiAction(ev) {
  if (ev.open_drawer) openInspector(ev.open_drawer);
  if (ev.open_modal === "model") openModelModal();
}
const desktopApi = () => (typeof window !== "undefined" && window.codeletDesktop) || null;

// ---------- plugin UI overrides: apply branding / theme tokens / css ----------
// Payload (`ui_overrides` field of the server `plugins` frame, merged from active plugins in mount order):
//   { branding: {app_name, logo_text, ...}, theme: {light: {--tok: v}, dark: {...}}, css: [{plugin, css}] }
function setLogo(node) {
  if (!node) return;
  node.textContent = "";
  if (brand.logo_url) {
    const im = document.createElement("img");
    im.src = brand.logo_url; im.alt = ""; im.className = "brand-logo-img";
    node.appendChild(im);
  } else {
    node.textContent = brand.logo_text || "◆";
  }
}
function windowTitle() {
  if (brand.window_title) return brand.window_title;
  const name = brand.app_name || "codelet";
  return lastWorkspaceName ? `${name} — ${lastWorkspaceName}` : name;
}
function applyBrandCopy() {
  if (brand.tagline) document.querySelectorAll(".empty-sub").forEach((n) => { n.textContent = brand.tagline; });
  if (brand.composer_placeholder && $("input")) $("input").placeholder = brand.composer_placeholder;
}
function themeCss(theme) {
  const decl = (obj) => Object.entries(obj || {}).map(([k, v]) => `${k}: ${v};`).join(" ");
  const light = decl(theme && theme.light);
  const dark = decl(theme && theme.dark);
  let css = "";
  if (light) css += `:root { ${light} }\n`;
  if (dark) {
    css += `:root[data-theme="dark"] { ${dark} }\n`;
    css += `@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { ${dark} } }\n`;
  }
  return css;
}
let lastUiOverridesJson = "";
function applyUiOverrides(ev, { persist = true } = {}) {
  const data = ev || {};
  const json = JSON.stringify({ b: data.branding || {}, t: data.theme || {}, c: data.css || [] });
  if (json === lastUiOverridesJson) return;
  lastUiOverridesJson = json;
  brand ={ ...BRAND_DEFAULTS, ...(data.branding || {}) };
  if (!brand.app_name) brand.app_name = "codelet";

  // Brand surfaces.
  const brandEl = document.querySelector(".brand");
  if (brandEl) {
    brandEl.textContent = "";
    const lg = el("span", "logo");
    setLogo(lg);
    brandEl.appendChild(lg);
    brandEl.appendChild(document.createTextNode(" " + brand.app_name));
  }
  document.querySelectorAll(".empty-logo, .st-about-logo, .dt-logo").forEach((n) => setLogo(n));
  document.querySelectorAll(".empty-title, .st-about-name, #dt-app-name").forEach((n) => { n.textContent = brand.app_name; });
  document.querySelectorAll(".msg.assistant .avatar").forEach((n) => setLogo(n));
  document.querySelectorAll(".msg.assistant .who").forEach((n) => { n.textContent = assistantName(); });
  document.title = windowTitle();
  applyLanguage(currentLang); // re-renders i18n copy through brandText() + applyBrandCopy()

  // Theme tokens.
  let themeEl = document.getElementById("plugin-theme");
  const tcss = themeCss(data.theme || {});
  if (tcss) {
    if (!themeEl) { themeEl = document.createElement("style"); themeEl.id = "plugin-theme"; document.head.appendChild(themeEl); }
    themeEl.textContent = tcss;
  } else if (themeEl) {
    themeEl.remove();
  }

  // Plugin stylesheets (appended after the theme so they can use the tokens).
  document.querySelectorAll("style[data-plugin-css]").forEach((n) => n.remove());
  (Array.isArray(data.css) ? data.css : []).forEach((item) => {
    if (!item || typeof item.css !== "string") return;
    const st = document.createElement("style");
    st.dataset.pluginCss = String(item.plugin || "plugin");
    st.textContent = item.css;
    document.head.appendChild(st);
  });

  const api = desktopApi();
  if (api) {
    if (typeof api.setTitle === "function") api.setTitle(windowTitle());
    if (typeof api.setBranding === "function") api.setBranding({ app_name: brand.app_name });
  }
  if (persist) {
    try {
      const noBrand = !data.branding || !Object.keys(data.branding).length;
      const noStyle = !tcss && !(Array.isArray(data.css) && data.css.length);
      if (noBrand && noStyle) localStorage.removeItem("codelet_ui_overrides");
      else localStorage.setItem("codelet_ui_overrides", JSON.stringify({ branding: data.branding || {}, theme: data.theme || {}, css: data.css || [] }));
    } catch (_) {}
  }
}
function onExternalPrompt(ev) {
  // A plugin started this turn (ctx.submit_prompt) — show it like a user message.
  const b = addMessage("user", { ts: ev.ts || null });
  const who = b.head && b.head.querySelector(".who");
  if (who) who.textContent = ev.source ? `⚙ ${ev.source}` : "⚙ plugin";
  b.msg.classList.add("auto-prompt");
  renderUserBubbleText(b, ev.text || "");
  current = null;
  setBusy(true);
  scroll(true);
}
function pushNotice(message, level = "info") {
  appendTransientNote(el("div", `note ${level}`, message));
  toggleEmpty();
  if (atBottom()) scroll();
}
let isCompacting = false;
let compactStartedAt = 0;
let compactTimer = null;
let compactStatusEl = null;

function setCompactingState(active, info = null) {
  isCompacting = Boolean(active);
  if (compactTimer) {
    clearInterval(compactTimer);
    compactTimer = null;
  }
  if (compactStatusEl) {
    compactStatusEl.remove();
    compactStatusEl = null;
  }
  const btn = $("ckCompactBtn");
  if (btn) {
    btn.disabled = isCompacting;
    btn.classList.toggle("is-busy", isCompacting);
    btn.textContent = isCompacting
      ? (currentLang === "en" ? "Compacting…" : "压缩中…")
      : "Compact";
  }
  document.querySelectorAll('.ck-pill[data-qcmd="/compact"]').forEach((p) => {
    p.disabled = isCompacting;
    p.classList.toggle("is-busy", isCompacting);
  });
  const ctxPill = $("ctx-pill");
  if (ctxPill) {
    ctxPill.classList.toggle("is-compacting", isCompacting);
    if (isCompacting) ctxPill.classList.add("show-pct");
  }
  const tpCompact = $("tp-compact-btn");
  if (tpCompact) {
    tpCompact.disabled = isCompacting || busy || !activeSession;
    tpCompact.textContent = isCompacting
      ? (currentLang === "en" ? "Compacting…" : "正在压缩上下文…")
      : t("tp.compact");
  }

  if (!isCompacting) return;

  compactStartedAt = Date.now();
  const card = el("div", "note compacting");
  card.id = "compact-status-banner";
  const left = el("div", "compact-left");
  left.appendChild(el("span", "compact-spin"));
  const label = currentLang === "en" ? "Compacting context…" : "正在压缩上下文…";
  left.appendChild(el("span", "compact-lbl", label));
  const tok = Number(info?.before_tokens || 0);
  const msgs = Number(info?.before_messages || 0);
  if (tok > 0 || msgs > 0) {
    const meta = currentLang === "en"
      ? `${fmtCompact(tok)} tok · ${msgs} msgs`
      : `${fmtCompact(tok)} tok · ${msgs} 条消息`;
    left.appendChild(el("span", "compact-meta mono", meta));
  }
  const focus = String(info?.focus || "").trim();
  if (focus) left.appendChild(el("span", "compact-focus", focus));
  const elapsed = el("span", "compact-elapsed mono", "0s");
  card.appendChild(left);
  card.appendChild(elapsed);
  compactStatusEl = card;
  appendTransientNote(card);
  toggleEmpty();
  scroll(true);

  compactTimer = setInterval(() => {
    if (!compactStatusEl || !compactStatusEl.isConnected) {
      clearInterval(compactTimer);
      compactTimer = null;
      return;
    }
    const secs = Math.max(0, Math.floor((Date.now() - compactStartedAt) / 1000));
    elapsed.textContent = `${secs}s`;
  }, 1000);
}

function clearInterruptedTurnBanner() {
  document.querySelectorAll(".interrupted-banner").forEach((n) => n.remove());
}

function renderInterruptedTurnBanner(info) {
  clearInterruptedTurnBanner();
  if (!info || typeof info !== "object") return;
  const step = Number(info.step || 0);
  const edited = Array.isArray(info.edited_files) ? info.edited_files.filter(Boolean) : [];
  const rawWhen = String(info.updated_at || info.started_at || "");
  let whenStr = "";
  if (rawWhen) {
    const parsed = Date.parse(rawWhen);
    if (Number.isFinite(parsed)) whenStr = fmtFullDateTime(parsed / 1000);
  }
  const metaParts = [];
  if (step > 0) metaParts.push(currentLang === "en" ? `saved through step ${step}` : `已保留至第 ${step} 步`);
  if (edited.length > 0) metaParts.push(currentLang === "en" ? `${edited.length} file(s) edited` : `修改 ${edited.length} 个文件`);
  if (whenStr) metaParts.push(whenStr);

  const card = el("div", "note interrupted-banner");
  const head = el("div", "interrupted-head");
  const titleWrap = el("div", "interrupted-title");
  titleWrap.appendChild(el("span", "interrupted-ic", "⚠"));
  const headline = currentLang === "en"
    ? "Previous run interrupted unexpectedly"
    : "检测到上次运行异常中断";
  titleWrap.appendChild(el("span", "interrupted-txt", metaParts.length ? `${headline}（${metaParts.join(" · ")}）` : headline));
  head.appendChild(titleWrap);

  const acts = el("div", "interrupted-acts");
  const btnResume = el("button", "btn pri sm", currentLang === "en" ? "Resume Run" : "一键继续");
  btnResume.type = "button";
  btnResume.onclick = () => {
    clearInterruptedTurnBanner();
    const continuePrompt = currentLang === "en"
      ? (step > 0
        ? `The previous run was interrupted unexpectedly around step ${step}. Review the restored conversation context and workspace files, then continue completing the remaining work.`
        : "The previous run was interrupted unexpectedly. Review the restored conversation context and workspace files, then continue completing the remaining work.")
      : (step > 0
        ? `上次运行在第 ${step} 步附近异常中断。请基于已恢复的上下文和当前工作区文件状态，继续完成剩余任务。`
        : "上次运行异常中断。请基于已恢复的上下文和当前工作区文件状态，继续完成剩余任务。");
    triggerProactivePrompt(continuePrompt, "", false);
  };
  const btnDismiss = el("button", "btn sm", currentLang === "en" ? "Dismiss" : "忽略");
  btnDismiss.type = "button";
  btnDismiss.onclick = () => {
    clearInterruptedTurnBanner();
    send({ type: "dismiss_interrupted", session_id: activeSession || "" });
  };
  acts.appendChild(btnResume);
  acts.appendChild(btnDismiss);
  head.appendChild(acts);
  card.appendChild(head);

  const origPrompt = String(info.prompt || "").trim();
  if (origPrompt) {
    const preview = origPrompt.length > 140 ? `${origPrompt.slice(0, 140)}…` : origPrompt;
    card.appendChild(el("div", "interrupted-prompt", (currentLang === "en" ? "Task: " : "原任务：") + preview));
  }
  appendTransientNote(card);
}

function renderCompactionBanner(info) {
  if (!info || typeof info !== "object") return;
  const bt = Number(info.before_tokens || 0);
  const at = Number(info.after_tokens || 0);
  const bm = Number(info.before_messages || 0);
  const am = Number(info.after_messages || 0);
  const ts = Number(info.ts || 0);
  const when = ts ? (currentLang === "en" ? ` (${fmtFullDateTime(ts)})` : `（${fmtFullDateTime(ts)}）`) : "";
  let text = "";
  if (bt > 0 && bm > 0) {
    text = currentLang === "en"
      ? `Compacted context${when}: ${bt.toLocaleString()} → ${at.toLocaleString()} tok (${bm} → ${am} msgs)`
      : `上下文已压缩${when}：${bt.toLocaleString()} → ${at.toLocaleString()} tok（${bm} → ${am} 条消息）`;
  } else {
    text = currentLang === "en"
      ? `Context compacted${when}: now ~${at.toLocaleString()} tok (${am} msgs)`
      : `上下文已压缩${when}：当前约 ${at.toLocaleString()} tok（${am} 条消息）`;
  }
  const summary = String(info.summary || "").trim();
  if (summary) {
    const det = document.createElement("details");
    det.className = "note compact-done compact-summary-card";
    const sum = document.createElement("summary");
    sum.className = "compact-sum-head";
    const left = el("span", "compact-sum-left");
    left.appendChild(el("span", "compact-ok-ic", "✓"));
    left.appendChild(el("span", "", text));
    sum.appendChild(left);
    sum.appendChild(el("span", "compact-sum-toggle", currentLang === "en" ? "View summary" : "查看摘要"));
    det.appendChild(sum);
    const body = el("div", "compaction-body md");
    body.innerHTML = renderMarkdown(summary);
    det.appendChild(body);
    appendTransientNote(det);
  } else {
    const card = el("div", "note compact-done");
    card.appendChild(el("span", "compact-ok-ic", "✓"));
    card.appendChild(el("span", "", text));
    appendTransientNote(card);
  }
}

async function onCompactDone(ev) {
  setCompactingState(false);
  if (ev.cancelled) {
    const msg = currentLang === "en" ? "Compaction cancelled." : "已取消上下文压缩。";
    appendTransientNote(el("div", "note dim", msg));
    toggleEmpty();
    if (atBottom()) scroll();
    return;
  }
  if (ev.error) {
    appendTransientNote(el("div", "note error", ev.error));
    toggleEmpty();
    scroll();
    return;
  }
  if (ev.compacted) {
    historyBucketCache.clear();
    const sid = activeSession;
    const isBucketed = (historyViewMode === "day" || historyViewMode === "week") && sid;
    if (isBucketed && (!ev.session_id || ev.session_id === sid)) {
      await loadBucketedHistory(sid, historyViewMode);
      if (activeSession !== sid) return;
    }
    renderCompactionBanner(ev);
    toggleEmpty();
    scroll(true);
    return;
  }
  const msg = currentLang === "en"
    ? (ev.message || "Nothing to compact yet (conversation is short).")
    : "对话较短，暂无需压缩。";
  appendTransientNote(el("div", "note dim", msg));
  toggleEmpty();
  if (atBottom()) scroll();
}
async function downloadMarkdown(filename, content) {
  const api = desktopApi();
  if (api && typeof api.saveMarkdown === "function") {
    try {
      const res = await api.saveMarkdown(filename, content);
      if (res && res.ok && res.path) {
        const msg = currentLang === "en" ? `Exported to ${res.path}` : `已导出到 ${res.path}`;
        const onClick = typeof api.revealPath === "function" ? () => api.revealPath(res.path) : null;
        showToast(msg, { level: "ok", duration: 5000, onClick });
      } else if (res && !res.canceled && res.error) {
        const errMsg = currentLang === "en" ? `Export failed: ${res.error}` : `导出失败: ${res.error}`;
        showToast(errMsg, { level: "err", duration: 7000 });
      }
      return;
    } catch (_) {}
  }
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = filename;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}

// ---------- inspector drawer (Plan 2A: Minimalist Title Switcher + auto-wake) ----------
const BUILTIN_INSPECTOR_TABS = [
  {
    id: "changes", group: "workspace", label: "Changes", labelZh: "代码改动",
    svg: '<svg viewBox="0 0 24 24"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><line x1="6" y1="9" x2="6" y2="21"/></svg>',
  },
  {
    id: "plan", group: "workspace", label: "Artifacts", labelZh: "产物",
    svg: '<svg viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="9" y1="13" x2="15" y2="13"/><line x1="9" y1="17" x2="13" y2="17"/></svg>',
  },
  {
    id: "btw", group: "workspace", label: "Side /btw", labelZh: "旁枝提问",
    svg: '<svg viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  },
  {
    id: "cockpit", group: "system", label: "Cockpit", labelZh: "监控仪表盘",
    svg: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 12l4-3"/><circle cx="12" cy="12" r="1.5"/></svg>',
  },
  {
    id: "schedules", group: "system", label: "Automations", labelZh: "自动化",
    svg: '<svg viewBox="0 0 24 24"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.5 1.5"/><path d="M5 3 2 6"/><path d="m22 6-3-3"/></svg>',
  },
];
const _PLUGIN_PANEL_SVG = '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>';
const _inspectorBadges = { changes: 0, schedules: 0, planStatus: "", artifacts: 0 };
let activeMainView = "chat"; // "chat" | "automations" | "plugin:<id>"
let _mountedPluginPaneId = null;
const _sandboxedAppFrames = new Map(); // HTMLIFrameElement -> { panelId }
const _loadedAppPanels = new Set();
let _msSchedCache = { jobs: [], pluginJobs: [] };
let _msSelectedSchedId = null; // job.id or "__new__"
let _msFreqPreset = "weekdays";
let openInspectorTabs = ["changes", "plan", "btw", "cockpit", "schedules"];
let autoOpenInspectorEnabled = (() => {
  try { return localStorage.getItem("codelet_insp_auto_open") !== "0"; } catch (_) { return true; }
})();
const dismissedTabsThisTurn = new Set();
const dirtyPluginPanels = new Set();
let pluginPanelsMeta = [];
let _pendingCockpitEvent = null;

function _saveInspectorTabPrefs() {
  try {
    localStorage.setItem("codelet_insp_auto_open", autoOpenInspectorEnabled ? "1" : "0");
  } catch (_) {}
}

function isInspectorOpen() {
  return Boolean($("app")?.classList.contains("insp-open"));
}

function isInspectorTabVisible(tab) {
  return isInspectorOpen() && activeInspectorTab === tab;
}

function _inspectorTabMeta(tab) {
  const builtin = BUILTIN_INSPECTOR_TABS.find((t) => t.id === tab);
  if (builtin) {
    return {
      id: builtin.id,
      label: currentLang === "en" ? builtin.label : (builtin.labelZh || builtin.label),
      svg: builtin.svg,
    };
  }
  if (tab && tab.startsWith("plugin:")) {
    const pid = tab.slice(7);
    const p = pluginPanelsMeta.find((x) => x.id === pid);
    return {
      id: tab,
      label: p ? (p.title || p.id) : pid,
      svg: _PLUGIN_PANEL_SVG,
    };
  }
  return _inspectorTabMeta("changes");
}

function _inspectorBadgeText(tab) {
  if (tab === "changes" && _inspectorBadges.changes > 0) return String(_inspectorBadges.changes);
  if (tab === "schedules" && _inspectorBadges.schedules > 0) return String(_inspectorBadges.schedules);
  if (tab === "plan") {
    if (_inspectorBadges.planStatus === "draft") return currentLang === "en" ? "Draft" : "草稿";
    if (_inspectorBadges.artifacts > 0) return String(_inspectorBadges.artifacts);
    return "";
  }
  return "";
}

function setInspectorBadge(key, val) {
  if (!(key in _inspectorBadges)) return;
  _inspectorBadges[key] = val;
  syncInspectorTabsDOM();
}

function syncInspectorTabsDOM() {
  const meta = _inspectorTabMeta(activeInspectorTab);
  const icEl = $("insp-sw-ic");
  const lblEl = $("insp-sw-lbl");
  const badgeEl = $("insp-sw-badge");
  if (icEl) icEl.innerHTML = meta.svg;
  if (lblEl) lblEl.textContent = meta.label;
  if (badgeEl) {
    const bTxt = _inspectorBadgeText(activeInspectorTab);
    badgeEl.textContent = bTxt;
    badgeEl.classList.toggle("hidden", !bTxt);
  }
  const menu = $("insp-switcher-menu");
  if (menu && !menu.classList.contains("hidden")) renderInspectorSwitcherMenu();
}

function updateInspectorTabsOverflow() {}

function ensureInspectorTabOpen(tab) {
  if (!tab) return false;
  if (!openInspectorTabs.includes(tab)) openInspectorTabs.push(tab);
  syncInspectorTabsDOM();
  return true;
}

function _isUserTypingInInspector() {
  const ae = document.activeElement;
  if (!ae) return false;
  if (ae.id === "btw-input") return true;
  if (activeInspectorTab === "plan" && ae.closest && ae.closest("#plan-active")) return true;
  return false;
}

function autoWakeInspectorTab(tab, { forceFocus = false } = {}) {
  if (!tab || tab === "tasks") return;
  if (!autoOpenInspectorEnabled) return;
  if (!forceFocus && dismissedTabsThisTurn.has(tab)) return;
  if (!forceFocus && isInspectorOpen() && activeInspectorTab !== tab && _isUserTypingInInspector()) {
    return;
  }
  openInspector(tab);
}

function closeInspectorSwitcherMenu() {
  $("insp-switcher-menu")?.classList.add("hidden");
  $("insp-switcher-btn")?.setAttribute("aria-expanded", "false");
}

function renderInspectorSwitcherMenu() {
  const menu = $("insp-switcher-menu");
  if (!menu) return;
  menu.innerHTML = "";

  const addSection = (title, items) => {
    if (!items.length) return;
    menu.appendChild(el("div", "insp-add-sec", title));
    items.forEach((it) => {
      const isActive = activeInspectorTab === it.id;
      const row = el("button", "insp-add-item" + (isActive ? " is-active" : ""));
      row.type = "button";
      row.setAttribute("role", "menuitem");
      const left = el("span", "ia-left");
      left.innerHTML = it.svg || _PLUGIN_PANEL_SVG;
      left.appendChild(el("span", "ia-lbl", currentLang === "en" ? it.label : (it.labelZh || it.label)));
      row.appendChild(left);
      const badge = _inspectorBadgeText(it.id);
      row.appendChild(el("span", "ia-state mono", badge || (isActive ? "✓" : "")));
      row.onclick = () => {
        closeInspectorSwitcherMenu();
        dismissedTabsThisTurn.delete(it.id);
        openInspector(it.id);
      };
      menu.appendChild(row);
    });
  };

  addSection(
    currentLang === "en" ? "Workspace" : "工作区面板",
    BUILTIN_INSPECTOR_TABS.filter((t) => t.group === "workspace")
  );
  addSection(
    currentLang === "en" ? "Monitor & Automation" : "监控与自动化",
    BUILTIN_INSPECTOR_TABS.filter((t) => t.group === "system")
  );
  const inspPlugins = pluginPanelsMeta.filter((p) => p && p.placement !== "main");
  if (inspPlugins.length) {
    addSection(
      currentLang === "en" ? "Plugin Panels" : "插件面板",
      inspPlugins.map((p) => ({
        id: "plugin:" + p.id,
        label: p.title || p.id,
        labelZh: p.title || p.id,
        svg: _PLUGIN_PANEL_SVG,
      }))
    );
  }

  const foot = document.createElement("label");
  foot.className = "insp-add-foot";
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = autoOpenInspectorEnabled;
  cb.addEventListener("change", () => {
    autoOpenInspectorEnabled = cb.checked;
    _saveInspectorTabPrefs();
  });
  foot.appendChild(cb);
  foot.appendChild(el("span", null, currentLang === "en" ? "Auto-open relevant panel" : "自动打开相关面板"));
  menu.appendChild(foot);
}

// Width is computed from the saved pane sizes, including after a drag or zoom.
let compactLeft = false;
function syncPaneLayout() {
  const app = $("app"), css = getComputedStyle(app);
  const left = parseFloat(css.getPropertyValue("--side-w")) || 284;
  const right = parseFloat(css.getPropertyValue("--insp-w")) || 428;
  const narrow = app.clientWidth <= Math.max(860, left + 525);
  if (compactLeft !== narrow) {
    app.classList.toggle("side-collapsed", narrow || localStorage.getItem("codelet_side_collapsed") === "1");
    compactLeft = narrow;
  }
  const used = app.classList.contains("side-collapsed") ? 0 : left + 5;
  app.classList.toggle("overlay-left", narrow);
  app.classList.toggle("overlay-right", narrow || app.clientWidth - used - right - 5 < 520);
  $("sidebar").inert = app.classList.contains("side-collapsed");
  $("inspector").inert = !app.classList.contains("insp-open");
  $("toggle-sidebar").setAttribute("aria-expanded", String(!$("sidebar").inert));
  $("toggle-inspector").setAttribute("aria-expanded", String(!$("inspector").inert));
}
function dismissDrawer() {
  const app = $("app");
  if (app.matches(".overlay-right.insp-open")) {
    closeInspector();
    $("toggle-inspector").focus();
  } else if (app.matches(".overlay-left:not(.side-collapsed)")) {
    app.classList.add("side-collapsed");
    $("toggle-sidebar").focus();
  } else return false;
  syncPaneLayout();
  return true;
}
$("drawer-shade").addEventListener("click", dismissDrawer);
document.addEventListener("keydown", e => {
  const hasOverlay = document.querySelector(
    ".modal:not(.hidden), .popover:not(.hidden), .tel-popover:not(.hidden), #slash-menu:not(.hidden), #plan-comment-pop:not(.hidden), #chat-search-bar:not(.hidden), #img-lightbox:not(.hidden), .remote-auth-modal:not(.hidden)"
  );
  if (e.key === "Escape" && !$("activity").open && !hasOverlay && dismissDrawer()) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }
}, true);
window.addEventListener("resize", syncPaneLayout);
document.addEventListener("visibilitychange", () => {
  document.documentElement.classList.toggle("page-hidden", document.hidden);
});

function openInspector(tab) {
  if (tab === "tasks") {
    if (typeof openInChatTodos === "function") openInChatTodos();
    return;
  }
  const fallback = (activeInspectorTab && activeInspectorTab !== "tasks") ? activeInspectorTab : "changes";
  const target = tab || fallback;
  ensureInspectorTabOpen(target);
  $("app").classList.add("insp-open");
  if (compactLeft) $("app").classList.add("side-collapsed");
  syncPaneLayout();
  $("toggle-inspector").classList.add("active");
  try { localStorage.setItem("codelet_insp_open", "1"); } catch (_) {}
  switchInspectorTab(target);
}
function closeInspector() {
  $("app").classList.remove("insp-open");
  syncPaneLayout();
  $("toggle-inspector").classList.remove("active");
  closeInspectorSwitcherMenu();
  $("plan-more-menu")?.classList.add("hidden");
  stopPluginPanelRefresh();
  try { localStorage.setItem("codelet_insp_open", "0"); } catch (_) {}
}
function switchInspectorTab(tab) {
  if (!tab) return;
  if (tab === "tasks") {
    if (typeof openInChatTodos === "function") openInChatTodos();
    return;
  }
  stopPluginPanelRefresh();
  ensureInspectorTabOpen(tab);
  activeInspectorTab = tab;
  try { localStorage.setItem("codelet_insp_tab", tab); } catch (_) {}
  syncInspectorTabsDOM();
  document.querySelectorAll(".insp-pane").forEach((p) => p.classList.toggle("active", p.dataset.pane === tab));
  if (tab === "cockpit") {
    if (_pendingCockpitEvent) {
      const ev = _pendingCockpitEvent;
      _pendingCockpitEvent = null;
      onCockpit(ev, { fromHistory: false, forceRender: true });
    }
    send({ type: "get_cockpit" });
  } else if (tab === "changes") {
    loadGitChanges();
  } else if (tab === "schedules") {
    loadSchedules();
  } else if (tab === "btw") {
    setTimeout(() => $("btw-input")?.focus(), 40);
  } else if (tab && tab.startsWith("plugin:")) {
    const pid = tab.slice(7);
    dirtyPluginPanels.delete(pid);
    requestPluginPanel(pid);
  }
}

// ---------- Dynamic plugin UI panels ----------
const pluginPanelParams = new Map();
const pluginPanelRefreshChoices = [0, 15, 30, 60, 120, 300];
const pluginPanelRefreshPrefs = new Map();
let pluginPanelRefreshTimer = null;

function pluginPanelRefreshDefault(id) {
  const seconds = pluginPanelsMeta.find((p) => p.id === id)?.auto_refresh_seconds;
  return Number.isInteger(seconds) && seconds > 0 ? seconds : 0;
}

function pluginPanelRefreshDelay(id) {
  const fallback = pluginPanelRefreshDefault(id);
  if (!fallback) return 0;
  let stored = pluginPanelRefreshPrefs.get(id);
  if (stored === undefined) {
    try { stored = localStorage.getItem(`codelet_panel_refresh:${id}`); } catch (_) {}
  }
  const value = Number(stored);
  return stored != null && (pluginPanelRefreshChoices.includes(value) || value === fallback) ? value : fallback;
}

function stopPluginPanelRefresh() {
  clearTimeout(pluginPanelRefreshTimer);
  pluginPanelRefreshTimer = null;
}

function schedulePluginPanelRefresh() {
  stopPluginPanelRefresh();
  const id = activeInspectorTab.startsWith("plugin:") ? activeInspectorTab.slice(7) : "";
  const delay = pluginPanelRefreshDelay(id);
  if (!delay || document.hidden || !isInspectorTabVisible("plugin:" + id) || ws?.readyState !== 1) return;
  pluginPanelRefreshTimer = setTimeout(() => {
    pluginPanelRefreshTimer = null;
    requestPluginPanel(id);
  }, Math.min(delay * 1000, 2147483647));
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && activeInspectorTab.startsWith("plugin:")) {
    const id = activeInspectorTab.slice(7);
    const pane = document.querySelector(`.insp-pane[data-pane="${CSS.escape(activeInspectorTab)}"] .plugin-pane-body`);
    if (pane && (!pane.hasChildNodes() || dirtyPluginPanels.has(id))) {
      if (requestPluginPanel(id)) dirtyPluginPanels.delete(id);
    }
  }
  schedulePluginPanelRefresh();
});
window.addEventListener("pagehide", stopPluginPanelRefresh);
window.addEventListener("pageshow", schedulePluginPanelRefresh);

function isPluginPanelVisible(pid) {
  if (!pid) return false;
  return isInspectorTabVisible("plugin:" + pid) || activeMainView === "plugin:" + pid;
}

function requestPluginPanel(panelId, paramsPatch = null, { ephemeral = false, forceVisible = false } = {}) {
  if (!panelId || document.hidden || (!forceVisible && !isPluginPanelVisible(panelId))) return false;
  const meta = pluginPanelsMeta.find((x) => x.id === panelId);
  if (meta && meta.is_app) {
    loadSandboxedPluginApp(panelId, { force: Boolean(forceVisible) });
    return true;
  }
  let cur = pluginPanelParams.get(panelId) || {};
  let sendParams = cur;
  if (paramsPatch && typeof paramsPatch === "object") {
    sendParams = { ...cur, ...paramsPatch };
    if (!ephemeral) {
      pluginPanelParams.set(panelId, sendParams);
    }
  }
  const frame = { type: "render_panel", id: panelId };
  if (Object.keys(sendParams).length) frame.params = sendParams;
  const sent = send(frame);
  schedulePluginPanelRefresh();
  return sent;
}

function formatPluginPanelHeaderTitle(p) {
  const plugin = String(p?.plugin || "").trim();
  const title = String(p?.title || p?.id || "").trim();
  const norm = (s) => s.toLowerCase().replace(/[\s_-]+/g, "");
  if (!plugin) return title || "plugin";
  if (!title || norm(plugin) === norm(title)) return title || plugin;
  return `${plugin} · ${title}`;
}

function formatPluginRefreshOption(seconds) {
  if (!seconds) return currentLang === "en" ? "Off" : "手动";
  if (seconds >= 60 && seconds % 60 === 0) return `${seconds / 60}m`;
  return `${seconds}s`;
}

function syncPluginPanels(panels) {
  const insp = $("inspector");
  if (!insp) return;
  pluginPanelsMeta = Array.isArray(panels) ? panels : [];
  const keepIds = new Set(pluginPanelsMeta.map((p) => "plugin:" + p.id));

  // Remove panes belonging to unmounted plugins.
  document.querySelectorAll(".insp-pane[data-dynamic='1']").forEach((pane) => {
    if (!keepIds.has(pane.dataset.pane)) pane.remove();
  });
  openInspectorTabs = openInspectorTabs.filter((id) => !id.startsWith("plugin:") || keepIds.has(id));

  if (activeInspectorTab.startsWith("plugin:") && !keepIds.has(activeInspectorTab)) {
    switchInspectorTab("changes");
  }
  if (activeMainView.startsWith("plugin:") && !keepIds.has(activeMainView)) {
    setMainView("chat");
  }

  pluginPanelsMeta.forEach((p) => {
    const key = "plugin:" + p.id;
    let pane = document.querySelector(`.insp-pane[data-pane="${CSS.escape(key)}"]`);
    if (!pane) {
      pane = el("section", "insp-pane plugin-pane");
      pane.dataset.pane = key;
      pane.dataset.dynamic = "1";
      const bar = el("div", "changes-bar");
      const titleEl = el("span", "git-branch mono", formatPluginPanelHeaderTitle(p));
      titleEl.title = `${p.plugin || "plugin"} · ${p.title || p.id}`;
      bar.appendChild(titleEl);
      bar.appendChild(el("div", "pl-tabs-slot"));
      const right = el("div", "pl-head-right");
      const popBtn = el("button", "ck-tb-btn pl-popout-btn");
      popBtn.type = "button";
      popBtn.title = currentLang === "en" ? "Open full-width in main pane" : "在主栏全宽打开";
      popBtn.setAttribute("aria-label", popBtn.title);
      popBtn.innerHTML = `<svg class="ic" viewBox="0 0 24 24"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>`;
      popBtn.onclick = () => openPluginInMainStage(p.id);
      right.appendChild(popBtn);
      const refBtn = el("button", "ck-tb-btn pl-refresh-btn");
      refBtn.type = "button";
      refBtn.title = currentLang === "en" ? "Refresh" : "刷新";
      refBtn.setAttribute("aria-label", refBtn.title);
      refBtn.innerHTML = `<svg class="ic" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/></svg>`;
      refBtn.onclick = () => {
        refBtn.classList.add("spinning");
        if (!requestPluginPanel(p.id, null, { forceVisible: true })) refBtn.classList.remove("spinning");
      };
      right.appendChild(refBtn);
      bar.appendChild(right);
      pane.appendChild(bar);
      pane.appendChild(el("div", "plugin-pane-body"));
      insp.appendChild(pane);
    }
    pane.dataset.layout = p.layout || "auto";
    pane.dataset.isApp = p.is_app ? "1" : "0";
    renderPluginPanelRefreshControl(p.id, pane.querySelector(".changes-bar"));
    if (isPluginPanelVisible(p.id)) {
      pane.classList.add("active");
      requestPluginPanel(p.id);
    }
  });
  renderSidePluginNav();
  syncInspectorTabsDOM();
  schedulePluginPanelRefresh();
}

function renderPluginPanelRefreshControl(id, bar) {
  if (!bar) return;
  const host = bar.querySelector(".pl-head-right") || bar;
  host.querySelector(".plugin-panel-refresh-rate")?.remove();
  const fallback = pluginPanelRefreshDefault(id);
  if (!fallback) return;
  const select = el("select", "ck-tb-sel ck-tb-poll plugin-panel-refresh-rate");
  select.setAttribute("aria-label", currentLang === "en" ? "Auto-refresh interval" : "自动刷新间隔");
  select.title = select.getAttribute("aria-label");
  [...new Set([...pluginPanelRefreshChoices, fallback])].sort((a, b) => a - b).forEach((seconds) => {
    const option = el("option", null, formatPluginRefreshOption(seconds));
    option.value = String(seconds);
    select.appendChild(option);
  });
  select.value = String(pluginPanelRefreshDelay(id));
  select.onchange = () => {
    pluginPanelRefreshPrefs.set(id, select.value);
    try { localStorage.setItem(`codelet_panel_refresh:${id}`, select.value); } catch (_) {}
    schedulePluginPanelRefresh();
  };
  host.insertBefore(select, host.querySelector("button"));
}

const pluginPanelLastHash = new Map();
const pluginPanelLastView = new Map();
const pluginPanelUiState = new Map();

function _getPluginUiState(pid) {
  let st = pluginPanelUiState.get(pid);
  if (!st) {
    st = { details: new Map(), collapsedCards: new Map(), filters: new Map(), queries: new Map() };
    pluginPanelUiState.set(pid, st);
  }
  return st;
}

function _closeAllPluginMoreMenus(except = null) {
  document.querySelectorAll(".pl-more-menu:not(.hidden)").forEach((m) => {
    if (m !== except) m.classList.add("hidden");
  });
}

let _mdReaderState = { markdown: "", filename: "document.md" };
function openMarkdownReader({ title = "", subtitle = "", markdown = "", filename = "document.md" } = {}) {
  const modal = $("md-reader-modal");
  if (!modal || !markdown) return;
  _mdReaderState = { markdown: String(markdown), filename: String(filename || "document.md") };
  $("md-reader-title").textContent = title || (currentLang === "en" ? "Document Reader" : "文档阅读");
  const subEl = $("md-reader-sub");
  if (subEl) {
    subEl.textContent = subtitle || "";
    subEl.classList.toggle("hidden", !subtitle);
  }
  const body = $("md-reader-body");
  if (body) {
    body.innerHTML = renderMarkdown(_mdReaderState.markdown);
    body.querySelectorAll(".code-block.collapsible").forEach((blk) => blk.classList.add("expanded"));
    wireCodeCopies(body);
    body.scrollTop = 0;
  }
  modal.classList.remove("hidden");
}
function closeMarkdownReader() {
  $("md-reader-modal")?.classList.add("hidden");
}
$("md-reader-close")?.addEventListener("click", closeMarkdownReader);
$("md-reader-modal")?.addEventListener("click", (e) => {
  if (e.target === $("md-reader-modal")) closeMarkdownReader();
});
$("md-reader-copy")?.addEventListener("click", async () => {
  if (!_mdReaderState.markdown) return;
  try {
    await navigator.clipboard.writeText(_mdReaderState.markdown);
    const btn = $("md-reader-copy");
    if (btn) {
      btn.textContent = currentLang === "en" ? "Copied" : "已复制";
      setTimeout(() => { btn.textContent = currentLang === "en" ? "Copy" : "复制"; }, 1200);
    }
  } catch (_) {}
});
$("md-reader-dl")?.addEventListener("click", () => {
  if (!_mdReaderState.markdown) return;
  downloadMarkdown(_mdReaderState.filename, _mdReaderState.markdown);
});

function _wirePluginActionButton(btn, pid, act, { defaultEphemeral = true, onAfterClick = null } = {}) {
  btn.onclick = async (e) => {
    e.stopPropagation();
    if (act.disabled) return;
    if (act.open_app) {
      if (onAfterClick) onAfterClick();
      openPluginInMainStage(String(act.open_app));
      return;
    }
    if (act.copy) {
      try {
        await navigator.clipboard.writeText(String(act.copy));
        const orig = btn.textContent;
        btn.textContent = currentLang === "en" ? "Copied" : "已复制";
        setTimeout(() => { btn.textContent = orig; }, 1200);
      } catch (_) {}
      if (onAfterClick) onAfterClick();
      return;
    }
    if (act.confirm) {
      const ok = await askConfirm({
        title: String(act.label),
        message: String(act.confirm),
        okText: currentLang === "en" ? "Confirm" : "确认",
        danger: act.style === "danger",
      });
      if (!ok) return;
    }
    const ephemeral = act.ephemeral !== undefined ? Boolean(act.ephemeral) : defaultEphemeral;
    if (onAfterClick) onAfterClick();
    if (requestPluginPanel(pid, act.params || {}, { ephemeral })) btn.disabled = true;
  };
}

function renderPluginPanelData(ev) {
  const pid = ev.id || "";
  const key = "plugin:" + pid;
  const paneRoot = document.querySelector(`.insp-pane[data-pane="${CSS.escape(key)}"]`);
  paneRoot?.querySelector(".pl-refresh-btn")?.classList.remove("spinning");
  const pane = paneRoot ? paneRoot.querySelector(".plugin-pane-body") : null;
  if (!pane) return;

  // Skip full DOM rebuild when background polling returns identical payload (prevents flicker & scroll jumps).
  let payloadHash = "";
  try { payloadHash = JSON.stringify(ev); } catch (_) {}
  if (payloadHash && pluginPanelLastHash.get(pid) === payloadHash && pane.hasChildNodes()) {
    return;
  }

  const uiState = _getPluginUiState(pid);
  const prevScrollTop = paneRoot ? paneRoot.scrollTop : 0;
  pane.querySelectorAll("details[data-pl-key]").forEach((det) => {
    uiState.details.set(det.dataset.plKey, det.open);
  });

  const viewSig = JSON.stringify([
    ev.tabs?.selected ?? "",
    ev.selector?.selected ?? "",
    ev.subtitle ?? "",
    Boolean(ev.markdown),
  ]);
  const viewChanged = pluginPanelLastView.has(pid) && pluginPanelLastView.get(pid) !== viewSig;
  if (payloadHash) pluginPanelLastHash.set(pid, payloadHash);
  pluginPanelLastView.set(pid, viewSig);

  // Render optional secondary tabs directly into the top header bar to save vertical space.
  const topBar = paneRoot?.querySelector(".changes-bar");
  const tabsSlot = topBar?.querySelector(".pl-tabs-slot");
  if (topBar && tabsSlot) {
    tabsSlot.innerHTML = "";
    const tabsSpec = ev.tabs && typeof ev.tabs === "object" && Array.isArray(ev.tabs.items) && ev.tabs.items.length ? ev.tabs : null;
    if (tabsSpec) {
      topBar.classList.add("has-tabs");
      const tabParam = String(tabsSpec.param || "tab");
      const curTab = tabsSpec.selected != null ? String(tabsSpec.selected) : String(tabsSpec.items[0]?.value ?? "");
      if (curTab) {
        const prev = pluginPanelParams.get(pid) || {};
        pluginPanelParams.set(pid, { ...prev, [tabParam]: curTab });
      }
      const tabsWrap = el("div", "pl-tabs");
      tabsWrap.setAttribute("role", "tablist");
      tabsSpec.items.forEach((tItem) => {
        if (!tItem || typeof tItem !== "object") return;
        const val = String(tItem.value ?? "");
        const btn = el("button", "pl-tab-btn" + (val === curTab ? " active" : ""));
        btn.type = "button";
        btn.setAttribute("role", "tab");
        btn.setAttribute("aria-selected", val === curTab ? "true" : "false");
        if (tItem.title) btn.title = String(tItem.title);
        btn.appendChild(el("span", null, String(tItem.label || val)));
        if (tItem.badge_text != null && String(tItem.badge_text) !== "") {
          const bCls = tItem.badge === "ok" ? " good" : tItem.badge === "warn" ? " warn" : tItem.badge === "err" ? " err" : "";
          btn.appendChild(el("span", "pl-tab-badge" + bCls, String(tItem.badge_text)));
        } else if (tItem.dot) {
          const dCls = ["ok", "warn", "err"].includes(tItem.dot) ? ` ${tItem.dot}` : "";
          btn.appendChild(el("span", "pl-tab-dot" + dCls));
        }
        btn.onclick = () => {
          const patch = tItem.params && typeof tItem.params === "object" ? tItem.params : { [tabParam]: val };
          requestPluginPanel(pid, patch);
        };
        tabsWrap.appendChild(btn);
      });
      tabsSlot.appendChild(tabsWrap);
    } else {
      topBar.classList.remove("has-tabs");
    }
  }

  pane.innerHTML = "";
  if (ev.error) {
    pane.appendChild(el("div", "note error", ev.error));
    return;
  }

  let renderedAny = false;

  // Optional status/action feedback notice banner
  if (ev.notice) {
    const nObj = typeof ev.notice === "object" ? ev.notice : { text: String(ev.notice), level: "info" };
    if (nObj.text) {
      const lvl = ["ok", "warn", "error", "info"].includes(nObj.level) ? nObj.level : "info";
      pane.appendChild(el("div", `pl-notice ${lvl}`, String(nObj.text)));
      renderedAny = true;
    }
  }

  // Optional compact status strip (replaces verbose status cards; supports optional click params)
  if (ev.status_bar && typeof ev.status_bar === "object") {
    const sb = ev.status_bar;
    const tone = ["ok", "warn", "err"].includes(sb.tone) ? sb.tone : "";
    const sbClickable = sb.params && typeof sb.params === "object";
    const box = el("div", "pl-status-bar" + (tone ? ` tone-${tone}` : "") + (sbClickable ? " clickable" : ""));
    if (sb.title) box.title = String(sb.title);
    const top = el("div", "pl-sb-top");
    const left = el("div", "pl-sb-left");
    left.appendChild(el("span", "pl-sb-dot" + (tone ? ` ${tone}` : "")));
    left.appendChild(el("span", null, String(sb.status || "")));
    top.appendChild(left);
    if (sb.right) {
      top.appendChild(el("span", "pl-sb-right" + (sb.right_mono ? " mono" : ""), String(sb.right)));
    }
    box.appendChild(top);
    if (sb.sub) {
      box.appendChild(el("div", "pl-sb-sub", String(sb.sub)));
    }
    if (sbClickable) {
      box.tabIndex = 0;
      box.setAttribute("role", "button");
      box.onclick = () => requestPluginPanel(pid, sb.params);
      box.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); requestPluginPanel(pid, sb.params); } };
    }
    pane.appendChild(box);
    renderedAny = true;
  }

  // Optional segmented sub-tabs (cleanly separates view switching from action buttons)
  if (ev.subtabs && typeof ev.subtabs === "object" && Array.isArray(ev.subtabs.items) && ev.subtabs.items.length) {
    const st = ev.subtabs;
    const stParam = String(st.param || "view");
    const curSub = st.selected != null ? String(st.selected) : String(st.items[0]?.value ?? "");
    const bar = el("div", "pl-subtabs");
    bar.setAttribute("role", "tablist");
    st.items.forEach((item) => {
      if (!item || typeof item !== "object") return;
      const val = String(item.value ?? "");
      const active = val === curSub;
      const btn = el("button", "pl-subtab-btn" + (active ? " active" : ""), String(item.label || val));
      btn.type = "button";
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", active ? "true" : "false");
      if (item.title) btn.title = String(item.title);
      btn.onclick = () => {
        const patch = item.params && typeof item.params === "object" ? item.params : { [stParam]: val };
        requestPluginPanel(pid, patch);
      };
      bar.appendChild(btn);
    });
    if (bar.childNodes.length) {
      pane.appendChild(bar);
      renderedAny = true;
    }
  }

  // Optional interactive action buttons (supports overflow: true for "... 更多" menu)
  if (Array.isArray(ev.actions) && ev.actions.length) {
    const actBar = el("div", "pl-actions-bar");
    const primaryActs = [];
    const overflowActs = [];
    ev.actions.forEach((act) => {
      if (!act || typeof act !== "object" || !act.label) return;
      if (act.overflow) overflowActs.push(act);
      else primaryActs.push(act);
    });
    primaryActs.forEach((act) => {
      const stCls = act.style === "primary" ? " primary" : act.style === "danger" ? " danger" : "";
      const btn = el("button", "pl-act-btn" + stCls, String(act.label));
      btn.type = "button";
      if (act.title) btn.title = String(act.title);
      if (act.disabled) btn.disabled = true;
      _wirePluginActionButton(btn, pid, act, { defaultEphemeral: Boolean(act.params && act.params.action) });
      actBar.appendChild(btn);
    });
    if (overflowActs.length) {
      const moreWrap = el("div", "pl-more-wrap");
      const moreBtn = el("button", "pl-act-btn pl-more-btn", currentLang === "en" ? "More ▾" : "更多 ▾");
      moreBtn.type = "button";
      moreBtn.setAttribute("aria-haspopup", "menu");
      const menu = el("div", "pl-more-menu hidden");
      menu.setAttribute("role", "menu");
      overflowActs.forEach((act) => {
        const mCls = act.style === "primary" ? " primary" : act.style === "danger" ? " danger" : "";
        const item = el("button", "pl-more-item" + mCls);
        item.type = "button";
        item.setAttribute("role", "menuitem");
        if (act.title) item.title = String(act.title);
        if (act.disabled) item.disabled = true;
        item.appendChild(el("span", null, String(act.label)));
        if (act.hint) item.appendChild(el("span", "ia-state", String(act.hint)));
        _wirePluginActionButton(item, pid, act, {
          defaultEphemeral: Boolean(act.params && act.params.action),
          onAfterClick: () => menu.classList.add("hidden"),
        });
        menu.appendChild(item);
      });
      moreBtn.onclick = (e) => {
        e.stopPropagation();
        const willOpen = menu.classList.contains("hidden");
        _closeAllPluginMoreMenus(menu);
        menu.classList.toggle("hidden", !willOpen);
      };
      moreWrap.appendChild(moreBtn);
      moreWrap.appendChild(menu);
      actBar.appendChild(moreWrap);
    }
    if (actBar.childNodes.length) {
      pane.appendChild(actBar);
      renderedAny = true;
    }
  }

  // Optional subtitle / archive path strip
  if (ev.subtitle || ev.path) {
    const sub = el("div", "pl-subtitle mono", String(ev.subtitle || ev.path));
    sub.title = String(ev.path || ev.subtitle || "");
    pane.appendChild(sub);
    renderedAny = true;
  }

  // Interactive selector bar (dropdown + prev/next)
  if (ev.selector && typeof ev.selector === "object" && Array.isArray(ev.selector.options)) {
    const selSpec = ev.selector;
    const paramName = String(selSpec.param || "selected");
    const opts = selSpec.options.filter((o) => o != null);
    const curVal = selSpec.selected != null ? String(selSpec.selected) : (opts[0] ? String(opts[0].value ?? opts[0]) : "");
    if (curVal) {
      const prev = pluginPanelParams.get(pid) || {};
      pluginPanelParams.set(pid, { ...prev, [paramName]: curVal });
    }
    const bar = el("div", "pl-sel-bar");
    if (selSpec.label) bar.appendChild(el("span", "pl-sel-lbl", String(selSpec.label)));
    const sel = document.createElement("select");
    sel.className = "pl-sel";
    let activeIdx = -1;
    opts.forEach((o, i) => {
      const val = typeof o === "object" ? String(o.value ?? "") : String(o);
      const lbl = typeof o === "object" ? String(o.label ?? val) : String(o);
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = lbl;
      if (val === curVal) {
        opt.selected = true;
        activeIdx = i;
      }
      sel.appendChild(opt);
    });
    sel.addEventListener("change", () => requestPluginPanel(pid, { [paramName]: sel.value }));
    bar.appendChild(sel);

    const prevBtn = el("button", "ck-mini-btn pl-nav-btn", "‹");
    prevBtn.type = "button";
    prevBtn.title = currentLang === "en" ? "Previous item" : "上一项";
    prevBtn.disabled = activeIdx <= 0;
    prevBtn.onclick = () => {
      if (activeIdx > 0) {
        const target = opts[activeIdx - 1];
        const v = typeof target === "object" ? String(target.value ?? "") : String(target);
        requestPluginPanel(pid, { [paramName]: v });
      }
    };
    const nextBtn = el("button", "ck-mini-btn pl-nav-btn", "›");
    nextBtn.type = "button";
    nextBtn.title = currentLang === "en" ? "Next item" : "下一项";
    nextBtn.disabled = activeIdx < 0 || activeIdx >= opts.length - 1;
    nextBtn.onclick = () => {
      if (activeIdx >= 0 && activeIdx < opts.length - 1) {
        const target = opts[activeIdx + 1];
        const v = typeof target === "object" ? String(target.value ?? "") : String(target);
        requestPluginPanel(pid, { [paramName]: v });
      }
    };
    bar.appendChild(prevBtn);
    bar.appendChild(nextBtn);
    pane.appendChild(bar);
    renderedAny = true;
  }

  // Clickable index list(s) (e.g. historical report dates, reviews, proposals)
  const renderItemSpecs = () => {
    const itemSpecs = [];
    const rawItems = ev.items;
    if (Array.isArray(rawItems)) {
      itemSpecs.push({ entries: rawItems, param: "selected", title: currentLang === "en" ? "Index" : "索引列表" });
    } else if (rawItems && typeof rawItems === "object" && Array.isArray(rawItems.entries)) {
      itemSpecs.push(rawItems);
    }
    if (Array.isArray(ev.extra_items)) {
      ev.extra_items.forEach((g) => {
        if (g && typeof g === "object" && Array.isArray(g.entries) && g.entries.length) itemSpecs.push(g);
      });
    }
    itemSpecs.forEach((itemsObj, specIdx) => {
      if (!itemsObj.entries.length) return;
      const paramName = String(itemsObj.param || "selected");
      const selectedVal = itemsObj.selected != null
        ? String(itemsObj.selected)
        : String((pluginPanelParams.get(pid) || {})[paramName] ?? "");
      const listWrap = el("div", "pl-idx-list");
      itemsObj.entries.forEach((it) => {
        const val = typeof it === "object" ? String(it.value ?? "") : String(it);
        const lbl = typeof it === "object" ? String(it.label ?? val) : String(it);
        const btn = el("button", "pl-idx-item" + (val === selectedVal ? " active" : ""));
        btn.type = "button";
        btn.appendChild(el("span", "pl-idx-lbl", lbl));
        if (typeof it === "object" && it.meta) {
          btn.appendChild(el("span", "pl-idx-meta", String(it.meta)));
        }
        if (typeof it === "object" && (it.badge || it.badge_text)) {
          const bCls = it.badge === "ok" ? " good" : it.badge === "warn" ? " warn" : it.badge === "err" ? " err" : "";
          btn.appendChild(el("span", "pl-idx-badge" + bCls, String(it.badge_text || it.badge)));
        }
        btn.onclick = () => requestPluginPanel(pid, { [paramName]: val });
        listWrap.appendChild(btn);
      });
      const wantCollapsible = itemsObj.collapsible !== undefined
        ? Boolean(itemsObj.collapsible)
        : (itemsObj.entries.length > 6 && Boolean(ev.markdown));
      if (wantCollapsible) {
        const det = document.createElement("details");
        det.className = "pl-idx-box";
        const detKey = String(itemsObj.key || itemsObj.title || `idx_${specIdx}`);
        det.dataset.plKey = detKey;
        const defaultOpen = itemsObj.collapsed === undefined ? !ev.markdown : !itemsObj.collapsed;
        det.open = uiState.details.has(detKey) ? uiState.details.get(detKey) : defaultOpen;
        det.addEventListener("toggle", () => uiState.details.set(detKey, det.open));
        const sum = document.createElement("summary");
        sum.className = "pl-idx-sum";
        sum.textContent = String(itemsObj.title || (currentLang === "en" ? `History (${itemsObj.entries.length})` : `历史索引 (${itemsObj.entries.length})`));
        det.appendChild(sum);
        det.appendChild(listWrap);
        pane.appendChild(det);
      } else {
        const card = el("div", "ck-card");
        if (itemsObj.title) card.appendChild(el("div", "ck-toggle", String(itemsObj.title)));
        card.appendChild(listWrap);
        pane.appendChild(card);
      }
      renderedAny = true;
    });
  };

  // Structured KPI / KV sections (supports optional sub-line, clickable params, inline actions, collapsible, filters)
  const renderSections = () => {
    if (!Array.isArray(ev.sections) || !ev.sections.length) return;
    ev.sections.forEach((sec, secIdx) => {
      const secKey = String(sec.key || sec.title || `sec_${secIdx}`);
      const card = el("div", "ck-card" + (sec.tone ? ` pl-tone-${sec.tone}` : ""));
      const collapsible = Boolean(sec.collapsible);
      const isCollapsed = collapsible
        ? (uiState.collapsedCards.has(secKey) ? uiState.collapsedCards.get(secKey) : Boolean(sec.collapsed))
        : false;
      if (isCollapsed) card.classList.add("collapsed");

      const head = el("div", "pl-card-head");
      if (collapsible) {
        const tog = el("button", "ck-toggle");
        tog.type = "button";
        tog.innerHTML = `<svg class="ic ck-chev" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg>`;
        tog.appendChild(el("span", null, sec.title || ""));
        tog.onclick = () => {
          const next = card.classList.toggle("collapsed");
          uiState.collapsedCards.set(secKey, next);
        };
        head.appendChild(tog);
      } else {
        head.appendChild(el("div", "ck-toggle", sec.title || ""));
      }
      if (sec.header_action && typeof sec.header_action === "object" && sec.header_action.label) {
        const hAct = sec.header_action;
        const linkBtn = el("button", "pl-card-link", String(hAct.label));
        linkBtn.type = "button";
        _wirePluginActionButton(linkBtn, pid, hAct, { defaultEphemeral: false });
        head.appendChild(linkBtn);
      }
      card.appendChild(head);

      const body = el("div", "ck-body");
      const allItems = Array.isArray(sec.items) ? sec.items : [];
      const rowNodes = [];

      // Optional native lightweight bar / diverging chart (replaces fragile CSS-via-title hacks)
      if (sec.chart && typeof sec.chart === "object") {
        const ch = sec.chart;
        const chWrap = el("div", "pl-chart" + (ch.kind === "diverging" ? " is-diverging" : " is-bar"));
        if (ch.hero && typeof ch.hero === "object") {
          const hero = el("div", "pl-ch-hero");
          hero.appendChild(el("span", "pl-ch-hero-k", String(ch.hero.label || "")));
          const hvCls = ch.hero.badge === "ok" ? " good" : ch.hero.badge === "err" ? " err" : ch.hero.badge === "warn" ? " warn" : "";
          hero.appendChild(el("span", "pl-ch-hero-v mono" + hvCls, String(ch.hero.value || "")));
          chWrap.appendChild(hero);
        }
        if (Array.isArray(ch.metrics) && ch.metrics.length) {
          const mBar = el("div", "pl-ch-metrics");
          ch.metrics.forEach((m) => {
            if (!m || typeof m !== "object") return;
            const mb = el("button", "pl-ch-metric" + (m.active ? " active" : ""), String(m.label || ""));
            mb.type = "button";
            if (m.title) mb.title = String(m.title);
            if (m.params && typeof m.params === "object") {
              mb.onclick = () => requestPluginPanel(pid, m.params);
            }
            mBar.appendChild(mb);
          });
          chWrap.appendChild(mBar);
        }
        if (ch.title || ch.right) {
          const chHead = el("div", "pl-ch-head");
          chHead.appendChild(el("span", "pl-ch-title", String(ch.title || "")));
          if (ch.right) {
            const rtCls = ch.right_badge === "ok" ? " good" : ch.right_badge === "err" ? " err" : ch.right_badge === "warn" ? " warn" : "";
            chHead.appendChild(el("span", "pl-ch-right mono" + rtCls, String(ch.right)));
          }
          chWrap.appendChild(chHead);
        }
        if (ch.sub) {
          chWrap.appendChild(el("div", "pl-ch-sub mono", String(ch.sub)));
        }
        const bars = Array.isArray(ch.bars) ? ch.bars : [];
        if (bars.length) {
          const plot = el("div", "pl-ch-plot");
          const grid = el("div", "pl-ch-grid");
          if (ch.kind === "diverging") grid.appendChild(el("div", "pl-ch-zero"));
          plot.appendChild(grid);
          if (ch.axis && typeof ch.axis === "object") {
            const axis = el("div", "pl-ch-axis mono");
            if (ch.axis.top) axis.appendChild(el("span", "pl-ch-ax-top", String(ch.axis.top)));
            if (ch.axis.mid) axis.appendChild(el("span", "pl-ch-ax-mid", String(ch.axis.mid)));
            if (ch.axis.bottom) axis.appendChild(el("span", "pl-ch-ax-bot", String(ch.axis.bottom)));
            plot.appendChild(axis);
          }
          const cols = el("div", "pl-ch-cols");
          bars.forEach((b) => {
            if (!b || typeof b !== "object") return;
            const tone = ["ok", "err", "flat", "accent", "muted"].includes(b.tone) ? b.tone : "accent";
            const col = el("button", "pl-ch-col" + (b.active ? " active" : "") + ` tone-${tone}`);
            col.type = "button";
            if (b.tooltip) col.title = String(b.tooltip);
            const rawR = Number(b.ratio);
            const ratio = Number.isFinite(rawR) ? Math.max(-1, Math.min(1, rawR)) : 0;
            const track = el("div", "pl-ch-track");
            if (ch.kind === "diverging") {
              const pos = el("div", "pl-ch-half pos");
              const neg = el("div", "pl-ch-half neg");
              const pct = Math.round(Math.abs(ratio) * 100);
              if (ratio > 0) {
                const fill = el("span", "pl-ch-fill pos");
                fill.style.height = `${Math.max(7, pct)}%`;
                pos.appendChild(fill);
              } else if (ratio < 0) {
                const fill = el("span", "pl-ch-fill neg");
                fill.style.height = `${Math.max(7, pct)}%`;
                neg.appendChild(fill);
              } else {
                track.appendChild(el("span", "pl-ch-flat"));
              }
              track.appendChild(pos);
              track.appendChild(neg);
            } else {
              const pct = Math.round(Math.max(0, ratio) * 100);
              const fill = el("span", "pl-ch-fill" + (pct === 0 ? " is-zero" : ""));
              fill.style.height = pct === 0 ? "4px" : `${Math.max(5, pct)}%`;
              track.appendChild(fill);
            }
            col.appendChild(track);
            const lblBox = el("div", "pl-ch-labels mono");
            if (b.top_label != null && String(b.top_label) !== "") {
              lblBox.appendChild(el("span", "pl-ch-top", String(b.top_label)));
            }
            if (b.sub_label != null && String(b.sub_label) !== "") {
              lblBox.appendChild(el("span", "pl-ch-pct", String(b.sub_label)));
            }
            lblBox.appendChild(el("span", "pl-ch-day", String(b.label || "")));
            col.appendChild(lblBox);
            if (b.params && typeof b.params === "object") {
              col.onclick = () => requestPluginPanel(pid, b.params);
            } else {
              col.disabled = true;
            }
            cols.appendChild(col);
          });
          plot.appendChild(cols);
          chWrap.appendChild(plot);
        }
        if (ch.nav && typeof ch.nav === "object") {
          const nav = el("div", "pl-ch-nav");
          const prevB = el("button", "ck-mini-btn pl-nav-btn", "‹");
          prevB.type = "button";
          prevB.title = currentLang === "en" ? "Older window" : "更早窗口";
          prevB.disabled = !ch.nav.prev;
          if (ch.nav.prev) prevB.onclick = () => requestPluginPanel(pid, ch.nav.prev);
          const nextB = el("button", "ck-mini-btn pl-nav-btn", "›");
          nextB.type = "button";
          nextB.title = currentLang === "en" ? "Newer window" : "更近窗口";
          nextB.disabled = !ch.nav.next;
          if (ch.nav.next) nextB.onclick = () => requestPluginPanel(pid, ch.nav.next);
          nav.appendChild(prevB);
          nav.appendChild(el("span", "pl-ch-nav-lbl", String(ch.nav.label || "")));
          nav.appendChild(nextB);
          chWrap.appendChild(nav);
        }
        body.appendChild(chWrap);
      }

      // Optional client-side filter chips & search box
      const hasFilters = Array.isArray(sec.filters) && sec.filters.length > 0;
      const hasSearch = Boolean(sec.searchable);
      let activeFilter = uiState.filters.get(secKey) || (hasFilters ? String(sec.filters[0].value ?? "all") : "all");
      let activeQuery = uiState.queries.get(secKey) || "";
      let emptyHint = null;

      const applySectionFilter = () => {
        if (!hasFilters && !hasSearch) return;
        const q = activeQuery.trim().toLowerCase();
        let visibleCount = 0;
        rowNodes.forEach(({ node, item }) => {
          const tags = Array.isArray(item.tags) ? item.tags.map(String) : [];
          if (item.badge) tags.push(String(item.badge));
          const passChip = !hasFilters || activeFilter === "all" || tags.includes(activeFilter);
          const hay = `${item.label || ""} ${item.value || ""} ${item.sub || ""}`.toLowerCase();
          const passQuery = !q || hay.includes(q);
          const show = passChip && passQuery;
          node.classList.toggle("hidden", !show);
          if (show) visibleCount += 1;
        });
        if (emptyHint) emptyHint.classList.toggle("hidden", visibleCount > 0);
      };

      if (hasFilters || hasSearch) {
        const fBar = el("div", "pl-filter-bar");
        if (hasFilters) {
          sec.filters.forEach((f) => {
            const val = String(f.value ?? "all");
            const chip = el("button", "pl-chip" + (val === activeFilter ? " active" : ""), String(f.label || val));
            chip.type = "button";
            chip.onclick = () => {
              activeFilter = val;
              uiState.filters.set(secKey, val);
              fBar.querySelectorAll(".pl-chip").forEach((c) => c.classList.toggle("active", c === chip));
              applySectionFilter();
            };
            fBar.appendChild(chip);
          });
        }
        if (hasSearch) {
          const inp = document.createElement("input");
          inp.type = "search";
          inp.className = "pl-search";
          inp.value = activeQuery;
          inp.placeholder = String(sec.search_placeholder || (currentLang === "en" ? "Filter…" : "筛选关键词…"));
          inp.addEventListener("input", () => {
            activeQuery = inp.value;
            uiState.queries.set(secKey, activeQuery);
            applySectionFilter();
          });
          fBar.appendChild(inp);
        }
        body.appendChild(fBar);
      }

      allItems.forEach((it) => {
        const bCls = it.badge === "ok" ? " good"
          : it.badge === "warn" ? " warn"
          : it.badge === "err" ? " err"
          : (it.badge === "info" || it.badge === "running") ? " info" : "";
        const hasRich = Boolean(it.sub) || (it.params && typeof it.params === "object") || (Array.isArray(it.actions) && it.actions.length);
        if (!hasRich) {
          const row = el("div", "kv");
          row.appendChild(el("span", "kv-k", it.label || ""));
          const val = el("span", "kv-v" + (it.mono ? " mono" : "") + bCls, it.value || "");
          if (it.mono || String(it.value || "").length > 18) val.title = String(it.value || "");
          row.appendChild(val);
          body.appendChild(row);
          rowNodes.push({ node: row, item: it });
          return;
        }
        const clickable = it.params && typeof it.params === "object";
        const wrap = el("div", "pl-row" + (clickable ? " clickable" : ""));
        const top = el("div", "kv");
        top.appendChild(el("span", "kv-k", it.label || ""));
        const topVal = el("span", "kv-v" + (it.mono ? " mono" : "") + bCls, it.value || "");
        if (it.mono || String(it.value || "").length > 18) topVal.title = String(it.value || "");
        top.appendChild(topVal);
        wrap.appendChild(top);
        if (it.sub) wrap.appendChild(el("div", "pl-row-sub", String(it.sub)));
        if (Array.isArray(it.actions) && it.actions.length) {
          const actWrap = el("div", "pl-row-acts");
          it.actions.forEach((act) => {
            if (!act || typeof act !== "object" || !act.label) return;
            const stCls = act.style === "primary" ? " primary" : act.style === "danger" ? " danger" : "";
            const btn = el("button", "pl-act-btn pl-row-btn" + stCls, String(act.label));
            btn.type = "button";
            if (act.title) btn.title = String(act.title);
            if (act.disabled) btn.disabled = true;
            _wirePluginActionButton(btn, pid, act, { defaultEphemeral: Boolean(act.params && act.params.action) });
            actWrap.appendChild(btn);
          });
          if (actWrap.childNodes.length) wrap.appendChild(actWrap);
        }
        if (clickable) {
          wrap.tabIndex = 0;
          wrap.setAttribute("role", "button");
          wrap.onclick = () => requestPluginPanel(pid, it.params);
          wrap.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); requestPluginPanel(pid, it.params); } };
        }
        body.appendChild(wrap);
        rowNodes.push({ node: wrap, item: it });
      });

      if (hasFilters || hasSearch) {
        emptyHint = el("div", "pl-empty-filter hidden", currentLang === "en" ? "No matching records" : "无匹配记录");
        body.appendChild(emptyHint);
        applySectionFilter();
      }

      // Optional copyable secret / code box (e.g. TOTP secret or URI after Relay setup)
      if (sec.copy_box && typeof sec.copy_box === "object" && sec.copy_box.value) {
        const cb = sec.copy_box;
        const box = el("div", "pl-copy-box");
        if (cb.label) box.appendChild(el("div", "pl-copy-lbl", String(cb.label)));
        const row = el("div", "pl-copy-row");
        row.appendChild(el("code", "pl-copy-val mono", String(cb.value)));
        const cbtn = el("button", "ck-mini-btn", currentLang === "en" ? "Copy" : "复制");
        cbtn.type = "button";
        cbtn.onclick = async () => {
          try {
            await navigator.clipboard.writeText(String(cb.value));
            cbtn.textContent = currentLang === "en" ? "Copied" : "已复制";
            setTimeout(() => { cbtn.textContent = currentLang === "en" ? "Copy" : "复制"; }, 1400);
          } catch (_) {}
        };
        row.appendChild(cbtn);
        box.appendChild(row);
        if (cb.hint) box.appendChild(el("div", "pl-copy-hint", String(cb.hint)));
        body.appendChild(box);
      }

      // Optional ephemeral interactive form (fields: [{name, label, type, placeholder, value}], params, submit_label)
      if (sec.form && typeof sec.form === "object" && Array.isArray(sec.form.fields) && sec.form.fields.length) {
        const fSpec = sec.form;
        const formEl = document.createElement("form");
        formEl.className = "pl-form";
        const inputs = [];
        fSpec.fields.forEach((field) => {
          if (!field || typeof field !== "object" || !field.name) return;
          const wrap = el("label", "pl-form-field");
          if (field.label) wrap.appendChild(el("span", "pl-form-lbl", String(field.label)));
          const inp = document.createElement("input");
          inp.className = "pl-form-input";
          inp.type = field.type === "password" ? "password" : "text";
          inp.name = String(field.name);
          if (field.placeholder) inp.placeholder = String(field.placeholder);
          if (field.value != null) inp.value = String(field.value);
          inp.autocomplete = field.type === "password" ? "new-password" : "off";
          wrap.appendChild(inp);
          formEl.appendChild(wrap);
          inputs.push(inp);
        });
        const submitBtn = el("button", "pl-act-btn primary pl-form-submit", String(fSpec.submit_label || (currentLang === "en" ? "Submit" : "提交")));
        submitBtn.type = "submit";
        formEl.appendChild(submitBtn);
        formEl.addEventListener("submit", (e) => {
          e.preventDefault();
          const payload = { ...(fSpec.params && typeof fSpec.params === "object" ? fSpec.params : {}) };
          inputs.forEach((inp) => {
            payload[inp.name] = inp.value;
            if (inp.type === "password") inp.value = "";
          });
          submitBtn.disabled = true;
          requestPluginPanel(pid, payload, { ephemeral: true });
        });
        body.appendChild(formEl);
      }

      card.appendChild(body);
      pane.appendChild(card);
    });
    renderedAny = true;
  };

  const hasMarkdown = typeof ev.markdown === "string" && ev.markdown.length > 0;
  if (hasMarkdown) {
    renderItemSpecs();
    renderSections();
  } else {
    renderSections();
    renderItemSpecs();
  }

  // Markdown report body with Expand Reader + Copy + Download .md actions
  if (hasMarkdown) {
    const wrap = el("div", "ck-card pl-md-card");
    const tools = el("div", "pl-md-tools");
    const expandBtn = el("button", "ck-mini-btn", currentLang === "en" ? "Expand" : "放大阅读");
    expandBtn.type = "button";
    expandBtn.title = currentLang === "en" ? "Open in wide reader modal" : "在大弹窗中宽屏阅读";
    expandBtn.onclick = () => {
      const meta = pluginPanelsMeta.find((p) => p.id === pid);
      openMarkdownReader({
        title: ev.subtitle || meta?.title || pid || "Report",
        subtitle: ev.filename || "",
        markdown: ev.markdown,
        filename: ev.filename || `${pid || "report"}.md`,
      });
    };
    const copyBtn = el("button", "ck-mini-btn", currentLang === "en" ? "Copy" : "复制");
    copyBtn.type = "button";
    copyBtn.onclick = async () => {
      try {
        await navigator.clipboard.writeText(ev.markdown);
        copyBtn.textContent = currentLang === "en" ? "Copied" : "已复制";
        setTimeout(() => { copyBtn.textContent = currentLang === "en" ? "Copy" : "复制"; }, 1200);
      } catch (_) {}
    };
    const dlBtn = el("button", "ck-mini-btn", currentLang === "en" ? "Download .md" : "下载 .md");
    dlBtn.type = "button";
    dlBtn.onclick = () => downloadMarkdown(ev.filename || `${pid || "report"}.md`, ev.markdown);
    tools.appendChild(expandBtn);
    tools.appendChild(copyBtn);
    tools.appendChild(dlBtn);
    wrap.appendChild(tools);
    const box = el("div", "pl-md-body md");
    box.innerHTML = renderMarkdown(ev.markdown);
    wireCodeCopies(box);
    wrap.appendChild(box);
    pane.appendChild(wrap);
    renderedAny = true;
  }

  if (!renderedAny) {
    pane.appendChild(el("pre", "diff", JSON.stringify(ev, null, 2)));
  }

  if (paneRoot) {
    paneRoot.scrollTop = viewChanged ? 0 : prevScrollTop;
  }
}
$("toggle-inspector").addEventListener("click", () => {
  if ($("app").classList.contains("insp-open")) closeInspector();
  else openInspector((activeInspectorTab && activeInspectorTab !== "tasks") ? activeInspectorTab : "changes");
});
$("close-inspector").addEventListener("click", closeInspector);
document.addEventListener("click", (e) => {
  if (!e.target.closest(".pl-more-wrap")) _closeAllPluginMoreMenus();
  if (!e.target.closest(".insp-switcher-wrap")) closeInspectorSwitcherMenu();
  if (!e.target.closest(".plan-more-wrap")) {
    $("plan-more-menu")?.classList.add("hidden");
    $("plan-more-btn")?.setAttribute("aria-expanded", "false");
  }
});
$("insp-switcher-btn")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const menu = $("insp-switcher-menu");
  if (!menu) return;
  const opening = menu.classList.contains("hidden");
  if (opening) {
    renderInspectorSwitcherMenu();
    menu.classList.remove("hidden");
    $("insp-switcher-btn").setAttribute("aria-expanded", "true");
  } else {
    closeInspectorSwitcherMenu();
  }
});
$("plan-more-btn")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const menu = $("plan-more-menu");
  if (!menu) return;
  const opening = menu.classList.contains("hidden");
  menu.classList.toggle("hidden", !opening);
  $("plan-more-btn")?.setAttribute("aria-expanded", String(opening));
});
$("plan-more-menu")?.addEventListener("click", () => {
  $("plan-more-menu")?.classList.add("hidden");
  $("plan-more-btn")?.setAttribute("aria-expanded", "false");
});
syncInspectorTabsDOM();

// Composer context ring + consolidated usage & compact popover
function closeTelPopover() {
  $("tel-popover")?.classList.add("hidden");
  $("ctx-pill")?.setAttribute("aria-expanded", "false");
}
$("ctx-pill")?.addEventListener("click", (e) => {
  e.stopPropagation();
  closeModeMenu();
  const pop = $("tel-popover");
  if (!pop) return;
  const open = pop.classList.toggle("hidden") === false;
  $("ctx-pill").setAttribute("aria-expanded", open ? "true" : "false");
  const tpCompact = $("tp-compact-btn");
  if (tpCompact) tpCompact.disabled = isCompacting || busy || !activeSession;
  if (open && ws && ws.readyState === 1) send({ type: "get_cockpit" });
});
$("tp-open-cockpit")?.addEventListener("click", () => { closeTelPopover(); openInspector("cockpit"); });
$("tp-refresh-btn")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const btn = $("tp-refresh-btn");
  if (btn) {
    btn.classList.add("spinning");
    setTimeout(() => btn.classList.remove("spinning"), 700);
  }
  if (ws && ws.readyState === 1) send({ type: "get_cockpit" });
});
$("tp-compact-btn")?.addEventListener("click", () => {
  if (isCompacting || busy || !activeSession) return;
  closeTelPopover();
  send({ type: "compact", focus: "" });
});
document.addEventListener("click", (e) => {
  const wrap = $("tel-wrap");
  if (wrap && !wrap.contains(e.target)) closeTelPopover();
});

// ---------- Cockpit rendering ----------
function gaugeColor(pct) {
  if (pct >= 85) return "var(--err)";
  if (pct >= 70) return "var(--warn)";
  return "var(--ok)";
}
let cockpitViewSession = "__live__";
let cockpitProjectFilter = "__all__";
let cockpitSessionGroups = [];
let cockpitPollTimer = null;

function cacheSummary(cache, en) {
  const count = `${cache.reported_calls ?? 0}/${cache.total_calls ?? 0}`;
  const latest = cache.latest_hit_pct == null ? (en ? "unreported" : "未上报") : `${cache.latest_hit_pct}%`;
  const writes = fmtCompact(cache.total_cache_write || 0);
  const summary = en ? `Cache reporting ${count} · Latest ${latest} · Writes ${writes}`
    : `缓存上报 ${count} · 最近 ${latest} · 累计写入 ${writes}`;
  if (!cache.long_zero_calls) return summary;
  const hints = {
    first_call: ["为首次调用", "first call"], resumed: ["在会话恢复后", "session resumed"],
    model_changed: ["在模型切换后", "model changed"], compacted: ["在上下文压缩后", "context compacted"],
    prefix_changed: ["有系统提示或工具变化", "system or tools changed"],
    long_gap: ["请求间隔较长", "long idle gap"], cache_write: ["有缓存写入", "cache written"],
    unknown: ["暂无线索", "unknown"],
  };
  const hint = (hints[cache.last_zero_hint] || hints.unknown)[en ? 1 : 0];
  return summary + (en ? ` · Zero reads (≥${cache.long_prompt_tokens} tokens) ×${cache.long_zero_calls}, latest clue: ${hint}`
    : ` · 长请求（≥${cache.long_prompt_tokens} tokens）零读取 ${cache.long_zero_calls} 次，最近一次${hint}`);
}

function onCockpit(ev, { fromHistory = false, forceRender = false } = {}) {
  if (!fromHistory && !ev?.viewing_history && ev?.session_id) {
    const changed = activeSession !== ev.session_id;
    if (resumingId || (activeSession && changed)) return;
    selectConversation(ev.session_id, activeWorkspace);
    if (cockpitViewSession === activeSession) cockpitViewSession = "__live__";
    if (changed) { highlight(); renderCockpitToolbar(); }
  }
  if (fromHistory && ev && ev.viewing_history === false) {
    cockpitViewSession = "__live__";
    renderCockpitToolbar();
  }
  if (!fromHistory && !ev?.viewing_history && ev?.session) {
    onTelemetry(ev.session);
  }
  if (!fromHistory && cockpitViewSession !== "__live__") return;
  cockpitData = ev;
  const enabled = ev && ev.enabled !== false;
  $("ck-disabled").classList.toggle("hidden", enabled);
  $("ck-content").classList.toggle("hidden", !enabled);
  $("ctx-pill").classList.toggle("hidden", !enabled);
  const histBanner = $("ckHistBanner");
  if (histBanner) {
    const isHist = Boolean(ev && ev.viewing_history && (!activeSession || ev.session_id !== activeSession));
    histBanner.classList.toggle("hidden", !isHist);
    if (isHist) $("ckHistLabel").textContent = `历史会话：${ev.session_title || ev.session_id || ""}`;
  }
  if (!enabled) return;

  const ctx = ev.context || {}, cache = ev.cache || {}, perf = ev.perf || {}, usage = ev.usage || {};
  const limitSel = $("ckLimitSelect");
  if (limitSel && !ev.viewing_history && ev.context_window_override !== undefined && ev.context_window_override !== null) {
    const ov = String(Math.max(0, Number(ev.context_window_override) || 0));
    if (![...limitSel.options].some((o) => o.value === ov)) {
      const opt = document.createElement("option");
      opt.value = ov;
      opt.textContent = fmtCompact(Number(ov));
      limitSel.appendChild(opt);
    }
    if (limitSel.value !== ov) limitSel.value = ov;
  }
  const pct = Math.max(0, Math.min(100, Number(ctx.pct || 0)));
  const color = gaugeColor(pct);

  // Composer mini context ring + Antigravity-style Context Window & Usage popover
  const pctRounded = Math.round(pct);
  const ctxPill = $("ctx-pill");
  if ($("topCtxPct")) $("topCtxPct").textContent = pctRounded + "%";
  const mrFg = $("topRingFg");
  if (mrFg) {
    mrFg.style.strokeDashoffset = String(56.55 * (1 - pct / 100));
    mrFg.style.stroke = color;
  }
  const hitPct = Number(cache.cumulative_hit_pct || 0);
  const cacheTag = hitPct > 0 ? ` · ${Math.round(hitPct)}% cache` : "";
  if (ctxPill) {
    ctxPill.classList.toggle("show-pct", pct >= 70 || isCompacting);
    ctxPill.classList.toggle("is-warn", pct >= 70 && pct < 85);
    ctxPill.classList.toggle("is-err", pct >= 85);
    ctxPill.title = currentLang === "en"
      ? `Context: ${fmtCompact(ctx.used)} / ${fmtCompact(ctx.limit)} (${pctRounded}%)${cacheTag} — click for details`
      : `上下文：${fmtCompact(ctx.used)} / ${fmtCompact(ctx.limit)} (${pctRounded}%)${cacheTag} — 点击查看明细`;
  }

  const limitNum = Math.max(1, Number(ctx.limit || 200000));
  const seg = ctx.segments || {};
  const sysTok = Number(seg.system || 0) + Number(seg.tools || 0);
  const convTok = Number(seg.assistant || 0) + Number(seg.user || 0);
  const usedTok = Number(ctx.used || (sysTok + convTok));
  const freeTok = seg.free != null ? Math.max(0, Number(seg.free)) : Math.max(0, limitNum - usedTok);
  const sysPct = Math.min(100, (sysTok / limitNum) * 100);
  const convPct = Math.min(Math.max(0, 100 - sysPct), (convTok / limitNum) * 100);

  if ($("tp-ctx-used-pct")) {
    $("tp-ctx-used-pct").textContent = currentLang === "en" ? `${pctRounded}% used` : `${pctRounded}% 已用`;
  }
  if ($("tp-ctx")) {
    $("tp-ctx").textContent = currentLang === "en"
      ? `${fmtCompact(usedTok)} of ${fmtCompact(limitNum)} tokens`
      : `${fmtCompact(usedTok)} / ${fmtCompact(limitNum)} tokens`;
  }
  if ($("tp-seg-sys")) $("tp-seg-sys").style.width = `${sysPct > 0 ? Math.max(1.2, sysPct) : 0}%`;
  if ($("tp-seg-conv")) $("tp-seg-conv").style.width = `${convPct > 0 ? Math.max(1.2, convPct) : 0}%`;
  if ($("tp-seg-sys-val")) $("tp-seg-sys-val").textContent = fmtCompact(sysTok);
  if ($("tp-seg-conv-val")) $("tp-seg-conv-val").textContent = fmtCompact(convTok);
  if ($("tp-seg-free-val")) $("tp-seg-free-val").textContent = fmtCompact(freeTok);
  if ($("tp-bd-sys-row")) {
    $("tp-bd-sys-row").title = currentLang === "en"
      ? `System ${fmtCompact(seg.system || 0)} · Tools ${fmtCompact(seg.tools || 0)}`
      : `系统提示 ${fmtCompact(seg.system || 0)} · 工具与输出 ${fmtCompact(seg.tools || 0)}`;
  }
  if ($("tp-bd-conv-row")) {
    $("tp-bd-conv-row").title = currentLang === "en"
      ? `User ${fmtCompact(seg.user || 0)} · Assistant ${fmtCompact(seg.assistant || 0)}`
      : `用户消息 ${fmtCompact(seg.user || 0)} · 助手回复 ${fmtCompact(seg.assistant || 0)}`;
  }

  // Usage section inside popover (cache ring + session/today/7d + optional local budget rings)
  const _setMiniRing = (fgId, ratioPct, strokeColor) => {
    const fg = $(fgId);
    if (!fg) return;
    const clamped = Math.max(0, Math.min(100, Number(ratioPct || 0)));
    fg.style.strokeDashoffset = String(56.55 * (1 - clamped / 100));
    fg.style.stroke = strokeColor;
  };
  if ($("tp-cache")) {
    const hasHit = cache.cumulative_hit_pct != null;
    $("tp-cache").textContent = hasHit ? `${Math.round(hitPct)}%` : "—";
    _setMiniRing("tp-cache-ring", hasHit ? hitPct : 0, hitPct >= 50 ? "var(--ok)" : (hitPct >= 20 ? "var(--warn)" : "var(--faint)"));
  }
  if ($("tp-cache-sub")) {
    const calls = Number(cache.total_calls || 0);
    const readTok = fmtCompact(cache.total_cache_read || 0);
    $("tp-cache-sub").textContent = calls > 0
      ? (currentLang === "en" ? `${readTok} cached · ${calls} calls` : `${readTok} 命中 · ${calls} 次调用`)
      : (currentLang === "en" ? "No calls yet" : "暂无调用");
  }

  let budgetPrefs = {};
  try { budgetPrefs = JSON.parse(localStorage.getItem("codelet_budget_v1") || "{}") || {}; } catch (_) {}
  const sessLimit = Number(budgetPrefs.sessionCost || 0);
  const sessCost = Number(ev.session?.session?.cost_usd || 0);
  if ($("tp-sess-ring-wrap")) {
    if (sessLimit > 0) {
      const leftPct = Math.max(0, Math.min(100, Math.round((1 - sessCost / sessLimit) * 100)));
      $("tp-sess-ring-wrap").classList.remove("hidden");
      _setMiniRing("tp-sess-ring", leftPct, leftPct <= 15 ? "var(--err)" : (leftPct <= 35 ? "var(--warn)" : "var(--ok)"));
      $("tp-sess-ring-wrap").title = currentLang === "en" ? `${leftPct}% of $${sessLimit} session limit left` : `会话预算 $${sessLimit} 剩余 ${leftPct}%`;
    } else {
      $("tp-sess-ring-wrap").classList.add("hidden");
    }
  }

  const todayU = usage.today || {};
  const todayCost = Number(todayU.cost_usd || 0);
  const todayLimit = Number(budgetPrefs.todayCost || 0);
  if ($("tp-today-val")) {
    if (todayLimit > 0) {
      const leftPct = Math.max(0, Math.min(100, Math.round((1 - todayCost / todayLimit) * 100)));
      $("tp-today-val").textContent = currentLang === "en" ? `${leftPct}% left` : `剩 ${leftPct}%`;
      $("tp-today-ring-wrap")?.classList.remove("hidden");
      _setMiniRing("tp-today-ring", leftPct, leftPct <= 15 ? "var(--err)" : (leftPct <= 35 ? "var(--warn)" : "var(--ok)"));
    } else {
      $("tp-today-val").textContent = fmtUsd(todayCost);
      $("tp-today-ring-wrap")?.classList.add("hidden");
    }
  }
  if ($("tp-today-sub")) {
    const tTok = fmtCompact((todayU.input_tokens || 0) + (todayU.output_tokens || 0));
    $("tp-today-sub").textContent = todayLimit > 0
      ? `${fmtUsd(todayCost)} / $${todayLimit} · ${todayU.calls || 0} calls`
      : `${todayU.calls || 0} calls · ${tTok} tok`;
  }

  const weekU = usage.last_7d || {};
  if ($("tp-week-val")) $("tp-week-val").textContent = fmtUsd(Number(weekU.cost_usd || 0));
  if ($("tp-week-sub")) {
    const wTok = fmtCompact((weekU.input_tokens || 0) + (weekU.output_tokens || 0));
    $("tp-week-sub").textContent = `${weekU.calls || 0} calls · ${wTok} tok`;
  }

  if ($("tp-compact-btn")) {
    $("tp-compact-btn").disabled = isCompacting || busy || !activeSession;
  }

  // Plan A: compact single-line telemetry bar right-aligned beside #ws-chip (zero extra vertical space)
  const compTel = $("composer-telemetry");
  if (compTel) {
    const hasSignal = Boolean(ctx.limit > 0 || cache.total_calls > 0 || sessCost > 0 || todayCost > 0);
    compTel.classList.toggle("hidden", !hasSignal);
    if (hasSignal) {
      const ctxEl = $("ct-ctx");
      if (ctxEl) {
        const pctTxt = ctx.limit > 0 ? `${Math.round(pct)}%` : "";
        ctxEl.textContent = pctTxt;
        ctxEl.classList.toggle("is-warn", pct >= 70 && pct < 88);
        ctxEl.classList.toggle("is-err", pct >= 88);
      }
      const cacheEl = $("ct-cache");
      if (cacheEl) {
        const hitVal = cache.cumulative_hit_pct ?? cache.latest_hit_pct;
        if (hitVal != null && cache.total_calls > 0) {
          const hitRounded = Math.round(Number(hitVal));
          cacheEl.textContent = currentLang === "en" ? `Cache ${hitRounded}%` : `缓存 ${hitRounded}%`;
          cacheEl.classList.toggle("is-ok", hitRounded >= 70);
          cacheEl.classList.toggle("is-warn", hitRounded >= 30 && hitRounded < 70);
        } else {
          cacheEl.textContent = "";
          cacheEl.classList.remove("is-ok", "is-warn");
        }
      }
      const sessEl = $("ct-sess");
      if (sessEl) {
        sessEl.textContent = sessCost > 0 ? fmtUsd(sessCost) : "";
      }
      const todayEl = $("ct-today");
      if (todayEl) {
        todayEl.textContent = todayCost > 0
          ? (currentLang === "en" ? `Today ${fmtUsd(todayCost)}` : `今日 ${fmtUsd(todayCost)}`)
          : "";
      }
    }
  }

  // Idle sleep: skip heavy SVG charts / spend bars DOM redraws when Cockpit tab
  // is closed or in the background; hydrate instantly on next tab activation.
  if (!forceRender && !fromHistory && !isInspectorTabVisible("cockpit")) {
    _pendingCockpitEvent = ev;
    return;
  }
  _pendingCockpitEvent = null;

  // Card 1: Context gauge + 5-segment popover
  $("ckRingFg").style.strokeDashoffset = String(251.33 * (1 - pct / 100));
  $("ckRingFg").style.stroke = color;
  $("ckCtxPct").textContent = pct.toFixed(pct >= 10 ? 0 : 1) + "%";
  $("ckCtxUsed").textContent = fmtCompact(ctx.used);
  $("ckCtxRatio").textContent = `${fmtCompact(ctx.used)} / ${fmtCompact(ctx.limit)}`;
  $("ckCacheHit").textContent = cache.cumulative_hit_pct == null ? "—" : `${cache.cumulative_hit_pct}%`;
  const info = $("ckCacheInfo");
  info.hidden = !cache.total_calls;
  if (cache.total_calls) {
    renderCockpitCacheInfo(info, cache, currentLang === "en");
  } else {
    info.innerHTML = "";
  }
  $("ckUncachedIn").textContent = fmtCompact(cache.latest_uncached_in);
  $("ckLatestOut").textContent = fmtCompact(cache.latest_out);
  $("ckTotIn").textContent = fmtCompact(cache.total_uncached_in);
  $("ckTotCache").textContent = fmtCompact(cache.total_cache_read);
  $("ckTotOut").textContent = fmtCompact(cache.total_out);
  const callsCnt = cache.total_calls || 0;
  const toolsCnt = ctx.total_tool_calls || 0;
  $("ckTotTurns").textContent = `${callsCnt}/${toolsCnt}`;
  $("ckTotTurns").title = currentLang === "en"
    ? `${callsCnt} LLM calls · ${toolsCnt} tool calls`
    : `模型调用 ${callsCnt} 次 · 工具调用 ${toolsCnt} 次`;

  renderContextPopover(ctx);

  // Card 2: Mode sync
  if (ev.mode) syncCockpitMode(ev.mode);

  // Card 3: Latency & speed
  $("ckPerfSamples").textContent = `${perf.samples || 0} calls`;
  $("ckPerfSamples").title = ev.outbound
    ? (currentLang === "en" ? "Peak send queue" : "发送队列峰值") +
      " " + fmtCompact(ev.outbound.peak_bytes) + " / " + fmtCompact(ev.outbound.limit_bytes) + " B"
    : "";
  $("ckLatLatest").textContent = `${fmtMs(perf.latest_ttft_ms)} / ${fmtMs(perf.latest_latency_ms)}`;
  $("ckSpdLatest").textContent = perf.latest_speed_tps != null ? `${perf.latest_speed_tps} tok/s` : "—";
  $("ckLatAvg").textContent = perf.avg_latency_ms != null ? `${fmtMs(perf.avg_latency_ms)} / ${fmtMs(perf.p95_latency_ms)}` : "—";
  $("ckSpdAvg").textContent = perf.avg_speed_tps != null ? `${perf.avg_speed_tps} / ${perf.peak_speed_tps} t/s` : "—";
  renderTrendChart(perf.series || []);

  // "N calls · X tok" as two wrap-able chunks + a token breakdown tooltip.
  function renderSpendSub(node, b) {
    if (!node) return;
    b = b || {};
    const ipt = b.input_tokens || 0, out = b.output_tokens || 0;
    const cr = b.cache_read_tokens || 0, cw = b.cache_write_tokens || 0;
    node.textContent = "";
    node.appendChild(el("span", "", `${b.calls || 0} calls`));
    node.appendChild(el("span", "", `· ${fmtCompact(ipt + out)} tok`));
    const fmt = (n) => Number(n).toLocaleString();
    node.title = currentLang === "en"
      ? `Total ${fmt(ipt + out)} tokens\nInput ${fmt(ipt)} (cache read ${fmt(cr)}, cache write ${fmt(cw)}, uncached ${fmt(Math.max(0, ipt - cr - cw))})\nOutput ${fmt(out)}`
      : `合计 ${fmt(ipt + out)} tokens\n输入 ${fmt(ipt)}（缓存读 ${fmt(cr)}，缓存写 ${fmt(cw)}，未缓存 ${fmt(Math.max(0, ipt - cr - cw))}）\n输出 ${fmt(out)}`;
  }

  // Card 4: Usage & spend (provider-agnostic)
  renderSpendValue($("ckTodaySpend"), usage.today);
  renderSpendSub($("ckTodayCalls"), usage.today);
  renderSpendValue($("ckWeekSpend"), usage.last_7d);
  renderSpendSub($("ckWeekCalls"), usage.last_7d);
  $("ckAllTime").textContent = `累计 ${fmtUsd(usage.all_time?.cost_usd || 0)}`;
  renderSpendVisuals(usage);
  if (typeof renderCockpitAutonomyAudit === "function") {
    renderCockpitAutonomyAudit(ev.autonomy_audit);
  }
}

function renderContextPopover(ctx) {
  const seg = ctx.segments || {};
  const limit = Math.max(1, Number(ctx.limit || 200000));
  $("ckPopTotal").textContent = `${fmtCompact(ctx.used)} / ${fmtCompact(limit)}`;
  const items = [
    ["system", "System prompt", seg.system || 0],
    ["tools", "Tools & outputs", seg.tools || 0],
    ["assistant", "Assistant", seg.assistant || 0],
    ["user", "User messages", seg.user || 0],
    ["free", "Free headroom", seg.free || 0],
  ];
  const stack = $("ckPopStack"); stack.innerHTML = "";
  items.slice(0, 4).forEach(([k, _, v]) => {
    if (v <= 0) return;
    const div = el("div", `pop-seg pop-seg-${k}`);
    div.style.width = `${Math.max(0.5, (v / limit) * 100)}%`;
    stack.appendChild(div);
  });
  const rows = $("ckPopRows"); rows.innerHTML = "";
  items.forEach(([k, label, v]) => {
    const r = el("div", "pop-row");
    const l = el("span", "pop-row-left");
    l.appendChild(el("span", `pop-dot pop-dot-${k}`));
    l.appendChild(el("span", null, label));
    const pct = ((v / limit) * 100).toFixed(1);
    r.appendChild(l);
    r.appendChild(el("span", "mono", `${fmtCompact(v)} (${pct}%)`));
    rows.appendChild(r);
  });
  const toolsBox = $("ckPopTools"); toolsBox.innerHTML = "";
  (ctx.top_tools || []).forEach((t) => toolsBox.appendChild(el("span", "pop-tool-pill", `${t.name} ×${t.count}`)));
}

function renderTrendChart(series) {
  const svg = $("ckTrendSvg");
  const empty = $("ckChartEmpty");
  if (!series || series.length === 0) {
    svg.innerHTML = ""; empty.classList.remove("hidden");
    $("ckChartMax").textContent = ""; $("ckChartSum").textContent = "";
    return;
  }
  empty.classList.add("hidden");
  const key = cockpitChartTab === "latency" ? "latency_s" : cockpitChartTab === "context" ? "context_k" : "speed";
  const unit = cockpitChartTab === "latency" ? "s" : cockpitChartTab === "context" ? "K" : "tok/s";
  const vals = series.map((d) => Number(d[key] || 0));
  const maxV = Math.max(1, ...vals);
  const lastV = vals[vals.length - 1];
  const fmtChartVal = (v) => cockpitChartTab === "latency" ? fmtMs(v * 1000) : `${v.toFixed(1)} ${unit}`;
  $("ckChartMax").textContent = `max ${fmtChartVal(maxV)}`;
  $("ckChartSum").textContent = `latest ${fmtChartVal(lastV)}`;

  const W = 320, H = 96, padT = 22, padB = 8, padX = 8;
  const stepX = vals.length > 1 ? (W - padX * 2) / (vals.length - 1) : 0;
  const pts = vals.map((v, i) => {
    const x = vals.length > 1 ? padX + i * stepX : W / 2;
    const y = padT + (1 - v / maxV) * (H - padT - padB);
    return [x, y];
  });
  const line = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const area = `${pts[0][0].toFixed(1)},${H - padB} ${line} ${pts[pts.length - 1][0].toFixed(1)},${H - padB}`;
  const dots = pts.map(([x, y]) => `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="2.6" fill="var(--accent)"/>`).join("");
  svg.innerHTML =
    `<polygon points="${area}" fill="var(--accent)" opacity="0.14"/>` +
    `<polyline points="${line}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>` +
    dots;
}

// Cost provenance: "provider" = billed amount reported by the relay, "estimate" =
// price table, "mixed", "partial" (some calls unpriced), "none" (nothing priced).
function costBasisLabel(basis, long = false) {
  const en = currentLang === "en";
  const L = {
    provider: en ? ["billed", "Billed amount reported by the provider"] : ["实际", "中转站返回的实际计费金额"],
    estimate: en ? ["est.", "Estimated from the model price table"] : ["估算", "按模型价格表估算（服务商未返回计费金额）"],
    mixed: en ? ["partly est.", "Part billed by the provider, part estimated from the price table"] : ["含估算", "部分为中转站实际计费，部分按价格表估算"],
    partial: en ? ["incomplete", "Some calls have no price (model missing from the price table) and are counted as $0"] : ["部分无定价", "部分调用的模型没有定价，按 $0 计入，实际花费更高"],
    none: en ? ["unpriced", "No price available for these calls"] : ["无定价", "这些调用没有可用的定价"],
  }[basis];
  if (!L) return "";
  return long ? L[1] : L[0];
}
function fmtCostWithBasis(cost, basis) {
  if (cost == null || basis === "none") return "—";
  const v = fmtUsd(cost);
  return basis === "provider" || !basis ? v : "≈" + v;
}
function renderSpendValue(node, bucket) {
  if (!node) return;
  const b = bucket || {};
  node.textContent = "";
  const basis = b.cost_basis || "";
  node.appendChild(document.createTextNode(basis === "none" ? "—" : fmtUsd(b.cost_usd || 0)));
  const short = costBasisLabel(basis);
  if (short) {
    const chip = el("span", "cost-chip " + basis, short);
    chip.title = costBasisLabel(basis, true);
    node.appendChild(chip);
  }
}
function renderSpendVisuals(usage) {
  const daily = usage.daily_7d || [];
  const bars = $("ckDailyBars"); bars.innerHTML = "";
  const field = cockpitSpendUnit === "tokens" ? "tokens" : "cost_usd";
  const maxD = Math.max(1e-9, ...daily.map((d) => Number(d[field] || 0)));
  daily.forEach((d) => {
    const col = el("div", "daily-col" + (d.is_today ? " today" : ""));
    const val = Number(d[field] || 0);
    col.title = `${d.date}: ${fmtUsd(d.cost_usd)} · ${fmtCompact(d.tokens)} tok (${d.calls} calls)`;
    const track = el("div", "daily-bar-track");
    const bar = el("div", "daily-bar");
    bar.style.height = val > 0 ? `${Math.max(8, Math.round((val / maxD) * 100))}%` : "2px";
    track.appendChild(bar);
    col.appendChild(track);
    col.appendChild(el("span", "daily-day mono", d.date.slice(3)));
    bars.appendChild(col);
  });

  const models = usage.models_7d || [];
  $("ckModelCnt").textContent = `${models.length} 模型`;
  const mbox = $("ckModelList"); mbox.innerHTML = "";
  if (!models.length) { mbox.appendChild(el("div", "muted", "暂无模型记录")); return; }
  const maxM = Math.max(1e-9, ...models.map((m) => Number(m[field] || 0)));
  models.forEach((m) => {
    const row = el("div", "ck-mrow");
    const top = el("div", "ck-mrow-top");
    top.appendChild(el("span", "ck-mname mono", m.model));
    const unpriced = field !== "tokens" && m.cost_basis === "none";
    const vText = field === "tokens" ? fmtCompact(m.tokens) : (unpriced ? "—" : fmtCostWithBasis(m.cost_usd, m.cost_basis));
    const vEl = el("span", "mono muted", vText);
    if (field !== "tokens") vEl.title = costBasisLabel(m.cost_basis, true);
    top.appendChild(vEl);
    const bar = el("div", "ck-mbar");
    const fill = el("div", "ck-mfill");
    fill.style.width = `${Math.max(3, Math.round((Number(m[field] || 0) / maxM) * 100))}%`;
    bar.appendChild(fill);
    row.appendChild(top); row.appendChild(bar);
    mbox.appendChild(row);
  });
}

function syncCockpitMode(mode) {
  const b = $("ckModeBadge");
  if (b) { b.textContent = mode.toUpperCase(); b.dataset.mode = mode; }
  const desc = $("ckModeDesc");
  if (desc) desc.textContent = MODE_DESC[mode] || "";
  document.querySelectorAll("#ckModeSeg .seg-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === mode));
}
function syncCockpitEffort(effort) {
  const b = $("ckEffortBadge");
  if (b) { b.textContent = effort.toUpperCase(); b.dataset.effort = effort; }
  document.querySelectorAll("#ckEffortSeg .seg-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.effort === effort));
}

// Cockpit controls wiring
function renderCockpitToolbar() {
  const projSel = $("ckProjectSelect");
  const sessSel = $("ckSessionSelect");
  if (!projSel || !sessSel) return;

  const namedGroups = cockpitSessionGroups.filter((g) => g.workspace);
  const allGroups = cockpitSessionGroups;
  const prevProj = cockpitProjectFilter;
  projSel.innerHTML = "";
  const optAll = document.createElement("option");
  optAll.value = "__all__";
  optAll.textContent = `全部项目 (${namedGroups.length || allGroups.length})`;
  projSel.appendChild(optAll);
  allGroups.forEach((g) => {
    const val = g.workspace || "__other__";
    const o = document.createElement("option");
    o.value = val;
    o.textContent = `${g.name || "Other"} (${(g.sessions || []).length})`;
    projSel.appendChild(o);
  });
  const validProj = [...projSel.options].some((o) => o.value === prevProj) ? prevProj : "__all__";
  cockpitProjectFilter = validProj;
  projSel.value = validProj;

  const curWsName = ($("ws-name")?.textContent || "").trim();
  const prevSess = (activeSession && cockpitViewSession === activeSession) ? "__live__" : cockpitViewSession;
  cockpitViewSession = prevSess;
  sessSel.innerHTML = "";

  // Locate activeSession in the grouped session list so we never render duplicate entries
  let activeEntry = null, activeGroup = null;
  if (activeSession) {
    for (const g of allGroups) {
      const hit = (g.sessions || []).find((r) => r.id === activeSession);
      if (hit) { activeEntry = hit; activeGroup = g; break; }
    }
  }
  const showProjSuffix = validProj === "__all__";
  const liveOpt = document.createElement("option");
  liveOpt.value = "__live__";
  if (activeEntry) {
    const activeTitle = (activeEntry.title || activeEntry.summary || activeEntry.id).slice(0, 28);
    liveOpt.textContent = (showProjSuffix && activeGroup?.name) ? `${activeTitle} (${activeGroup.name})` : activeTitle;
  } else {
    liveOpt.textContent = (showProjSuffix && curWsName && curWsName !== "—") ? `当前对话 (${curWsName})` : "当前对话";
  }
  sessSel.appendChild(liveOpt);

  const visibleGroups = validProj === "__all__"
    ? allGroups
    : allGroups.filter((g) => (g.workspace || "__other__") === validProj);
  visibleGroups.forEach((g) => {
    (g.sessions || []).forEach((r) => {
      if (activeSession && r.id === activeSession) return;
      const o = document.createElement("option");
      o.value = r.id;
      const title = (r.title || r.summary || r.id).slice(0, 28);
      o.textContent = (showProjSuffix && g.name) ? `${title} (${g.name})` : title;
      sessSel.appendChild(o);
    });
  });

  if ([...sessSel.options].some((o) => o.value === prevSess)) {
    sessSel.value = prevSess;
  } else {
    cockpitViewSession = "__live__";
    sessSel.value = "__live__";
  }
}

async function refreshCockpitData({ manual = false, reloadList = false } = {}) {
  const btn = $("ckRefreshBtn");
  if (manual && btn) btn.classList.add("spinning");
  try {
    if (reloadList) await loadSessions();
    if (cockpitViewSession === "__live__") {
      if (ws && ws.readyState === 1) send({ type: "get_cockpit" });
      else {
        const snap = await safe("/api/cockpit");
        if (snap) onCockpit(snap);
      }
    } else {
      const snap = await safe("/api/cockpit?session_id=" + encodeURIComponent(cockpitViewSession));
      if (snap && !snap.error) onCockpit(snap, { fromHistory: true });
    }
  } finally {
    if (manual && btn) setTimeout(() => btn.classList.remove("spinning"), 380);
  }
}

let _gitChangesDebounceTimer = 0;
function scheduleGitChangesRefresh() {
  if (_gitChangesDebounceTimer) return;
  _gitChangesDebounceTimer = setTimeout(() => {
    _gitChangesDebounceTimer = 0;
    loadGitChanges();
  }, 450);
}

function resetCockpitPoller() {
  if (cockpitPollTimer) { clearInterval(cockpitPollTimer); cockpitPollTimer = null; }
  const ms = Number($("ckPollSelect")?.value || 0);
  if (ms >= 1000) {
    cockpitPollTimer = setInterval(() => {
      if (document.hidden) return;
      const cockpitOpen = $("app").classList.contains("insp-open") && activeInspectorTab === "cockpit";
      const telPopOpen = Boolean($("tel-popover") && !$("tel-popover").classList.contains("hidden"));
      // Only poll when telemetry UI is actually visible; turn_done pushes updates otherwise.
      if (cockpitOpen || telPopOpen) {
        refreshCockpitData({ manual: false, reloadList: false });
      }
    }, ms);
  }
}

$("ckProjectSelect")?.addEventListener("change", () => {
  cockpitProjectFilter = $("ckProjectSelect").value || "__all__";
  renderCockpitToolbar();
  if (cockpitViewSession === "__live__") refreshCockpitData();
});
$("ckSessionSelect")?.addEventListener("change", () => {
  cockpitViewSession = $("ckSessionSelect").value || "__live__";
  refreshCockpitData({ manual: true });
});
$("ckBackLive")?.addEventListener("click", () => {
  cockpitViewSession = "__live__";
  if ($("ckSessionSelect")) $("ckSessionSelect").value = "__live__";
  refreshCockpitData({ manual: true });
});
$("ckPollSelect")?.addEventListener("change", () => {
  try { localStorage.setItem("codelet_ck_poll", $("ckPollSelect").value); } catch (_) {}
  resetCockpitPoller();
});
$("ckRefreshBtn")?.addEventListener("click", () => refreshCockpitData({ manual: true, reloadList: true }));
try {
  const savedPoll = localStorage.getItem("codelet_ck_poll");
  if (savedPoll != null && $("ckPollSelect")) $("ckPollSelect").value = savedPoll;
} catch (_) {}
resetCockpitPoller();

$("ckRingTrigger").addEventListener("click", () => $("ckRingAnchor").classList.toggle("pinned"));
document.addEventListener("click", (e) => {
  if (!$("ckRingAnchor").contains(e.target)) $("ckRingAnchor").classList.remove("pinned");
});
$("ckLimitSelect").addEventListener("change", (e) => send({ type: "set_context_limit", limit: Number(e.target.value) }));
$("ckCompactBtn").addEventListener("click", () => {
  if (isCompacting) return;
  send({ type: "compact", focus: "" });
});
document.querySelectorAll("#ckModeSeg .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const m = btn.dataset.mode;
    if (m && m !== activeMode) { updateModeUI(m); send({ type: "set_mode", mode: m }); }
  });
});
document.querySelectorAll("#ckEffortSeg .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const ef = btn.dataset.effort;
    if (ef && ef !== activeEffort) { updateEffortUI(ef); send({ type: "set_effort", effort: ef }); }
  });
});
document.querySelectorAll(".ck-pill").forEach((btn) => {
  btn.addEventListener("click", () => {
    const cmd = btn.dataset.qcmd || "";
    if (cmd === "/btw") { openInspector("btw"); return; }
    if (cmd === "/diff") { openInspector("changes"); return; }
    if (cmd === "/compact") { if (!isCompacting) send({ type: "compact", focus: "" }); return; }
    if (cmd === "/export") { send({ type: "slash", line: cmd }); return; }
    $("input").value = cmd + " "; $("input").focus();
  });
});
document.querySelectorAll("#ckChartTabs .ck-tab").forEach((b) => {
  b.addEventListener("click", () => {
    cockpitChartTab = b.dataset.chart;
    document.querySelectorAll("#ckChartTabs .ck-tab").forEach((x) => x.classList.toggle("active", x === b));
    if (cockpitData?.perf) renderTrendChart(cockpitData.perf.series || []);
  });
});
document.querySelectorAll("#ckSpendUnit .ck-tab").forEach((b) => {
  b.addEventListener("click", () => {
    cockpitSpendUnit = b.dataset.unit;
    document.querySelectorAll("#ckSpendUnit .ck-tab").forEach((x) => x.classList.toggle("active", x === b));
    if (cockpitData?.usage) renderSpendVisuals(cockpitData.usage);
  });
});
document.querySelectorAll("[data-ck-toggle]").forEach((btn) => {
  const key = btn.dataset.ckToggle;
  const card = btn.closest(".ck-card");
  try {
    const saved = localStorage.getItem("codelet_ck_" + key);
    if (saved === "1" || (saved === null && key === "mode")) card.classList.add("collapsed");
  } catch (_) {}
  btn.addEventListener("click", () => {
    const col = card.classList.toggle("collapsed");
    try { localStorage.setItem("codelet_ck_" + key, col ? "1" : "0"); } catch (_) {}
  });
});

// ---------- Side /btw panel ----------
function clearBtwUI() {
  btwItems.clear();
  btwLocalUrls.forEach(releaseBlob);
  btwLocalUrls.clear();
  $("btw-messages").innerHTML =
    '<div class="btw-empty"><p><b>/btw 独立侧栏提问</b></p>' +
    '<p class="muted">随时顺嘴问旁枝问题，绝不污染主对话上下文；即使主任务正在运行中也可以并发提问。</p></div>';
}
function onBtwStart(ev) {
  autoWakeInspectorTab("btw", { forceFocus: true });
  const box = $("btw-messages");
  box.querySelector(".btw-empty")?.remove();
  const u = el("div", "btw-item user");
  const qText = (ev.question || "").trim();
  const atts = Array.isArray(ev.attachments) ? ev.attachments : [];
  if (qText || !atts.length) {
    u.appendChild(el("div", "btw-bub", qText || "(sent attachments)"));
  }
  if (atts.length) {
    const attBox = el("div", "btw-att");
    atts.forEach((att) => {
      const localUrl = att.path ? btwLocalUrls.get(att.path) : "";
      if (att.is_image && localUrl) {
        const im = document.createElement("img");
        im.src = localUrl;
        im.alt = att.name || "image";
        attBox.appendChild(im);
      } else {
        attBox.appendChild(el("span", "file", att.name || "file"));
      }
    });
    u.appendChild(attBox);
  }
  box.appendChild(u);
  const a = el("div", "btw-item assistant");
  const bub = el("div", "btw-bub md", "…");
  a.appendChild(bub);
  box.appendChild(a);
  btwItems.set(ev.id, { bub, text: "" });
  box.scrollTop = box.scrollHeight;
}
function onBtwDelta(ev) {
  const slot = btwItems.get(ev.id);
  if (!slot) return;
  slot.text += ev.text;
  if (slot._raf) return;
  slot._raf = requestAnimationFrame(() => {
    slot._raf = 0;
    const box = $("btw-messages");
    const wasBottom = box ? (box.scrollHeight - box.scrollTop - box.clientHeight <= 28) : true;
    slot.bub.innerHTML = renderMarkdown(slot.text);
    wireCodeCopies(slot.bub);
    if (box && wasBottom) box.scrollTop = box.scrollHeight;
  });
}
function onBtwDone(ev) {
  const slot = btwItems.get(ev.id);
  if (!slot) return;
  if (slot._raf) { cancelAnimationFrame(slot._raf); slot._raf = 0; }
  if (ev.text && !slot.text) slot.text = ev.text;
  if (slot.text) {
    slot.bub.innerHTML = renderMarkdown(slot.text);
    wireCodeCopies(slot.bub);
  }
}
function onBtwError(ev) {
  const slot = btwItems.get(ev.id);
  if (slot) slot.bub.textContent = "Error: " + (ev.message || "failed");
}
async function uploadBtwFiles(fileList) {
  const sid = activeSession;
  if (!sid || resumingId || !connectionId) return;
  const files = [...fileList];
  if (!files.length) return;
  const fd = new FormData();
  files.forEach((f) => fd.append("files", f));
  let res;
  try {
    const response = await workspaceFetch("/api/upload", { method: "POST", body: fd });
    if (!response.ok) throw new Error("Upload failed");
    res = await response.json();
  } catch (_) {
    showAppToast(currentLang === "en" ? "Upload failed" : "附件上传失败", "warn");
    return;
  }
  const target = sid === activeSession ? btwAttachments : stagedBtwFiles.get(sid) || [];
  (res.files || []).forEach((sv, i) => target.push({ ...sv, url: trackBlobUrl(files[i]) }));
  if (sid !== activeSession) { stagedBtwFiles.set(sid, target); return; }
  renderBtwAttachments();
  $("btw-input")?.focus();
}
function renderBtwAttachments() {
  const box = $("btw-attachments");
  if (!box) return;
  box.innerHTML = "";
  btwAttachments.forEach((a, idx) => {
    const chip = el("div", "att-chip");
    if (a.is_image && a.url) { const im = document.createElement("img"); im.src = a.url; chip.appendChild(im); }
    chip.appendChild(el("span", null, a.name));
    const x = el("span", "x", "×");
    x.onclick = () => { discardUploads(btwAttachments.splice(idx, 1)); renderBtwAttachments(); };
    chip.appendChild(x);
    box.appendChild(chip);
  });
}
function sendBtwQuestion(q, atts = []) {
  atts.forEach((a) => { if (a.path && a.url) btwLocalUrls.set(a.path, a.url); });
  send({
    type: "btw_ask", session_id: activeSession, workspace: activeWorkspace,
    text: q,
    include_context: $("btw-ctx").checked,
    attachments: atts.map((a) => ({ name: a.name, path: a.path, is_image: Boolean(a.is_image) })),
  });
}
function resizeBtwInput() {
  const el = $("btw-input");
  if (!el) return;
  el.style.height = "auto";
  if (!el.value) {
    el.style.height = "";
    el.style.overflowY = "hidden";
    return;
  }
  const h = Math.min(el.scrollHeight, 140);
  el.style.height = h + "px";
  el.style.overflowY = el.scrollHeight > 140 ? "auto" : "hidden";
}
function submitBtw() {
  const q = $("btw-input").value.trim();
  const atts = btwAttachments.slice();
  if (!q && !atts.length) return;
  if (!connectionId || resumingId || ws?.readyState !== 1) return;
  $("btw-input").value = "";
  resizeBtwInput();
  btwAttachments = [];
  renderBtwAttachments();
  sendBtwQuestion(q, atts);
}
$("btw-form").addEventListener("submit", (e) => { e.preventDefault(); submitBtw(); });
$("btw-attach")?.addEventListener("click", () => $("btw-file-input")?.click());
$("btw-file-input")?.addEventListener("change", (e) => { uploadBtwFiles(e.target.files); e.target.value = ""; });
$("btw-input").addEventListener("paste", (e) => {
  const files = extractClipboardFiles(e);
  if (files.length) { e.preventDefault(); uploadBtwFiles(files); }
});
$("btw-input").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submitBtw(); }
});
$("btw-clear").addEventListener("click", () => send({ type: "btw_clear" }));

// ---------- Live Tasks (TodoWrite) ----------
let currentTodos = [];
function saveTodos(nextList) {
  currentTodos = nextList.map((t) => ({
    content: t.content,
    status: t.status || "pending",
    activeForm: t.activeForm || "",
  }));
  renderTodos(currentTodos);
  send({ type: "set_todos", todos: currentTodos });
}
let completedTodoBatches = [];
let _todoDoneTimer = 0;
let _todoExpanded = false;
let _todoHovered = false;
let _todoAutoHidePending = false;

function _scheduleTodoAutoHide() {
  clearTimeout(_todoDoneTimer);
  _todoDoneTimer = 0;
  _todoAutoHidePending = true;
  if (_todoHovered || _todoExpanded) return;
  _todoDoneTimer = setTimeout(() => {
    _todoDoneTimer = 0;
    if (_todoHovered || _todoExpanded) return;
    _todoAutoHidePending = false;
    const bar = $("todo-bar");
    if (bar) {
      bar.classList.add("hidden");
      bar.classList.remove("all-done", "is-expanded");
    }
    $("tb-sheet")?.classList.add("hidden");
    $("tb-head")?.setAttribute("aria-expanded", "false");
  }, 6000);
}

function setTodoSheetOpen(open) {
  _todoExpanded = Boolean(open);
  const bar = $("todo-bar");
  const sheet = $("tb-sheet");
  const head = $("tb-head");
  if (bar) bar.classList.toggle("is-expanded", _todoExpanded);
  if (sheet) sheet.classList.toggle("hidden", !_todoExpanded);
  if (head) head.setAttribute("aria-expanded", String(_todoExpanded));
  if (!_todoExpanded && _todoAutoHidePending) _scheduleTodoAutoHide();
}

function openInChatTodos() {
  const bar = $("todo-bar");
  if (!bar) return;
  if (!currentTodos.length && !completedTodoBatches.length) {
    showToast(currentLang === "en" ? "No active task checklist in this chat" : "当前对话暂无任务清单", { level: "info" });
    return;
  }
  clearTimeout(_todoDoneTimer);
  _todoDoneTimer = 0;
  _todoAutoHidePending = false;
  bar.classList.remove("hidden");
  setTodoSheetOpen(true);
}

function formatActiveTodoSummary(t) {
  if (!t) return "";
  const content = String(t.content || "").trim();
  const active = String(t.activeForm || t.active_form || "").trim();
  if (!active) return content;
  if (!content) return active;
  if (content.startsWith(active) && content.length > active.length) return content;
  if (active.length < content.length * 0.65 && content.length - active.length >= 6) return content;
  return active;
}

function renderTodos(todos, completedBatches = undefined, justCompleted = 0) {
  const list = Array.isArray(todos) ? todos : [];
  currentTodos = list;
  if (Array.isArray(completedBatches)) {
    completedTodoBatches = completedBatches;
  }
  const done = list.filter((t) => t.status === "completed").length;
  const allDone = list.length > 0 && done === list.length;
  const active = list.find((t) => t.status === "in_progress");
  const hasHistory = completedTodoBatches.length > 0;

  const progressLbl = $("tasks-progress-lbl");
  if (progressLbl) {
    progressLbl.textContent = list.length
      ? (currentLang === "en" ? `${done} of ${list.length} completed` : `已完成 ${done} / ${list.length}`)
      : (currentLang === "en" ? "No active checklist" : "当前无进行中任务");
  }
  const fillEl = $("tasks-fill");
  if (fillEl) {
    fillEl.style.width = list.length
      ? `${Math.round((done / list.length) * 100)}%`
      : (justCompleted > 0 ? "100%" : "0%");
  }
  const acts = $("tasks-acts");
  if (acts) acts.classList.toggle("hidden", !list.length && !hasHistory);
  const doneBtn = $("tasks-complete-all");
  if (doneBtn) doneBtn.classList.toggle("hidden", !list.length || allDone);

  // In-chat expandable bar above composer: auto-collapses & fades out 6s after completion (pauses on hover/open).
  const bar = $("todo-bar");
  clearTimeout(_todoDoneTimer);
  _todoDoneTimer = 0;
  _todoAutoHidePending = false;
  if (!list.length && justCompleted > 0) {
    bar.classList.remove("hidden");
    bar.classList.add("all-done");
    $("tb-text").textContent = currentLang === "en" ? "All tasks completed" : "全部任务已完成";
    $("tb-count").textContent = `${justCompleted}/${justCompleted}`;
    setTodoSheetOpen(false);
    _scheduleTodoAutoHide();
  } else if (!list.length) {
    setTodoSheetOpen(false);
    bar.classList.add("hidden");
    bar.classList.remove("all-done");
  } else {
    bar.classList.remove("hidden");
    bar.classList.toggle("all-done", allDone);
    $("tb-text").textContent = active ? formatActiveTodoSummary(active) : (allDone ? (currentLang === "en" ? "All tasks completed" : "全部任务已完成") : list[0].content);
    $("tb-count").textContent = `${done}/${list.length}`;
    if (allDone) {
      setTodoSheetOpen(false);
      _scheduleTodoAutoHide();
    }
  }

  const ul = $("tasks-list"); ul.innerHTML = "";
  if (!list.length) {
    ul.appendChild(el("li", "muted", currentLang === "en"
      ? "When the agent plans multi-step work via todo_write, steps appear live here."
      : "Agent 使用 todo_write 拆解多步任务时，进度会实时显示在这里。"));
  } else {
    list.forEach((t, idx) => {
      const li = el("li", `task-row ${t.status || "pending"}`);
      li.title = t.status === "completed"
        ? (currentLang === "en" ? "Click to mark pending" : "点击恢复为待办")
        : (currentLang === "en" ? "Click to mark completed" : "点击勾选为已完成");
      const ic = el("span", "task-st");
      if (t.status === "completed") ic.innerHTML = SVG_CHECK;
      else if (t.status === "in_progress") ic.textContent = "●";
      else ic.textContent = "○";
      li.appendChild(ic);
      li.appendChild(el("span", null, t.content || t.activeForm || ""));
      li.addEventListener("click", () => {
        const next = currentTodos.map((item, i) => (
          i === idx
            ? { ...item, status: item.status === "completed" ? "pending" : "completed" }
            : item
        ));
        saveTodos(next);
      });
      ul.appendChild(li);
    });
  }

  // Render collapsed "Recently completed" history (persisted up to 5 batches per session)
  const parent = ul.parentElement;
  if (parent) {
    let histBox = parent.querySelector(".tasks-history");
    if (!hasHistory) {
      if (histBox) histBox.remove();
    } else {
      const wasOpen = histBox ? histBox.open : false;
      if (!histBox) {
        histBox = document.createElement("details");
        histBox.className = "tasks-history";
        parent.appendChild(histBox);
      }
      histBox.open = wasOpen;
      histBox.innerHTML = "";
      const sum = document.createElement("summary");
      sum.className = "tasks-history-sum";
      sum.textContent = currentLang === "en"
        ? `Recently completed (${completedTodoBatches.length})`
        : `最近已完成（${completedTodoBatches.length} 批）`;
      histBox.appendChild(sum);

      const wrap = el("div", "tasks-history-body");
      completedTodoBatches.forEach((batch) => {
        const items = Array.isArray(batch.items) ? batch.items : [];
        if (!items.length) return;
        const grp = el("div", "tasks-hist-batch");
        const tsStr = batch.ts ? fmtFullDateTime(batch.ts) : "";
        const headText = currentLang === "en"
          ? `${tsStr ? tsStr + " · " : ""}${items.length} done`
          : `${tsStr ? tsStr + " · " : ""}完成 ${items.length} 项`;
        grp.appendChild(el("div", "tasks-hist-head mono", headText));
        items.forEach((it) => {
          const row = el("div", "tasks-hist-item");
          const ic = el("span", "task-st");
          ic.innerHTML = SVG_CHECK;
          row.appendChild(ic);
          row.appendChild(el("span", null, it.content || ""));
          grp.appendChild(row);
        });
        wrap.appendChild(grp);
      });
      histBox.appendChild(wrap);
    }
  }
}
$("tb-head")?.addEventListener("click", (e) => {
  if (e.target.closest("#tb-clear")) return;
  setTodoSheetOpen(!_todoExpanded);
});
$("tb-head")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setTodoSheetOpen(!_todoExpanded); }
});
$("todo-bar")?.addEventListener("mouseenter", () => {
  _todoHovered = true;
  clearTimeout(_todoDoneTimer);
  _todoDoneTimer = 0;
});
$("todo-bar")?.addEventListener("mouseleave", () => {
  _todoHovered = false;
  if (_todoAutoHidePending && !_todoExpanded) _scheduleTodoAutoHide();
});
$("tb-clear")?.addEventListener("click", (e) => {
  e.stopPropagation();
  setTodoSheetOpen(false);
  saveTodos([]);
});
$("tasks-complete-all")?.addEventListener("click", () => {
  saveTodos(currentTodos.map((t) => ({ ...t, status: "completed" })));
});
$("tasks-clear")?.addEventListener("click", () => {
  completedTodoBatches = [];
  setTodoSheetOpen(false);
  renderTodos([], []);
  send({ type: "set_todos", todos: [], clear_history: true });
});

// ---------- Git Changes & Diff ----------
let _gitFilesCollapsed = false;
function _syncGitFilesToggle(fileCount = 0) {
  const ul = $("git-files");
  const btn = $("git-files-toggle");
  const hasDiff = !$("git-diff-wrap")?.classList.contains("hidden");
  if (!hasDiff || fileCount <= 0) _gitFilesCollapsed = false;
  if (ul) ul.classList.toggle("is-collapsed", _gitFilesCollapsed);
  if (btn) {
    btn.classList.toggle("hidden", !hasDiff || fileCount <= 0);
    btn.textContent = _gitFilesCollapsed
      ? (currentLang === "en" ? `Files (${fileCount}) ▾` : `展开 ${fileCount} 文件 ▾`)
      : (currentLang === "en" ? "Hide list ▴" : "收起列表 ▴");
  }
}
let _lastGitFileCount = 0;
async function loadGitChanges() {
  const data = await safe("/api/git/changes");
  const ul = $("git-files"); ul.innerHTML = "";
  if (!data || !data.is_git) {
    _lastGitFileCount = 0;
    $("git-branch").textContent = "not a git repo";
    setInspectorBadge("changes", 0);
    ul.appendChild(el("li", "muted", "Current workspace is not a Git repository."));
    $("git-diff-wrap").classList.add("hidden");
    _syncGitFilesToggle(0);
    return;
  }
  $("git-branch").textContent = data.branch || "HEAD";
  const files = data.files || [];
  _lastGitFileCount = files.length;
  setInspectorBadge("changes", files.length);
  if (!files.length) {
    ul.appendChild(el("li", "muted", "Working tree clean — no modified files."));
    $("git-diff-wrap").classList.add("hidden");
    _syncGitFilesToggle(0);
    return;
  }
  files.forEach((f) => {
    const li = el("li", "git-file" + (f.path === activeDiffPath ? " active" : ""));
    li.appendChild(el("span", `gf-code ${f.status}`, f.code));
    li.appendChild(el("span", "gf-path", f.path));
    if (typeof isPreviewableArtifactPath === "function" && isPreviewableArtifactPath(f.path)) {
      const prevBtn = el("button", "gf-prev-btn", currentLang === "en" ? "Preview" : "预览");
      prevBtn.type = "button";
      prevBtn.title = currentLang === "en" ? "Open in Artifacts preview" : "在产物栏中预览";
      prevBtn.onclick = (e) => {
        e.stopPropagation();
        openFileArtifact(f.path, { pin: true, wake: true });
      };
      li.appendChild(prevBtn);
    }
    const stat = el("span", "gf-stat");
    if (f.added) stat.appendChild(el("span", "gf-add", `+${f.added}`));
    if (f.deleted) stat.appendChild(el("span", "gf-del", `-${f.deleted}`));
    li.appendChild(stat);
    li.onclick = () => openGitDiff(f.path);
    ul.appendChild(li);
  });
  _syncGitFilesToggle(files.length);
}
async function openGitDiff(path) {
  activeDiffPath = path;
  document.querySelectorAll(".git-file").forEach((li) => li.classList.toggle("active", li.querySelector(".gf-path")?.textContent === path));
  const r = await safe("/api/git/diff?path=" + encodeURIComponent(path));
  $("git-diff-path").textContent = path;
  const pre = $("git-diff-pre"); pre.innerHTML = "";
  ((r && r.diff) || "(no diff)").split("\n").forEach((line) => {
    let cls = "";
    if (line.startsWith("+") && !line.startsWith("+++")) cls = "add";
    else if (line.startsWith("-") && !line.startsWith("---")) cls = "del";
    pre.appendChild(el("span", cls, line + "\n"));
  });
  $("git-diff-wrap").classList.remove("hidden");
  _syncGitFilesToggle(_lastGitFileCount);
}
$("git-refresh").addEventListener("click", loadGitChanges);
$("git-files-toggle")?.addEventListener("click", () => {
  _gitFilesCollapsed = !_gitFilesCollapsed;
  _syncGitFilesToggle(_lastGitFileCount);
});
$("git-diff-close").addEventListener("click", () => {
  activeDiffPath = "";
  $("git-diff-wrap").classList.add("hidden");
  _syncGitFilesToggle(_lastGitFileCount);
});

function renderCockpitCacheInfo(container, cache, en) {
  if (!container) return;
  const c = cache || {};
  container.innerHTML = "";
  container.title = cacheSummary(c, en);

  const pills = el("div", "ck-cache-pills");
  const total = Number(c.total_calls || 0);
  const reported = Number(c.reported_calls || 0);
  const latest = c.latest_hit_pct;
  const writeTok = Number(c.total_cache_write || 0);

  if (latest != null) {
    const p = el("span", "ck-cache-pill mono");
    const cls = latest >= 70 ? "ok" : (latest >= 30 ? "warn" : "low");
    p.classList.add(cls);
    p.textContent = en ? `Last ${latest}%` : `最近 ${latest}%`;
    pills.appendChild(p);
  }
  if (writeTok > 0) {
    const p = el("span", "ck-cache-pill mono");
    p.textContent = en ? `Write ${fmtCompact(writeTok)}` : `写入 ${fmtCompact(writeTok)}`;
    pills.appendChild(p);
  }
  const repPill = el("span", "ck-cache-pill mono muted");
  repPill.textContent = en
    ? `Reported ${reported}/${total}`
    : (reported > 0 ? `上报 ${reported}/${total}` : `未上报 0/${total}`);
  pills.appendChild(repPill);
  container.appendChild(pills);

  const longZero = Number(c.long_zero_calls || 0);
  if (longZero > 0) {
    const hintKey = c.last_zero_hint || "";
    const hintZh = {
      first_call: "首轮请求", resumed: "恢复会话后", model_changed: "模型切换后",
      compacted: "上下文压缩后", prompt_changed: "系统提示变更后",
      tools_changed: "工具列表变更后", cache_written: "仅写入未命中", idle_gap: "静默间隔过长",
    }[hintKey] || "";
    const hintEn = {
      first_call: "first call", resumed: "after resume", model_changed: "after model switch",
      compacted: "after compaction", prompt_changed: "after prompt change",
      tools_changed: "after tool change", cache_written: "write-only", idle_gap: "after idle gap",
    }[hintKey] || "";
    const warn = el("div", "ck-cache-warn");
    const reason = en ? (hintEn ? ` · ${hintEn}` : "") : (hintZh ? ` · 最近在${hintZh}` : "");
    warn.textContent = en
      ? `⚠ ${longZero} long-prompt miss${longZero > 1 ? "es" : ""}${reason}`
      : `⚠ 长请求零读 ${longZero} 次${reason}`;
    container.appendChild(warn);
  }
}

// ---------- Ctrl+K Global Command Palette & Unified Search ----------
let cmdActiveTab = "all"; // "all" | "session" | "action" | "panel"
let cmdFlatList = [];

function _hlMatch(text, q) {
  const s = String(text || "");
  if (!q) return escHtml(s);
  const idx = s.toLowerCase().indexOf(q.toLowerCase());
  if (idx === -1) return escHtml(s);
  return (
    escHtml(s.slice(0, idx))
    + "<mark>" + escHtml(s.slice(idx, idx + q.length)) + "</mark>"
    + escHtml(s.slice(idx + q.length))
  );
}

function buildPaletteItems(query) {
  const en = currentLang === "en";
  const q = (query || "").trim();
  const ql = q.toLowerCase();
  const items = [];

  // 1. Direct in-conversation search when user typed a query
  if (q && activeSession) {
    items.push({
      group: en ? "In Current Conversation" : "当前对话搜索",
      tab: "action",
      icon: "🔍",
      name: en ? `Search "${q}" in current chat` : `在当前对话中搜索「${q}」`,
      desc: en ? "Find across folded day/week history & notes" : "定位并高亮当前会话（含折叠日期）里的匹配消息",
      kbd: "Ctrl+Shift+F",
      kw: q,
      scoreBoost: 100,
      run: () => openChatSearch(q),
    });
  }

  // 2. Sessions across all workspaces
  const groups = (lastSessionsPayload && Array.isArray(lastSessionsPayload.groups)) ? lastSessionsPayload.groups : [];
  groups.forEach((g) => {
    const wsLabel = g.label || (g.workspace ? g.workspace.split(/[/\\]/).pop() : "");
    (g.sessions || []).forEach((s) => {
      const title = s.title || s.summary || (en ? "(untitled)" : "(未命名会话)");
      const isCur = s.id === activeSession;
      items.push({
        group: en ? "Conversations" : "切换会话",
        tab: "session",
        icon: isCur ? "●" : "💬",
        name: title,
        desc: [wsLabel, fmtSessionTime(s.updated_at || s.created_at), s.message_count ? `${s.message_count} 条` : ""].filter(Boolean).join(" · "),
        badge: isCur ? (en ? "current" : "当前") : wsLabel,
        kw: `${title} ${s.summary || ""} ${wsLabel} ${s.id}`,
        scoreBoost: isCur ? -5 : (g.is_current ? 6 : 0),
        run: () => {
          if (s.id === activeSession) return;
          requestResumeSession(s.id, s.title || s.summary || "");
        },
      });
    });
  });

  // 3. Core actions & slash commands
  const coreActs = [
    {
      tab: "action", icon: "✨",
      name: en ? "New conversation" : "新建对话",
      desc: en ? "Clear messages and start a fresh session" : "清空当前会话并开始新对话",
      kw: "new chat clear 新建 清空 重开",
      run: () => send({ type: "new_conversation" }),
    },
    {
      tab: "action", icon: "🔍",
      name: en ? "Search in conversation" : "搜索当前对话内容",
      desc: en ? "Search across folded day/week history & notes" : "跨折叠日期与进度条全文检索",
      kbd: "Ctrl+Shift+F",
      kw: "search find chat 搜索 查找 历史",
      run: () => openChatSearch(q),
    },
    {
      tab: "action", icon: "📦",
      name: en ? "Compact context (/compact)" : "压缩上下文 (/compact)",
      desc: en ? "Summarize middle turns to free context window" : "整理历史对话摘要，释放上下文窗口",
      kw: "compact compress 压缩 清理 上下文",
      run: () => send({ type: "compact", focus: "" }),
    },
    {
      tab: "action", icon: "🧬",
      name: en ? "Review & self-evolve (/evolve reflect)" : "复盘最近对话并自进化",
      desc: en ? "Audit recent sessions, error hotspots & experience hygiene" : "审计会话指标、错误热点、经验/记忆减熵并提炼建议",
      kw: "evolve audit reflect hygiene 复盘 自进化 审计 经验 减熵",
      run: () => { $("input").value = en ? "Review my recent sessions and self-evolve" : "帮我复盘最近的对话、做经验与记忆减熵体检并自进化"; $("input").focus(); },
    },
    {
      tab: "action", icon: "🔀",
      name: en ? "Fork current conversation" : "分叉当前会话",
      desc: en ? "Branch current session into an independent copy" : "从当前进度分出一条独立会话副本",
      kw: "fork branch 分叉 复制 分支",
      run: () => forkActiveSession(),
    },
    {
      tab: "action", icon: "🚀",
      name: en ? "Start Background Goal (/goal)" : "发起后台自主目标 (/goal)",
      desc: en ? "Run an autonomous background goal with budget & turn cap" : "设定预算与步数上限，在后台自动推进任务",
      kw: "goal autonomy background 后台 目标 自主",
      run: () => { openInspector("schedules"); switchTasksSubtab("goals"); $("goals-create-form")?.classList.remove("hidden"); $("goal-prompt")?.focus(); },
    },
    {
      tab: "action", icon: "⬇️",
      name: en ? "Export conversation (/export)" : "导出对话为 Markdown",
      desc: en ? "Download current conversation as .md file" : "将当前会话导出下载为 Markdown 文件",
      kw: "export markdown download 导出 下载",
      run: () => send({ type: "slash", line: "/export" }),
    },
    {
      tab: "panel", icon: "🤖",
      name: en ? "Switch model & thinking effort…" : "切换模型与思考强度…",
      desc: activeModel || "",
      kw: "model thinking effort llm 模型 思考",
      run: () => openModelModal(),
    },
    {
      tab: "panel", icon: "📁",
      name: en ? "Change workspace…" : "切换工作区目录…",
      desc: $("ws-chip")?.title || "",
      kw: "workspace folder dir project 工作区 目录 项目",
      run: () => openWorkspacePicker(),
    },
    {
      tab: "panel", icon: "⚙️",
      name: en ? "Settings Center…" : "打开设置中心…",
      desc: en ? "Models, API Key, Sandbox, Autonomy & Workspace Profile" : "模型接口、安全沙盒、自主控制与工作区轮廓",
      kw: "settings api key config sandbox autonomy 设置 沙盒 密钥",
      run: () => openSettingsModal(),
    },
    {
      tab: "panel", icon: "🧭",
      name: en ? "Open Cockpit" : "打开驾驶舱 (Cockpit)",
      desc: en ? "Context gauge, latency, cache & spend" : "上下文窗口、延迟、缓存命中率与花费统计",
      kw: "cockpit telemetry cache cost 驾驶舱 统计 缓存 花费",
      run: () => openInspector("cockpit"),
    },
    {
      tab: "panel", icon: "📋",
      name: en ? "Show In-Chat Task Checklist (/todos)" : "展开当前任务清单 (/todos)",
      desc: en ? "Expand live todo checklist above the composer" : "在输入框上方就地展开当前对话任务清单",
      kw: "tasks todo checklist 任务 清单 待办",
      run: () => openInChatTodos(),
    },
    {
      tab: "panel", icon: "🔔",
      name: en ? "Open Autonomy Inbox" : "打开自主收件箱",
      desc: en ? "Pending approvals, reflection cards, alerts & checkpoints" : "查看待审批项、经验卡建议、告警与检查点",
      kw: "inbox approval reflect checkpoint 收件箱 审批 经验",
      run: () => $("inbox-btn")?.click(),
    },
    {
      tab: "panel", icon: "±",
      name: en ? "Open Git Changes" : "打开 Git 变更面板",
      desc: en ? "Inspect modified files & diffs" : "查看当前工作区修改文件与差异",
      kw: "git diff changes 变更 差异 提交",
      run: () => openInspector("changes"),
    },
    {
      tab: "panel", icon: "💭",
      name: en ? "Open Side /btw" : "打开侧边追问 (/btw)",
      desc: en ? "Ask a side question without polluting main context" : "基于当前背景旁路提问，不污染主对话上下文",
      kw: "btw side question 旁路 追问",
      run: () => openInspector("btw"),
    },
    {
      tab: "panel", icon: "🌓",
      name: en ? "Toggle Light / Dark theme" : "切换浅色 / 深色主题",
      desc: en ? "Switch UI color scheme" : "切换界面明暗配色方案",
      kw: "theme dark light 主题 深色 浅色 配色",
      run: () => toggleLightDarkTheme(),
    },
  ];
  coreActs.forEach((a) => {
    items.push({
      group: a.tab === "panel" ? (en ? "Panels & Settings" : "面板与设置") : (en ? "Quick Actions" : "快捷操作"),
      ...a,
    });
  });

  // 4. Modes
  const modeZh = { normal: "普通模式", ask: "询问模式", plan: "规划模式", auto: "全自动模式" };
  ["normal", "ask", "plan", "auto"].forEach((m) => {
    items.push({
      group: en ? "Execution Mode" : "切换执行模式",
      tab: "action",
      icon: "⚡",
      name: en ? `Mode: ${m}` : `切换到 ${modeZh[m]} (${m})`,
      desc: MODE_DESC[m] || "",
      badge: m === activeMode ? (en ? "active" : "当前") : "",
      kw: `mode ${m} ${modeZh[m]} 模式 切换`,
      run: () => { updateModeUI(m); send({ type: "set_mode", mode: m }); },
    });
  });

  // 5. Slash commands
  availableCommands.forEach((c) => {
    const zhDesc = _slashZhDesc(c.name, c.description);
    items.push({
      group: en ? "Slash Commands" : "斜杠指令",
      tab: "action",
      icon: "/",
      name: `/${c.name}`,
      desc: zhDesc,
      badge: c.source || "",
      kw: `/${c.name} ${c.name} ${zhDesc} ${c.description || ""} slash 指令`,
      run: () => {
        const inp = $("input");
        inp.value = `/${c.name} `;
        inp.dispatchEvent(new Event("input"));
        inp.focus();
      },
    });
  });

  // Filter by tab and score by query
  const tabFiltered = cmdActiveTab === "all" ? items : items.filter((it) => it.tab === cmdActiveTab);
  if (!ql) {
    // Keep curated concise defaults when query is empty
    const sess = tabFiltered.filter((it) => it.tab === "session").slice(0, cmdActiveTab === "session" ? 15 : 4);
    const others = tabFiltered.filter((it) => it.tab !== "session").slice(0, cmdActiveTab === "all" ? 14 : 20);
    return [...others, ...sess];
  }

  const scored = [];
  for (const it of tabFiltered) {
    const nLow = (it.name || "").toLowerCase();
    const dLow = (it.desc || "").toLowerCase();
    const kLow = (it.kw || "").toLowerCase();
    let score = -1;
    if (nLow.startsWith(ql)) score = 90;
    else if (nLow.includes(ql)) score = 70;
    else if (dLow.includes(ql)) score = 50;
    else if (kLow.includes(ql)) score = 40;
    if (score >= 0) {
      scored.push({ ...it, _score: score + (it.scoreBoost || 0) });
    }
  }
  scored.sort((a, b) => b._score - a._score);
  return scored.slice(0, 20);
}

function renderCmdPalette() {
  const inp = $("cmd-input");
  const q = (inp?.value || "").trim();
  $("cmd-clear")?.classList.toggle("hidden", !q);
  document.querySelectorAll("#cmd-tabs .cmd-tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === cmdActiveTab);
  });

  const list = buildPaletteItems(q);
  cmdFlatList = list;
  const ul = $("cmd-list");
  ul.innerHTML = "";
  if (!list.length) {
    ul.appendChild(el("li", "m-empty", currentLang === "en" ? "No matching sessions or actions." : "未找到匹配的会话、操作或指令"));
    return;
  }
  cmdIdx = Math.max(0, Math.min(cmdIdx, list.length - 1));
  let lastGroup = "";
  list.forEach((a, i) => {
    if (a.group && a.group !== lastGroup) {
      lastGroup = a.group;
      ul.appendChild(el("li", "cmd-group-hd", a.group));
    }
    const li = el("li", "cmd-row" + (i === cmdIdx ? " active" : ""));
    li.dataset.cmdIdx = String(i);
    li.appendChild(el("span", "cmd-ic", a.icon || "•"));
    const main = el("div", "cmd-main");
    const nameEl = el("span", "cmd-name");
    nameEl.innerHTML = _hlMatch(a.name, q);
    main.appendChild(nameEl);
    if (a.desc) {
      const descEl = el("span", "cmd-desc");
      descEl.innerHTML = _hlMatch(a.desc, q);
      main.appendChild(descEl);
    }
    li.appendChild(main);
    if (a.kbd) {
      li.appendChild(el("kbd", "cmd-kbd", a.kbd));
    } else if (a.badge) {
      li.appendChild(el("span", "cmd-cat", a.badge));
    }
    li.onmouseenter = () => {
      if (cmdIdx === i) return;
      cmdIdx = i;
      ul.querySelectorAll(".cmd-row").forEach((r) => r.classList.toggle("active", Number(r.dataset.cmdIdx) === cmdIdx));
    };
    li.onclick = () => { $("cmd-modal").classList.add("hidden"); a.run(); };
    ul.appendChild(li);
  });
  const actRow = ul.querySelector(".cmd-row.active");
  if (actRow && typeof actRow.scrollIntoView === "function") actRow.scrollIntoView({ block: "nearest" });
}

function openCmdPalette() {
  cmdIdx = 0;
  cmdActiveTab = "all";
  $("cmd-input").value = "";
  $("cmd-modal").classList.remove("hidden");
  renderCmdPalette();
  $("cmd-input").focus();
}
$("cmd-palette-btn").addEventListener("click", openCmdPalette);
$("chat-search-btn")?.addEventListener("click", () => { if (typeof openChatSearch === "function") openChatSearch(); });
$("composer-telemetry")?.addEventListener("click", (e) => {
  e.stopPropagation();
  $("ctx-pill")?.click();
});
$("cmd-modal").addEventListener("click", (e) => { if (e.target === $("cmd-modal")) $("cmd-modal").classList.add("hidden"); });
$("cmd-clear")?.addEventListener("click", () => {
  $("cmd-input").value = "";
  cmdIdx = 0;
  renderCmdPalette();
  $("cmd-input").focus();
});
document.querySelectorAll("#cmd-tabs .cmd-tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    cmdActiveTab = btn.dataset.tab || "all";
    cmdIdx = 0;
    renderCmdPalette();
    $("cmd-input").focus();
  });
});
$("cmd-input").addEventListener("input", () => { cmdIdx = 0; renderCmdPalette(); });
$("cmd-input").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Tab") {
    e.preventDefault();
    const order = ["all", "session", "action", "panel"];
    const next = (order.indexOf(cmdActiveTab) + (e.shiftKey ? -1 : 1) + order.length) % order.length;
    cmdActiveTab = order[next];
    cmdIdx = 0;
    renderCmdPalette();
    return;
  }
  if (e.key === "ArrowDown" && cmdFlatList.length) { e.preventDefault(); cmdIdx = (cmdIdx + 1) % cmdFlatList.length; renderCmdPalette(); }
  else if (e.key === "ArrowUp" && cmdFlatList.length) { e.preventDefault(); cmdIdx = (cmdIdx - 1 + cmdFlatList.length) % cmdFlatList.length; renderCmdPalette(); }
  else if (e.key === "Enter" && cmdFlatList[cmdIdx]) {
    e.preventDefault();
    const chosen = cmdFlatList[cmdIdx];
    $("cmd-modal").classList.add("hidden");
    chosen.run();
  }
  else if (e.key === "Escape") { $("cmd-modal").classList.add("hidden"); }
});

// ---------- mode & model UI ----------
const _PERM_MODE_ORDER = { plan: 0, ask: 1, normal: 2, auto: 3 };
let activeRiskTier = "standard";
let activePermissionCap = "";

function updateRiskTierUI(tier, cap) {
  activeRiskTier = (tier && ["standard", "elevated", "high-stakes"].includes(tier)) ? tier : "standard";
  activePermissionCap = (cap && Object.prototype.hasOwnProperty.call(_PERM_MODE_ORDER, cap)) ? cap : "";
  const pill = $("risk-tier-pill");
  const lbl = $("topRiskLbl");
  if (pill) {
    pill.classList.toggle("hidden", activeRiskTier === "standard");
    pill.classList.toggle("risk-elevated", activeRiskTier === "elevated");
    pill.classList.toggle("risk-high-stakes", activeRiskTier === "high-stakes");
    if (lbl) {
      lbl.textContent = activeRiskTier === "high-stakes"
        ? (currentLang === "en" ? "High-Stakes" : "高危锁定")
        : (currentLang === "en" ? "Elevated" : "受控项目");
    }
    const capTxt = activePermissionCap ? activePermissionCap.toUpperCase() : "AUTO";
    pill.title = activeRiskTier === "high-stakes"
      ? `高危锁定工作区（最高权限模式：${capTxt}，禁 AI 自动放行，点击配置红线）`
      : `受控工作区（最高权限模式：${capTxt}，点击配置）`;
  }
  const capRank = activePermissionCap ? _PERM_MODE_ORDER[activePermissionCap] : 99;
  document.querySelectorAll("#mode-menu .pop-item").forEach((b) => {
    const m = b.dataset.mode || "";
    const rank = Object.prototype.hasOwnProperty.call(_PERM_MODE_ORDER, m) ? _PERM_MODE_ORDER[m] : 0;
    const capped = rank > capRank;
    b.disabled = capped;
    b.classList.toggle("is-capped", capped);
    b.title = capped ? `当前工作区上限为 ${activePermissionCap.toUpperCase()}（在 设置 → 安全与联网 → 工作区覆盖 中调整）` : "";
  });
}

function updateModeUI(mode) {
  if (!MODE_ICONS[mode]) return;
  activeMode = mode;
  $("mode-label").textContent = mode;
  $("mode-icon").innerHTML = MODE_ICONS[mode];
  $("mode-chip").dataset.mode = mode;
  [...$("mode-menu").querySelectorAll(".pop-item")].forEach((b) => {
    const on = b.dataset.mode === mode;
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  syncCockpitMode(mode);
}
function closeModeMenu() {
  $("mode-menu").classList.add("hidden");
  $("mode-chip").setAttribute("aria-expanded", "false");
}
function updateEffortUI(effort) {
  if (!EFFORT_DESC[effort]) return;
  activeEffort = effort;
  const effortNames = { auto: "Auto", off: "Off", low: "Low", medium: "Med", high: "High" };
  const tag = $("model-effort-tag");
  if (tag) {
    const show = effort !== "auto";
    tag.classList.toggle("hidden", !show);
    tag.textContent = show ? (effortNames[effort] || effort) : "";
    tag.dataset.effort = effort;
  }
  const desc = $("model-effort-desc");
  if (desc) desc.textContent = EFFORT_DESC[effort] || "";
  const menu = $("effort-menu");
  if (menu) {
    [...menu.querySelectorAll("[data-effort]")].forEach((b) => {
      const on = b.dataset.effort === effort;
      b.classList.toggle("active", on);
      b.setAttribute("aria-checked", on ? "true" : "false");
    });
  }
  updateModelChip();
  syncCockpitEffort(effort);
}
function closeEffortMenu() {}
function onProfile(ev) {
  if (ev.user) {
    if ($("user")) $("user").textContent = ev.user;
    if ($("user-avatar")) $("user-avatar").textContent = (ev.user[0] || "?").toUpperCase();
  }
  if (ev.mode) updateModeUI(ev.mode);
  if (ev.risk_tier !== undefined || ev.permission_mode_cap !== undefined) {
    updateRiskTierUI(ev.risk_tier, ev.permission_mode_cap);
  }
  if (ev.reasoning_effort) updateEffortUI(ev.reasoning_effort);
  if (ev.sandbox) updateSandboxUI(ev.sandbox);
  if (ev.model) activeModel = ev.model;
  if (Array.isArray(ev.model_catalog) && ev.model_catalog.length) modelCatalog = ev.model_catalog;
  else if (Array.isArray(ev.models)) modelCatalog = ev.models.map((id) => ({ id, owned_by: id.includes("/") ? id.split("/")[0] : "" }));
  if (ev.models_meta) modelsMeta = ev.models_meta;
  if (typeof ev.api_key_configured === "boolean") {
    $("settings-dot")?.classList.toggle("hidden", ev.api_key_configured);
    $("st-nav-key-dot")?.classList.toggle("hidden", ev.api_key_configured);
  }
  setRefreshing(false);
  wsHandshakeReady = true;
  tryAutoResumeLastSession();
  updateModelChip();
  if (!$("model-modal").classList.contains("hidden")) renderModelPicker();
}
function fmtCtx(n) {
  if (!n) return "";
  if (n >= 1e6) { const v = n / 1e6; return (Number.isInteger(v) ? v : v.toFixed(1)) + "M"; }
  if (n >= 1e3) return Math.round(n / 1e3) + "K";
  return String(n);
}
function fmtPrice(p) {
  if (!p || p.input == null || p.output == null) return "";
  return `$${Number(p.input)}/$${Number(p.output)}`;
}
function fmtAge(ts) {
  if (!ts) return "";
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (sec < 60) return "just now";
  if (sec < 3600) return Math.floor(sec / 60) + "m ago";
  if (sec < 86400) return Math.floor(sec / 3600) + "h ago";
  return Math.floor(sec / 86400) + "d ago";
}
function _parseIsoDate(raw) {
  if (!raw) return null;
  if (typeof raw === "number") {
    const d = new Date(raw > 1e12 ? raw : raw * 1000);
    return Number.isNaN(d.getTime()) ? null : d;
  }
  const iso = /[Zz]|[+-]\d{2}:?\d{2}$/.test(raw) ? raw : raw + "Z";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}
function _pad2(n) { return String(n).padStart(2, "0"); }
function fmtFullDateTime(raw) {
  const d = _parseIsoDate(raw);
  if (!d) return raw ? String(raw) : "";
  return `${d.getFullYear()}-${_pad2(d.getMonth() + 1)}-${_pad2(d.getDate())} ${_pad2(d.getHours())}:${_pad2(d.getMinutes())}:${_pad2(d.getSeconds())}`;
}
function fmtClockTime(raw) {
  const d = _parseIsoDate(raw);
  if (!d) return "";
  const now = new Date();
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  const hms = `${_pad2(d.getHours())}:${_pad2(d.getMinutes())}:${_pad2(d.getSeconds())}`;
  return sameDay ? hms : `${_pad2(d.getMonth() + 1)}-${_pad2(d.getDate())} ${hms}`;
}
function fmtDurationMs(ms, live = false) {
  if (!live) return fmtMs(ms);
  const sec = Math.max(0, Math.floor(Number(ms || 0) / 1000));
  if (sec >= 86400) {
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    return `${d}d ${_pad2(h)}h`;
  }
  if (sec >= 3600) {
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    return `${h}h ${_pad2(m)}m`;
  }
  if (sec >= 60) {
    return `${Math.floor(sec / 60)}m ${_pad2(sec % 60)}s`;
  }
  return `${sec}s`;
}
function fmtLiveElapsed(startedMs) {
  if (!startedMs) return currentLang === "en" ? "running" : "运行中";
  return fmtDurationMs(Math.max(0, Date.now() - startedMs), true);
}
function fmtSessionTime(raw) {
  if (!raw) return "";
  const d = _parseIsoDate(raw);
  if (!d) return String(raw);
  const now = new Date();
  const mdhm = `${_pad2(d.getMonth() + 1)}-${_pad2(d.getDate())} ${_pad2(d.getHours())}:${_pad2(d.getMinutes())}`;
  return d.getFullYear() === now.getFullYear() ? mdhm : `${d.getFullYear()}-${mdhm}`;
}
// Live 1s ticker for running tool cards and active turn trace elapsed timers (skips DOM scan when idle).
setInterval(() => {
  if (document.hidden) return;
  const activeTurn = current && !current.finalized;
  if (activeTurn && current._openTools?.size) {
    const now = Date.now();
    for (const card of current._openTools.cards()) {
      if (card._ttime && card._startedMs > 0) {
        card._ttime.textContent = fmtDurationMs(Math.max(0, now - card._startedMs), true);
      }
    }
  }
  if (activeTurn && current.traceMeta) {
    _refreshLiveThinkingStats(current);
  }
}, 1000);
function modelMetaText() {
  const n = modelCatalog.length;
  const parts = [`${n} model${n === 1 ? "" : "s"}`];
  if (modelsMeta.source) parts.push(modelsMeta.source);
  if (modelsMeta.fetched_at) parts.push("updated " + fmtAge(modelsMeta.fetched_at));
  return parts.join(" · ");
}
function shortModelName(displayName, modelId) {
  let raw = String(displayName || modelId || "").trim();
  if (!raw) return "—";
  // Strip org/ prefix on bare slash-delimited IDs (e.g. "moonshotai/kimi-k3" -> "kimi-k3")
  if (!/\s/.test(raw) && raw.includes("/")) {
    raw = raw.split("/").pop() || raw;
  }
  // Strip leading "Vendor: " prefix from aggregator display names (e.g. "DeepSeek: DeepSeek V4.1" -> "DeepSeek V4.1")
  const colonIdx = raw.indexOf(":");
  if (colonIdx > 0 && colonIdx < 28) {
    const after = raw.slice(colonIdx + 1).trim();
    if (after.length >= 4 && !/^(free|beta|preview|latest|nitro|extended)$/i.test(after)) {
      raw = after;
    }
  }
  // Drop noisy trailing YYYYMMDD date stamps or ":free" suffixes in the compact chip
  raw = raw
    .replace(/-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$/, "")
    .replace(/\s*\(free\)\s*$/i, "")
    .replace(/:free$/i, "")
    .trim();
  return raw || String(modelId || "—");
}
function updateModelChip() {
  const entry = modelCatalog.find((m) => m.id === activeModel);
  const fullLabel = (entry && entry.display_name) ? entry.display_name : activeModel;
  const compact = shortModelName(entry?.display_name, activeModel);
  if ($("model-name")) $("model-name").textContent = compact || "—";
  const idHint = (entry && entry.display_name && entry.display_name !== activeModel) ? `${entry.display_name} (${activeModel})` : fullLabel;
  const effortHint = activeEffort && activeEffort !== "auto" ? ` · Thinking: ${activeEffort}` : "";
  if ($("model-chip")) $("model-chip").title = (idHint ? idHint + effortHint + " — " : "") + modelMetaText();
  const metaEl = $("model-meta");
  if (metaEl) metaEl.textContent = modelMetaText();
}
function setRefreshing(on) {
  refreshingModels = on;
  const btn = $("model-modal-refresh");
  if (btn) {
    btn.disabled = on; btn.classList.toggle("spinning", on);
    const lbl = btn.querySelector("span");
    if (lbl) lbl.textContent = on ? "Refreshing…" : "Refresh";
  }
}
function triggerModelRefresh() {
  if (refreshingModels || !ws || ws.readyState !== 1) return;
  setRefreshing(true);
  send({ type: "refresh_models" });
  setTimeout(() => setRefreshing(false), 18000);
}
function selectModel(id) {
  if (!id) return;
  activeModel = id;
  updateModelChip();
  $("model-modal").classList.add("hidden");
  send({ type: "set_model", model: id });
}
function openModelModal() {
  closeModeMenu();
  closeTelPopover();
  updateEffortUI(activeEffort || "auto");
  $("model-modal").classList.remove("hidden");
  $("model-search").value = "";
  renderModelPicker();
  $("model-search").focus();
}
function renderModelPicker() {
  updateModelChip();
  const q = ($("model-search").value || "").trim().toLowerCase();
  const hasPinned = modelCatalog.some((m) => m.pinned);
  const vendorCounts = new Map();
  modelCatalog.forEach((m) => {
    const v = (m.owned_by || (m.id.includes("/") ? m.id.split("/")[0] : "other")).toLowerCase();
    vendorCounts.set(v, (vendorCounts.get(v) || 0) + 1);
  });
  const vendors = [...vendorCounts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));

  const tabBox = $("model-vendors"); tabBox.innerHTML = "";
  const tabs = [["all", `All (${modelCatalog.length})`]];
  if (hasPinned) tabs.push(["pinned", "Pinned"]);
  vendors.slice(0, 12).forEach(([v, cnt]) => tabs.push([v, `${v} (${cnt})`]));
  if (activeVendor !== "all" && !tabs.some(([k]) => k === activeVendor)) activeVendor = "all";
  tabs.forEach(([key, label]) => {
    const b = el("button", "vtab" + (activeVendor === key ? " active" : ""), label);
    b.type = "button"; b.onclick = () => { activeVendor = key; renderModelPicker(); };
    tabBox.appendChild(b);
  });

  const filtered = modelCatalog.filter((m) => {
    const v = (m.owned_by || (m.id.includes("/") ? m.id.split("/")[0] : "other")).toLowerCase();
    if (activeVendor === "pinned" && !m.pinned) return false;
    if (activeVendor !== "all" && activeVendor !== "pinned" && v !== activeVendor) return false;
    if (!q) return true;
    return m.id.toLowerCase().includes(q) || (m.display_name || "").toLowerCase().includes(q) || v.includes(q);
  });

  const ul = $("model-list"); ul.innerHTML = "";
  filtered.forEach((m) => {
    const li = el("li", "m-row" + (m.id === activeModel ? " active" : ""));
    const left = el("div", "m-main");
    const hasAlias = m.display_name && m.display_name.toLowerCase() !== m.id.toLowerCase();
    left.appendChild(el("div", "m-id", hasAlias ? m.display_name : m.id));
    if (hasAlias) left.appendChild(el("div", "m-sub mono", m.id));
    const right = el("div", "m-tags");
    if (m.custom) right.appendChild(el("span", "m-tag pin", "directory"));
    else if (m.pinned) right.appendChild(el("span", "m-tag pin", "pinned"));
    const ctx = fmtCtx(m.context_length); if (ctx) right.appendChild(el("span", "m-tag", ctx));
    const price = fmtPrice(m.pricing); if (price) right.appendChild(el("span", "m-tag", price));
    if (m.vision) right.appendChild(el("span", "m-tag cap", "vision"));
    if (m.reasoning) right.appendChild(el("span", "m-tag cap", "reasoning"));
    li.appendChild(left); li.appendChild(right);
    li.onclick = () => selectModel(m.id);
    ul.appendChild(li);
  });

  const rawQ = ($("model-search").value || "").trim();
  if (rawQ && !modelCatalog.some((m) => m.id === rawQ)) {
    const custom = el("li", "m-row custom");
    custom.appendChild(el("div", "m-id", `Use custom model "${rawQ}"`));
    custom.onclick = () => selectModel(rawQ);
    ul.appendChild(custom);
  } else if (!filtered.length) {
    ul.appendChild(el("li", "m-empty", "No matching models."));
  }
}
let wsUiState = { nav_open: {}, ws_groups_open: {} };
let applyingWsUi = false;
function applyWorkspaceUiState(st) {
  wsUiState = {
    nav_open: (st && typeof st.nav_open === "object" && st.nav_open) ? { ...st.nav_open } : {},
    ws_groups_open: (st && typeof st.ws_groups_open === "object" && st.ws_groups_open) ? { ...st.ws_groups_open } : {},
  };
  applyingWsUi = true;
  try {
    ["nav-sessions", "nav-plugins", "nav-tools", "nav-skills"].forEach((id) => {
      const d = $(id);
      if (!d) return;
      if (Object.prototype.hasOwnProperty.call(wsUiState.nav_open, id)) {
        d.open = Boolean(wsUiState.nav_open[id]);
      }
    });
  } finally {
    applyingWsUi = false;
  }
}
function onWorkspace(ev) {
  connectionId = ev.connection_id || connectionId;
  if (resumingId && resumingId !== "__switch__" && ev.session_id !== resumingId) return;
  if (ev.session_id) selectConversation(ev.session_id, ev.cwd, Boolean(ev.fresh));
  if (resumingId === "__switch__") resumingId = "";
  const name = ev.name || ev.cwd;
  $("ws-name").textContent = name;
  $("ws-chip").title = ev.cwd;
  if (ev.risk_tier !== undefined || ev.permission_mode_cap !== undefined) {
    updateRiskTierUI(ev.risk_tier, ev.permission_mode_cap);
  }
  if (ev.ui_state) {
    applyWorkspaceUiState(ev.ui_state);
    loadSessions();
  }
  lastWorkspaceName = name || "";
  if ($("dt-ws-name")) {
    $("dt-ws-name").textContent = lastWorkspaceName;
    $("dt-ws-chip")?.classList.toggle("hidden", !lastWorkspaceName);
    $("dt-sep")?.classList.toggle("hidden", !lastWorkspaceName);
    if ($("dt-ws-chip") && ev.cwd) $("dt-ws-chip").title = ev.cwd;
  }
  document.title = windowTitle();
  const api = desktopApi();
  if (api) {
    if (typeof api.setTitle === "function") api.setTitle(windowTitle());
    if (typeof api.reportWorkspace === "function" && ev.cwd) api.reportWorkspace(ev.cwd);
  }
}
// Context-compaction marker: the summary the model now sees instead of the turns
// above it. Collapsed by default; the original turns stay visible in the transcript.
function addCompactionMarker(summary, ts) {
  const box = document.createElement("details");
  box.className = "compaction-marker";
  const sum = document.createElement("summary");
  const when = ts ? ` · ${fmtClockTime(ts)}` : "";
  sum.textContent = (currentLang === "en" ? "Context compacted — the model continues from this summary" : "上下文已压缩 — 模型此后基于这份摘要继续") + when;
  box.appendChild(sum);
  const body = el("div", "compaction-body md");
  body.innerHTML = renderMarkdown(summary || "");
  wireCodeCopies(body);
  box.appendChild(body);
  appendLiveHistory(box);
  toggleEmpty();
}
let historyLoadedStart = 0;
let historyHasOlder = false;
let historyLoadingOlder = false;

function hydrateTraceSteps(b, steps) {
  (steps || []).forEach((st) => {
    if (st.type === "thinking" && st.text) appendTraceThinking(b, st.text, { streaming: false });
    else if (st.type === "note" && st.text) appendTraceNote(b, st.text);
    else if (st.type === "tool") {
      appendToolCard(b, {
        name: st.name, tool_use_id: st.tool_use_id,
        input: st.input || {},
        output: st.output || "",
        is_error: Boolean(st.is_error),
        status: "done",
        startedAt: st.started_at || 0,
        durationMs: st.duration_ms != null ? st.duration_ms : null,
      });
    }
  });
}

function attachHistoryTrace(b, steps) {
  ensureTrace(b, { open: false, running: false });
  b.traceEl.toolIds = new Set(steps.map(step => step.tool_use_id).filter(Boolean));
  const shouldOpen = !b.text.trim();
  if (shouldOpen) {
    hydrateTraceSteps(b, steps);
    updateTraceSummary(b, { done: true, showDuration: false });
    b.traceEl.open = true;
    return;
  }
  // Lazy DOM: compute summary from step metadata without building hidden tool cards
  // until the user actually expands the <details> disclosure.
  steps.forEach((st) => {
    if (st.type === "thinking" && st.text) {
      b.hasThinking = true;
      b.thinkCount += 1;
    } else if (st.type === "tool") {
      b.toolCount += 1;
      b.toolNames.push(st.name || "?");
      if (st.is_error) b.errCount += 1;
    }
  });
  updateTraceSummary(b, { done: true, showDuration: false });
  let hydrated = false;
  b.traceEl.addEventListener("toggle", () => {
    if (hydrated || !b.traceEl.open) return;
    hydrated = true;
    b.toolCount = 0;
    b.toolNames = [];
    b.errCount = 0;
    b.thinkCount = 0;
    b.hasThinking = false;
    hydrateTraceSteps(b, steps);
    updateTraceSummary(b, { done: true, showDuration: false });
  });
}

function appendHistoryItem(m, { container = transcript } = {}) {
  if (m.role === "compaction") {
    const box = document.createElement("details");
    box.className = "compaction-marker";
    const sum = document.createElement("summary");
    const when = m.ts ? ` · ${fmtClockTime(m.ts)}` : "";
    sum.textContent = (currentLang === "en" ? "Context compacted — the model continues from this summary" : "上下文已压缩 — 模型此后基于这份摘要继续") + when;
    box.appendChild(sum);
    const body = el("div", "compaction-body md");
    let rendered = false;
    box.addEventListener("toggle", () => {
      if (rendered || !box.open) return;
      rendered = true;
      body.innerHTML = renderMarkdown(m.text || "");
      wireCodeCopies(body);
    });
    box.appendChild(body);
    container.appendChild(box);
    return null;
  }
  if (m.role === "plugin_note") {
    addPluginNote(m, container);
    return null;
  }
  if (m.role === "auto_continue") {
    container.appendChild(el("div", "note dim", "↻ " + t("turn.auto_continue_marker").replace("{x}", m.text || "")));
    return null;
  }
  const b = addMessage(m.role, { ts: m.ts || 0, container });
  b.finalized = true;
  b.text = m.text || "";
  if (m.role === "assistant") {
    const steps = Array.isArray(m.steps) && m.steps.length
      ? m.steps
      : (m.tools || []).map((name) => ({ type: "tool", name, input: {}, output: "", is_error: false }));
    if (steps.length) {
      attachHistoryTrace(b, steps);
    }
    if (b.text.trim()) {
      b.bubble.classList.remove("empty-bubble");
      setAssistantMarkdown(b);
      if (Number(m.duration_ms || 0) >= 100) updateMsgDurationBadge(b, { running: false, finalMs: Number(m.duration_ms) });
      if (Number(m.cost_usd || 0) > 0) appendMsgCostBadge(b, m.cost_usd);
      return b;
    }
    b.bubble.classList.add("empty-bubble");
    if (Number(m.duration_ms || 0) >= 100) updateMsgDurationBadge(b, { running: false, finalMs: Number(m.duration_ms) });
    if (Number(m.cost_usd || 0) > 0) appendMsgCostBadge(b, m.cost_usd);
    return null;
  }
  renderUserBubbleText(b, b.text);
  return null;
}

let historyViewMode = "flat"; // "flat" | "day" | "week"
let historySessionMeta = { isManaged: false, multiDay: false, hasPastDay: false, totalMessages: 0 };
const historyBucketCache = new Map();
const HISTORY_BUCKET_CACHE_MAX = 12;
let historyBucketsGen = 0;
let historyDayTimer;
let historyOpenDay = null;
let historyDaySession = null;
let historyTurnDay = null;
const historyDays = new Map();
const activeBlobUrls = new Set();

function releaseBlob(url) {
  if (url && activeBlobUrls.delete(url)) URL.revokeObjectURL(url);
}
function discardUploads(files) {
  const ids = files.map(a => a.upload_id).filter(Boolean);
  files.forEach(a => { releaseBlob(a.url); btwLocalUrls.delete(a.path); });
  if (ids.length && connectionId) storageAction("release", ids).catch(() => {});
}
function trackBlobUrl(file) {
  if (!file.type.startsWith("image/")) return "";
  const url = URL.createObjectURL(file);
  activeBlobUrls.add(url);
  return url;
}
function revokeAllBlobUrls() {
  const retained = new Set([...attachments, ...btwAttachments, ..._uploadingChips,
    ...[...stagedFiles.values()].flat(), ...[...stagedBtwFiles.values()].flat(),
    ...[...delivery.pending.values()].flatMap(item => item.attachments),
    ...[...delivery.queues.values()].flat().flatMap(item => item.attachments)].map(a => a.url));
  for (const url of btwLocalUrls.values()) retained.add(url);
  for (const url of activeBlobUrls) {
    if (!retained.has(url)) releaseBlob(url);
  }

}
function setBucketCache(key, val) {
  if (historyBucketCache.has(key)) historyBucketCache.delete(key);
  // Bound both page count and retained strings, including large tool outputs.
  let remaining = 256 * 1024;
  function fits(value) {
    if (typeof value === "string") remaining -= value.length;
    if (remaining < 0) return false;
    return !value || typeof value !== "object" || Object.values(value).every(fits);
  }
  if (!fits(val)) return;
  historyBucketCache.set(key, val);
  while (historyBucketCache.size > HISTORY_BUCKET_CACHE_MAX) {
    historyBucketCache.delete(historyBucketCache.keys().next().value);
  }
}

function preferredHistoryMode(sid, { isManaged = false, multiDay = false, hasPastDay = false } = {}) {
  if (sid) {
    try {
      const saved = localStorage.getItem("codelet_hist_mode_" + sid);
      if (saved === "flat" || saved === "day" || saved === "week") return saved;
    } catch (_) {}
  }
  return (isManaged || multiDay || hasPastDay) ? "day" : "flat";
}

function saveHistoryMode(sid, mode) {
  if (!sid) return;
  try { localStorage.setItem("codelet_hist_mode_" + sid, mode); } catch (_) {}
}

function formatBucketCounts(b) {
  const parts = [];
  if (b.msg_count > 0) {
    parts.push(currentLang === "en" ? `${b.msg_count} msgs` : `${b.msg_count} 条对话`);
  }
  if (b.note_count > 0) {
    parts.push(currentLang === "en" ? `${b.note_count} notes` : `${b.note_count} 条进度`);
  }
  if (!parts.length) {
    parts.push(currentLang === "en" ? `${b.count} items` : `${b.count} 条`);
  }
  return parts.join(" · ");
}

function localHistoryDay(date = new Date()) {
  return `${date.getFullYear()}-${_pad2(date.getMonth() + 1)}-${_pad2(date.getDate())}`;
}

function managedDayHistory() {
  return Boolean(activeSession && historyDaySession === activeSession && historyViewMode === "day");
}

function resetHistoryDays(sid = null) {
  clearTimeout(historyDayTimer);
  historyOpenDay = null;
  historyDaySession = sid;
  historyTurnDay = null;
  historyDays.clear();
}

function syncHistoryDay() {
  clearTimeout(historyDayTimer);
  if (!managedDayHistory()) return;
  const now = new Date();
  const today = localHistoryDay(now);
  if (historyOpenDay !== today && !busy) {
    for (const [day, { det }] of historyDays) {
      det.open = day === today;
      det.classList.toggle("latest", day === today);
    }
    historyOpenDay = today;
  }
  const next = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  historyDayTimer = setTimeout(syncHistoryDay, next - now + 50);
}

// Timers can be throttled overnight when the window is hidden or the machine sleeps.
document.addEventListener("visibilitychange", () => { if (!document.hidden) syncHistoryDay(); });
window.addEventListener("focus", syncHistoryDay);

function buildHistoryBucket(b, open) {
  const det = document.createElement("details");
  det.className = "hist-bucket" + (open ? " latest" : "");
  det.open = open;
  const sum = document.createElement("summary");
  sum.className = "hist-bucket-sum";
  sum.innerHTML = `<svg class="ic hist-bucket-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg>`;
  const label = b.key === "undated" ? (currentLang === "en" ? "Earlier" : "更早记录") : String(b.label || b.key || "");
  sum.appendChild(el("span", "hist-bucket-lbl mono", label));
  const count = el("span", "hist-bucket-cnt", formatBucketCounts(b));
  sum.appendChild(count);
  if (b.preview) sum.appendChild(el("span", "hist-bucket-prev", b.preview));
  det.appendChild(sum);
  const body = el("div", "hist-bucket-body");
  det.appendChild(body);
  return { det, body, count, totals: { ...b } };
}

function appendLiveHistory(node, ts, kind, role = null) {
  if (!managedDayHistory()) return transcript.appendChild(node);
  const today = localHistoryDay();
  if (historyOpenDay !== today && !busy) syncHistoryDay();
  const date = _parseIsoDate(ts);
  let day = date ? localHistoryDay(date) : today;
  if (role === "user") {
    historyTurnDay = day;
  } else if (role === "assistant" && historyTurnDay && historyDays.has(historyTurnDay)) {
    // Keep a cross-midnight assistant reply in the same day bucket as its prompting user turn.
    day = historyTurnDay;
  }
  let bucket = historyDays.get(day);
  if (!bucket) {
    bucket = buildHistoryBucket({ key: day, count: 0, msg_count: 0, note_count: 0 }, day === today);
    const nextDay = [...historyDays.keys()].filter((key) => key !== "undated" && key > day).sort()[0];
    transcript.insertBefore(bucket.det, historyDays.get(nextDay)?.det ?? null);
    historyDays.set(day, bucket);
  }
  bucket.totals.count += 1;
  if (kind) {
    bucket.totals[kind] += 1;
    historySessionMeta.totalMessages += 1;
    renderHistoryModeBar({ bucketCount: historyDays.size });
  }
  bucket.count.textContent = formatBucketCounts(bucket.totals);
  return bucket.body.appendChild(node);
}

function shouldRenderNoticeMarkdown(ev) {
  if (!ev) return false;
  if (ev.format === "markdown") return true;
  const msg = String(ev.message || "");
  if (!msg.includes("\n")) return false;
  return /^#{1,6}\s+\S/m.test(msg)
    || /^\|.+\|\s*\n\|[\s:|-]+\|/m.test(msg)
    || /```/.test(msg)
    || /^\s*[-*+]\s+\*\*[^*]+\*\*/m.test(msg);
}

// Append a transient UI notice/status card without fabricating a fake today day bucket
// on past-day folded sessions (and without inflating persisted message counts).
function appendTransientNote(node) {
  if (managedDayHistory()) {
    const todayBucket = historyDays.get(localHistoryDay());
    if (todayBucket) return todayBucket.body.appendChild(node);
  }
  return transcript.appendChild(node);
}

function renderHistoryModeBar({ bucketCount = null } = {}) {
  const host = typeof $ === "function" ? $("hist-mode-bar") : null;
  const searchBtn = typeof $ === "function" ? $("chat-search-btn") : null;
  if (!host) return;
  const total = historySessionMeta.totalMessages || 0;
  const isBucketed = historyViewMode === "day" || historyViewMode === "week";
  if (searchBtn) {
    searchBtn.classList.toggle("hidden", !activeSession || total <= 0);
  }
  if (
    !activeSession
    || (total <= 0 && !historySessionMeta.isManaged)
    || (!historySessionMeta.isManaged && !isBucketed && !historySessionMeta.multiDay && total <= 20)
  ) {
    host.classList.add("hidden");
    return;
  }

  let metaText = "";
  let popCountText = "";
  if (historyViewMode === "day" && bucketCount != null) {
    metaText = currentLang === "en" ? `· ${bucketCount}d ${total}` : `· ${bucketCount} 天 ${total} 条`;
    popCountText = currentLang === "en" ? `${bucketCount}d / ${total}` : `${bucketCount} 天 / ${total} 条`;
  } else if (historyViewMode === "week" && bucketCount != null) {
    metaText = currentLang === "en" ? `· ${bucketCount}w ${total}` : `· ${bucketCount} 周 ${total} 条`;
    popCountText = currentLang === "en" ? `${bucketCount}w / ${total}` : `${bucketCount} 周 / ${total} 条`;
  } else {
    metaText = currentLang === "en" ? `· ${total}` : `· ${total} 条`;
    popCountText = currentLang === "en" ? `${total} items` : `共 ${total} 条`;
  }

  const modeLabels = {
    flat: currentLang === "en" ? "Flat" : "平铺",
    day: currentLang === "en" ? "By Day" : "按天",
    week: currentLang === "en" ? "By Week" : "按周",
  };

  host.classList.remove("hidden");

  let wrap = host.querySelector(".hist-view-wrap");
  if (!wrap) {
    host.innerHTML = "";
    wrap = el("div", "hist-view-wrap");

    const trigger = el("button", "top-hist-btn");
    trigger.type = "button";
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    trigger.title = currentLang === "en" ? "History grouping & folding" : "历史分组与展开设置";
    trigger.innerHTML =
      `<span class="top-hist-mode-lbl"></span>` +
      `<span class="top-hist-meta"></span>` +
      `<svg class="ic chev-sm" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg>`;

    const pop = el("div", "hist-view-pop hidden");
    pop.setAttribute("role", "menu");

    const popHead = el("div", "hist-pop-head");
    popHead.appendChild(el("span", "", currentLang === "en" ? "History View" : "历史显示方式"));
    popHead.appendChild(el("span", "hist-mode-info mono", popCountText));
    pop.appendChild(popHead);

    const seg = el("div", "hist-mode-seg");
    [["flat", modeLabels.flat], ["day", modeLabels.day], ["week", modeLabels.week]].forEach(([m, label]) => {
      const btn = el("button", "hist-mode-btn" + (historyViewMode === m ? " active" : ""), label);
      btn.type = "button";
      btn.dataset.mode = m;
      btn.onclick = () => {
        pop.classList.add("hidden");
        trigger.classList.remove("open");
        trigger.setAttribute("aria-expanded", "false");
        setHistoryViewMode(m);
      };
      seg.appendChild(btn);
    });
    pop.appendChild(seg);
    pop.appendChild(el("div", "hist-pop-div"));

    const expandBtn = el("button", "hist-pop-item");
    expandBtn.type = "button";
    expandBtn.dataset.act = "expand-all";
    expandBtn.innerHTML = `<span>${currentLang === "en" ? "Expand All" : "全部展开"}</span>`;
    expandBtn.onclick = () => {
      document.querySelectorAll(".hist-bucket").forEach((b) => { b.open = true; });
      pop.classList.add("hidden");
      trigger.classList.remove("open");
      trigger.setAttribute("aria-expanded", "false");
    };
    pop.appendChild(expandBtn);

    const collapseBtn = el("button", "hist-pop-item");
    collapseBtn.type = "button";
    collapseBtn.dataset.act = "collapse-all";
    collapseBtn.innerHTML = `<span>${currentLang === "en" ? "Collapse All" : "全部折叠"}</span>`;
    collapseBtn.onclick = () => {
      document.querySelectorAll(".hist-bucket").forEach((b) => { b.open = false; });
      pop.classList.add("hidden");
      trigger.classList.remove("open");
      trigger.setAttribute("aria-expanded", "false");
    };
    pop.appendChild(collapseBtn);

    trigger.onclick = (e) => {
      e.stopPropagation();
      const willOpen = pop.classList.contains("hidden");
      pop.classList.toggle("hidden", !willOpen);
      trigger.classList.toggle("open", willOpen);
      trigger.setAttribute("aria-expanded", willOpen ? "true" : "false");
    };
    if (!document._histViewPopBound) {
      document._histViewPopBound = true;
      document.addEventListener("click", (e) => {
        const w = $("hist-mode-bar")?.querySelector(".hist-view-wrap");
        if (!w || w.contains(e.target)) return;
        const p = w.querySelector(".hist-view-pop");
        const t = w.querySelector(".top-hist-btn");
        if (p) p.classList.add("hidden");
        if (t) { t.classList.remove("open"); t.setAttribute("aria-expanded", "false"); }
      });
    }

    wrap.appendChild(trigger);
    wrap.appendChild(pop);
    host.appendChild(wrap);
  }

  const modeLbl = wrap.querySelector(".top-hist-mode-lbl");
  if (modeLbl) modeLbl.textContent = modeLabels[historyViewMode] || modeLabels.day;
  const metaEl = wrap.querySelector(".top-hist-meta");
  if (metaEl) metaEl.textContent = metaText;
  const infoEl = wrap.querySelector(".hist-mode-info");
  if (infoEl) infoEl.textContent = popCountText;
  const expandBtn = wrap.querySelector('[data-act="expand-all"]');
  if (expandBtn) expandBtn.classList.toggle("hidden", !isBucketed);
  const collapseBtn = wrap.querySelector('[data-act="collapse-all"]');
  if (collapseBtn) collapseBtn.classList.toggle("hidden", !isBucketed);
  wrap.querySelectorAll(".hist-mode-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === historyViewMode);
  });
}

async function setHistoryViewMode(mode) {
  if (!activeSession || !["flat", "day", "week"].includes(mode)) return;
  if (historyViewMode === mode) return;
  historyViewMode = mode;
  resetHistoryDays();
  saveHistoryMode(activeSession, mode);
  const sid = activeSession;
  if (mode === "flat") {
    const gen = ++historyBucketsGen;
    const data = await safe(`/api/sessions/${encodeURIComponent(sid)}/messages?limit=25`);
    if (!data || activeSession !== sid || gen !== historyBucketsGen) return;
    transcript.innerHTML = "";
    transcript.classList?.toggle?.("is-bucketed", false);
    current = null;
    historyLoadedStart = Number(data.loaded_start || 0);
    historyHasOlder = Boolean(data.has_older && historyLoadedStart > 0);
    historyLoadingOlder = false;
    historySessionMeta.totalMessages = Number(data.total_messages || (data.messages || []).length);
    const flatFrag = document.createDocumentFragment?.();
    const useFrag = Boolean(flatFrag && typeof flatFrag.appendChild === "function");
    (data.messages || []).forEach((m) => appendHistoryItem(m, useFrag ? { container: flatFrag } : {}));
    if (useFrag) transcript.appendChild(flatFrag);
    renderLoadOlderBar();
    renderHistoryModeBar();
    toggleEmpty();
    scroll(true);
    return;
  }
  await loadBucketedHistory(sid, mode);
}

// Cap concurrent bucket /messages fetches so "Expand All" never blasts N parallel requests.
const _BUCKET_FETCH_MAX = 4;
let _bucketFetchActive = 0;
const _bucketFetchWaiters = [];
async function _runBucketFetch(fn) {
  if (_bucketFetchActive >= _BUCKET_FETCH_MAX) {
    await new Promise((resolve) => _bucketFetchWaiters.push(resolve));
  }
  _bucketFetchActive += 1;
  try {
    return await fn();
  } finally {
    _bucketFetchActive -= 1;
    const next = _bucketFetchWaiters.shift();
    if (next) next();
  }
}

async function loadBucketedHistory(sid, gran, { tailMessages = null, tailStart = 0, isLiveBusy = false, liveEvents = null, preloadedBuckets = null } = {}) {
  const gen = ++historyBucketsGen;
  const buf = isLiveBusy ? { sid, gen, events: [] } : null;
  if (buf) globalThis._bucketBuffer = buf;
  let data = null;
  if (Array.isArray(preloadedBuckets)) {
    data = {
      buckets: preloadedBuckets,
      total_messages: historySessionMeta.totalMessages || 0,
      is_managed: historySessionMeta.isManaged,
    };
  } else {
    try {
      data = await safe(`/api/sessions/${encodeURIComponent(sid)}/buckets?granularity=${encodeURIComponent(gran)}`);
    } finally {
      if (globalThis._bucketBuffer === buf && (!data || activeSession !== sid || gen !== historyBucketsGen)) {
        globalThis._bucketBuffer = null;
      }
    }
  }
  if (!data || activeSession !== sid || gen !== historyBucketsGen) return;

  const buckets = Array.isArray(data.buckets) ? data.buckets : [];
  historySessionMeta.totalMessages = Number(data.total_messages || 0);
  historySessionMeta.isManaged = Boolean(data.is_managed || historySessionMeta.isManaged);
  transcript.innerHTML = "";
  transcript.classList?.toggle?.("is-bucketed", true);
  current = null;
  historyLoadedStart = 0;
  historyHasOlder = false;
  historyLoadingOlder = false;

  let lastPlanCandidate = null;
  const hydrateTasks = [];
  resetHistoryDays(sid);
  const rollover = managedDayHistory();
  const today = localHistoryDay();
  if (rollover) historyOpenDay = today;

  const _bf = document.createDocumentFragment?.();
  const bucketFrag = (_bf && typeof _bf.appendChild === "function") ? _bf : null;
  const bucketTarget = bucketFrag || transcript;
  buckets.forEach((b, idx) => {
    const isLatest = idx === buckets.length - 1;
    const open = isLatest;
    const bucket = buildHistoryBucket(b, open);
    const { det, body } = bucket;
    if (det.dataset) det.dataset.bucketKey = String(b.key || "");
    // History and live events may arrive concurrently. Replace only the history nodes.
    const boundary = document.createComment("end of persisted history");
    body.appendChild(boundary);
    if (rollover) historyDays.set(b.key, bucket);
    bucketTarget.appendChild(det);
    let loadingNode = null;

    let cursor = b.end_idx;
    let loading = false;
    let openGen = 0;
    const older = el("button", "btn hist-earlier", "");
    older.type = "button";
    older.hidden = true;
    body.insertBefore(older, boundary);

    const hydrate = async () => {
      if (loading || cursor <= b.start_idx) return;
      loading = true;
      const myOpenGen = openGen;
      older.disabled = true;
      const start = Math.max(b.start_idx, cursor - 60);
      const key = [sid, gran, start, cursor].join(":");
      const prepend = cursor < b.end_idx;
      try {
        let items = historyBucketCache.get(key);
        if (!items && Array.isArray(tailMessages) && tailStart <= start && cursor <= tailStart + tailMessages.length) {
          items = tailMessages.slice(start - tailStart, cursor - tailStart);
        }
        if (!items) {
          loadingNode = el("div", "hist-bucket-loading", currentLang === "en" ? "Loading…" : "正在按需加载…");
          body.insertBefore(loadingNode, older.nextSibling || boundary);
          const url = "/api/sessions/" + encodeURIComponent(sid) + "/messages?start=" + start + "&end=" + cursor;
          const fetchFn = typeof _runBucketFetch === "function" ? () => _runBucketFetch(() => safe(url)) : () => safe(url);
          items = (await fetchFn())?.messages;
          if (activeSession !== sid || gen !== historyBucketsGen || !det.open || myOpenGen !== openGen) return;
        }
        if (!Array.isArray(items)) {
          older.hidden = false;
          older.textContent = currentLang === "en" ? "Retry" : "重试加载";
          return;
        }
        setBucketCache(key, items);
        const frag = document.createDocumentFragment();
        for (const m of items) {
          const cand = appendHistoryItem(m, { container: frag });
          if (isLatest && !prepend && cand) lastPlanCandidate = cand;
        }
        loadingNode?.remove();
        loadingNode = null;
        // Measure right before inserting `frag` so concurrent streaming growth below does not skew scrollTop.
        const previousHeight = prepend ? scroller.scrollHeight : 0;
        body.insertBefore(frag, older.nextSibling || boundary);
        cursor = start;
        older.hidden = start <= b.start_idx;
        older.textContent = (currentLang === "en" ? "Load earlier messages · " : "加载更早消息 · ") + (cursor - b.start_idx);
        if (prepend) scroller.scrollTop += scroller.scrollHeight - previousHeight;
      } finally {
        loadingNode?.remove();
        loadingNode = null;
        older.disabled = loading = false;
      }
    };
    older.onclick = hydrate;
    det.addEventListener("toggle", () => {
      if (det.open) {
        if (cursor === b.end_idx) hydrate();
      } else {
        openGen += 1;
        // Keep live events after the boundary, release only the persisted DOM.
        while (older.nextSibling && older.nextSibling !== boundary) older.nextSibling.remove();
        cursor = b.end_idx;
        older.hidden = true;
      }
    });
    if (open) hydrateTasks.push(hydrate());
  });
  if (bucketFrag) transcript.appendChild(bucketFrag);

  if (rollover) syncHistoryDay();
  renderHistoryModeBar({ bucketCount: buckets.length });
  if (hydrateTasks.length) await Promise.all(hydrateTasks);
  const bufferedEvents = (globalThis._bucketBuffer === buf && buf) ? buf.events.slice() : [];
  if (globalThis._bucketBuffer === buf) globalThis._bucketBuffer = null;
  if (activeSession !== sid || gen !== historyBucketsGen) return;

  const replayList = [];
  if (isLiveBusy && Array.isArray(liveEvents) && liveEvents.length) replayList.push(...liveEvents);
  if (bufferedEvents.length) replayList.push(...bufferedEvents);
  if (replayList.length) {
    replayList.forEach((liveEv) => {
      if (liveEv && liveEv.type && liveEv.type !== "resumed" && liveEv.type !== "cleared") {
        render(liveEv);
      }
    });
    if (current) flushAssistantMarkdown(current);
  } else if (!isLiveBusy && activeMode === "plan" && lastPlanCandidate && typeof attachPlanReview === "function") {
    attachPlanReview(lastPlanCandidate);
  }
  toggleEmpty();
  scroll(true);
}

function renderLoadOlderBar() {
  const existing = transcript.querySelector(".load-older-bar");
  if (existing) existing.remove();
  if (historyViewMode !== "flat" || !historyHasOlder || historyLoadedStart <= 0 || !activeSession) return;
  const bar = el("div", "load-older-bar");
  const btn = el("button", "load-older-btn",
    currentLang === "en"
      ? `Load older messages (${historyLoadedStart} more)`
      : `加载更早的对话（还有 ${historyLoadedStart} 轮）`
  );
  btn.type = "button";
  btn.onclick = async () => {
    if (historyLoadingOlder || !activeSession || !historyHasOlder) return;
    historyLoadingOlder = true;
    btn.disabled = true;
    btn.textContent = currentLang === "en" ? "Loading…" : "正在加载…";
    const targetSid = activeSession;
    const gen = historyBucketsGen;
    let succeeded = false;
    try {
      const data = await safe(`/api/sessions/${encodeURIComponent(targetSid)}/messages?before=${historyLoadedStart}&limit=25`);
      if (!data || activeSession !== targetSid || gen !== historyBucketsGen || historyViewMode !== "flat" || !bar.isConnected) return;
      const scrollEl = $("chat-scroll") || transcript.parentElement;
      const prevHeight = scrollEl ? scrollEl.scrollHeight : 0;
      const frag = document.createDocumentFragment();
      (data.messages || []).forEach((m) => appendHistoryItem(m, { container: frag }));
      historyLoadedStart = Number(data.loaded_start || 0);
      historyHasOlder = Boolean(data.has_older && historyLoadedStart > 0);
      bar.after(frag);
      succeeded = true;
      renderLoadOlderBar();
      renderHistoryModeBar();
      if (scrollEl) {
        const delta = scrollEl.scrollHeight - prevHeight;
        if (delta > 0) scrollEl.scrollTop += delta;
      }
    } finally {
      historyLoadingOlder = false;
      if (!succeeded && activeSession === targetSid && gen === historyBucketsGen && historyViewMode === "flat" && bar.isConnected) {
        renderLoadOlderBar();
      }
    }
  };
  bar.appendChild(btn);
  const modeBar = transcript.querySelector(".hist-mode-bar");
  if (modeBar) modeBar.after(bar);
  else transcript.prepend(bar);
}

function _revealTranscriptSmooth() {
  if (!transcript?.classList) return;
  transcript.classList.remove("is-switching");
  transcript.classList.add("is-revealing");
  requestAnimationFrame(() => {
    requestAnimationFrame(() => {
      transcript?.classList?.remove("is-revealing");
    });
  });
}

function onResumed(ev) {
  setCompactingState(false);
  _lastEventSeq = typeof ev.latest_seq === "number" ? ev.latest_seq : 0;
  resetHistoryDays();
  transcript.innerHTML = ""; current = null;
  transcript.classList?.toggle?.("is-bucketed", false);
  if (typeof activeQuestionCards !== "undefined") activeQuestionCards.clear();
  revokeAllBlobUrls();
  historyBucketsGen += 1;
  historyBucketCache.clear();
  historyLoadedStart = Number(ev.loaded_start || 0);
  historyHasOlder = Boolean(ev.has_older && historyLoadedStart > 0);
  historyLoadingOlder = false;
  const isManaged = Boolean(ev.is_managed || ev.managed);
  const multiDay = Boolean(ev.multi_day);
  const hasPastDay = Boolean(ev.has_past_day);
  const totalMsgs = Number(ev.total_messages ?? (ev.messages || []).length);
  historySessionMeta = { isManaged, multiDay, hasPastDay, totalMessages: totalMsgs };
  if (typeof resetPlanReviewState === "function") resetPlanReviewState();
  if (ev.id) {
    resumingId = "";
    setTurnPhase("");
    selectConversation(ev.id, ev.workspace || activeWorkspace);
    rememberLastSession(ev.id);
  }
  if (Array.isArray(ev.running_sessions)) syncRunningSessions(ev.running_sessions);
  cockpitViewSession = "__live__";

  const isLiveBusy = Boolean(ev.busy);
  historyViewMode = preferredHistoryMode(activeSession, { isManaged, multiDay, hasPastDay });
  if (totalMsgs === 0 && isManaged && historyViewMode === "day") {
    resetHistoryDays(activeSession);
    syncHistoryDay();
  }
  setBusy(isLiveBusy);
  sessionArtifacts = Array.isArray(ev.artifacts) ? ev.artifacts.slice() : [];
  selectedArtifactId = null;
  _loadedArtifactData = null;
  if (typeof renderPlanPane === "function") renderPlanPane(ev.plan || null);
  if (typeof renderQueueTray === "function") renderQueueTray();
  highlight(); renderCockpitToolbar();

  if (historyViewMode !== "flat" && activeSession && totalMsgs > 0) {
    const sidNow = activeSession;
    const preloadedBuckets = (historyViewMode === "day" && Array.isArray(ev.day_buckets)) ? ev.day_buckets : null;
    loadBucketedHistory(sidNow, historyViewMode, {
      tailMessages: ev.messages || [],
      tailStart: historyLoadedStart,
      isLiveBusy,
      liveEvents: ev.live_events || [],
      preloadedBuckets,
    }).then(() => {
      if (activeSession !== sidNow) return;
      if (ev.last_compaction) {
        renderCompactionBanner(ev.last_compaction);
      }
      if (!isLiveBusy && ev.interrupted_turn) {
        renderInterruptedTurnBanner(ev.interrupted_turn);
      }
      if (ev.last_compaction || (!isLiveBusy && ev.interrupted_turn)) {
        toggleEmpty();
        scroll(true);
      }
      restoreView(sidNow);
      _revealTranscriptSmooth();
    });
    return;
  }

  let lastPlanCandidate = null;
  const _if = document.createDocumentFragment?.();
  const initFrag = (_if && typeof _if.appendChild === "function") ? _if : null;
  (ev.messages || []).forEach((m) => {
    const cand = appendHistoryItem(m, initFrag ? { container: initFrag } : {});
    if (cand) lastPlanCandidate = cand;
  });
  if (initFrag) transcript.appendChild(initFrag);
  renderLoadOlderBar();
  renderHistoryModeBar();
  if (ev.last_compaction) renderCompactionBanner(ev.last_compaction);
  if (!isLiveBusy && ev.interrupted_turn) renderInterruptedTurnBanner(ev.interrupted_turn);
  current = null;
  if (isLiveBusy && Array.isArray(ev.live_events) && ev.live_events.length) {
    // Reconstruct the in-flight assistant turn so live streaming continues seamlessly.
    ev.live_events.forEach((liveEv) => {
      if (liveEv && liveEv.type && liveEv.type !== "resumed" && liveEv.type !== "cleared") {
        render(liveEv);
      }
    });
    if (current) flushAssistantMarkdown(current);
  } else if (!isLiveBusy && activeMode === "plan" && lastPlanCandidate && typeof attachPlanReview === "function") {
    attachPlanReview(lastPlanCandidate);
  }
  toggleEmpty(); scroll(true);
  restoreView(ev.id);
  _revealTranscriptSmooth();
}

// ---------- confirm & diff modals ----------
function askConfirm({ title, message, okText = "Confirm", danger = false }) {
  return new Promise((resolve) => {
    $("confirm-title").textContent = title;
    $("confirm-msg").textContent = message;
    const okBtn = $("confirm-ok");
    okBtn.textContent = okText;
    okBtn.className = "btn " + (danger ? "danger" : "primary");
    const prevFocus = document.activeElement;
    const modal = $("confirm-modal"); modal.classList.remove("hidden");
    setTimeout(() => okBtn.focus(), 0);
    const finish = (val) => {
      modal.classList.add("hidden");
      okBtn.onclick = null; $("confirm-cancel").onclick = null; modal.onclick = null;
      if (prevFocus && typeof prevFocus.focus === "function") try { prevFocus.focus(); } catch (_) {}
      resolve(val);
    };
    okBtn.onclick = () => finish(true);
    $("confirm-cancel").onclick = () => finish(false);
    modal.onclick = (e) => { if (e.target === modal) finish(false); };
  });
}
const _approvalQueue = [];
let _approvalActive = null;
let approvalFocus = null;
function restoreApprovalFocus() {
  const target = approvalFocus;
  approvalFocus = null;
  if (target?.isConnected && !target.closest("[inert]")) target.focus({preventScroll:true});
  else $("input").focus({preventScroll:true});
}
function cyclePanelFocus(event, panel) {
  const controls = [...panel.querySelectorAll("button:not(:disabled),input:not(:disabled),textarea:not(:disabled),select,summary,[tabindex='0']")]
    .filter(node => node.getClientRects().length && !node.closest("[inert]"));
  if (!controls.length) return;
  const first = controls[0], last = controls.at(-1);
  if (!panel.contains(document.activeElement) || document.activeElement === (event.shiftKey ? first : last)) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  }
}
document.addEventListener("keydown", event => {
  if (event.key !== "Tab" || $("activity").open) return;
  if (!$("modal").classList.contains("hidden")) return cyclePanelFocus(event, $("modal"));
  if (document.querySelector(".modal:not(.hidden), .popover:not(.hidden)")) return;
  if ($("app").matches(".overlay-right.insp-open")) cyclePanelFocus(event, $("inspector"));
  else if ($("app").matches(".overlay-left:not(.side-collapsed)")) cyclePanelFocus(event, $("sidebar"));
}, true);
function _renderApprovalItem(ev) {
  if ($("activity").open) $("activity").close();
  if (!approvalFocus) approvalFocus = document.activeElement;
  _approvalActive = ev;
  const suffix = _approvalQueue.length > 0 ? ` (+${_approvalQueue.length})` : "";
  const isSbxRetry = ev.tool === "bash_sandbox_retry";
  const isSbxBypass = ev.tool === "bash_sandbox_bypass";
  const modalCard = $("modal")?.querySelector(".modal-card");
  modalCard?.classList.toggle("is-sandbox-esc", isSbxRetry || isSbxBypass);

  if (isSbxRetry) {
    $("modal-tool").textContent = (currentLang === "en" ? "🛡 Sandbox Blocked — Retry?" : "🛡 沙盒拦截 — 是否放行重试") + suffix;
  } else if (isSbxBypass) {
    $("modal-tool").textContent = (currentLang === "en" ? "🛡 Sandbox Bypass Request" : "🛡 请求临时绕过沙盒") + suffix;
  } else {
    $("modal-tool").textContent = `${ev.tool || "tool"}${suffix}`;
  }

  const diffText = String(ev.diff || "");
  const pre = $("modal-diff"); pre.innerHTML = "";
  const frag = document.createDocumentFragment();
  let blockedDomains = [];
  diffText.split("\n").forEach((line) => {
    let cls = "";
    if (line.startsWith("+") && !line.startsWith("+++")) cls = "add";
    else if (line.startsWith("-") && !line.startsWith("---")) cls = "del";
    else if (line.startsWith("[SANDBOX") || line.startsWith("[AI 审批官") || line.startsWith("Reason:") || line.startsWith("Blocked domains:")) cls = "sbx-warn-ln";
    const dm = /^Blocked domains:\s*(.+)$/i.exec(line.trim());
    if (dm) blockedDomains = dm[1].split(",").map((s) => s.trim()).filter(Boolean);
    frag.appendChild(el("span", cls, line + "\n"));
  });
  pre.appendChild(frag);

  const approveBtn = $("approve");
  const approveDomBtn = $("approve-domain");
  const approveRemBtn = $("approve-remember");
  const rejectBtn = $("reject");
  if (approveBtn) {
    approveBtn.textContent = isSbxRetry
      ? (currentLang === "en" ? "Retry on Host Once" : "仅本次宿主机重试")
      : isSbxBypass
        ? (currentLang === "en" ? "Allow Host Run Once" : "仅本次宿主机放行")
        : (currentLang === "en" ? "Approve" : "批准");
  }
  if (rejectBtn) rejectBtn.textContent = currentLang === "en" ? "Reject" : "拒绝";
  if (approveDomBtn) {
    const showDom = isSbxRetry && blockedDomains.length > 0;
    approveDomBtn.classList.toggle("hidden", !showDom);
    if (showDom) {
      approveDomBtn.textContent = currentLang === "en"
        ? `Allow ${blockedDomains[0]} & Retry in Sandbox`
        : `放行 ${blockedDomains[0]} 并在沙盒重试`;
    }
  }
  if (approveRemBtn) {
    const isSbxHost = (isSbxRetry && blockedDomains.length === 0) || isSbxBypass;
    const canRememberTool = (ev.tool === "bash" || ev.tool === "write_file" || ev.tool === "edit_file") && !isSbxRetry && !isSbxBypass;
    const canRememberSbx = isSbxHost && activeRiskTier !== "high-stakes";
    const canRemember = canRememberTool || canRememberSbx;
    approveRemBtn.classList.toggle("hidden", !canRemember);
    if (canRemember) {
      approveRemBtn.textContent = canRememberSbx
        ? (currentLang === "en" ? "Allow & Remember Host Run" : "放行并记住免沙盒（本项目）")
        : (currentLang === "en" ? "Approve & Remember" : "批准并记住");
    }
  }

  const wsBadge = $("modal-ws-badge");
  if (wsBadge) {
    const wsName = ev.workspace_name || "";
    wsBadge.textContent = wsName ? `[${wsName}]` : "";
    wsBadge.classList.toggle("hidden", !wsName);
  }
  const persistWrap = $("approve-domain-persist-wrap");
  const persistCb = $("approve-domain-persist");
  if (persistWrap) {
    const showDom = isSbxRetry && blockedDomains.length > 0;
    persistWrap.classList.toggle("hidden", !showDom);
    if (showDom && persistCb) persistCb.checked = true;
  }

  $("modal").classList.remove("hidden");
  setTimeout(() => (isSbxRetry && blockedDomains.length > 0 ? approveDomBtn : approveBtn)?.focus(), 0);
  const decide = (ok, extra = {}) => {
    if (busy && !_approvalQueue.length) setTurnPhase("tools");
    $("modal").classList.add("hidden");
    send({
      type: ok ? "approve" : "reject",
      id: ev.id,
      ...(ev.preview_sha256 ? { preview_sha256: ev.preview_sha256 } : {}),
      ...extra,
    });
    _approvalActive = null;
    if (typeof _minimizedApprovals !== "undefined") _minimizedApprovals.delete(ev.id);
    if (_approvalQueue.length > 0) _renderApprovalItem(_approvalQueue.shift());
    else restoreApprovalFocus();
    if (typeof refreshAutonomyInbox === "function") refreshAutonomyInbox({ silent: true });
  };
  approveBtn.onclick = () => decide(true);
  if (approveDomBtn) {
    approveDomBtn.onclick = () => decide(true, {
      allow_domains: blockedDomains,
      persist_domain: Boolean($("approve-domain-persist")?.checked),
    });
  }
  if (approveRemBtn) approveRemBtn.onclick = () => decide(true, { remember: true });
  rejectBtn.onclick = () => decide(false);
  const minBtn = $("modal-minimize");
  if (minBtn) {
    minBtn.onclick = () => {
      if (typeof _minimizeActiveApproval === "function") _minimizeActiveApproval();
    };
  }
}
function onPermissionResolved(ev) {
  const rid = ev && ev.id ? String(ev.id) : "";
  if (!rid) return;
  for (let i = _approvalQueue.length - 1; i >= 0; i -= 1) {
    if (_approvalQueue[i] && String(_approvalQueue[i].id) === rid) {
      _approvalQueue.splice(i, 1);
    }
  }
  if (typeof _minimizedApprovals !== "undefined") {
    _minimizedApprovals.delete(rid);
  }
  if (_approvalActive && String(_approvalActive.id) === rid) {
    if (busy && !_approvalQueue.length) setTurnPhase("tools");
    $("modal").classList.add("hidden");
    _approvalActive = null;
    if (_approvalQueue.length > 0) _renderApprovalItem(_approvalQueue.shift());
    else restoreApprovalFocus();
  }
  if (typeof refreshAutonomyInbox === "function") refreshAutonomyInbox({ silent: true });
}
function showDiff(ev) {
  if (!ev) return;
  const rid = ev.id != null ? String(ev.id) : "";
  if (rid && _approvalActive && String(_approvalActive.id) === rid) return;
  if (rid && _approvalQueue.some((x) => x && String(x.id) === rid)) return;
  if (_approvalActive) {
    _approvalQueue.push(ev);
    const suffix = ` (+${_approvalQueue.length})`;
    $("modal-tool").textContent = `${_approvalActive.tool || "tool"}${suffix}`;
    return;
  }
  _renderApprovalItem(ev);
}

// ---------- socket & busy/stop button ----------
let _lastEventSeq = 0;
let _wsRetryMs = 1500;
let _wsReconnectTimer = 0;
let _wsBannerTimer = 0;

function setConnState(state) {
  const dot = $("conn-dot");
  if (dot) {
    dot.className = "dot" + (state === "on" ? " on" : state === "err" ? " err" : "");
    dot.title = state === "on" ? "Connected" : state === "err" ? "Disconnected" : "Reconnecting…";
  }
  const banner = $("conn-banner");
  if (!banner) return;
  if (state === "on") {
    if (_wsBannerTimer) { clearTimeout(_wsBannerTimer); _wsBannerTimer = 0; }
    banner.classList.add("hidden");
  } else if (wsEverConnected && !_wsBannerTimer && banner.classList.contains("hidden")) {
    _wsBannerTimer = setTimeout(() => {
      _wsBannerTimer = 0;
      if (!ws || ws.readyState !== 1) banner.classList.remove("hidden");
    }, 3000);
  }
}
$("conn-retry-btn")?.addEventListener("click", () => {
  if (_wsReconnectTimer) { clearTimeout(_wsReconnectTimer); _wsReconnectTimer = 0; }
  _wsRetryMs = 1500;
  connect();
});
let wsPingTimer = null;
let wsEverConnected = false;
function viewKey() { return "codelet_view_v1_" + JSON.stringify([activeWorkspace, activeSession]); }
function rememberView() {
  if (!activeSession || resumingId) return;
  const state = { tab:activeInspectorTab, open:isInspectorOpen(), mode:historyViewMode,
    distance:atBottom() ? 0 : Math.max(0,scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop),
    panes:[...document.querySelectorAll("#inspector details[id][open]")].map(d=>d.id) };
  try { localStorage.setItem(viewKey(),JSON.stringify(state)); } catch (_) {}
}
function restoreView(id) {
  if (!id || id !== activeSession) return;
  let view;
  try { view = JSON.parse(localStorage.getItem(viewKey())); } catch (_) {}
  if (!view) return;
  if (!compactLeft && !$("app").classList.contains("overlay-right")) {
    const targetTab = view.tab === "tasks" ? "changes" : view.tab;
    if (view.open && [...document.querySelectorAll(".insp-pane")].some(el=>el.dataset.pane===targetTab)) openInspector(targetTab);
    else closeInspector();
  }
  document.querySelectorAll("#inspector details[id]").forEach(d=>{ d.open = view.panes?.includes(d.id) || false; });
  if (view.mode === historyViewMode && view.distance > 0) requestAnimationFrame(()=>{
    if (id !== activeSession || resumingId) return;
    _pauseAutoFollow();
    scroller.scrollTop = Math.max(0,scroller.scrollHeight-scroller.clientHeight-view.distance);
  });
}
window.addEventListener("pagehide",rememberView);
function send(o) {
  if (ws && ws.readyState === 1) {
    if (["resume", "set_workspace", "new_conversation"].includes(o.type)) {
      // An explicit navigation must win over a slower startup session listing.
      autoResumeDone = true;
      rememberView();
    }
    ws.send(JSON.stringify(o));
    if (["resume", "new_conversation", "set_workspace"].includes(o.type) && compactLeft) dismissDrawer();
    if (o.type === "resume") {
      resumingId = o.id;
      if (typeof setMainView === "function" && activeMainView !== "chat") setMainView("chat");
    }
    if (o.type === "new_conversation" || o.type === "set_workspace") {
      resumingId = "__switch__";
      if (typeof setMainView === "function" && activeMainView !== "chat") setMainView("chat");
    }
    return true;
  }
  return false;
}
function connect() {
  if (_wsReconnectTimer) { clearTimeout(_wsReconnectTimer); _wsReconnectTimer = 0; }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const wsUrl = (window.CodeletPlatform && typeof window.CodeletPlatform.getWsUrl === "function")
    ? window.CodeletPlatform.getWsUrl(_lastEventSeq)
    : `${proto}://${location.host}/ws`;
  if (!wsUrl) {
    setConnState("off");
    return;
  }
  setConnState("wait");
  if (wsPingTimer) { clearInterval(wsPingTimer); wsPingTimer = null; }
  ws = new WebSocket(wsUrl);
  window.connect = connect;
  ws.onopen = () => {
    _wsRetryMs = 1500;
    setConnState("on");
    const isReconnect = wsEverConnected;
    wsEverConnected = true;
    for (const item of delivery.pending.values()) {
      send({type: "message_status", session_id: item.sessionId, client_message_id: item.id});
    }
    wsPingTimer = setInterval(() => {
      if (ws && ws.readyState === 1) send({ type: "ping", ts: Date.now() });
    }, 25000);
    if (isReconnect && activeSession && (!unsavedChat || busy)) {
      // Always re-attach activeSession after a disconnect (idle or busy) so the
      // new backend Connection never splits into an empty session; clear stale modals.
      if (typeof _dismissStaleApprovalModal === "function") _dismissStaleApprovalModal();
      send({ type: "resume", id: activeSession, ...(_lastEventSeq > 0 ? { last_seq: _lastEventSeq } : {}) });
    }
  };
  ws.onclose = (event) => {
    if (event.code === 1013) showAppToast(currentLang === "en"
      ? "Connection fell behind. Reconnecting to restore the conversation…"
      : "消息积压，正在重新连接并恢复对话…", "warn");
    connectionId = "";
    resumingId = "";
    globalThis._bucketBuffer = null;
    stopPluginPanelRefresh();
    setConnState("wait");
    if (wsPingTimer) { clearInterval(wsPingTimer); wsPingTimer = null; }
    const wait = _wsRetryMs;
    _wsRetryMs = Math.min(15000, Math.round(_wsRetryMs * 1.6));
    _wsReconnectTimer = setTimeout(connect, wait);
  };
  ws.onerror = () => setConnState("err");
  ws.onmessage = (e) => {
    try {
      const msg = JSON.parse(e.data);
      if (msg && typeof msg.latest_seq === "number") _lastEventSeq = msg.latest_seq;
      if (msg && typeof msg.seq === "number" && msg.seq > _lastEventSeq) _lastEventSeq = msg.seq;
      render(msg);
    } catch (err) {
      console.error("ws message render error:", err);
    }
  };
}
if (window.CodeletPlatform && typeof window.CodeletPlatform.onVisibilityChange === "function") {
  window.CodeletPlatform.onVisibilityChange((st) => {
    if (ws && ws.readyState === 1 && window.CodeletPlatform.state.isRemote) {
      send({ type: "client_presence", state: st });
    }
  });
}
function _dismissStaleApprovalModal() {
  const m = $("modal");
  if (m && !m.classList.contains("hidden")) m.classList.add("hidden");
  if (typeof _approvalActive !== "undefined") _approvalActive = null;
  if (typeof _approvalQueue !== "undefined") _approvalQueue.length = 0;
  if (typeof approvalFocus !== "undefined") approvalFocus = null;
}
function toolBadge(running, failed) {
  if (running) return "";
  if (failed) return currentLang === "en" ? "Error" : "失败";
  return "✓";
}
function setTurnPhase(phase) {
  renderTurnPhase($("turn-phase"), phase, currentLang);
}
function setBusy(b) {
  busy = b;
  if (b) {
    if (!_turnLiveStartedAt) _turnLiveStartedAt = Date.now();
    if (!_busyElapsedTimer) {
      _busyElapsedTimer = setInterval(() => {
        if (!busy) {
          clearInterval(_busyElapsedTimer);
          _busyElapsedTimer = 0;
          return;
        }
        if (!document.hidden) _refreshTurnElapsedBar(current && !current.finalized ? current : null);
      }, 500);
    }
  } else {
    _turnLiveStartedAt = 0;
    if (_busyElapsedTimer) { clearInterval(_busyElapsedTimer); _busyElapsedTimer = 0; }
  }
  setTurnPhase(b ? "pending" : "");
  _refreshTurnElapsedBar(b && current && !current.finalized ? current : null);
  const btn = $("send");
  btn.classList.toggle("stop", b);
  btn.innerHTML = b ? SVG_STOP : SVG_SEND;
  btn.title = b ? (currentLang === "en" ? "Stop current turn" : "停止当前回复") : (currentLang === "en" ? "Send (Enter)" : "发送 (Enter)");
  if (b && typeof hidePlanOverlays === "function") hidePlanOverlays();
  if (typeof refreshAllPlanCardsI18n === "function") refreshAllPlanCardsI18n();
  if (typeof updateQueueSendBtn === "function") updateQueueSendBtn();
  const tpCompact = $("tp-compact-btn");
  if (tpCompact) tpCompact.disabled = isCompacting || b || !activeSession;
  if (b) {
    dismissedTabsThisTurn.clear();
  }
  if (!b) {
    historyTurnDay = null;
    if (managedDayHistory() && historyOpenDay !== localHistoryDay()) syncHistoryDay();
  }
}

// ---------- theme & sidebar ----------
function syncDesktopTheme() {
  const dApi = desktopApi();
  if (!dApi || typeof dApi.setTheme !== "function") return;
  const root = document.documentElement;
  const attr = root.getAttribute("data-theme");
  const isDark = attr === "dark" || (!attr && window.matchMedia("(prefers-color-scheme: dark)").matches);
  const pal = root.getAttribute("data-palette") || "warm";
  let bgColor = "";
  let symbolColor = "";
  try {
    const cs = getComputedStyle(root);
    bgColor = (cs.getPropertyValue("--sidebar") || "").trim();
    symbolColor = (cs.getPropertyValue("--muted") || "").trim();
  } catch (_) {}
  dApi.setTheme({ theme: isDark ? "dark" : "light", palette: pal, bgColor, symbolColor });
}

function applyTheme(theme) {
  const root = document.documentElement;
  if (theme === "dark" || theme === "light") root.setAttribute("data-theme", theme);
  else root.removeAttribute("data-theme");
  const isDark = theme === "dark" || (!theme && window.matchMedia("(prefers-color-scheme: dark)").matches);
  const tbtn = $("theme-toggle");
  if (tbtn) {
    tbtn.innerHTML = isDark ? SVG_SUN : SVG_MOON;
    tbtn.title = isDark ? "Switch to light theme" : "Switch to dark theme";
  }
  const genTheme = $("st-gen-theme");
  if (genTheme) genTheme.value = (theme === "dark" || theme === "light") ? theme : "system";
  syncDesktopTheme();
  if (typeof broadcastThemeToPluginApps === "function") broadcastThemeToPluginApps();
}
function toggleLightDarkTheme() {
  const cur = document.documentElement.getAttribute("data-theme");
  const isDark = cur === "dark" || (!cur && window.matchMedia("(prefers-color-scheme: dark)").matches);
  const next = isDark ? "light" : "dark";
  try { localStorage.setItem("codelet_theme", next); } catch (_) {}
  applyTheme(next);
}
if (desktopApi()?.isDesktop) {
  document.documentElement.classList.add("is-desktop");
  if (desktopApi().platform === "darwin") document.documentElement.classList.add("is-mac");
  $("desktop-titlebar")?.classList.remove("hidden");
  $("dt-ws-chip")?.addEventListener("click", () => $("ws-chip")?.click());
}
try {
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    const saved = document.documentElement.getAttribute("data-theme");
    if (!saved) applyTheme(null);
  });
} catch (_) {}
$("theme-toggle")?.addEventListener("click", toggleLightDarkTheme);
$("toggle-sidebar").addEventListener("click", () => {
  const collapsed = $("app").classList.toggle("side-collapsed");
  if (!compactLeft) {
    try { localStorage.setItem("codelet_side_collapsed", collapsed ? "1" : "0"); } catch (_) {}
  }
  syncPaneLayout();
});

// ---------- draggable pane resizers ----------
const DEFAULT_SIDE_W = 284, DEFAULT_INSP_W = 428, WIDE_INSP_W = 680, MAX_INSP_W = 920;
let _prevNarrowInspW = DEFAULT_INSP_W;
function syncInspectorExpandBtn() {
  const btn = $("insp-expand-btn");
  const app = $("app");
  if (!btn || !app) return;
  const curW = parseFloat(getComputedStyle(app).getPropertyValue("--insp-w")) || DEFAULT_INSP_W;
  const isWide = curW >= 560;
  btn.classList.toggle("active", isWide);
  btn.setAttribute("aria-pressed", isWide ? "true" : "false");
  btn.title = isWide
    ? (currentLang === "en" ? "Restore standard inspector width" : "恢复标准侧栏宽度")
    : (currentLang === "en" ? "Expand inspector to wide mode" : "切换宽屏侧栏（适合阅读报告与 Diff）");
}
function setPaneWidth(varName, px, storageKey) {
  const app = $("app");
  app.style.setProperty(varName, Math.round(px) + "px");
  syncPaneLayout();
  if (storageKey) { try { localStorage.setItem(storageKey, String(Math.round(px))); } catch (_) {} }
  if (varName === "--insp-w") {
    syncInspectorExpandBtn();
    updateInspectorTabsOverflow();
  }
}
$("insp-expand-btn")?.addEventListener("click", () => {
  const app = $("app");
  const curW = parseFloat(getComputedStyle(app).getPropertyValue("--insp-w")) || DEFAULT_INSP_W;
  if (curW >= 560) {
    setPaneWidth("--insp-w", Math.max(320, Math.min(520, _prevNarrowInspW || DEFAULT_INSP_W)), "codelet_insp_w");
  } else {
    _prevNarrowInspW = curW;
    const otherW = app.classList.contains("side-collapsed") ? 0 : (parseFloat(getComputedStyle(app).getPropertyValue("--side-w")) || DEFAULT_SIDE_W);
    const maxAllowed = Math.max(480, Math.min(MAX_INSP_W, Math.floor(window.innerWidth * 0.62), window.innerWidth - otherW - 320));
    setPaneWidth("--insp-w", Math.min(WIDE_INSP_W, maxAllowed), "codelet_insp_w");
  }
});
function wireResizer(elId, { side, varName, storageKey, minW, maxW, defaultW }) {
  const handle = $(elId);
  if (!handle) return;
  handle.addEventListener("dblclick", () => setPaneWidth(varName, defaultW, storageKey));
  handle.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const app = $("app");
    handle.setPointerCapture(e.pointerId);
    handle.classList.add("active");
    app.classList.add("resizing");

    const onMove = (ev) => {
      const vw = window.innerWidth;
      const otherW = side === "left"
        ? (app.classList.contains("insp-open") ? parseFloat(getComputedStyle(app).getPropertyValue("--insp-w")) || DEFAULT_INSP_W : 0)
        : (app.classList.contains("side-collapsed") ? 0 : parseFloat(getComputedStyle(app).getPropertyValue("--side-w")) || DEFAULT_SIDE_W);
      const viewportCap = side === "right" ? Math.floor(vw * 0.65) : maxW;
      const availMax = Math.max(minW, Math.min(maxW, viewportCap, vw - otherW - 530));
      const raw = side === "left" ? ev.clientX : (vw - ev.clientX);
      const clamped = Math.max(minW, Math.min(availMax, raw));
      app.style.setProperty(varName, Math.round(clamped) + "px");
      if (varName === "--insp-w") {
        syncInspectorExpandBtn();
        updateInspectorTabsOverflow();
      }
    };
    const onUp = () => {
      handle.classList.remove("active");
      app.classList.remove("resizing");
      syncPaneLayout();
      const finalW = parseFloat(getComputedStyle(app).getPropertyValue(varName)) || defaultW;
      try { localStorage.setItem(storageKey, String(Math.round(finalW))); } catch (_) {}
      handle.removeEventListener("pointermove", onMove);
      handle.removeEventListener("pointerup", onUp);
      handle.removeEventListener("pointercancel", onUp);
    };
    handle.addEventListener("pointermove", onMove);
    handle.addEventListener("pointerup", onUp);
    handle.addEventListener("pointercancel", onUp);
  });
}
wireResizer("resizer-left", { side: "left", varName: "--side-w", storageKey: "codelet_side_w", minW: 200, maxW: 520, defaultW: DEFAULT_SIDE_W });
wireResizer("resizer-right", { side: "right", varName: "--insp-w", storageKey: "codelet_insp_w", minW: 300, maxW: MAX_INSP_W, defaultW: DEFAULT_INSP_W });
["nav-sessions", "nav-plugins", "nav-tools", "nav-skills"].forEach((id) => {
  const d = $(id);
  if (!d) return;
  try {
    const saved = localStorage.getItem("codelet_" + id);
    if (saved === "1") d.open = true;
    else if (saved === "0") d.open = false;
  } catch (_) {}
  d.addEventListener("toggle", () => {
    try { localStorage.setItem("codelet_" + id, d.open ? "1" : "0"); } catch (_) {}
    if (!applyingWsUi) {
      wsUiState.nav_open[id] = d.open;
      send({ type: "set_ui_state", nav_open: { [id]: d.open } });
    }
  });
});
// Any upward wheel / touch scroll immediately releases auto-follow so the
// first notch of the scroll wheel never twitches back to the bottom.
scroller.addEventListener("wheel", (e) => {
  if (e.deltaY < 0) _pauseAutoFollow(600);
}, { passive: true });
let _touchStartY = null;
scroller.addEventListener("touchstart", (e) => {
  if (e.touches && e.touches.length) _touchStartY = e.touches[0].clientY;
}, { passive: true });
scroller.addEventListener("touchmove", (e) => {
  if (_touchStartY != null && e.touches && e.touches.length) {
    if (e.touches[0].clientY > _touchStartY + 4) _pauseAutoFollow(600);
  }
}, { passive: true });
let _smoothScrollTimer = 0;
function updateScrollBottomBtn(dist) {
  const btn = $("scroll-bottom");
  if (!btn) return;
  const far = dist > 120;
  btn.classList.toggle("hidden", !far);
  if (autoFollow) unreadSteps = 0;
  btn.classList.toggle("has-new", far && (busy || unreadSteps > 0) && !autoFollow);
  btn.querySelector(".sb-new-label").textContent = unreadSteps
    ? (currentLang === "en" ? unreadSteps + " updates" : unreadSteps + " 条新进展")
    : (currentLang === "en" ? "New content" : "有新内容");
}
scroller.addEventListener("scroll", () => {
  const curTop = scroller.scrollTop;
  const dist = scroller.scrollHeight - curTop - scroller.clientHeight;
  if (!_programmaticScroll) {
    if (curTop < _lastScrollTop - 1) {
      // User scrolled upward (wheel, scrollbar drag, PageUp/ArrowUp)
      _pauseAutoFollow(450);
    } else if (dist <= 16 && Date.now() >= _userScrollLockUntil) {
      // User intentionally returned all the way to the bottom -> re-enable follow
      autoFollow = true;
    } else if (dist > 24) {
      autoFollow = false;
    }
  } else if (dist <= 8) {
    _programmaticScroll = false;
    if (_smoothScrollTimer) { clearTimeout(_smoothScrollTimer); _smoothScrollTimer = 0; }
  }
  _lastScrollTop = curTop;
  updateScrollBottomBtn(dist);
}, { passive: true });
$("scroll-bottom").addEventListener("click", () => {
  unreadSteps = 0;
  autoFollow = true;
  _userScrollLockUntil = 0;
  _programmaticScroll = true;
  if (_smoothScrollTimer) clearTimeout(_smoothScrollTimer);
  _smoothScrollTimer = setTimeout(() => { _programmaticScroll = false; _smoothScrollTimer = 0; }, 500);
  scroller.scrollTo({ top: scroller.scrollHeight, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  const btn = $("scroll-bottom");
  btn.classList.add("hidden");
  btn.classList.remove("has-new");
});
if (typeof ResizeObserver === "function") {
  new ResizeObserver(() => {
    if (autoFollow && Date.now() >= _userScrollLockUntil) {
      scroll();
    } else if (busy) {
      const dist = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
      updateScrollBottomBtn(dist);
    }
  }).observe(transcript);
}

// ---------- uploads / paste / drag-drop & image lightbox ----------
function openImageLightbox(src, alt = "") {
  if (!src) return;
  let lb = $("img-lightbox");
  if (!lb) {
    lb = el("div", "img-lightbox hidden");
    lb.id = "img-lightbox";
    lb.setAttribute("role", "dialog");
    lb.setAttribute("aria-modal", "true");
    lb.setAttribute("aria-label", "Image preview");
    const closeBtn = el("button", "img-lb-close", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "Close preview");
    const img = document.createElement("img");
    img.className = "img-lb-img";
    const cap = el("div", "img-lb-cap");
    lb.appendChild(closeBtn);
    lb.appendChild(img);
    lb.appendChild(cap);
    const hide = () => lb.classList.add("hidden");
    closeBtn.onclick = hide;
    lb.onclick = (e) => { if (e.target === lb) hide(); };
    document.body.appendChild(lb);
  }
  lb.querySelector(".img-lb-img").src = src;
  lb.querySelector(".img-lb-img").alt = alt || "preview";
  lb.querySelector(".img-lb-cap").textContent = alt || "";
  lb.classList.remove("hidden");
}

document.addEventListener("click", (e) => {
  const fitBtn = e.target && e.target.closest ? e.target.closest(".code-fit") : null;
  if (fitBtn) {
    const blk = fitBtn.closest(".code-block");
    if (blk) {
      const nextOn = !blk.classList.contains("is-fitted");
      blk.dataset.fitManual = nextOn ? "on" : "off";
      if (nextOn && blk.classList.contains("wrapped")) {
        blk.classList.remove("wrapped");
        blk.querySelector(".code-wrap")?.classList.remove("active");
      }
      _measureAndFitCodeBlock(blk);
    }
    return;
  }
  const wrapBtn = e.target && e.target.closest ? e.target.closest(".code-wrap") : null;
  if (wrapBtn) {
    const blk = wrapBtn.closest(".code-block");
    if (blk) {
      const wrapped = blk.classList.toggle("wrapped");
      wrapBtn.classList.toggle("active", wrapped);
      _measureAndFitCodeBlock(blk);
    }
    return;
  }
  const zoomBtn = e.target && e.target.closest ? e.target.closest(".code-zoom") : null;
  if (zoomBtn) {
    const blk = zoomBtn.closest(".code-block");
    const codeEl = blk && blk.querySelector("pre code");
    if (codeEl) {
      const raw = codeEl.textContent || "";
      const lang = blk.querySelector(".code-lang")?.firstChild?.textContent?.trim() || "text";
      const runs = raw.match(/`+/g) || [];
      const maxTicks = runs.reduce((m, s) => Math.max(m, s.length), 2);
      const fence = "`".repeat(maxTicks + 1);
      const lineCount = raw ? raw.split("\n").length : 0;
      const isEn = currentLang === "en";
      openMarkdownReader({
        title: blk.classList.contains("is-diagram")
          ? (isEn ? "Diagram Preview" : "示意图预览")
          : (isEn ? `Code Preview (${lang})` : `代码块预览（${lang}）`),
        subtitle: `${lang} · ${lineCount}${isEn ? " lines" : " 行"}`,
        markdown: `${fence}${lang}\n${raw}\n${fence}`,
        filename: `snippet.${/^[a-z0-9]+$/i.test(lang) ? lang : "txt"}`,
      });
    }
    return;
  }
  const expBtn = e.target && e.target.closest ? e.target.closest(".code-expand-btn") : null;
  if (expBtn) {
    const blk = expBtn.closest(".code-block");
    if (blk) {
      const expanded = blk.classList.toggle("expanded");
      const n = expBtn.dataset.lines || "";
      expBtn.textContent = expanded ? "收起代码" : `展开全部 (${n} 行)`;
    }
    return;
  }
  const img = e.target && e.target.closest ? e.target.closest(".att-chip img, .msg.user .att img") : null;
  if (img && img.src) {
    openImageLightbox(img.src, img.alt || "");
  }
});

let _uploadingChips = [];
async function uploadFiles(fileList) {
  const sid = activeSession;
  if (!sid || resumingId || !connectionId) return;
  const files = [...fileList];
  if (!files.length) return;
  const placeholders = files.map((f) => ({
    name: f.name || "file",
    is_image: f.type.startsWith("image/"),
    url: trackBlobUrl(f),
    uploading: true,
    sid,
  }));
  _uploadingChips.push(...placeholders);
  renderAttachments();
  const fd = new FormData();
  files.forEach((f) => fd.append("files", f));
  let res;
  try {
    const httpRes = await workspaceFetch("/api/upload", { method: "POST", body: fd });
    if (!httpRes.ok) throw new Error(`HTTP ${httpRes.status}`);
    res = await httpRes.json();
  } catch (err) {
    _uploadingChips = _uploadingChips.filter((p) => !placeholders.includes(p));
    placeholders.forEach(p => releaseBlob(p.url));
    renderAttachments();
    showToast(
      (currentLang === "en" ? "Upload failed: " : "附件上传失败：") + (err && err.message ? err.message : "network error"),
      { level: "err" }
    );
    return;
  }
  _uploadingChips = _uploadingChips.filter((p) => !placeholders.includes(p));
  const target = sid === activeSession ? attachments : stagedFiles.get(sid) || [];
  if (sid !== activeSession) stagedFiles.set(sid, target);
  (res.files || []).forEach((sv, i) => target.push({ ...sv, url: placeholders[i] && placeholders[i].url }));
  renderAttachments();
}
function renderAttachments() {
  const box = $("attachments"); box.innerHTML = "";
  attachments.forEach((a, idx) => {
    const chip = el("div", "att-chip");
    if (a.is_image && a.url) {
      const im = document.createElement("img");
      im.src = a.url;
      im.alt = a.name || "image";
      im.title = currentLang === "en" ? "Click to preview" : "点击放大预览";
      chip.appendChild(im);
    }
    chip.appendChild(el("span", null, a.name));
    const x = el("button", "x", "×");
    x.type = "button";
    x.setAttribute("aria-label", `Remove ${a.name || "attachment"}`);
    x.onclick = () => {
      discardUploads(attachments.splice(idx, 1));
      renderAttachments();
    };
    chip.appendChild(x); box.appendChild(chip);
  });
  _uploadingChips.filter(p => p.sid === activeSession).forEach((p) => {
    const chip = el("div", "att-chip uploading");
    chip.appendChild(el("span", "att-spin"));
    chip.appendChild(el("span", null, p.name));
    box.appendChild(chip);
  });
  if (typeof updateQueueSendBtn === "function") updateQueueSendBtn();
}
function extractClipboardFiles(e) {
  const cd = e.clipboardData;
  if (!cd) return [];
  const fromItems = [...(cd.items || [])]
    .filter((it) => it.kind === "file")
    .map((it) => it.getAsFile())
    .filter(Boolean);
  if (fromItems.length) return fromItems;
  return [...(cd.files || [])].filter(Boolean);
}
$("attach").addEventListener("click", () => $("file-input").click());
$("file-input").addEventListener("change", (e) => { uploadFiles(e.target.files); e.target.value = ""; });
$("input").addEventListener("paste", (e) => {
  const files = extractClipboardFiles(e);
  if (files.length) { e.preventDefault(); uploadFiles(files); }
});
let dragDepth = 0;
window.addEventListener("dragenter", (e) => {
  if (!e.dataTransfer?.types?.includes("Files")) return;
  e.preventDefault(); dragDepth++; $("drop-overlay").classList.remove("hidden");
});
window.addEventListener("dragover", (e) => { if (e.dataTransfer?.types?.includes("Files")) e.preventDefault(); });
window.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (dragDepth === 0) $("drop-overlay").classList.add("hidden"); });
window.addEventListener("drop", (e) => {
  dragDepth = 0; $("drop-overlay").classList.add("hidden");
  if (!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  const insp = $("inspector");
  const inBtw = Boolean(
    $("app")?.classList.contains("insp-open") &&
    activeInspectorTab === "btw" &&
    (e.target?.closest?.("#inspector") || (insp && e.clientX >= insp.getBoundingClientRect().left))
  );
  if (inBtw) uploadBtwFiles(e.dataTransfer.files);
  else uploadFiles(e.dataTransfer.files);
});

// ---------- slash & @mention autocomplete + composer token effects ----------
const _SLASH_ZH_DESC = {
  compact: "压缩上下文并生成摘要，释放窗口空间",
  clear: "清空当前对话并开启全新会话",
  export: "导出当前对话为 Markdown 文件",
  evolve: "会话审计、记忆/经验减熵体检与自进化 (audit | reflect | hygiene | exp)",
  memory: "查看跨会话持久化记忆索引",
  goal: "在后台发起带预算与步数上限的自主目标任务",
  btw: "基于当前上下文发起侧边旁路提问",
  mode: "切换执行模式 (normal | ask | plan | auto)",
  model: "切换模型或查看当前模型配置",
  skills: "列出已加载的程序化技能",
  tools: "查看当前会话启用的工具列表",
  help: "查看可用斜杠指令帮助",
};
function _slashZhDesc(name, fallback) {
  if (currentLang === "en") return fallback || "";
  return _SLASH_ZH_DESC[String(name || "").toLowerCase()] || fallback || "";
}

const _MENTION_EXT_META = {
  py: { tag: "PY", cls: "ext-py" },
  js: { tag: "JS", cls: "ext-js" },
  cjs: { tag: "JS", cls: "ext-js" },
  mjs: { tag: "JS", cls: "ext-js" },
  ts: { tag: "TS", cls: "ext-ts" },
  tsx: { tag: "TSX", cls: "ext-ts" },
  jsx: { tag: "JSX", cls: "ext-js" },
  md: { tag: "MD", cls: "ext-md" },
  json: { tag: "JSON", cls: "ext-cfg" },
  yaml: { tag: "YML", cls: "ext-cfg" },
  yml: { tag: "YML", cls: "ext-cfg" },
  toml: { tag: "TOML", cls: "ext-cfg" },
  css: { tag: "CSS", cls: "ext-ui" },
  html: { tag: "HTML", cls: "ext-ui" },
  sh: { tag: "SH", cls: "ext-sh" },
  ps1: { tag: "PS1", cls: "ext-sh" },
};

let _acMode = ""; // "" | "slash" | "mention"
let _acItems = [];
let _mentionFilesCache = { ws: "", at: 0, files: [], total: 0 };
let _mentionFetchTimer = 0;
let _mentionFetchSeq = 0;

function getMatchingCommands(val) {
  if (!val.startsWith("/") || /\s/.test(val)) return [];
  const q = val.slice(1).toLowerCase();
  return availableCommands
    .filter((c) => !q || c.name.toLowerCase().includes(q) || (_slashZhDesc(c.name, c.description) || "").toLowerCase().includes(q))
    .sort((a, b) => {
      const as = a.name.toLowerCase().startsWith(q) ? 0 : 1;
      const bs = b.name.toLowerCase().startsWith(q) ? 0 : 1;
      return as - bs || a.name.localeCompare(b.name);
    });
}

function getActiveMentionToken(inp) {
  if (!inp) return null;
  const val = inp.value || "";
  const pos = typeof inp.selectionStart === "number" ? inp.selectionStart : val.length;
  const before = val.slice(0, pos);
  const m = /(^|[\s(（【\[])@([^\s@]*)$/.exec(before);
  if (!m) return null;
  return {
    start: pos - m[2].length - 1,
    end: pos,
    query: m[2],
  };
}

async function _ensureMentionFiles(query = "") {
  const wsKey = activeWorkspace || "__default__";
  const now = Date.now();
  const cleanQ = (query || "").trim();
  // Only serve the 15s cache when query is empty; non-empty queries always
  // search the full workspace on the server so deep subdirectory files appear.
  if (!cleanQ && _mentionFilesCache.ws === wsKey && now - _mentionFilesCache.at < 15000 && _mentionFilesCache.files.length) {
    return { files: _mentionFilesCache.files, total: _mentionFilesCache.total || _mentionFilesCache.files.length };
  }
  const r = await safe(`/api/workspace/files?limit=80${cleanQ ? "&q=" + encodeURIComponent(cleanQ) : ""}`);
  if (r && r.ok && Array.isArray(r.files)) {
    const total = Number(r.total || r.files.length);
    if (!cleanQ) _mentionFilesCache = { ws: wsKey, at: Date.now(), files: r.files, total };
    return { files: r.files, total };
  }
  return { files: _mentionFilesCache.files || [], total: _mentionFilesCache.total || 0 };
}

function _mentionFuzzyMatches(q, pLow) {
  if (!q) return true;
  if (pLow.includes(q)) return true;
  const parts = q.split(/[\s/_-]+/).filter(Boolean);
  if (parts.length > 1 && parts.every((t) => pLow.includes(t))) return true;
  let idx = 0;
  for (let i = 0; i < pLow.length && idx < q.length; i++) {
    if (pLow[i] === q[idx]) idx++;
  }
  return idx === q.length;
}

function _buildMentionCandidates(query, files) {
  const q = (query || "").toLowerCase();
  const en = currentLang === "en";
  const out = [];
  const builtins = [
    { insert: "@git", label: "@git", sub: en ? "Reference current uncommitted git changes" : "引用当前工作区未提交的 Git 改动", tag: "CTX", cls: "ext-ctx" },
    { insert: "@todos", label: "@todos", sub: en ? "Reference current task checklist" : "引用当前任务清单与待办", tag: "CTX", cls: "ext-ctx" },
  ];
  builtins.forEach((b) => {
    if (!q || b.label.toLowerCase().includes(q) || b.sub.toLowerCase().includes(q)) out.push(b);
  });
  // Skills loaded in session (cached in availableSkills; DOM fallback if sidebar list exists)
  const skillNames = availableSkills.length
    ? availableSkills
    : [...document.querySelectorAll("#skills .tname, #skills-list .skill-name, #skills .item-name")]
        .map((n) => (n.textContent || "").trim())
        .filter(Boolean);
  skillNames.forEach((sn) => {
    const tok = `@skill:${sn}`;
    if (!q || tok.toLowerCase().includes(q)) {
      out.push({ insert: tok, label: tok, sub: en ? "Load skill procedure" : "引用程序化技能", tag: "SKILL", cls: "ext-md" });
    }
  });
  (files || []).forEach((f) => {
    const p = f.path || f.name || "";
    if (!p) return;
    const pLow = p.toLowerCase();
    const nLow = (f.name || p).toLowerCase();
    if (q && !_mentionFuzzyMatches(q, pLow)) return;
    const isDir = Boolean(f.is_dir);
    const meta = isDir
      ? { tag: "DIR", cls: "ext-ctx" }
      : (_MENTION_EXT_META[f.ext] || { tag: (f.ext || "FILE").toUpperCase().slice(0, 4), cls: "ext-file" });
    out.push({
      insert: `@${p}`,
      label: f.name || p,
      sub: f.dir || (isDir ? (en ? "folder · Enter to browse" : "目录 · 回车展开") : (en ? "workspace root" : "工作区根目录")),
      fullPath: p,
      isDir,
      tag: meta.tag,
      cls: meta.cls,
      _score: q ? (nLow.startsWith(q) ? 0 : (nLow.includes(q) ? 1 : (pLow.includes(q) ? 2 : 3))) : (isDir ? 1 : 2),
    });
  });
  if (q) {
    out.sort((a, b) => (a._score ?? 0) - (b._score ?? 0));
  }
  return out.slice(0, 60);
}

function hideSlashMenu() {
  _acMode = "";
  _acItems = [];
  $("slash-menu")?.classList.add("hidden");
}

let activeSlashCmd = null; // { name, desc } when a slash command is rendered inline as a pill

function getComposedInputText() {
  const raw = $("input")?.value || "";
  if (!activeSlashCmd) return raw;
  const trimmed = raw.trimStart();
  return "/" + activeSlashCmd.name + (trimmed ? " " + trimmed : "");
}

function _syncInlineSlashUI() {
  const pill = $("inline-slash-pill");
  const nameEl = $("inline-slash-name");
  const inp = $("input");
  const form = $("composer");
  if (!pill || !inp) return;
  if (activeSlashCmd) {
    if (nameEl) nameEl.textContent = "/" + activeSlashCmd.name;
    pill.title = activeSlashCmd.desc || ("/" + activeSlashCmd.name);
    pill.classList.remove("hidden");
    const desc = activeSlashCmd.desc || "";
    inp.placeholder = currentLang === "en"
      ? (desc ? `${desc} · Enter to run · Backspace to remove` : "Optional arguments… · Enter to run")
      : (desc ? `${desc} · Enter 执行 · Backspace 移除` : "可选补充参数… · Enter 执行 · Backspace 移除");
    if (form) form.classList.add("is-slash");
  } else {
    pill.classList.add("hidden");
    inp.placeholder = t("composer.ph");
  }
}

function setActiveSlashCmd(name, { focus = false, flash = false } = {}) {
  const clean = String(name || "").replace(/^\/+/, "").trim();
  if (!clean) { clearActiveSlashCmd(); return; }
  const known = availableCommands.find((c) => c.name.toLowerCase() === clean.toLowerCase());
  const desc = known ? _slashZhDesc(known.name, known.description) : "";
  activeSlashCmd = { name: known ? known.name : clean, desc };
  if (typeof clearGhostSuggestion === "function") clearGhostSuggestion();
  if (typeof clearInlineGhost === "function") clearInlineGhost();
  _syncInlineSlashUI();
  updateComposerTokens();
  updateQueueSendBtn();
  if (flash) {
    const form = $("composer");
    if (form) { form.classList.remove("token-flash"); void form.offsetWidth; form.classList.add("token-flash"); }
  }
  if (focus) $("input")?.focus();
}

function clearActiveSlashCmd({ restoreText = false } = {}) {
  const prev = activeSlashCmd;
  activeSlashCmd = null;
  const inp = $("input");
  if (restoreText && prev && inp) {
    const rest = inp.value || "";
    inp.value = "/" + prev.name + (rest ? " " + rest : "");
    const pos = prev.name.length + 1;
    inp.setSelectionRange(pos, pos);
  }
  _syncInlineSlashUI();
  updateComposerTokens();
  updateQueueSendBtn();
}

function loadComposerText(fullText) {
  const inp = $("input");
  if (!inp) return;
  const raw = String(fullText || "");
  activeSlashCmd = null;
  const m = /^\/([a-zA-Z0-9_-]+)(?:\s+([\s\S]*))?$/.exec(raw.trimStart());
  const known = m ? availableCommands.find((c) => c.name.toLowerCase() === m[1].toLowerCase()) : null;
  if (m && known) {
    inp.value = m[2] || "";
    setActiveSlashCmd(known.name, { focus: false, flash: false });
  } else {
    inp.value = raw;
    _syncInlineSlashUI();
    updateComposerTokens();
  }
  inp.style.height = "auto";
  if (inp.value) inp.style.height = Math.min(inp.scrollHeight, 200) + "px";
  updateQueueSendBtn();
}

$("inline-slash-rm")?.addEventListener("click", () => {
  clearActiveSlashCmd({ restoreText: false });
  saveDraft();
  $("input")?.focus();
});

function updateComposerTokens() {
  const inp = $("input");
  const form = $("composer");
  const dock = $("composer-tokens");
  if (!inp || !form || !dock) return;
  const val = inp.value || "";

  // Auto-promote `/cmd ` (known command followed by space) into the inline command pill
  if (!activeSlashCmd) {
    const promo = /^\/([a-zA-Z0-9_-]+)\s+([\s\S]*)$/.exec(val.trimStart());
    if (promo) {
      const known = availableCommands.find((c) => c.name.toLowerCase() === promo[1].toLowerCase());
      if (known) {
        inp.value = promo[2];
        setActiveSlashCmd(known.name, { focus: false, flash: true });
        hideSlashMenu();
        return;
      }
    }
  }

  // 1. Track slash state (no longer duplicates a stacked chip row in #composer-tokens)
  const slashM = !activeSlashCmd ? /^\/([a-zA-Z0-9_-]+)(?:\s+(.*))?$/.exec(val.trimStart()) : null;
  const isSlash = Boolean(activeSlashCmd || slashM);

  // 2. Detect @mentions in text
  const mentions = [];
  const seen = new Set();
  const mentionRe = /(?:^|[\s(（【\[])(@[A-Za-z0-9_./:-]+)/g;
  let m;
  while ((m = mentionRe.exec(val)) !== null) {
    const tok = m[1];
    if (tok.length > 1 && !seen.has(tok)) {
      seen.add(tok);
      mentions.push(tok);
    }
  }

  form.classList.toggle("is-slash", isSlash);
  form.classList.toggle("is-mention", !isSlash && mentions.length > 0);

  if (!mentions.length) {
    dock.classList.add("hidden");
    dock.innerHTML = "";
    return;
  }

  dock.innerHTML = "";
  mentions.slice(0, 8).forEach((tok) => {
    const raw = tok.slice(1);
    const isCtx = raw === "git" || raw === "todos" || raw.startsWith("skill:");
    const ext = raw.includes(".") ? raw.split(".").pop().toLowerCase() : "";
    const meta = isCtx
      ? { tag: raw.startsWith("skill:") ? "SKILL" : "CTX", cls: raw.startsWith("skill:") ? "ext-md" : "ext-ctx" }
      : (_MENTION_EXT_META[ext] || { tag: "@", cls: "ext-file" });
    const shortLabel = isCtx ? tok : ("@" + raw.split("/").pop());
    const chip = el("span", `ctok ctok-mention ${meta.cls}`);
    chip.title = tok;
    chip.appendChild(el("span", "ctok-badge mono", meta.tag));
    chip.appendChild(el("span", "ctok-name mono", shortLabel));
    const rm = el("button", "ctok-rm", "×");
    rm.type = "button";
    rm.title = currentLang === "en" ? `Remove ${tok}` : `移除 ${tok}`;
    rm.onclick = () => {
      const escTok = tok.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      inp.value = inp.value.replace(new RegExp(`(^|\\s)${escTok}(?=\\s|$)`, "g"), "$1").replace(/\s{2,}/g, " ").trimStart();
      inp.dispatchEvent(new Event("input"));
      inp.focus();
    };
    chip.appendChild(rm);
    dock.appendChild(chip);
  });

  dock.classList.remove("hidden");
}

function _applyMentionSelection(cand) {
  const inp = $("input");
  const tok = getActiveMentionToken(inp);
  if (!inp || !tok) return;
  const val = inp.value || "";
  // Selecting a directory drills into it immediately (no trailing space, keep menu open).
  const inserted = cand.isDir ? cand.insert : (cand.insert + " ");
  inp.value = val.slice(0, tok.start) + inserted + val.slice(tok.end);
  const nextPos = tok.start + inserted.length;
  inp.setSelectionRange(nextPos, nextPos);
  if (cand.isDir) {
    slashIdx = 0;
    inp.focus();
    renderSlashMenu();
    return;
  }
  hideSlashMenu();
  updateComposerTokens();
  // Trigger subtle highlight pulse on composer border
  const form = $("composer");
  if (form) {
    form.classList.remove("token-flash");
    void form.offsetWidth;
    form.classList.add("token-flash");
  }
  inp.focus();
}

function renderSlashMenu() {
  const inp = $("input");
  const menu = $("slash-menu");
  if (!inp || !menu) return;
  const val = inp.value || "";

  // Priority 1: /slash command at start (skipped once already promoted to inline pill)
  const slashList = activeSlashCmd ? [] : getMatchingCommands(val);
  if (slashList.length) {
    _acMode = "slash";
    _acItems = slashList;
    slashIdx = Math.max(0, Math.min(slashIdx, slashList.length - 1));
    const q = val.slice(1).trim();
    menu.dataset.acMode = "slash";
    menu.innerHTML = "";

    const head = el("div", "ac-head");
    head.appendChild(el("span", "ac-title", currentLang === "en" ? "⚡ Slash Commands" : "⚡ 斜杠指令"));
    head.appendChild(el("span", "ac-count mono", `${slashList.length}`));
    menu.appendChild(head);

    const listBox = el("div", "ac-list");
    slashList.forEach((c, i) => {
      const isAct = i === slashIdx;
      const b = el("button", "slash-item" + (isAct ? " active" : ""));
      b.type = "button";
      b.setAttribute("role", "option");
      b.setAttribute("aria-selected", isAct ? "true" : "false");
      const cmdSpan = el("span", "s-cmd mono");
      cmdSpan.innerHTML = "/" + _hlMatch(c.name, q);
      b.appendChild(cmdSpan);
      const descTxt = _slashZhDesc(c.name, c.description);
      const descSpan = el("span", "s-desc");
      descSpan.innerHTML = _hlMatch(descTxt, q);
      b.appendChild(descSpan);
      if (c.source) b.appendChild(el("span", "s-src", c.source));
      b.onmouseenter = () => {
        if (slashIdx === i) return;
        slashIdx = i;
        listBox.querySelectorAll(".slash-item").forEach((n, j) => n.classList.toggle("active", j === slashIdx));
      };
      b.onclick = () => {
        inp.value = "";
        hideSlashMenu();
        setActiveSlashCmd(c.name, { focus: true, flash: true });
      };
      listBox.appendChild(b);
    });
    menu.appendChild(listBox);

    const foot = el("div", "ac-foot");
    foot.innerHTML = currentLang === "en"
      ? "<span><kbd>↑↓</kbd> Select</span><span><kbd>Tab</kbd>/<kbd>Enter</kbd> Insert</span><span><kbd>Esc</kbd> Close</span>"
      : "<span><kbd>↑↓</kbd> 选择</span><span><kbd>Tab</kbd>/<kbd>Enter</kbd> 补全</span><span><kbd>Esc</kbd> 收起</span>";
    menu.appendChild(foot);

    menu.classList.remove("hidden");
    const activeItem = listBox.querySelector(".slash-item.active");
    if (activeItem && typeof activeItem.scrollIntoView === "function") activeItem.scrollIntoView({ block: "nearest" });
    return;
  }

  // Priority 2: @mention anywhere at caret
  const mTok = getActiveMentionToken(inp);
  if (mTok) {
    _acMode = "mention";
    const renderMentionList = (files, totalCount = 0) => {
      const freshTok = getActiveMentionToken(inp);
      if (!freshTok || _acMode !== "mention") return;
      const cands = _buildMentionCandidates(freshTok.query, files);
      _acItems = cands;
      if (!cands.length) {
        menu.dataset.acMode = "mention";
        menu.innerHTML = `<div class="ac-head"><span class="ac-title">@ ${currentLang === "en" ? "Reference file or context" : "引用文件与上下文"}</span></div><div class="ac-empty">${currentLang === "en" ? "No matching files" : "未找到匹配文件"}</div>`;
        menu.classList.remove("hidden");
        return;
      }
      slashIdx = Math.max(0, Math.min(slashIdx, cands.length - 1));
      menu.dataset.acMode = "mention";
      menu.innerHTML = "";

      const head = el("div", "ac-head");
      head.appendChild(el("span", "ac-title", currentLang === "en" ? "@ Reference File / Context" : "@ 引用文件与上下文"));
      const countText = totalCount > cands.length ? `${cands.length} / ${totalCount}` : `${cands.length}`;
      head.appendChild(el("span", "ac-count mono", countText));
      menu.appendChild(head);

      const listBox = el("div", "ac-list");
      cands.forEach((cand, i) => {
        const isAct = i === slashIdx;
        const b = el("button", "slash-item mention-item" + (isAct ? " active" : ""));
        b.type = "button";
        b.setAttribute("role", "option");
        b.setAttribute("aria-selected", isAct ? "true" : "false");
        b.appendChild(el("span", `m-ext-badge mono ${cand.cls || "ext-file"}`, cand.tag || "@"));
        const nameEl = el("span", "m-file-name mono");
        nameEl.innerHTML = _hlMatch(cand.label, freshTok.query);
        b.appendChild(nameEl);
        if (cand.sub) {
          const subEl = el("span", "s-desc mono");
          subEl.innerHTML = _hlMatch(cand.sub, freshTok.query);
          b.appendChild(subEl);
        }
        b.onmouseenter = () => {
          if (slashIdx === i) return;
          slashIdx = i;
          listBox.querySelectorAll(".slash-item").forEach((n, j) => n.classList.toggle("active", j === slashIdx));
        };
        b.onclick = () => _applyMentionSelection(cand);
        listBox.appendChild(b);
      });
      menu.appendChild(listBox);

      const foot = el("div", "ac-foot");
      foot.innerHTML = currentLang === "en"
        ? "<span><kbd>↑↓</kbd> Select</span><span><kbd>Tab</kbd>/<kbd>Enter</kbd> Insert</span><span><kbd>Esc</kbd> Close</span>"
        : "<span><kbd>↑↓</kbd> 选择</span><span><kbd>Tab</kbd>/<kbd>Enter</kbd> 引用</span><span><kbd>Esc</kbd> 收起</span>";
      menu.appendChild(foot);

      menu.classList.remove("hidden");
      const activeItem = listBox.querySelector(".slash-item.active");
      if (activeItem && typeof activeItem.scrollIntoView === "function") activeItem.scrollIntoView({ block: "nearest" });
    };

    // Instant render from cache, then fetch full-workspace results from server on any query or cold cache
    const cachedSameWs = _mentionFilesCache.ws === (activeWorkspace || "__default__");
    renderMentionList(cachedSameWs ? _mentionFilesCache.files : [], cachedSameWs ? _mentionFilesCache.total : 0);
    clearTimeout(_mentionFetchTimer);
    const reqSeq = ++_mentionFetchSeq;
    const reqQuery = mTok.query;
    _mentionFetchTimer = setTimeout(async () => {
      const res = await _ensureMentionFiles(reqQuery);
      if (reqSeq !== _mentionFetchSeq) return;
      renderMentionList(res.files, res.total);
    }, (cachedSameWs && _mentionFilesCache.files.length && reqQuery) ? 80 : 0);
    return;
  }

  hideSlashMenu();
}

// ---------- queued messages & composer ----------
const SVG_BOLT = `<svg class="ic" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`;
let queuedMessageBehavior = (() => {
  try {
    const v = localStorage.getItem("codelet_queue_mode");
    return v === "immediate" ? "immediate" : "queue";
  } catch (_) {
    return "queue";
  }
})();
const delivery = new SessionDelivery();
let draftTimer = 0;
const stagedFiles = new Map();
const stagedBtwFiles = new Map();
let unsavedChat = false;
function draftKey() {
  return "codelet_draft_v2_" + JSON.stringify([activeWorkspace, unsavedChat ? "__new__" : activeSession]);
}
function saveDraft() {
  clearTimeout(draftTimer);
  if (!activeSession) return;
  const text = getComposedInputText(), key = draftKey();
  try {
    if (text) localStorage.setItem(key, text);
    else if (![...delivery.pending.values()].some(m => m.draftKey === key)) localStorage.removeItem(key);
  } catch (_) {}
}
function selectConversation(id, workspace, fresh = false) {
  if (activeSession === id && activeWorkspace === workspace) return;
  if ($("activity").open) $("activity").close();
  saveDraft();
  if (activeSession && attachments.length) stagedFiles.set(activeSession, attachments);
  if (activeSession && btwAttachments.length) stagedBtwFiles.set(activeSession, btwAttachments);
  if (activeSession) clearBtwUI();
  btwAttachments = stagedBtwFiles.get(id) || [];
  stagedBtwFiles.delete(id);
  renderBtwAttachments();
  activeSession = id;
  activeWorkspace = workspace;
  scanStorage();
  unsavedChat = fresh;
  attachments = stagedFiles.get(id) || [];
  stagedFiles.delete(id);
  const input = $("input");
  let restoredDraft = "";
  if (![...delivery.pending.values()].some(item => item.sessionId === id)) {
    try { restoredDraft = localStorage.getItem(draftKey()) || ""; } catch (_) {}
  }
  loadComposerText(restoredDraft);
  renderAttachments();
  renderQueueTray();
  if (typeof clearNextStepSuggestions === "function") clearNextStepSuggestions();
  if (typeof updateTopSessionTitle === "function") updateTopSessionTitle();
}
window.addEventListener("pagehide", saveDraft);
function currentQueueKey() { return activeSession || "__new__"; }
function getActiveQueue() { return delivery.queue(currentQueueKey()); }
function newMessage(text, files) {
  return { id: crypto.randomUUID?.() || crypto.getRandomValues(new Uint32Array(4)).join("-"), sessionId: activeSession, workspace: activeWorkspace,
           text, attachments: files.slice() };
}
function applyQueueBehaviorUI(mode) {
  const norm = mode === "immediate" ? "immediate" : "queue";
  queuedMessageBehavior = norm;
  try { localStorage.setItem("codelet_queue_mode", norm); } catch (_) {}
  document.querySelectorAll("#st-gen-queue-seg .st-seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.queueMode === norm);
  });
  updateQueueSendBtn();
}
function updateQueueSendBtn() {
  const btn = $("queue-send");
  if (!btn) return;
  const hasDraft = Boolean(getComposedInputText().trim() || attachments.length);
  const show = Boolean(busy && hasDraft);
  btn.classList.toggle("hidden", !show);
  if (!show) return;
  const isImm = queuedMessageBehavior === "immediate";
  btn.classList.toggle("immediate", isImm);
  btn.innerHTML = isImm ? SVG_BOLT : SVG_SEND;
  btn.title = isImm
    ? (currentLang === "en" ? "Interrupt & send immediately (Enter) · Ctrl+Enter to queue" : "打断并立即发送 (Enter) · Ctrl+Enter 改为排队")
    : (currentLang === "en" ? "Add to queue (Enter) · Ctrl+Enter to send immediately" : "加入发送队列 (Enter) · Ctrl+Enter 立即发送");
}
function renderQueueTray() {
  const sid = currentQueueKey();
  drawQueueTray($("queue-tray"), delivery.peek(sid), currentLang, el, {
    clear() {
      discardUploads(delivery.clear(sid).flatMap(item => item.attachments));
      renderQueueTray();
    },
    send(item) {
      item.needsRetry = false;
      if (busy) triggerImmediateSend(item);
      else dispatchPayloadNow(item);
    },
    edit(item) {
      if (!delivery.remove(sid, item)) return;
      const input = $("input");
      input.value = item.text || "";
      saveDraft();
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 200) + "px";
      attachments = attachments.concat(item.attachments || []);
      renderAttachments();
      renderQueueTray();
      updateQueueSendBtn();
      input.focus();
    },
    remove(item) {
      if (delivery.remove(sid, item)) discardUploads(item.attachments);
      renderQueueTray();
    },
    moveUp(item) {
      delivery.moveUp(sid, item);
      renderQueueTray();
    },
  });
}
function dispatchPayloadNow(item) {
  const { text, attachments: atts = [] } = item;
  if (resumingId || !delivery.transmit(item, activeSession, activeWorkspace, send)) {
    if (!item.sending && !delivery.queue(item.sessionId).includes(item)) delivery.queue(item.sessionId).unshift(item);
    renderQueueTray();
    return;
  }
  renderQueueTray();
  const cleanText = String(text || "").trim();
  const list = Array.isArray(atts) ? atts : [];
  if (!cleanText && !list.length) return;
  const isSlash = cleanText.startsWith("/") && !list.length;
  if (!isSlash) {
    const b = addMessage("user");
    item.preview = b.msg;
    renderUserBubbleText(b, cleanText || "(sent attachments)");
    if (list.length) {
      const box = el("div", "att");
      list.forEach((a) => {
        if (a.is_image && a.url) { const im = document.createElement("img"); im.src = a.url; box.appendChild(im); }
        else box.appendChild(el("span", "file", a.name));
      });
      b.body.appendChild(box);
    }
  }
  current = null;
  if (!isSlash) setBusy(true);
  scroll(true);
}
function requestStop() {
  if (resumingId || !send({ type: "cancel", session_id: activeSession, workspace: activeWorkspace })) return false;
  setTurnPhase("stopping");
  return true;
}
function triggerImmediateSend(item) {
  const queue = getActiveQueue();
  if (!queue.includes(item)) queue.unshift(item);
  if (requestStop()) delivery.interrupts.set(activeSession, item);
  renderQueueTray();
}
function handleTurnFinishedQueue(advance) {
  const sid = activeSession;
  delivery.afterTurn(sid, advance, (item) => {
    if (!busy && !resumingId && sid === activeSession) dispatchPayloadNow(item);
  });
}

function submit({ modeOverride = null, fromStopButton = false } = {}) {
  if (busy && fromStopButton) {
    delivery.interrupts.delete(activeSession);
    requestStop();
    return;
  }
  if (resumingId || !activeSession || _uploadingChips.some(p => p.sid === activeSession)) {
    showToast(currentLang === "en" ? "Wait for the session or uploads to finish" : "请等待会话切换或附件上传完成", { level: "warn" });
    return;
  }
  const text = getComposedInputText().trim();
  if (!text && !attachments.length) {
    if (busy) { delivery.interrupts.delete(activeSession); requestStop(); }
    return;
  }
  hideSlashMenu();
  if (typeof clearNextStepSuggestions === "function") clearNextStepSuggestions();

  if (!ws || ws.readyState !== 1) {
    showToast(
      currentLang === "en" ? "Disconnected from backend — waiting to reconnect." : "后端连接已断开，请等待重连后再发送",
      { level: "warn" }
    );
    return;
  }
  // `/btw` runs in the isolated Side panel without polluting main transcript or busy lock.
  if (/^\/btw(?:\s|$)/i.test(text)) {
    const q = text.replace(/^\/btw\s*/i, "").trim();
    if (text && !text.startsWith("/")) {
      recordInputHistory(text);
    }
    const atts = attachments.slice();
    $("input").value = ""; $("input").style.height = "auto";
    clearActiveSlashCmd();
    attachments = []; renderAttachments();
    saveDraft();
    updateQueueSendBtn();
    openInspector("btw");
    if (q || atts.length) sendBtwQuestion(q, atts);
    return;
  }

  if (text && !text.startsWith("/")) {
    recordInputHistory(text);
  }
  const atts = attachments.slice();
  const item = newMessage(text, atts);
  if (!busy) {
    saveDraft();
    item.draftKey = draftKey();
    item.draftText = text;
  } else clearTimeout(draftTimer);
  $("input").value = ""; $("input").style.height = "auto";
  clearActiveSlashCmd();
  attachments = []; renderAttachments();
  if (busy) saveDraft();
  updateQueueSendBtn();

  if (busy) {
    const effMode = modeOverride || queuedMessageBehavior;
    if (effMode === "immediate") {
      triggerImmediateSend(item);
    } else {
      getActiveQueue().push(item);
      renderQueueTray();
    }
    return;
  }
  dispatchPayloadNow(item);
}
$("composer").addEventListener("submit", (e) => {
  e.preventDefault();
  submit({ fromStopButton: busy });
});
$("queue-send")?.addEventListener("click", () => {
  if (busy) submit();
});
$("input").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  const inpEl = $("input");
  if (activeSlashCmd && e.key === "Backspace" && inpEl && inpEl.selectionStart === 0 && inpEl.selectionEnd === 0) {
    e.preventDefault();
    clearActiveSlashCmd({ restoreText: true });
    renderSlashMenu();
    return;
  }
  const menuOpen = !$("slash-menu").classList.contains("hidden");
  if (!menuOpen && activeSlashCmd && e.key === "Escape" && inpEl && !inpEl.value) {
    e.preventDefault();
    clearActiveSlashCmd({ restoreText: false });
    return;
  }
  if (menuOpen) {
    const items = [...$("slash-menu").querySelectorAll(".slash-item")];
    if (e.key === "ArrowDown") { e.preventDefault(); slashIdx = (slashIdx + 1) % items.length; renderSlashMenu(); return; }
    if (e.key === "ArrowUp") { e.preventDefault(); slashIdx = (slashIdx - 1 + items.length) % items.length; renderSlashMenu(); return; }
    if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
      if (items[slashIdx]) { e.preventDefault(); items[slashIdx].click(); return; }
    }
    if (e.key === "Escape") { e.preventDefault(); hideSlashMenu(); return; }
  }
  if (!menuOpen && !$("input").value && ghostSuggestion) {
    if ((e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) || e.key === "ArrowRight") {
      e.preventDefault();
      acceptGhostSuggestion({ sendNow: false });
      return;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      clearGhostSuggestion();
      return;
    }
  }
  if (!menuOpen && $("input").value && inlineGhostSuffix && _isCaretAtEnd($("input"))) {
    if (e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      acceptInlineGhost({ wordOnly: false });
      return;
    }
    if (e.key === "ArrowRight") {
      if (e.ctrlKey || e.altKey) {
        e.preventDefault();
        acceptInlineGhost({ wordOnly: true });
        return;
      }
      if (!e.shiftKey && !e.metaKey) {
        e.preventDefault();
        acceptInlineGhost({ wordOnly: false });
        return;
      }
    }
    if (e.key === "Escape") {
      e.preventDefault();
      clearInlineGhost();
      return;
    }
  }
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    if (busy) {
      const override = (e.ctrlKey || e.metaKey)
        ? (queuedMessageBehavior === "queue" ? "immediate" : "queue")
        : null;
      submit({ modeOverride: override });
    } else {
      submit();
    }
  }
});
$("input").addEventListener("compositionstart", () => {
  inputIsComposing = true;
  clearInlineGhost();
});
$("input").addEventListener("compositionend", () => {
  inputIsComposing = false;
  scheduleInlinePrediction();
});
$("input").addEventListener("scroll", () => {
  const ghost = $("input-ghost");
  if (ghost) ghost.scrollTop = $("input").scrollTop;
});
$("input").addEventListener("input", (e) => {
  e.target.style.height = "auto";
  e.target.style.height = Math.min(e.target.scrollHeight, 220) + "px";
  if (e.target.value) clearGhostSuggestion();
  slashIdx = 0; renderSlashMenu();
  updateComposerTokens();
  updateQueueSendBtn();
  clearTimeout(draftTimer);
  draftTimer = setTimeout(saveDraft, 250);
  if (!inputIsComposing && !e.isComposing) {
    scheduleInlinePrediction();
  }
});
$("input").addEventListener("keyup", (e) => {
  if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) {
    renderSlashMenu();
    if (!_isCaretAtEnd($("input"))) clearInlineGhost();
  }
});
$("input").addEventListener("click", () => {
  renderSlashMenu();
  if (!_isCaretAtEnd($("input"))) clearInlineGhost();
});
$("btw-input")?.addEventListener("input", () => resizeBtwInput());

document.querySelectorAll(".starter").forEach((btn) => {
  btn.addEventListener("click", () => { $("input").value = btn.dataset.prompt || ""; $("input").focus(); submit(); });
});

$("mode-chip").addEventListener("click", (e) => {
  e.stopPropagation();
  closeEffortMenu();
  const open = $("mode-menu").classList.toggle("hidden") === false;
  $("mode-chip").setAttribute("aria-expanded", open ? "true" : "false");
});
[...$("mode-menu").querySelectorAll(".pop-item")].forEach((b) => {
  b.addEventListener("click", () => {
    const m = b.dataset.mode; closeModeMenu();
    if (m && m !== activeMode) { updateModeUI(m); send({ type: "set_mode", mode: m }); }
  });
});
[...($("effort-menu")?.querySelectorAll("[data-effort]") || [])].forEach((b) => {
  b.addEventListener("click", () => {
    const ef = b.dataset.effort;
    if (ef && ef !== activeEffort) { updateEffortUI(ef); send({ type: "set_effort", effort: ef }); }
  });
});
document.addEventListener("click", (e) => {
  if (!$("mode-wrap").contains(e.target)) closeModeMenu();
  if (!$("composer").contains(e.target)) hideSlashMenu();
});
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    const blockingOpen = ["confirm-modal", "modal", "settings-modal"].some(
      (id) => $(id) && !$(id).classList.contains("hidden")
    );
    if (blockingOpen) return;
    e.preventDefault();
    if ($("cmd-modal").classList.contains("hidden")) openCmdPalette();
    else $("cmd-modal").classList.add("hidden");
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key === "." && busy) {
    e.preventDefault();
    requestStop();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && $("modal") && !$("modal").classList.contains("hidden")) {
    e.preventDefault();
    $("approve")?.click();
    return;
  }
  if (
    ((e.shiftKey && e.key === "Tab" && !e.ctrlKey && !e.metaKey && !e.altKey && document.activeElement === $("input"))
     || (e.altKey && !e.ctrlKey && !e.metaKey && e.key.toLowerCase() === "m"))
  ) {
    const blockingOpen = ["confirm-modal", "modal", "settings-modal", "cmd-modal", "model-modal", "ws-modal", "md-reader-modal"].some(
      (id) => $(id) && !$(id).classList.contains("hidden")
    );
    if (!blockingOpen) {
      e.preventDefault();
      const order = ["auto", "plan", "normal", "ask"];
      const idx = order.indexOf(activeMode);
      const next = order[(idx + 1) % order.length];
      closeModeMenu();
      updateModeUI(next);
      send({ type: "set_mode", mode: next });
      const chip = $("mode-chip");
      if (chip) {
        chip.classList.remove("is-pulsing");
        void chip.offsetWidth;
        chip.classList.add("is-pulsing");
        setTimeout(() => chip.classList.remove("is-pulsing"), 650);
      }
      return;
    }
  }
  if (e.altKey && !e.ctrlKey && !e.metaKey && (e.key === "]" || e.key === "[") && isInspectorOpen() && openInspectorTabs.length > 1) {
    e.preventDefault();
    const curIdx = Math.max(0, openInspectorTabs.indexOf(activeInspectorTab));
    const step = e.key === "]" ? 1 : -1;
    const nextIdx = (curIdx + step + openInspectorTabs.length) % openInspectorTabs.length;
    switchInspectorTab(openInspectorTabs[nextIdx]);
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key === "," && !$("settings-modal")?.classList.contains("hidden") === false) {
    e.preventDefault();
    openSettingsModal("general");
    return;
  }
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "b") {
    const ae = document.activeElement;
    if (!ae || (ae.tagName !== "INPUT" && ae.tagName !== "TEXTAREA")) {
      e.preventDefault();
      $("toggle-sidebar")?.click();
      return;
    }
  }
  if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key === "\\") {
    e.preventDefault();
    $("toggle-inspector")?.click();
    return;
  }
  if (e.key === "Escape") {
    // Layered Escape: dismiss only the topmost active modal / overlay per keypress.
    if ($("confirm-modal") && !$("confirm-modal").classList.contains("hidden")) {
      $("confirm-cancel")?.click();
      return;
    }
    if ($("md-reader-modal") && !$("md-reader-modal").classList.contains("hidden")) {
      closeMarkdownReader();
      return;
    }
    if ($("modal") && !$("modal").classList.contains("hidden")) {
      // Minimize pending approval to the topbar Inbox instead of accidentally rejecting.
      if (typeof _minimizeActiveApproval === "function") _minimizeActiveApproval();
      else $("reject")?.click();
      return;
    }
    const searchBar = $("chat-search-bar");
    if (searchBar && !searchBar.classList.contains("hidden")) {
      closeChatSearch();
      return;
    }
    const lb = $("img-lightbox");
    if (lb && !lb.classList.contains("hidden")) {
      lb.classList.add("hidden");
      return;
    }
    const modalOrder = ["cmd-modal", "model-modal", "ws-modal", "discover-modal", "settings-modal"];
    for (const mid of modalOrder) {
      const m = $(mid);
      if (m && !m.classList.contains("hidden")) {
        if (mid === "settings-modal") requestCloseSettingsModal();
        else m.classList.add("hidden");
        return;
      }
    }
    closeModeMenu(); closeEffortMenu(); hideSlashMenu();
    _closeAllPluginMoreMenus();
    $("tel-popover")?.classList.add("hidden");
    $("inbox-popover")?.classList.add("hidden");
    $("git-cp-menu")?.classList.add("hidden");
    closeInspectorSwitcherMenu();
    $("plan-more-menu")?.classList.add("hidden");
    if (typeof hidePlanOverlays === "function") hidePlanOverlays();
  }
});
$("model-chip").addEventListener("click", () => { closeTelPopover(); openModelModal(); });
$("model-modal-refresh").addEventListener("click", triggerModelRefresh);
$("model-close").addEventListener("click", () => $("model-modal").classList.add("hidden"));
$("model-modal").addEventListener("click", (e) => { if (e.target === $("model-modal")) $("model-modal").classList.add("hidden"); });
let _modelSearchTimer = 0;
$("model-search").addEventListener("input", () => {
  clearTimeout(_modelSearchTimer);
  _modelSearchTimer = setTimeout(renderModelPicker, 80);
});
$("model-search").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Escape") { $("model-modal").classList.add("hidden"); return; }
  const rows = [...$("model-list").querySelectorAll(".m-row")];
  if (!rows.length) return;
  const curIdx = rows.findIndex((r) => r.classList.contains("kbd-focus"));
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    if (curIdx >= 0) rows[curIdx].classList.remove("kbd-focus");
    const nextIdx = e.key === "ArrowDown"
      ? (curIdx + 1) % rows.length
      : (curIdx <= 0 ? rows.length - 1 : curIdx - 1);
    rows[nextIdx].classList.add("kbd-focus");
    rows[nextIdx].scrollIntoView({ block: "nearest" });
    return;
  }
  if (e.key === "Enter") {
    e.preventDefault();
    (curIdx >= 0 ? rows[curIdx] : rows[0]).click();
  }
});
$("new-chat").addEventListener("click", () => send({ type: "new_conversation" }));

// ---------- workspace picker ----------
let wsCurrent = "";
async function browseTo(path) {
  let r; try { r = await (await workspaceFetch("/api/browse?path=" + encodeURIComponent(path || ""))).json(); } catch (_) { return; }
  wsCurrent = r.is_root ? "" : r.path;
  $("ws-cur").textContent = r.path; $("ws-input").value = r.is_root ? "" : r.path;
  const ul = $("ws-dirs"); ul.innerHTML = "";
  if (r.parent) {
    const up = el("li", "up");
    up.innerHTML = '<svg class="ic" viewBox="0 0 24 24"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>';
    up.appendChild(document.createTextNode(" ..")); up.onclick = () => browseTo(r.parent); ul.appendChild(up);
  }
  (r.entries || []).forEach((d) => {
    const li = el("li");
    li.innerHTML = '<svg class="ic" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>';
    li.appendChild(document.createTextNode(" " + d.name)); li.onclick = () => browseTo(d.path); ul.appendChild(li);
  });
}
async function openWorkspacePicker() {
  const api = desktopApi();
  if (api && typeof api.pickWorkspaceDir === "function") {
    try {
      const chosen = await api.pickWorkspaceDir($("ws-chip").title || "");
      if (chosen) send({ type: "set_workspace", path: chosen });
      return;
    } catch (_) {}
  }
  $("ws-modal").classList.remove("hidden");
  browseTo("");
}
$("ws-chip").addEventListener("click", openWorkspacePicker);
$("ws-cancel").addEventListener("click", () => $("ws-modal").classList.add("hidden"));
$("ws-modal").addEventListener("click", (e) => { if (e.target === $("ws-modal")) $("ws-modal").classList.add("hidden"); });
$("ws-go").addEventListener("click", () => browseTo($("ws-input").value.trim()));
$("ws-input").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); browseTo($("ws-input").value.trim()); } });
$("ws-open").addEventListener("click", () => {
  const path = $("ws-input").value.trim() || wsCurrent;
  if (!path) return;
  $("ws-modal").classList.add("hidden");
  send({ type: "set_workspace", path });
});

// ---------- left sidebar lists ----------
async function safe(url) {
  try {
    const res = await workspaceFetch(url);
    if (!res || !res.ok) return null;
    return await res.json();
  } catch (_) {
    return null;
  }
}
function startInlineRename(li, r) {
  const titleEl = li.querySelector(".title");
  if (!titleEl || li.querySelector(".s-rename-input")) return;
  const orig = r.title || r.summary || "";
  const inp = el("input", "s-rename-input"); inp.type = "text"; inp.value = orig;
  titleEl.replaceWith(inp); inp.focus(); inp.select();
  let done = false;
  const finish = (save) => {
    if (done) return; done = true;
    const next = inp.value.trim();
    inp.replaceWith(el("span", "title", (save && next) ? next : (orig || "(untitled)")));
    if (save && next && next !== orig) send({ type: "rename_session", id: r.id, title: next });
  };
  inp.onclick = (e) => e.stopPropagation();
  inp.onkeydown = (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.preventDefault(); finish(false); }
  };
  inp.onblur = () => finish(true);
}
// ---------- managed (plugin-owned) sessions ----------
let managedSessions = new Map();          // id -> {owner, busy, attention, unread, title, ...}
function syncManagedSessions(list) {
  managedSessions = new Map((Array.isArray(list) ? list : []).map((m) => [m.id, m]));
  (Array.isArray(list) ? list : []).forEach((m) => { if (m.busy) runningSessions.add(m.id); });
  highlight();
}
function showToast(message, opts = {}) {
  const norm = typeof opts === "string" ? { level: opts } : (opts || {});
  const { onClick = null, level = "info", duration = 8000 } = norm;
  let box = $("app-toasts");
  if (!box) { box = el("div", "app-toasts"); box.id = "app-toasts"; document.body.appendChild(box); }
  const t = el("div", "app-toast " + level);
  t.setAttribute("role", level === "warn" || level === "err" ? "alert" : "status");
  const txt = el("span", "app-toast-msg", message);
  const close = el("button", "app-toast-close", "×");
  close.type = "button";
  close.setAttribute("aria-label", "Close notification");
  close.onclick = (e) => { e.stopPropagation(); t.remove(); };
  t.appendChild(txt);
  t.appendChild(close);
  if (onClick) { t.classList.add("clickable"); t.onclick = () => { onClick(); t.remove(); }; }
  box.appendChild(t);
  let timer = setTimeout(() => t.remove(), duration);
  t.addEventListener("mouseenter", () => { if (timer) { clearTimeout(timer); timer = 0; } });
  t.addEventListener("mouseleave", () => { timer = setTimeout(() => t.remove(), 3000); });
}
function showAppToast(message, level = "info") {
  showToast(message, { level });
}
function onManagedSessions(ev) {
  syncManagedSessions(ev.sessions || []);
  const a = ev.attention;
  if (a && a.id !== activeSession) {
    const msg = currentLang === "en"
      ? `⚠ ${a.title} (${a.owner}) needs your approval — click to open`
      : `⚠「${a.title}」（${a.owner}）需要你审批 —— 点击打开`;
    showToast(msg, { level: "warn", onClick: () => { send({ type: "resume", id: a.id }); highlight(); } });
    try {
      if (window.Notification && Notification.permission === "granted") new Notification("codelet", { body: msg });
    } catch (_) {}
  }
}
function addPluginNote(n, container = null) {
  const box = el("div", "plugin-note " + (n.level || "info"));
  const head = el("span", "pn-src", "⚙ " + (n.source || "plugin"));
  box.appendChild(head);
  if (n.ts) box.appendChild(el("span", "pn-time mono", fmtClockTime(n.ts)));
  const body = el("div", "pn-body md");
  body.innerHTML = renderMarkdown(n.text || "");
  wireCodeCopies(body);
  box.appendChild(body);
  if (container) container.appendChild(box);
  else appendLiveHistory(box, n.ts, "note_count");
  toggleEmpty();
  if (atBottom()) scroll();
}

function buildSessionRow(r) {
  const li = el("li", "session");
  const main = el("div", "s-main");
  const titleRow = el("div", "s-title-row");
  const titleEl = el("span", "title", r.title || r.summary || "(untitled)");
  const badgeEl = el("span", "s-status-badge");
  badgeEl.setAttribute("aria-hidden", "true");
  titleRow.appendChild(titleEl);
  titleRow.appendChild(badgeEl);
  main.appendChild(titleRow);
  const startRaw = r.created_at || r.updated_at;
  const when = fmtSessionTime(startRaw);
  const metaEl = el("span", "meta", `${when}${when ? " · " : ""}${r.message_count ?? "?"} msgs`);
  const tips = [];
  if (r.created_at) tips.push(`开始: ${fmtFullDateTime(r.created_at)}`);
  if (r.updated_at && r.updated_at !== r.created_at) tips.push(`更新: ${fmtFullDateTime(r.updated_at)}`);
  if (tips.length) metaEl.title = tips.join("\n");
  if (r.owner) {
    const badge = el("span", "s-owner", "⚙ " + r.owner);
    badge.title = currentLang === "en" ? "Plugin-owned session: keeps running in the background" : "插件专属会话：在后台持续运行";
    metaEl.prepend(badge);
  }
  main.appendChild(metaEl);
  main.onclick = () => requestResumeSession(r.id, r.title || r.summary || "");
  const acts = el("div", "s-acts");
  const rename = el("button", "s-btn"); rename.type = "button"; rename.innerHTML = SVG_PENCIL; rename.setAttribute("aria-label", "Rename conversation");
  rename.onclick = (e) => { e.stopPropagation(); startInlineRename(li, r); };
  const del = el("button", "s-btn danger"); del.type = "button"; del.innerHTML = SVG_TRASH; del.setAttribute("aria-label", "Delete conversation");
  del.onclick = async (e) => {
    e.stopPropagation();
    const ok = await askConfirm({ title: "Delete conversation?", message: `Remove "${r.title || r.summary || "(untitled)"}" permanently?`, okText: "Delete", danger: true });
    if (ok) send({ type: "delete_session", id: r.id });
  };
  acts.appendChild(rename); acts.appendChild(del);
  li.appendChild(main); li.appendChild(acts);
  li._id = r.id;
  return li;
}
function requestResumeSession(id, titleHint = "") {
  if (!id || id === activeSession) return;
  // Optimistic <16ms UI feedback: highlight target session and gently dim old transcript
  // immediately while the WS resume frame loads.
  const sessUl = $("sessions");
  if (sessUl) {
    sessUl.querySelectorAll("li.session").forEach((li) => {
      li.classList.toggle("active", li._id === id);
    });
  }
  if (titleHint) {
    const titleEl = $("top-session-title");
    if (titleEl) {
      titleEl.textContent = titleHint;
      titleEl.classList.remove("hidden");
    }
  }
  transcript?.classList?.add("is-switching");
  send({ type: "resume", id });
}
let _loadSessionsRetryTimer = null;
async function loadSessions(retryCount = 0) {
  clearTimeout(_loadSessionsRetryTimer);
  _loadSessionsRetryTimer = null;
  const s = await safe("/api/sessions");
  if (!s || (!Array.isArray(s.groups) && !Array.isArray(s.project))) {
    // Transient fetch error (e.g. 409 during session switch): never wipe the visible sidebar!
    if (retryCount < 2) {
      _loadSessionsRetryTimer = setTimeout(() => loadSessions(retryCount + 1), 400);
    }
    return;
  }
  lastSessionsPayload = s;
  if (Array.isArray(s.managed)) syncManagedSessions(s.managed);
  const ul = $("sessions"); ul.innerHTML = "";
  const groups = (Array.isArray(s.groups) && s.groups.length) ? s.groups : null;
  cockpitSessionGroups = groups || [];
  renderCockpitToolbar();
  if (groups) {
    let total = 0;
    groups.forEach((g) => { total += (g.sessions || []).length; });
    $("cnt-sessions").textContent = String(total);
    if (total === 0 && groups.length === 1 && !groups[0].sessions.length) {
      ul.appendChild(el("li", "meta", currentLang === "en" ? "(no conversations yet)" : "暂无对话"));
      return;
    }
    const SVG_FOLDER = '<svg class="ic ws-g-ic" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>';
    const SVG_CHEV = '<svg class="ic ws-g-chev" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg>';
    groups.forEach((g) => {
      const items = g.sessions || [];
      if (!g.is_current && !items.length) return;
      const wrap = el("li", "ws-grp-li");
      const det = document.createElement("details");
      det.className = "ws-grp" + (g.is_current ? " current" : "");
      const gKey = (g.workspace || "_other").toLowerCase();
      const key = "codelet_wsg_" + gKey;
      let isOpen = g.is_current || items.some((x) => x.id === activeSession);
      if (wsUiState.ws_groups_open && Object.prototype.hasOwnProperty.call(wsUiState.ws_groups_open, gKey)) {
        isOpen = Boolean(wsUiState.ws_groups_open[gKey]);
      } else {
        try {
          const saved = localStorage.getItem(key);
          if (saved === "1") isOpen = true;
          else if (saved === "0") isOpen = false;
        } catch (_) {}
      }
      det.open = isOpen;
      let lastOpen = isOpen;
      det.addEventListener("toggle", () => {
        if (det.open === lastOpen) return;
        lastOpen = det.open;
        try { localStorage.setItem(key, det.open ? "1" : "0"); } catch (_) {}
        wsUiState.ws_groups_open[gKey] = det.open;
        send({ type: "set_ui_state", ws_groups_open: { [gKey]: det.open } });
      });
      const sum = document.createElement("summary");
      sum.title = g.workspace || "Other workspaces";
      sum.innerHTML = SVG_FOLDER;
      sum.appendChild(el("span", "ws-g-name", g.name || g.workspace || "Other"));
      sum.appendChild(el("span", "ws-g-cnt", String(items.length)));
      sum.insertAdjacentHTML("beforeend", SVG_CHEV);
      det.appendChild(sum);

      const subUl = el("ul", "ws-grp-list");
      if (!items.length) {
        subUl.appendChild(el("li", "ws-grp-empty", currentLang === "en" ? "(no conversations in this folder)" : "此目录暂无对话"));
      } else {
        items.forEach((r) => subUl.appendChild(buildSessionRow(r)));
      }
      det.appendChild(subUl);
      wrap.appendChild(det);
      ul.appendChild(wrap);
    });
    highlight();
    tryAutoResumeLastSession();
    return;
  }
  const rows = (s && s.project) || [];
  $("cnt-sessions").textContent = String(rows.length);
  if (!rows.length) { ul.appendChild(el("li", "meta", currentLang === "en" ? "(no conversations here yet)" : "暂无对话")); tryAutoResumeLastSession(); return; }
  rows.forEach((r) => ul.appendChild(buildSessionRow(r)));
  highlight();
  tryAutoResumeLastSession();
}
function syncRunningSessions(ids) {
  runningSessions = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
  highlight();
}
function applySessionFilter() {
  const inp = $("session-filter");
  const q = inp ? inp.value.trim().toLowerCase() : "";
  const root = $("sessions");
  if (!root) return;
  root.querySelectorAll("li.session").forEach((li) => {
    const title = (li.querySelector(".title")?.textContent || "").toLowerCase();
    const owner = (li.querySelector(".s-owner")?.textContent || "").toLowerCase();
    const match = !q || title.includes(q) || owner.includes(q);
    li.classList.toggle("hidden", !match);
  });
  root.querySelectorAll("li.ws-grp-li").forEach((wrap) => {
    const det = wrap.querySelector("details.ws-grp");
    if (!det) return;
    if (!q) {
      wrap.classList.remove("hidden");
      return;
    }
    const visible = det.querySelectorAll("li.session:not(.hidden)").length;
    wrap.classList.toggle("hidden", visible === 0);
    if (visible > 0) det.open = true;
  });
}
$("session-filter")?.addEventListener("input", applySessionFilter);

function updateTopSessionTitle() {
  const node = $("top-session-title");
  if (!node) return;
  if (!activeSession) {
    node.textContent = "";
    node.title = "";
    node.classList.add("hidden");
    node.classList.remove("is-renamable");
    return;
  }
  const activeLi = [...($("sessions")?.querySelectorAll("li.session") || [])].find((li) => li._id === activeSession);
  const titleText = activeLi?.querySelector(".title")?.textContent?.trim()
    || managedSessions.get(activeSession)?.title
    || "";
  if (!titleText) {
    node.classList.add("hidden");
    node.classList.remove("is-renamable");
    return;
  }
  node.textContent = titleText;
  const isManaged = managedSessions.has(activeSession);
  node.classList.toggle("is-renamable", Boolean(activeLi && !isManaged));
  node.title = isManaged
    ? titleText
    : `${titleText}${currentLang === "en" ? " — click to rename" : " — 点击重命名"}`;
  node.classList.remove("hidden");
}
$("top-session-title")?.addEventListener("click", () => {
  if (!activeSession || managedSessions.has(activeSession)) return;
  const activeLi = [...($("sessions")?.querySelectorAll("li.session") || [])].find((li) => li._id === activeSession);
  const renBtn = activeLi?.querySelector('.s-acts button:not(.danger)');
  if (renBtn) {
    if ($("app")?.classList.contains("side-collapsed")) $("toggle-sidebar")?.click();
    renBtn.click();
  }
});

function highlight() {
  $("sessions").querySelectorAll("li.session").forEach((li) => {
    li.classList.toggle("active", li._id === activeSession);
    li.classList.toggle("running", runningSessions.has(li._id));
    const m = managedSessions.get(li._id);
    const hasAttn = Boolean(m && m.attention);
    const hasUnread = Boolean(m && m.unread && li._id !== activeSession);
    li.classList.toggle("attention", hasAttn);
    li.classList.toggle("unread", hasUnread);
    const badge = li.querySelector(".s-status-badge");
    if (badge) {
      badge.textContent = hasAttn ? "⚠" : (hasUnread ? "•" : "");
      badge.title = hasAttn ? "需要审批" : (hasUnread ? "有未读更新" : "");
    }
  });
  // Aggregate attention / unread / running indicators on collapsed workspace groups.
  $("sessions").querySelectorAll("details.ws-grp").forEach((det) => {
    const items = det.querySelectorAll("li.session");
    let anyAttn = false, anyUnread = false, anyRun = false;
    items.forEach((li) => {
      if (li.classList.contains("attention")) anyAttn = true;
      if (li.classList.contains("unread")) anyUnread = true;
      if (li.classList.contains("running")) anyRun = true;
    });
    det.classList.toggle("grp-attention", anyAttn);
    det.classList.toggle("grp-unread", anyUnread);
    det.classList.toggle("grp-running", anyRun);
  });
  updateTopSessionTitle();
  applySessionFilter();
}

let availableSkills = [];

function renderPluginsList(rows) {
  const list = Array.isArray(rows) ? rows : [];
  const cntText = `${list.filter((p) => p.enabled).length}/${list.length}`;
  if ($("cnt-plugins")) $("cnt-plugins").textContent = cntText;
  if ($("ext-cnt")) $("ext-cnt").textContent = cntText;
  syncSettingsPluginsLive(list);
  const ul = $("plugins");
  if (!ul) return;
  ul.innerHTML = "";
  if (!list.length) { ul.appendChild(el("li", "meta", "(none)")); return; }
  list.forEach((p) => {
    const li = el("li", "plugin-row" + (p.enabled ? "" : " off"));
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = !!p.enabled;
    cb.onchange = () => send({ type: "set_plugin_enabled", name: p.name, enabled: cb.checked });
    const main = el("div", "p-main");
    main.appendChild(el("div", "p-name", p.name));
    if (p.description) main.appendChild(el("div", "p-desc", p.description));
    const chips = el("div", "p-chips");
    (p.requires || []).forEach((r) => chips.appendChild(el("span", "p-chip req", "req:" + r)));
    (p.tools || []).forEach((t) => chips.appendChild(el("span", "p-chip", t)));
    (p.skills || []).forEach((s) => chips.appendChild(el("span", "p-chip skill", "✦ " + s)));
    (p.panels || []).forEach((pn) => chips.appendChild(el("span", "p-chip panel", "◫ " + (pn.title || pn.id))));
    (p.commands || []).forEach((c) => chips.appendChild(el("span", "p-chip cmd", "/" + c)));
    if (p.has_turn_policy) chips.appendChild(el("span", "p-chip", "turn policy"));
    if (p.has_middleware) chips.appendChild(el("span", "p-chip", "middleware"));
    if (p.skipped_reason) chips.appendChild(el("span", "p-chip warn", p.skipped_reason));
    if (chips.children.length) main.appendChild(chips);
    li.appendChild(cb); li.appendChild(main); ul.appendChild(li);
  });
}
function renderToolsList(rows) {
  const list = Array.isArray(rows) ? rows : [];
  if ($("cnt-tools")) $("cnt-tools").textContent = `${list.filter((t) => t.enabled !== false).length}/${list.length}`;
  const ul = $("tools");
  if (!ul) return;
  ul.innerHTML = "";
  if (!list.length) { ul.appendChild(el("li", "meta", "(none)")); return; }
  const core = [], fromPlugins = [], evolved = [];
  list.forEach((r) => {
    const src = r.source || "core";
    if (src === "core") core.push(r);
    else if (src === "evolved") evolved.push(r);
    else fromPlugins.push(r);
  });
  const appendGroup = (title, items, showSource) => {
    if (!items.length) return;
    ul.appendChild(el("li", "group-hdr", title));
    items.forEach((r) => {
      const li = el("li", "toggle" + (r.enabled !== false ? "" : " off"));
      const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = r.enabled !== false;
      cb.onchange = () => send({ type: "set_tool_enabled", name: r.name, enabled: cb.checked });
      const body = el("div", "t-body");
      const label = el("span", "tname", r.name);
      if (r.description) label.title = r.description;
      body.appendChild(label);
      if (showSource && r.source && r.source !== "core") {
        body.appendChild(el("span", "src-tag" + (r.source === "evolved" ? " evolved" : ""), r.source));
      }
      li.appendChild(cb); li.appendChild(body); ul.appendChild(li);
    });
  };
  appendGroup("Core", core, false);
  appendGroup("From plugins", fromPlugins, true);
  appendGroup("Self-evolved", evolved, true);
}
function renderSkillsList(rows) {
  const list = Array.isArray(rows) ? rows : [];
  availableSkills = list
    .filter((s) => s && s.enabled !== false && s.name)
    .map((s) => String(s.name).trim())
    .filter(Boolean);
  if ($("cnt-skills")) $("cnt-skills").textContent = `${list.filter((s) => s.enabled !== false).length}/${list.length}`;
  const ul = $("skills");
  if (!ul) return;
  ul.innerHTML = "";
  if (!list.length) { ul.appendChild(el("li", "meta", "(none)")); return; }

  const fromPlugins = [], proj = [], glob = [], builtin = [], other = [];
  list.forEach((r) => {
    if (r.plugin) fromPlugins.push(r);
    else if (r.scope === "project") proj.push(r);
    else if (r.scope === "global") glob.push(r);
    else if (r.scope === "builtin") builtin.push(r);
    else other.push(r);
  });

  const appendGroup = (title, items) => {
    if (!items.length) return;
    ul.appendChild(el("li", "group-hdr", title));
    items.forEach((r) => {
      const li = el("li", "toggle" + (r.enabled !== false ? "" : " off"));
      const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = r.enabled !== false;
      cb.onchange = () => send({ type: "set_skill_enabled", name: r.name, enabled: cb.checked });
      const body = el("div", "t-body");
      const label = el("span", "tname", r.name);
      if (r.description) label.title = r.description;
      body.appendChild(label);
      if (r.plugin) {
        body.appendChild(el("span", "src-tag plugin", r.plugin));
      } else if (r.category) {
        body.appendChild(el("span", "src-tag cat", r.category));
      }
      li.appendChild(cb); li.appendChild(body); ul.appendChild(li);
    });
  };

  appendGroup("Built-in", builtin);
  appendGroup("From plugins", fromPlugins);
  appendGroup("Standalone · Project", proj);
  appendGroup("Standalone · Global", glob);
  appendGroup("Standalone", other);
}

async function triggerQuitApp() {
  const api = desktopApi();
  if (api && typeof api.quitApp === "function") {
    const ok = await askConfirm({ title: brandText("退出 codelet？"), message: brandText("将退出 codelet 桌面端并停止本地后端服务。"), okText: "退出", danger: true });
    if (!ok) return;
    await api.quitApp();
    return;
  }
  const ok = await askConfirm({ title: brandText("停止 codelet 服务？"), message: "将关闭本地后端服务并断开当前页面连接。", okText: "停止服务", danger: true });
  if (!ok) return;
  try { await workspaceFetch("/api/shutdown", { method: "POST" }); } catch (_) {}
  stopPluginPanelRefresh();
  if (ws) { ws.onclose = null; ws.close(); }
  setConnState("err");
  document.body.innerHTML = '<div style="display:grid;place-items:center;height:100vh;font:15px var(--sans,system-ui);color:var(--muted,#857e74);background:var(--bg,#191816)">codelet server stopped — you can close this tab.</div>';
}
$("st-quit-app")?.addEventListener("click", triggerQuitApp);

// ---------- desktop integration hooks ----------
{
  const api = desktopApi();
  if (api) {
    document.body.classList.add("is-desktop");
    if (typeof api.openExternal === "function") {
      document.addEventListener("click", (e) => {
        const a = e.target && e.target.closest ? e.target.closest("a[href]") : null;
        if (!a) return;
        const href = a.getAttribute("href") || "";
        if (/^https?:\/\//i.test(href)) {
          e.preventDefault();
          api.openExternal(href);
        }
      });
    }
    if (typeof api.onAction === "function") {
      api.onAction((payload) => {
        if (!payload || !payload.type) return;
        if (payload.type === "new-chat") send({ type: "new_conversation" });
        else if (payload.type === "pick-workspace") openWorkspacePicker();
        else if (payload.type === "open-settings") openSettingsModal();
        else if (payload.type === "open-workspace" && payload.path) send({ type: "set_workspace", path: payload.path });
        else if (payload.type === "update-status") onUpdateStatus(payload);
      });
    }
  }
}

// The preview is scoped to one workspace. A later scan cannot expand an action.
let storageScan = 0;
async function storageAction(action, ids) {
  const response = await workspaceFetch("/api/storage", {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ action, ids }),
  });
  if (!response.ok) throw new Error("HTTP " + response.status);
  return (await response.json()).count;
}
async function scanStorage() {
  const panel = $("storage-panel");
  if (!panel.open) return;
  const generation = ++storageScan, sid = activeSession, en = currentLang === "en";
  const info = $("storage-info");
  const actions = ["recycle", "restore", "purge"];
  actions.forEach(a => { $("storage-" + a).disabled = true; });
  info.textContent = en ? "Scanning…" : "正在扫描…";
  try {
    const res = await workspaceFetch("/api/storage");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (generation !== storageScan || sid !== activeSession) return;
    const label = (zh, english, bytes) => (en ? english : zh) + " " + fmtBytes(bytes);
    const location = el("div", "storage-location", data.workspace);
    location.title = data.workspace;
    const grid = el("div", "storage-grid");
    const metrics = [
      [en ? "Uploads" : "工作区附件", data.uploads],
      [en ? "Eligible" : "可回收", data.available, data.candidates.length],
      [en ? "Trash" : "回收区", data.trash, data.recycled.length],
    ];
    for (const [name, bytes, count] of metrics) {
      const cell = el("div", "storage-stat");
      cell.appendChild(el("span", "", count == null ? name : name + " (" + count + ")"));
      cell.appendChild(el("strong", "mono", fmtBytes(bytes)));
      grid.appendChild(cell);
    }
    const totals = [label("全部会话文件", "All sessions", data.sessions),
      label("归档与索引", "History & index", data.archives), label("用量日志", "Usage logs", data.usage)];
    info.replaceChildren(location, grid, el("div", "muted", totals.join(" · ")));
    for (const action of actions) {
      const button = $("storage-" + action);
      const ids = action === "recycle" ? data.candidates : data.recycled;
      button.disabled = !ids.length;
      button.onclick = async () => {
        if (generation !== storageScan || sid !== activeSession) return;
        const prompt = action === "purge"
          ? (en ? "Permanently delete these uploads? This cannot be undone." : "永久删除这些附件副本？此操作无法撤销。")
          : button.textContent + "？";
        const ok = await askConfirm({
          title: action === "purge" ? (en ? "Permanently delete uploads" : "永久删除附件副本") : button.textContent,
          message: [prompt, data.workspace, ids.length + (en ? " files" : " 个文件"),
            fmtBytes(action === "recycle" ? data.available : data.trash)].join("\n"),
          okText: action === "purge" ? (en ? "Delete permanently" : "确认永久删除") : (en ? "Confirm" : "确认"),
          danger: action === "purge",
        });
        if (!ok) return;
        actions.forEach(a => { $("storage-" + a).disabled = true; });
        try {
          const count = await storageAction(action, ids);
          showAppToast((en ? "Files processed " : "已处理文件数 ") + count);
        } catch (_) {
          showAppToast(en ? "Storage operation failed. Check the updated list." : "操作未完成，请核对刷新后的列表", "warn");
        } finally { scanStorage(); }
      };
    }
  } catch (_) {
    if (generation === storageScan) info.textContent = en ? "Reconnect and refresh." : "扫描失败，请确认连接后重试。";
  }
}
$("storage-panel").addEventListener("toggle", scanStorage);
$("storage-refresh").onclick = scanStorage;

function fmtBytes(n) {
  const b = Number(n || 0);
  if (b >= 1024 * 1024) return (b / (1024 * 1024)).toFixed(1) + " MB";
  if (b >= 1024) return (b / 1024).toFixed(0) + " KB";
  return Math.round(b) + " B";
}
let desktopUpdateState = { state: "idle", version: "", percent: 0 };

async function triggerRestartToUpdate() {
  const api = desktopApi();
  if (!api || typeof api.installUpdate !== "function") return;
  if (busy) {
    const ok = await askConfirm({
      title: currentLang === "en" ? "Restart to install update?" : "确认重启以安装更新？",
      message: currentLang === "en"
        ? "A conversation turn is currently running. Restarting now will interrupt it and install the downloaded update."
        : "当前有对话任务正在运行，立即重启将中断当前回复并自动安装新版本。",
      okText: currentLang === "en" ? "Restart & Update" : "立即重启更新",
      danger: false,
    });
    if (!ok) return;
  }
  const pill = $("update-pill");
  const lbl = $("update-pill-lbl");
  if (pill) pill.disabled = true;
  if (lbl) lbl.textContent = currentLang === "en" ? "Restarting…" : "正在重启更新…";
  try {
    await api.installUpdate();
  } catch (err) {
    if (pill) pill.disabled = false;
    if (lbl) lbl.textContent = currentLang === "en" ? "Restart to update" : "重启以更新";
    setAboutFeedback((currentLang === "en" ? "Update failed: " : "重启安装失败: ") + err.message, "err");
  }
}

function onUpdateStatus(ev) {
  if (!ev || typeof ev !== "object") return;
  desktopUpdateState = { ...desktopUpdateState, ...ev };
  const ver = ev.version || (currentLang === "en" ? "new version" : "新版本");
  const pill = $("update-pill");
  const lbl = $("update-pill-lbl");
  const aboutInstBtn = $("st-about-install-update");
  const aboutCheckBtn = $("st-about-check-update");

  // Keep bottom-right legacy toast hidden; AGY-style top-right pill handles ready updates cleanly.
  $("update-toast")?.classList.add("hidden");

  if (ev.state === "downloaded") {
    if (pill) {
      pill.classList.remove("hidden");
      pill.disabled = false;
      pill.title = currentLang === "en"
        ? `codelet ${ver} is ready — click to restart and install automatically`
        : `codelet ${ver} 已在后台下载完成，点击立即重启并自动安装更新`;
    }
    if (lbl) lbl.textContent = currentLang === "en" ? "Restart to update" : "重启以更新";
    if (aboutInstBtn) {
      aboutInstBtn.classList.remove("hidden");
      aboutInstBtn.textContent = currentLang === "en" ? `Restart to update (${ver})` : `立即重启以更新 (${ver})`;
    }
    if (aboutCheckBtn) aboutCheckBtn.classList.add("hidden");
    setAboutFeedback(
      currentLang === "en"
        ? `✓ ${ver} downloaded in background — click Restart to Update.`
        : `✓ ${ver} 已在后台下载完成，点击「立即重启以更新」或右上角按钮即可自动安装。`,
      "ok"
    );
  } else if (ev.state === "downloading") {
    if (pill) pill.classList.add("hidden");
    if (aboutInstBtn) aboutInstBtn.classList.add("hidden");
    if (aboutCheckBtn) aboutCheckBtn.classList.remove("hidden");
    if (ev.manual || (!$("settings-modal")?.classList.contains("hidden") && activeSettingsTab === "about")) {
      const pct = Math.max(0, Math.min(100, Math.round(Number(ev.percent || 0))));
      const total = Number(ev.total || 0);
      const prog = total > 0 ? ` (${pct}% · ${fmtBytes(ev.transferred)} / ${fmtBytes(total)})` : "…";
      setAboutFeedback(
        currentLang === "en" ? `Downloading ${ver}${prog}` : `正在后台下载 ${ver}${prog}`
      );
    }
  } else if (ev.state === "checking") {
    if (ev.manual) {
      setAboutFeedback(currentLang === "en" ? "Checking GitHub Releases for updates…" : "正在向 GitHub Releases 检查更新…");
    }
  } else if (ev.state === "up-to-date") {
    if (ev.manual) {
      setAboutFeedback(
        currentLang === "en" ? `✓ Already up to date (${ver})` : `✓ 当前已是最新版本 (${ver})`,
        "ok"
      );
    }
  } else if (ev.state === "dev") {
    if (ev.manual) {
      setAboutFeedback(ev.message || (currentLang === "en" ? "Auto-update only runs in packaged desktop builds." : "当前处于开发模式，自动更新仅在打包安装版生效。"));
    }
  } else if (ev.state === "error") {
    if (ev.manual) {
      setAboutFeedback(
        (currentLang === "en" ? "✕ Update check failed: " : "✕ 检查或下载更新失败: ") + (ev.message || "网络异常"),
        "err"
      );
    }
  }
}
$("update-pill")?.addEventListener("click", triggerRestartToUpdate);
$("st-about-install-update")?.addEventListener("click", triggerRestartToUpdate);
$("ut-close")?.addEventListener("click", () => $("update-toast")?.classList.add("hidden"));
$("ut-install")?.addEventListener("click", triggerRestartToUpdate);
// Hydrate top-right update pill on reload if an update was already downloaded in the background.
if (desktopApi() && typeof desktopApi().getUpdateStatus === "function") {
  desktopApi().getUpdateStatus().then((st) => {
    if (st && st.state && st.state !== "idle") onUpdateStatus(st);
  }).catch(() => {});
}
$("ut-releases")?.addEventListener("click", () => {
  const api = desktopApi();
  const url = "https://github.com/muamuauh/codelet/releases";
  if (api && typeof api.openExternal === "function") api.openExternal(url);
  else window.open(url, "_blank", "noopener");
});

// ---------- API & Model Settings Modal (with Desktop DPAPI vault) ----------
const SETTINGS_PRESETS = {
  zenmux: { label: "ZenMux", name: "zenmux", provider: "openai", base_url: "https://zenmux.ai/api/v1", model: "", api_key_env: "ZENMUX_API_KEY" },
  openai: { label: "OpenAI", name: "openai", provider: "openai", base_url: "https://api.openai.com/v1", model: "gpt-4.1", api_key_env: "OPENAI_API_KEY" },
  anthropic: { label: "Anthropic", name: "anthropic", provider: "anthropic", base_url: "https://api.anthropic.com", model: "claude-sonnet-4-5", api_key_env: "ANTHROPIC_API_KEY" },
  deepseek: { label: "DeepSeek", name: "deepseek", provider: "openai", base_url: "https://api.deepseek.com/v1", model: "deepseek-chat", api_key_env: "DEEPSEEK_API_KEY" },
  kimi: { label: "Kimi (Moonshot)", name: "kimi", provider: "openai", base_url: "https://api.moonshot.cn/v1", model: "moonshot-v1-auto", api_key_env: "MOONSHOT_API_KEY" },
  openrouter: { label: "OpenRouter", name: "openrouter", provider: "openai", base_url: "https://openrouter.ai/api/v1", model: "anthropic/claude-sonnet-4.5", api_key_env: "OPENROUTER_API_KEY" },
  qwen: { label: "Qwen (通义千问)", name: "qwen", provider: "openai", base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-max", api_key_env: "DASHSCOPE_API_KEY" },
  siliconflow: { label: "SiliconFlow (硅基流动)", name: "siliconflow", provider: "openai", base_url: "https://api.siliconflow.cn/v1", model: "deepseek-ai/DeepSeek-V3", api_key_env: "SILICONFLOW_API_KEY" },
  ollama: { label: "Ollama (本地)", name: "ollama", provider: "openai", base_url: "http://localhost:11434/v1", model: "qwen2.5-coder", api_key_env: "OLLAMA_API_KEY" },
  custom: { label: "自定义 API", name: "custom", provider: "openai", base_url: "", model: "", api_key_env: "LLM_API_KEY" },
};
let settingsState = null;
let settingsVaultInfo = null;
let settingsClearKeyPending = false;
let settingsModelsDraft = [];
let settingsRelaySelected = false;
let discoverContext = null;
let activeSettingsTab = "general";
let activeSettingsPlugin = null;
let livePluginsCache = [];
let editingProfileName = null;   // string name when editing existing, "" when adding new, null when editor closed
let editorProviderMode = "builtin"; // "builtin" | "custom"

const OFFICIAL_HOSTS = new Set(["api.openai.com", "api.anthropic.com", "api.deepseek.com", "openrouter.ai", "localhost", "127.0.0.1"]);

function isRelayEndpoint(baseUrl) {
  if (settingsRelaySelected) return true;
  const raw = (baseUrl || "").trim();
  if (!raw) return false;
  try {
    const host = new URL(raw).hostname.toLowerCase();
    return Boolean(host) && !OFFICIAL_HOSTS.has(host);
  } catch (_) {
    return false;
  }
}

function setBoxFeedback(id, msg, kind = "") {
  const box = $(id);
  if (!box) return;
  if (!msg) { box.className = "st-feedback hidden"; box.textContent = ""; return; }
  box.className = "st-feedback" + (kind ? " " + kind : "");
  box.textContent = msg;
}
function setSettingsFeedback(msg, kind = "") { setBoxFeedback("st-feedback", msg, kind); }
function setGeneralFeedback(msg, kind = "") { setBoxFeedback("st-gen-feedback", msg, kind); }
function setPluginFeedback(msg, kind = "") { setBoxFeedback("st-pl-feedback", msg, kind); }

function getSettingsPlugins() {
  if (settingsState && Array.isArray(settingsState.plugins)) return settingsState.plugins;
  return livePluginsCache;
}

function syncSettingsPluginsLive(rows) {
  livePluginsCache = Array.isArray(rows) ? rows : [];
  if (settingsState) {
    settingsState.plugins = livePluginsCache;
  }
  const modal = $("settings-modal");
  if (!modal || modal.classList.contains("hidden")) return;
  renderSettingsPluginsNav();
  if (activeSettingsTab === "plugins") {
    if (activeSettingsPlugin) {
      const p = getSettingsPlugins().find((x) => x.name === activeSettingsPlugin);
      if (p) {
        const cb = $("st-pl-denable");
        const txt = $("st-pl-denable-txt");
        if (cb) cb.checked = !!p.enabled;
        if (txt) txt.textContent = p.enabled ? "已启用" : "未启用";
        renderPluginDetailChips(p);
      }
    } else {
      renderSettingsPluginsOverview();
    }
  }
}

function renderSettingsPluginsNav() {
  const list = getSettingsPlugins();
  const cntEl = $("st-nav-pl-cnt");
  if (cntEl) cntEl.textContent = `${list.filter((p) => p.enabled).length}/${list.length}`;
  const sub = $("st-nav-plugins");
  if (!sub) return;
  sub.innerHTML = "";
  list.forEach((p) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "st-nav-sub-item" + (activeSettingsTab === "plugins" && activeSettingsPlugin === p.name ? " active" : "");
    btn.dataset.stPlugin = p.name;
    btn.title = p.description || p.name;
    const dot = el("span", "st-nav-sub-dot" + (p.enabled ? " on" : ""));
    const nm = el("span", "st-nav-sub-name", p.name);
    btn.appendChild(dot);
    btn.appendChild(nm);
    btn.addEventListener("click", () => switchSettingsTab("plugins", p.name));
    sub.appendChild(btn);
  });
}

function renderPluginDetailChips(p) {
  const chips = $("st-pl-dchips");
  if (!chips) return;
  chips.innerHTML = "";
  (p.requires || []).forEach((r) => chips.appendChild(el("span", "p-chip req", "req:" + r)));
  (p.tools || []).forEach((t) => chips.appendChild(el("span", "p-chip", t)));
  (p.skills || []).forEach((s) => chips.appendChild(el("span", "p-chip skill", "✦ " + s)));
  (p.panels || []).forEach((pn) => chips.appendChild(el("span", "p-chip panel", "◫ " + (pn.title || pn.id))));
  (p.commands || []).forEach((c) => chips.appendChild(el("span", "p-chip cmd", "/" + c)));
  if (p.has_turn_policy) chips.appendChild(el("span", "p-chip", "turn policy"));
  if (p.has_middleware) chips.appendChild(el("span", "p-chip", "middleware"));
  if (p.skipped_reason) chips.appendChild(el("span", "p-chip warn", p.skipped_reason));
}

function renderSettingsPluginsOverview() {
  const box = $("st-pl-overview");
  if (!box) return;
  box.innerHTML = "";
  const list = getSettingsPlugins();
  if (!list.length) {
    box.appendChild(el("div", "st-hint", "暂未发现可用插件。你可以在 ~/.codelet/plugins/ 或当前项目的 .codelet/plugins/ 下添加插件。"));
    return;
  }
  list.forEach((p) => {
    const card = el("div", "st-pl-card");
    const main = el("div", "st-pl-card-main");
    main.addEventListener("click", () => switchSettingsTab("plugins", p.name));
    const top = el("div", "st-pl-card-top");
    top.appendChild(el("span", "st-pl-card-name", p.name));
    top.appendChild(el("span", "p-chip" + (p.builtin ? "" : " skill"), p.builtin ? "内置" : "自定义"));
    const schemaLen = Array.isArray(p.settings_schema) ? p.settings_schema.length : 0;
    if (schemaLen > 0) top.appendChild(el("span", "p-chip", `${schemaLen} 项设置`));
    main.appendChild(top);
    if (p.description) main.appendChild(el("div", "st-pl-card-desc", p.description));

    const acts = el("div", "st-pl-card-acts");
    const sw = el("label", "toggle-switch");
    sw.title = p.enabled
      ? (currentLang === "en" ? "Enabled — click to disable" : "已启用 — 点击关闭")
      : (currentLang === "en" ? "Disabled — click to enable" : "已关闭 — 点击启用");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !!p.enabled;
    cb.setAttribute("aria-label", `Toggle ${p.name}`);
    cb.addEventListener("change", () => send({ type: "set_plugin_enabled", name: p.name, enabled: cb.checked }));
    sw.appendChild(cb);
    sw.appendChild(el("span", "toggle-track"));
    const cfgBtn = el("button", "btn ghost sm", currentLang === "en" ? "Configure →" : "设置 →");
    cfgBtn.type = "button";
    cfgBtn.addEventListener("click", () => switchSettingsTab("plugins", p.name));
    acts.appendChild(sw);
    acts.appendChild(cfgBtn);

    card.appendChild(main);
    card.appendChild(acts);
    box.appendChild(card);
  });
}

function openPluginSettingsDetail(name) {
  const list = getSettingsPlugins();
  const p = list.find((x) => x.name === name);
  if (!p) {
    activeSettingsPlugin = null;
    $("st-pl-detail")?.classList.add("hidden");
    $("st-pl-overview")?.classList.remove("hidden");
    renderSettingsPluginsOverview();
    return;
  }
  activeSettingsPlugin = p.name;
  $("st-pl-overview")?.classList.add("hidden");
  $("st-pl-detail")?.classList.remove("hidden");
  $("st-pl-dname").textContent = p.name;
  const badge = $("st-pl-dbadge");
  badge.textContent = p.builtin ? "内置插件" : "自定义插件";
  badge.className = "p-chip" + (p.builtin ? "" : " skill");
  $("st-pl-ddesc").textContent = p.description || "无简介";
  renderPluginDetailChips(p);

  const cb = $("st-pl-denable");
  if (cb) cb.checked = !!p.enabled;

  const form = $("st-pl-form");
  form.innerHTML = "";
  const cfg = (p.config && typeof p.config === "object") ? p.config : {};
  const schema = Array.isArray(p.settings_schema) ? p.settings_schema : [];

  const renderField = (field, target) => {
    const wrap = el("div", "st-pl-field");
    const key = field.key;
    const ftype = field.type || "string";
    const val = Object.prototype.hasOwnProperty.call(cfg, key) ? cfg[key] : field.default;

    if (ftype === "boolean") {
      const row = el("label", "st-pl-field-row");
      row.style.cursor = "pointer";
      row.appendChild(el("span", "st-pl-field-lbl", field.label || key));
      const sw = el("span", "toggle-switch");
      const inp = document.createElement("input");
      inp.type = "checkbox";
      inp.checked = Boolean(val);
      inp.dataset.plKey = key;
      inp.dataset.plType = "boolean";
      sw.appendChild(inp);
      sw.appendChild(el("span", "toggle-track"));
      row.appendChild(sw);
      wrap.appendChild(row);
    } else {
      const lbl = el("label", "st-pl-field-lbl", field.label || key);
      wrap.appendChild(lbl);
      if (ftype === "select" && Array.isArray(field.options)) {
        const sel = document.createElement("select");
        sel.className = "st-input";
        sel.dataset.plKey = key;
        sel.dataset.plType = "select";
        field.options.forEach((opt) => {
          const o = document.createElement("option");
          const oVal = (opt && typeof opt === "object") ? String(opt.value ?? "") : String(opt);
          const oLbl = (opt && typeof opt === "object") ? String(opt.label ?? oVal) : oVal;
          o.value = oVal;
          o.textContent = oLbl;
          sel.appendChild(o);
        });
        if (val != null) sel.value = String(val);
        wrap.appendChild(sel);
      } else if (ftype === "number") {
        const inp = document.createElement("input");
        inp.type = "number";
        inp.className = "st-input mono";
        inp.dataset.plKey = key;
        inp.dataset.plType = "number";
        if (field.min != null) inp.min = String(field.min);
        if (field.max != null) inp.max = String(field.max);
        if (field.step != null) inp.step = String(field.step);
        if (field.placeholder) inp.placeholder = field.placeholder;
        inp.value = val != null ? String(val) : "";
        wrap.appendChild(inp);
      } else if (ftype === "secret") {
        const st = (p.secrets && p.secrets[key]) || { set: false, preview: "" };
        const row = el("div", "st-pl-secret-row");
        const inp = document.createElement("input");
        inp.type = "password";
        inp.className = "st-input mono";
        inp.autocomplete = "new-password";
        inp.dataset.plKey = key;
        inp.dataset.plType = "secret";
        inp.placeholder = st.set
          ? `已设置 ${st.preview || "••••"} — 留空则保持不变`
          : (field.placeholder || "未设置");
        row.appendChild(inp);
        const status = el("span", "st-pl-secret-status " + (st.set ? "set" : "unset"), st.set ? "🔒 已加密保存" : "未设置");
        if (st.set) {
          const clr = el("button", "btn ghost sm", "清除");
          clr.type = "button";
          clr.onclick = () => {
            const on = inp.dataset.clear !== "1";
            inp.dataset.clear = on ? "1" : "";
            inp.disabled = on;
            if (on) inp.value = "";
            clr.textContent = on ? "撤销清除" : "清除";
            status.textContent = on ? "保存后将删除" : "🔒 已加密保存";
            status.className = "st-pl-secret-status " + (on ? "unset" : "set");
          };
          row.appendChild(clr);
        }
        row.appendChild(status);
        wrap.appendChild(row);
      } else if (ftype === "json") {
        const ta = document.createElement("textarea");
        ta.className = "st-pl-json";
        ta.dataset.plKey = key;
        ta.dataset.plType = "json";
        ta.spellcheck = false;
        if (field.placeholder) ta.placeholder = field.placeholder;
        try {
          ta.value = val !== undefined ? JSON.stringify(val, null, 2) : (field.default !== undefined ? JSON.stringify(field.default, null, 2) : "{}");
        } catch (_) {
          ta.value = "{}";
        }
        wrap.appendChild(ta);
      } else {
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "st-input mono";
        inp.dataset.plKey = key;
        inp.dataset.plType = "string";
        if (field.placeholder) inp.placeholder = field.placeholder;
        inp.value = val != null ? String(val) : "";
        wrap.appendChild(inp);
      }
    }
    if (field.description) wrap.appendChild(el("div", "st-pl-field-desc", field.description));
    target.appendChild(wrap);
  };

  if (schema.length > 0) {
    const hasGroups = schema.some((f) => f && f.group);
    if (!hasGroups) {
      schema.forEach((field) => renderField(field, form));
    } else {
      const groupedOrder = [];
      const groupBuckets = new Map();
      const ungrouped = [];
      schema.forEach((field) => {
        const gName = String(field.group || "").trim();
        if (!gName) {
          ungrouped.push(field);
          return;
        }
        if (!groupBuckets.has(gName)) {
          const bucket = { name: gName, desc: "", collapsed: false, fields: [] };
          groupBuckets.set(gName, bucket);
          groupedOrder.push(bucket);
        }
        const b = groupBuckets.get(gName);
        b.fields.push(field);
        if (field.group_description && !b.desc) b.desc = field.group_description;
        if (field.collapsed === true) b.collapsed = true;
      });
      ungrouped.forEach((field) => renderField(field, form));
      groupedOrder.forEach((grp) => {
        const det = document.createElement("details");
        det.className = "st-pl-group";
        const storeKey = `codelet_pl_grp_${p.name}_${grp.name}`;
        let isOpen = !grp.collapsed;
        try {
          const saved = localStorage.getItem(storeKey);
          if (saved === "1") isOpen = true;
          else if (saved === "0") isOpen = false;
        } catch (_) {}
        det.open = isOpen;
        det.addEventListener("toggle", () => {
          try { localStorage.setItem(storeKey, det.open ? "1" : "0"); } catch (_) {}
        });
        const sum = document.createElement("summary");
        sum.className = "st-pl-group-sum";
        sum.innerHTML = '<svg class="ic st-pl-group-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg>';
        sum.appendChild(el("span", "st-pl-group-title", grp.name));
        sum.appendChild(el("span", "st-pl-group-cnt", String(grp.fields.length)));
        det.appendChild(sum);
        const body = el("div", "st-pl-group-body");
        if (grp.desc) body.appendChild(el("div", "st-pl-group-desc", grp.desc));
        grp.fields.forEach((field) => renderField(field, body));
        det.appendChild(body);
        form.appendChild(det);
      });
    }
  } else {
    const wrap = el("div", "st-pl-field");
    wrap.appendChild(el("label", "st-pl-field-lbl", "自定义插件配置 (JSON)"));
    wrap.appendChild(el("div", "st-pl-field-desc", "该插件未声明 settings_schema，可直接以 JSON 对象编辑其配置（保存至 ~/.codelet/settings.json 的 plugins.config）。在插件中声明 settings_schema 即可自动生成表单。"));
    const ta = document.createElement("textarea");
    ta.className = "st-pl-json";
    ta.dataset.plRaw = "1";
    ta.spellcheck = false;
    try { ta.value = JSON.stringify(cfg, null, 2); } catch (_) { ta.value = "{}"; }
    wrap.appendChild(ta);
    form.appendChild(wrap);
  }
  setPluginFeedback("");
}

function collectPluginSettingsForm(plugin) {
  const form = $("st-pl-form");
  const rawEl = form?.querySelector("[data-pl-raw='1']");
  if (rawEl) {
    const txt = (rawEl.value || "").trim() || "{}";
    let parsed;
    try { parsed = JSON.parse(txt); }
    catch (err) { return { error: `JSON 语法错误：${err.message}` }; }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { error: "插件配置必须是一个 JSON 对象（例如 {}）。" };
    }
    return { config: parsed };
  }

  const schema = Array.isArray(plugin.settings_schema) ? plugin.settings_schema : [];
  const schemaKeys = new Set(schema.map((f) => f.key));
  const out = {};
  // Preserve any extra keys not represented in schema
  if (plugin.config && typeof plugin.config === "object") {
    Object.entries(plugin.config).forEach(([k, v]) => {
      if (!schemaKeys.has(k)) out[k] = v;
    });
  }
  const controls = [...(form ? form.querySelectorAll("[data-pl-key]") : [])];
  const secrets = {};
  for (const ctl of controls) {
    const key = ctl.dataset.plKey;
    const ftype = ctl.dataset.plType;
    if (ftype === "secret") {
      if (ctl.dataset.clear === "1") secrets[key] = null;          // delete
      else if (ctl.value !== "") secrets[key] = ctl.value;         // replace; empty = keep
      continue;
    }
    if (ftype === "boolean") {
      out[key] = Boolean(ctl.checked);
    } else if (ftype === "number") {
      const raw = (ctl.value || "").trim();
      if (raw === "") continue;
      const num = Number(raw);
      if (Number.isNaN(num)) return { error: `字段 "${key}" 必须是数字` };
      out[key] = num;
    } else if (ftype === "json") {
      const raw = (ctl.value || "").trim();
      if (!raw) {
        const spec = schema.find((f) => f.key === key);
        out[key] = spec && spec.default !== undefined ? spec.default : {};
      } else {
        try { out[key] = JSON.parse(raw); }
        catch (err) { return { error: `字段 "${key}" 的 JSON 格式无效：${err.message}` }; }
      }
    } else {
      const raw = ctl.value;
      if (raw !== "") out[key] = raw;
    }
  }
  return { config: out, secrets };
}

function setAboutFeedback(msg, kind = "") { setBoxFeedback("st-about-feedback", msg, kind); }

const VALID_PALETTES = new Set(["warm", "indigo", "nordic", "sage"]);

function applyPalette(pal) {
  const v = VALID_PALETTES.has(pal) ? pal : "warm";
  if (v === "warm") {
    delete document.documentElement.dataset.palette;
  } else {
    document.documentElement.dataset.palette = v;
  }
  const sel = $("st-gen-palette");
  if (sel) sel.value = v;
  document.querySelectorAll("#st-gen-palette-cards .st-pal-card").forEach((c) => {
    const on = c.dataset.palette === v;
    c.classList.toggle("active", on);
    c.setAttribute("aria-pressed", on ? "true" : "false");
  });
  syncDesktopTheme();
  if (typeof broadcastThemeToPluginApps === "function") broadcastThemeToPluginApps();
}

const FONT_SIZE_MAP = { compact: "13.5px", standard: "14.5px", comfortable: "15.5px", large: "16.5px" };
let generalSettingsDirty = false;
function setGeneralDirty(dirty) {
  generalSettingsDirty = Boolean(dirty);
  const badge = $("st-gen-dirty");
  if (badge) badge.classList.toggle("hidden", !generalSettingsDirty);
}
function applyFontSize(key) {
  const k = Object.prototype.hasOwnProperty.call(FONT_SIZE_MAP, key) ? key : "standard";
  if (k === "standard") {
    document.documentElement.style.removeProperty("--user-fs");
  } else {
    document.documentElement.style.setProperty("--user-fs", FONT_SIZE_MAP[k]);
  }
  document.querySelectorAll("#st-gen-fontsize-seg .st-seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.fontsize === k);
  });
}

async function requestCloseSettingsModal() {
  const modal = $("settings-modal");
  if (!modal || modal.classList.contains("hidden")) return;
  if (generalSettingsDirty) {
    const discard = await askConfirm({
      title: currentLang === "en" ? "Discard unsaved changes?" : "放弃未保存的通用设置？",
      message: currentLang === "en"
        ? "You modified fields in General settings without saving."
        : "「通用」设置中有尚未保存的更改，关闭将丢失这些修改。",
      okText: currentLang === "en" ? "Discard & Close" : "放弃并关闭",
      danger: true,
    });
    if (!discard) return;
    setGeneralDirty(false);
  }
  modal.classList.add("hidden");
}

let inputPredictionCfg = { enabled: true, mode: "aux", inline_ai_enabled: false };
const _COMPACT_PRESETS = {
  saving:   { ratio: 0.65, keep_recent: 8,  keep_tok: 25000,  clear_max: 120000, max_msgs: 500, label: "省钱激进" },
  balanced: { ratio: 0.75, keep_recent: 16, keep_tok: 60000,  clear_max: 250000, max_msgs: 800, label: "均衡（推荐）" },
  gentle:   { ratio: 0.85, keep_recent: 24, keep_tok: 120000, clear_max: 450000, max_msgs: 1200, label: "长记忆温和" },
};
let selectedCompactPreset = null;
function _detectCompactPreset(g) {
  const ratio = Number(g?.compact_threshold_ratio ?? 0.75);
  if (ratio <= 0.68) return "saving";
  if (ratio >= 0.82) return "gentle";
  return "balanced";
}
function _highlightCompactPreset(key) {
  document.querySelectorAll(".st-cp-preset").forEach((b) => {
    const active = b.dataset.cp === key;
    b.classList.toggle("active", active);
    b.setAttribute("aria-pressed", active ? "true" : "false");
  });
}

function populateGeneralSettings(gen) {
  setGeneralDirty(false);
  selectedCompactPreset = null;
  const g = gen || {};
  const savedTheme = (() => { try { return localStorage.getItem("codelet_theme"); } catch (_) { return null; } })();
  if ($("st-gen-theme")) $("st-gen-theme").value = (savedTheme === "dark" || savedTheme === "light") ? savedTheme : "system";
  const savedPal = (() => { try { return localStorage.getItem("codelet_palette"); } catch (_) { return null; } })();
  const effPal = VALID_PALETTES.has(g.color_palette) ? g.color_palette : (VALID_PALETTES.has(savedPal) ? savedPal : "warm");
  try { localStorage.setItem("codelet_palette", effPal); } catch (_) {}
  applyPalette(effPal);
  const savedFs = (() => { try { return localStorage.getItem("codelet_font_size"); } catch (_) { return null; } })();
  applyFontSize(savedFs || "standard");
  if (g.language && (g.language === "zh" || g.language === "en")) {
    try { localStorage.setItem("codelet_lang", g.language); } catch (_) {}
    if (g.language !== currentLang) applyLanguage(g.language);
  }
  if ($("st-gen-lang")) $("st-gen-lang").value = currentLang;
  if ($("st-gen-startup-view")) $("st-gen-startup-view").value = g.startup_view === "home" ? "home" : "last_session";
  if ($("st-gen-close") && g.close_behavior) $("st-gen-close").value = g.close_behavior;
  if ($("st-gen-windows-wake")) $("st-gen-windows-wake").checked = Boolean(g.windows_wake);
  if (g.queued_message_behavior === "queue" || g.queued_message_behavior === "immediate") {
    applyQueueBehaviorUI(g.queued_message_behavior);
  } else {
    applyQueueBehaviorUI(queuedMessageBehavior);
  }
  if ($("st-gen-max-turns")) $("st-gen-max-turns").value = g.max_turns ?? 60;
  if ($("st-gen-max-tokens")) $("st-gen-max-tokens").value = g.max_tokens ?? 16384;
  if ($("st-gen-ctx-win")) $("st-gen-ctx-win").value = g.context_window ?? 200000;
  if ($("st-gen-compact-ratio")) $("st-gen-compact-ratio").value = g.compact_threshold_ratio ?? 0.75;
  if ($("st-gen-keep-recent")) $("st-gen-keep-recent").value = g.compact_keep_recent ?? 16;
  if ($("st-gen-keep-recent-tok")) $("st-gen-keep-recent-tok").value = g.compact_keep_recent_tokens ?? 60000;
  if ($("st-gen-clear-max-tok")) $("st-gen-clear-max-tok").value = g.compact_clear_max_tokens ?? 250000;
  if ($("st-gen-max-ctx-msgs")) $("st-gen-max-ctx-msgs").value = g.max_context_messages ?? 800;
  _highlightCompactPreset(_detectCompactPreset(g));
  if ($("st-gen-sub-turns")) $("st-gen-sub-turns").value = g.subagent_max_turns ?? 20;
  if ($("st-gen-sub-depth")) $("st-gen-sub-depth").value = g.subagent_max_depth ?? 2;
  if ($("st-gen-sub-summary")) $("st-gen-sub-summary").value = g.subagent_max_summary_chars ?? 8000;
  if ($("st-gen-sub-effort")) $("st-gen-sub-effort").value = g.subagent_reasoning_effort || "low";
  if ($("st-gen-compact-model")) $("st-gen-compact-model").value = g.compact_model || "";
  if ($("st-gen-sub-model")) $("st-gen-sub-model").value = g.subagent_model || "";
  if ($("st-gen-aux-model")) $("st-gen-aux-model").value = g.aux_model || "";
  if ($("st-gen-cost-limit")) $("st-gen-cost-limit").value = g.turn_cost_limit_usd ?? 0;
  const dl = $("st-model-datalist");
  if (dl && Array.isArray(modelCatalog)) {
    dl.innerHTML = "";
    modelCatalog.forEach((m) => {
      if (!m || !m.id) return;
      const opt = document.createElement("option");
      opt.value = m.id;
      dl.appendChild(opt);
    });
  }
  if ($("st-gen-cache-ttl")) $("st-gen-cache-ttl").value = g.models_cache_ttl ?? 86400;
  if ($("st-gen-auto-refresh")) $("st-gen-auto-refresh").checked = g.models_auto_refresh !== false;
  if ($("st-gen-auto-continue")) $("st-gen-auto-continue").checked = g.auto_continue !== false;
  if ($("st-gen-auto-continue-max")) $("st-gen-auto-continue-max").value = g.auto_continue_max ?? 5;
  const ip = (g.input_prediction && typeof g.input_prediction === "object") ? g.input_prediction : {};
  inputPredictionCfg = {
    enabled: ip.enabled !== false,
    mode: ip.mode === "cache_fork" ? "cache_fork" : "aux",
    inline_ai_enabled: Boolean(ip.inline_ai_enabled),
  };
  if ($("st-gen-pred-on")) $("st-gen-pred-on").checked = inputPredictionCfg.enabled;
  if ($("st-gen-pred-mode")) $("st-gen-pred-mode").value = inputPredictionCfg.mode;
  if ($("st-gen-pred-inline")) $("st-gen-pred-inline").checked = inputPredictionCfg.inline_ai_enabled;
  if ($("st-gen-followup-mode")) {
    const chipsOn = Boolean(settingsState?.autonomy?.proactive_suggestions_enabled);
    $("st-gen-followup-mode").value = inputPredictionCfg.enabled ? "ghost" : (chipsOn ? "chips" : "off");
  }
  if (settingsState && settingsState.sandbox) populateSandboxSection(settingsState.sandbox);
  if (settingsState && settingsState.web_search) populateWebSearchSection(settingsState.web_search);
  setGeneralFeedback("");
}

let activeSandboxState = null;
function updateSandboxUI(sbx) {
  if (!sbx || typeof sbx !== "object") return;
  activeSandboxState = sbx;
  const pill = $("sandbox-pill");
  const lbl = $("topSbxLbl");
  if (!pill || !lbl) return;
  const mode = String(sbx.mode || "workspace-write");
  const backend = String(sbx.active_backend || sbx.backend || "host");
  const net = String(sbx.network || "allowlist");
  pill.classList.remove("sbx-on", "sbx-ro", "sbx-off");
  if (mode === "off" || backend === "host") {
    pill.classList.add("sbx-off");
    lbl.textContent = currentLang === "en" ? "Host" : "宿主机";
  } else if (mode === "read-only") {
    pill.classList.add("sbx-ro");
    lbl.textContent = currentLang === "en" ? "RO Sandbox" : "只读沙盒";
  } else {
    pill.classList.add("sbx-on");
    lbl.textContent = currentLang === "en" ? "Sandbox" : "沙盒";
  }
  const blocks = Array.isArray(sbx.recent_blocks) ? sbx.recent_blocks.length : 0;
  pill.title = currentLang === "en"
    ? `Sandbox: ${mode} (${backend}, network: ${net})${blocks ? ` · ${blocks} recent blocks` : ""} — click to configure`
    : `沙盒模式：${mode}（后端：${backend}，网络：${net}）${blocks ? ` · 最近拦截 ${blocks} 次` : ""} — 点击配置`;
}

let _sbxFormMode = "workspace-write";
function _setSbxModeButtons(mode) {
  _sbxFormMode = mode || "workspace-write";
  document.querySelectorAll("#st-sbx-mode-seg .st-seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.sbxMode === _sbxFormMode);
  });
}

function populateSandboxSection(sbx) {
  if (!sbx || typeof sbx !== "object") return;
  updateSandboxUI(sbx);
  _setSbxModeButtons(sbx.mode || "workspace-write");
  if ($("st-sbx-backend")) $("st-sbx-backend").value = sbx.backend || "auto";
  if ($("st-sbx-network")) $("st-sbx-network").value = sbx.network || "allowlist";
  if ($("st-sbx-auto-allow")) $("st-sbx-auto-allow").checked = sbx.auto_allow_in_sandbox !== false;
  if ($("st-sbx-mem")) $("st-sbx-mem").value = sbx.memory_limit_mb ?? 4096;
  if ($("st-sbx-procs")) $("st-sbx-procs").value = sbx.max_processes ?? 64;
  if ($("st-sbx-domains")) $("st-sbx-domains").value = (sbx.allowed_domains || []).join("\n");
  if ($("st-sbx-extra-dirs")) $("st-sbx-extra-dirs").value = (sbx.extra_writable_dirs || []).join("\n");
  const infoEl = $("st-sbx-backends-info");
  if (infoEl && Array.isArray(sbx.available_backends)) {
    const parts = sbx.available_backends.map((b) => `${b.available ? "✓" : "×"} ${b.id} (${b.name})`);
    infoEl.textContent = (currentLang === "en" ? "Detected backends: " : "本机可用后端：") + parts.join(" · ");
  }
}

function _readSandboxFormPayload() {
  const splitLines = (id) =>
    String($(id)?.value || "")
      .split(/[\r\n,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  const sbxPrev = settingsState?.sandbox || {};
  return {
    mode: _sbxFormMode,
    backend: $("st-sbx-backend")?.value || "auto",
    network: $("st-sbx-network")?.value || "allowlist",
    auto_allow_in_sandbox: $("st-sbx-auto-allow") ? Boolean($("st-sbx-auto-allow").checked) : (sbxPrev.auto_allow_in_sandbox !== false),
    memory_limit_mb: $("st-sbx-mem") ? Number($("st-sbx-mem").value || 4096) : (sbxPrev.memory_limit_mb ?? 4096),
    max_processes: $("st-sbx-procs") ? Number($("st-sbx-procs").value || 64) : (sbxPrev.max_processes ?? 64),
    allowed_domains: splitLines("st-sbx-domains"),
    extra_writable_dirs: splitLines("st-sbx-extra-dirs"),
  };
}

document.querySelectorAll("#st-sbx-mode-seg .st-seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => _setSbxModeButtons(btn.dataset.sbxMode));
});

$("risk-tier-pill")?.addEventListener("click", async () => {
  await openSettingsModal("security");
  const sec = document.querySelector('[data-st-sec="ws-profile"]');
  if (sec) {
    sec.open = true;
    sec.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "start" });
  }
});

$("sandbox-pill")?.addEventListener("click", async () => {
  await openSettingsModal("security");
  const sec = document.querySelector('[data-st-sec="sandbox"]');
  if (sec) {
    sec.open = true;
    sec.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "start" });
  }
});

$("st-sbx-save")?.addEventListener("click", async () => {
  const fb = $("st-sbx-feedback");
  const btn = $("st-sbx-save");
  if (btn) btn.disabled = true;
  if (fb) fb.textContent = currentLang === "en" ? "Saving…" : "正在保存…";
  try {
    const res = await workspaceFetch("/api/settings/sandbox", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(_readSandboxFormPayload()),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      if (fb) fb.textContent = data.error || "保存失败";
      return;
    }
    settingsState = data;
    if (data.sandbox) populateSandboxSection(data.sandbox);
    if (fb) fb.textContent = currentLang === "en" ? "Saved & applied." : "已保存并实时生效。";
  } catch (err) {
    if (fb) fb.textContent = String(err);
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("st-sbx-test")?.addEventListener("click", async () => {
  const out = $("st-sbx-test-out");
  const btn = $("st-sbx-test");
  if (btn) btn.disabled = true;
  if (out) {
    out.classList.remove("hidden");
    out.textContent = currentLang === "en" ? "Running live sandbox self-test…" : "正在运行沙盒实测（工作区写入 / 越界拦截 / 代理拦截）…";
  }
  try {
    const res = await workspaceFetch("/api/settings/sandbox/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(_readSandboxFormPayload()),
    });
    const rep = await res.json();
    if (!out) return;
    out.innerHTML = "";
    const head = el("div", "sbx-test-head " + (rep.ok ? "ok" : "err"),
      `${rep.ok ? "✓ 沙盒自检通过" : "✗ 沙盒自检未通过"} · ${rep.backend} (${rep.mode}, ${rep.network})`);
    out.appendChild(head);
    (rep.checks || []).forEach((c) => {
      out.appendChild(el("div", "sbx-test-row " + (c.passed ? "ok" : "err"), `${c.passed ? "✓" : "✗"} ${c.name}: ${c.detail}`));
    });
  } catch (err) {
    if (out) out.textContent = String(err);
  } finally {
    if (btn) btn.disabled = false;
  }
});

// ---------- Web Search & WebFetch Settings ----------
const _WS_KEY_META = {
  deepseek_api_key: { label: "DeepSeek", placeholder: "粘贴 DeepSeek API Key（同时支持搜索与反爬抓取兜底）" },
  bocha_api_key: { label: "博查 Bocha", placeholder: "粘贴 Bocha API Key（留空保持不变）" },
  tavily_api_key: { label: "Tavily", placeholder: "粘贴 Tavily API Key（留空保持不变）" },
  perplexity_api_key: { label: "Perplexity", placeholder: "粘贴 Perplexity API Key（留空保持不变）" },
  exa_api_key: { label: "Exa", placeholder: "粘贴 Exa API Key（留空则自动走免费 MCP）" },
  serper_api_key: { label: "Serper", placeholder: "粘贴 Serper API Key（留空保持不变）" },
  brave_api_key: { label: "Brave", placeholder: "粘贴 Brave API Key（留空保持不变）" },
};
let _wsSnapshot = null;
const _wsPendingClearKeys = new Set();

function _syncWebSearchKeyField() {
  const engine = $("st-ws-key-engine")?.value || "bocha_api_key";
  const isSearx = engine === "searxng_url";
  $("st-ws-key-input-wrap")?.classList.toggle("hidden", isSearx);
  $("st-ws-searxng-wrap")?.classList.toggle("hidden", !isSearx);
  if (isSearx) return;
  const meta = _WS_KEY_META[engine] || { label: engine, placeholder: "粘贴 API Key" };
  const inp = $("st-ws-key-input");
  if (inp) {
    inp.value = "";
    inp.placeholder = meta.placeholder;
  }
  const st = $("st-ws-key-status");
  const info = (_wsSnapshot && _wsSnapshot.keys && _wsSnapshot.keys[engine]) || {};
  if (st) {
    if (_wsPendingClearKeys.has(engine)) {
      st.textContent = "待清除（保存生效）";
    } else if (info.configured) {
      const src = info.source === "env" ? "环境变量" : "已加密保存";
      st.textContent = `✓ ${info.preview || "已配置"} (${src})`;
    } else {
      st.textContent = "未配置";
    }
  }
}

function _renderWebSearchBadges() {
  const box = $("st-ws-badges");
  if (!box) return;
  box.innerHTML = "";
  const keys = (_wsSnapshot && _wsSnapshot.keys) || {};
  Object.entries(_WS_KEY_META).forEach(([field, meta]) => {
    const info = keys[field] || {};
    if (!info.configured || _wsPendingClearKeys.has(field)) return;
    const chip = el("span", "st-ws-badge");
    chip.appendChild(el("span", "dot-ok"));
    chip.appendChild(el("span", null, `${meta.label}${info.preview ? ` · ${info.preview}` : ""}`));
    if (info.source !== "env") {
      const del = el("button", "st-ws-badge-del", "×");
      del.type = "button";
      del.title = `清除 ${meta.label} API Key`;
      del.addEventListener("click", async () => {
        _wsPendingClearKeys.add(field);
        _renderWebSearchBadges();
        _syncWebSearchKeyField();
        // Immediately persist key deletion so user sees instant confirmation
        await _saveWebSearchSettings({ silent: false });
      });
      chip.appendChild(del);
    }
    box.appendChild(chip);
  });
  if (_wsSnapshot && _wsSnapshot.searxng_configured) {
    const chip = el("span", "st-ws-badge");
    chip.appendChild(el("span", "dot-ok"));
    chip.appendChild(el("span", null, "SearXNG · 已配置"));
    box.appendChild(chip);
  }
}

function populateWebSearchSection(ws) {
  if (!ws || typeof ws !== "object") return;
  _wsSnapshot = ws;
  _wsPendingClearKeys.clear();
  if ($("st-ws-provider")) $("st-ws-provider").value = ws.provider || "auto";
  if ($("st-ws-timeout")) $("st-ws-timeout").value = ws.timeout_seconds ?? 15;
  if ($("st-ws-searxng")) $("st-ws-searxng").value = ws.searxng_url || "";
  if ($("st-ws-fetch-sum")) $("st-ws-fetch-sum").checked = ws.fetch_summarize_enabled !== false;
  if ($("st-ws-allowed-domains")) $("st-ws-allowed-domains").value = (ws.allowed_domains || []).join("\n");
  if ($("st-ws-blocked-domains")) $("st-ws-blocked-domains").value = (ws.blocked_domains || []).join("\n");

  _renderWebSearchBadges();
  _syncWebSearchKeyField();

  const sumEl = $("st-ws-summary");
  if (sumEl) {
    const active = Array.isArray(ws.configured_providers) ? ws.configured_providers : [];
    sumEl.textContent = active.length
      ? "自动模式将优先使用下方已激活的专用引擎，失败后自动回退到免 Key 引擎（密钥加密存储，绝不写明文）。"
      : "未配置专用 API Key 时自动使用内置免 Key 多引擎兜底；选择下方任意引擎粘贴 Key 并保存即可生效。";
  }
  if ($("st-ws-feedback")) $("st-ws-feedback").textContent = "";
}

function _readWebSearchFormPayload() {
  const splitDomains = (id) =>
    String($(id)?.value || "")
      .split(/[\r\n,;]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  const keys = {};
  const clear_keys = Array.from(_wsPendingClearKeys);
  const engine = $("st-ws-key-engine")?.value || "bocha_api_key";
  if (engine !== "searxng_url") {
    const val = String($("st-ws-key-input")?.value || "").trim();
    if (val) keys[engine] = val;
  }
  const wsPrev = settingsState?.web_search || {};
  return {
    provider: $("st-ws-provider")?.value || "auto",
    timeout_seconds: $("st-ws-timeout") ? Number($("st-ws-timeout").value || 15) : (wsPrev.timeout_seconds ?? 15),
    searxng_url: String($("st-ws-searxng")?.value || "").trim(),
    fetch_summarize_enabled: Boolean($("st-ws-fetch-sum")?.checked),
    allowed_domains: splitDomains("st-ws-allowed-domains"),
    blocked_domains: splitDomains("st-ws-blocked-domains"),
    keys,
    clear_keys,
  };
}

async function _saveWebSearchSettings({ silent = false } = {}) {
  const fb = $("st-ws-feedback");
  const btn = $("st-ws-save");
  if (!silent) {
    if (btn) btn.disabled = true;
    if (fb) fb.textContent = currentLang === "en" ? "Saving…" : "正在保存…";
  }
  try {
    const res = await workspaceFetch("/api/settings/web-search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(_readWebSearchFormPayload()),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      if (!silent && fb) fb.textContent = data.error || "保存失败";
      return null;
    }
    settingsState = data;
    if (data.web_search) populateWebSearchSection(data.web_search);
    if (!silent && fb) fb.textContent = currentLang === "en" ? "Saved & applied." : "✓ 已加密保存并立即生效";
    return data;
  } catch (err) {
    if (!silent && fb) fb.textContent = String(err);
    return null;
  } finally {
    if (!silent && btn) btn.disabled = false;
  }
}

$("st-ws-key-engine")?.addEventListener("change", _syncWebSearchKeyField);
$("st-ws-provider")?.addEventListener("change", () => {
  const p = $("st-ws-provider")?.value || "";
  const map = {
    deepseek: "deepseek_api_key",
    bocha: "bocha_api_key",
    tavily: "tavily_api_key",
    perplexity: "perplexity_api_key",
    exa: "exa_api_key",
    serper: "serper_api_key",
    brave: "brave_api_key",
    searxng: "searxng_url",
  };
  if (map[p] && $("st-ws-key-engine")) {
    $("st-ws-key-engine").value = map[p];
    _syncWebSearchKeyField();
  }
});
$("st-ws-save")?.addEventListener("click", () => _saveWebSearchSettings({ silent: false }));

$("st-ws-test")?.addEventListener("click", async () => {
  const out = $("st-ws-test-out");
  const fb = $("st-ws-feedback");
  const btn = $("st-ws-test");
  if (btn) btn.disabled = true;
  if (fb) fb.textContent = currentLang === "en" ? "Testing web search…" : "正在测试联网搜索…";
  if (out) {
    out.classList.remove("hidden");
    out.textContent = "正在执行实时搜索测试…";
  }
  try {
    const payload = _readWebSearchFormPayload();
    const q = String($("st-ws-test-query")?.value || "").trim();
    if (q) payload.query = q;
    const res = await workspaceFetch("/api/settings/web-search/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const rep = await res.json();
    if (rep && rep.ok) {
      const prov = rep.provider ? ` · 引擎 ${rep.provider}` : "";
      const ms = typeof rep.latency_ms === "number" ? ` · ${rep.latency_ms}ms` : "";
      if (fb) fb.textContent = `✓ 搜索成功${prov}${ms}`;
      if (out) out.textContent = rep.preview || "(无输出)";
    } else {
      if (fb) fb.textContent = "✕ 搜索失败，请查看下方详情";
      if (out) out.textContent = (rep && rep.error) || "测试失败";
    }
  } catch (err) {
    if (fb) fb.textContent = "✕ 测试请求异常";
    if (out) out.textContent = String(err);
  } finally {
    if (btn) btn.disabled = false;
  }
});

let cachedDesktopVersion = null;
function populateAboutSection() {
  const rawVer = cachedDesktopVersion || (settingsState && settingsState.version) || "0.1.3";
  const verLabel = rawVer.startsWith("v") ? rawVer : "v" + rawVer;
  if ($("st-about-ver")) $("st-about-ver").textContent = verLabel;
  if ($("st-about-ver-row")) $("st-about-ver-row").textContent = verLabel;
  const api = desktopApi();
  if ($("st-about-mode")) {
    $("st-about-mode").textContent = api
      ? (currentLang === "en" ? "Desktop (Electron)" : "桌面端 (Electron)")
      : (currentLang === "en" ? "Web Browser" : "浏览器模式 (Web)");
  }
  if ($("st-about-autoupdate-sec")) {
    $("st-about-autoupdate-sec").classList.toggle("hidden", !api);
  }
  if (desktopUpdateState && desktopUpdateState.state && desktopUpdateState.state !== "idle") {
    onUpdateStatus(desktopUpdateState);
  } else {
    setAboutFeedback("");
  }
}

function updateSettingsPaneTitle() {
  const titles = {
    general: t("st.nav.general"),
    models: t("st.nav.models"),
    security: t("st.nav.security"),
    plugins: activeSettingsPlugin ? `${t("st.nav.plugins")} · ${activeSettingsPlugin}` : t("st.nav.plugins"),
    autonomy: t("st.nav.autonomy"),
    about: t("st.nav.about"),
  };
  if ($("st-pane-title")) $("st-pane-title").textContent = titles[activeSettingsTab] || t("st.title");
}

function switchSettingsTab(tab, pluginName = null) {
  const target = (tab === "general" || tab === "models" || tab === "security" || tab === "plugins" || tab === "autonomy" || tab === "about") ? tab : "general";
  activeSettingsTab = target;
  activeSettingsPlugin = target === "plugins" ? (pluginName || null) : null;

  document.querySelectorAll(".st-nav-item[data-st-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.stTab === target);
  });
  document.querySelectorAll(".st-pane[data-st-pane]").forEach((pane) => {
    pane.classList.toggle("hidden", pane.dataset.stPane !== target);
  });

  updateSettingsPaneTitle();

  if (target === "security") {
    if (settingsState && settingsState.sandbox) populateSandboxSection(settingsState.sandbox);
    if (settingsState && settingsState.web_search) populateWebSearchSection(settingsState.web_search);
    if (typeof loadWorkspaceProfileSettings === "function") loadWorkspaceProfileSettings();
  } else if (target === "plugins") {
    if (activeSettingsPlugin) {
      openPluginSettingsDetail(activeSettingsPlugin);
    } else {
      $("st-pl-detail")?.classList.add("hidden");
      $("st-pl-overview")?.classList.remove("hidden");
      renderSettingsPluginsOverview();
    }
  } else if (target === "autonomy") {
    if (settingsState && settingsState.autonomy) populateAutonomySettings(settingsState.autonomy);
    loadAutonomyRules();
    loadAutonomyCheckpoints();
  } else if (target === "about") {
    populateAboutSection();
  }
  renderSettingsPluginsNav();
  const scrollEl = document.querySelector(".st-main-scroll");
  if (scrollEl) scrollEl.scrollTop = 0;
}

function renderSettingsModels() {
  const box = $("st-models-list");
  const sub = $("st-models-sub");
  const cols = $("st-mdir-cols");
  box.innerHTML = "";
  const validCnt = settingsModelsDraft.filter((m) => (m.id || "").trim()).length;
  sub.textContent = validCnt > 0
    ? `已配置 ${validCnt} 个自定义模型（显示名称优先展示于选择器）`
    : "正在使用适配器 / 接口默认模型";
  cols.classList.toggle("hidden", settingsModelsDraft.length === 0);

  let dragIdx = -1;
  settingsModelsDraft.forEach((item, idx) => {
    const row = el("div", "st-mrow");
    row.draggable = false;
    row.addEventListener("dragstart", (e) => {
      if (!row.draggable) { e.preventDefault(); return; }
      dragIdx = idx;
      row.classList.add("dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        try { e.dataTransfer.setData("text/plain", String(idx)); } catch (_) {}
      }
    });
    row.addEventListener("dragend", () => {
      row.draggable = false;
      dragIdx = -1;
      row.classList.remove("dragging");
      box.querySelectorAll(".drag-over").forEach((x) => x.classList.remove("drag-over"));
    });
    row.addEventListener("dragover", (e) => {
      if (dragIdx < 0) return;
      e.preventDefault();
      row.classList.add("drag-over");
    });
    row.addEventListener("dragleave", () => row.classList.remove("drag-over"));
    row.addEventListener("drop", (e) => {
      if (dragIdx < 0) return;
      e.preventDefault();
      row.classList.remove("drag-over");
      const fromIdx = dragIdx;
      dragIdx = -1;
      if (fromIdx === idx) return;
      const [moved] = settingsModelsDraft.splice(fromIdx, 1);
      settingsModelsDraft.splice(idx, 0, moved);
      renderSettingsModels();
    });

    const handle = el("span", "st-mhandle", "≡");
    handle.title = "拖动调整顺序";
    handle.addEventListener("pointerdown", () => {
      row.draggable = true;
      const reset = () => { row.draggable = false; };
      window.addEventListener("pointerup", reset, { once: true });
      window.addEventListener("pointercancel", reset, { once: true });
    });

    const idInp = document.createElement("input");
    idInp.type = "text";
    idInp.className = "st-mid";
    idInp.spellcheck = false;
    idInp.placeholder = "实际模型 ID，如 deepseek-flash";
    idInp.value = item.id || "";
    idInp.addEventListener("input", () => { item.id = idInp.value; });

    const nameInp = document.createElement("input");
    nameInp.type = "text";
    nameInp.className = "st-mname";
    nameInp.spellcheck = false;
    nameInp.placeholder = "显示名称，如 DeepSeek-V4.1-Flash";
    nameInp.value = item.display_name || "";
    nameInp.addEventListener("input", () => { item.display_name = nameInp.value; });

    const del = document.createElement("button");
    del.type = "button";
    del.className = "st-mdel";
    del.innerHTML = SVG_TRASH;
    del.title = "删除该模型";
    del.addEventListener("click", () => {
      settingsModelsDraft.splice(idx, 1);
      renderSettingsModels();
    });

    row.appendChild(handle);
    row.appendChild(idInp);
    row.appendChild(nameInp);
    row.appendChild(del);
    box.appendChild(row);
  });
}

function collectSettingsModels() {
  const out = [];
  const seen = new Set();
  settingsModelsDraft.forEach((m) => {
    const id = (m.id || "").trim();
    if (!id || seen.has(id)) return;
    seen.add(id);
    const display_name = (m.display_name || "").trim() || id;
    out.push({ id, display_name });
  });
  return out;
}

function formatProfileDisplayName(name) {
  return !name || name === "_env" ? "default" : name;
}

function matchBuiltinPresetKey(prof) {
  if (!prof) return null;
  const n = (prof.name || "").toLowerCase();
  if (n && n !== "custom" && SETTINGS_PRESETS[n]) return n;
  const url = (prof.base_url || "").toLowerCase();
  if (url) {
    for (const [k, p] of Object.entries(SETTINGS_PRESETS)) {
      if (k === "custom" || !p.base_url) continue;
      try {
        if (new URL(p.base_url).host === new URL(url).host) return k;
      } catch (_) {}
    }
  }
  return null;
}

function initBuiltinPresetSelect() {
  const sel = $("st-preset-select");
  if (!sel || sel.options.length > 0) return;
  Object.entries(SETTINGS_PRESETS).forEach(([k, p]) => {
    if (k === "custom") return;
    const opt = document.createElement("option");
    opt.value = k;
    opt.textContent = p.label || k;
    sel.appendChild(opt);
  });
}

function updateKeyEnvHint(configured, preview) {
  const envName = ($("st-key-env")?.value || "").trim() || "LLM_API_KEY";
  const inp = $("st-api-key");
  if (inp) inp.placeholder = configured ? "留空保持当前密钥不变" : `留空使用环境认证 (${envName})`;
  const hint = $("st-key-env-hint");
  if (!hint) return;
  if (settingsClearKeyPending) {
    hint.textContent = `待清除已保存的密钥（点击保存后生效）。`;
    hint.className = "st-env-hint warn";
  } else if (configured) {
    hint.textContent = `已检测到密钥 (${preview || "••••"})，可直接保存或留空保持不变。`;
    hint.className = "st-env-hint ok";
  } else {
    hint.textContent = `未检测到环境变量。请填写 API 密钥，或设置环境变量 ${envName}。`;
    hint.className = "st-env-hint warn";
  }
}

function setEditorProviderMode(mode, { applyPreset = false } = {}) {
  editorProviderMode = mode === "custom" ? "custom" : "builtin";
  settingsRelaySelected = editorProviderMode === "custom";
  document.querySelectorAll("#st-pmode-tabs .st-mode-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.pmode === editorProviderMode);
  });
  const desc = $("st-pmode-desc");
  if (desc) {
    desc.textContent = editorProviderMode === "custom"
      ? "接入任意 OpenAI 或 Anthropic 兼容的中转站、代理或本地推理服务，填写名称、Base URL 与 API 密钥即可。"
      : "从内置目录中选择 OpenAI、Anthropic、DeepSeek、Kimi、ZenMux 等提供商，填入其 API 密钥即可使用。";
  }
  $("st-builtin-row")?.classList.toggle("hidden", editorProviderMode === "custom");
  const adv = $("st-adv-details");
  if (adv && editorProviderMode === "custom") adv.open = true;

  if (applyPreset) {
    if (editorProviderMode === "builtin") {
      applyBuiltinPresetToForm($("st-preset-select")?.value || "openai");
    } else {
      const curName = ($("st-name")?.value || "").trim();
      if (!curName || SETTINGS_PRESETS[curName]) $("st-name").value = "custom";
      if (!$("st-key-env").value.trim() || Object.values(SETTINGS_PRESETS).some((p) => p.api_key_env === $("st-key-env").value.trim())) {
        $("st-key-env").value = "LLM_API_KEY";
      }
      updateKeyEnvHint(false, "");
    }
  }
}

function applyBuiltinPresetToForm(presetKey) {
  const p = SETTINGS_PRESETS[presetKey];
  if (!p) return;
  const existing = settingsState?.profiles?.[p.name];
  if (existing && editingProfileName === "") {
    populateSettingsForm(existing, { keepMode: true });
    return;
  }
  $("st-name").value = p.name;
  $("st-provider").value = p.provider;
  $("st-base-url").value = p.base_url;
  $("st-model").value = p.model;
  $("st-key-env").value = p.api_key_env;
  const isCfg = Boolean(existing && existing.api_key_configured);
  const stEl = $("st-key-status");
  if (stEl) {
    stEl.textContent = isCfg ? `已配置 (${existing.api_key_preview || "••••"})` : "未配置";
    stEl.className = "st-key-status mono " + (isCfg ? "ok" : "warn");
  }
  updateKeyEnvHint(isCfg, existing?.api_key_preview || "");
}

function populateSettingsForm(prof, { keepMode = false } = {}) {
  initBuiltinPresetSelect();
  settingsClearKeyPending = false;
  const p = prof || {};
  $("st-name").value = p.name && p.name !== "_env" ? p.name : "default";
  $("st-provider").value = p.provider === "anthropic" ? "anthropic" : "openai";
  $("st-base-url").value = p.base_url || "";
  $("st-model").value = p.model || "";
  $("st-key-env").value = p.api_key_env || ($("st-provider").value === "anthropic" ? "ANTHROPIC_API_KEY" : "LLM_API_KEY");
  if ($("st-cost-source")) $("st-cost-source").value = ["estimate", "provider"].includes(p.cost_source) ? p.cost_source : "auto";
  $("st-api-key").value = "";
  $("st-api-key").type = "password";
  $("st-key-eye").textContent = "显示";

  settingsModelsDraft = Array.isArray(p.models)
    ? p.models.map((m) => ({ id: m.id || "", display_name: m.display_name || m.id || "" }))
    : [];
  renderSettingsModels();

  const stEl = $("st-key-status");
  if (p.api_key_configured) {
    stEl.textContent = `已配置 (${p.api_key_preview || "••••"})`;
    stEl.className = "st-key-status mono ok";
  } else {
    stEl.textContent = "未配置";
    stEl.className = "st-key-status mono warn";
  }
  updateKeyEnvHint(Boolean(p.api_key_configured), p.api_key_preview || "");

  if (!keepMode) {
    const matched = matchBuiltinPresetKey(p);
    if (matched) {
      $("st-preset-select").value = matched;
      setEditorProviderMode("builtin");
      const adv = $("st-adv-details");
      if (adv) adv.open = settingsModelsDraft.length > 0;
    } else {
      setEditorProviderMode("custom");
    }
  }

  const canDel = Boolean(editingProfileName && editingProfileName !== "_env" && settingsState?.profiles?.[editingProfileName]);
  $("st-prof-del")?.classList.toggle("hidden", !canDel);
  setSettingsFeedback("");
}

function openProviderEditor(profileName) {
  initBuiltinPresetSelect();
  const profiles = (settingsState && settingsState.profiles) || {};
  if (profileName && profiles[profileName]) {
    editingProfileName = profileName;
    populateSettingsForm(profiles[profileName]);
  } else {
    editingProfileName = "";
    const firstUnused = Object.keys(SETTINGS_PRESETS).find((k) => k !== "custom" && !profiles[k]?.api_key_configured) || "openai";
    $("st-preset-select").value = firstUnused;
    populateSettingsForm({ ...SETTINGS_PRESETS[firstUnused], api_key_configured: false, models: [] });
    setEditorProviderMode("builtin");
    const adv = $("st-adv-details");
    if (adv) adv.open = false;
  }
  const editor = $("st-prov-editor");
  editor?.classList.remove("hidden");
  $("st-prov-add")?.classList.toggle("hidden", editingProfileName === "");
  renderSettingsProfiles();
  if (editor) editor.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "nearest" });
}

function closeProviderEditor() {
  editingProfileName = null;
  const editor = $("st-prov-editor");
  const addBtn = $("st-prov-add");
  if (editor && addBtn && addBtn.parentNode) {
    addBtn.parentNode.insertBefore(editor, addBtn);
  }
  editor?.classList.add("hidden");
  addBtn?.classList.remove("hidden");
  setSettingsFeedback("");
  renderSettingsProfiles();
}

async function activateProviderProfile(name) {
  const p = settingsState?.profiles?.[name];
  if (!p) return;
  try {
    const r = await (await workspaceFetch("/api/settings/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        profile: name === "_env" ? "default" : name,
        provider: p.provider || "openai",
        base_url: p.base_url || "",
        model: p.model || "",
        api_key_env: p.api_key_env || "LLM_API_KEY",
        models: Array.isArray(p.models) ? p.models : [],
        cost_source: p.cost_source || "auto",
      }),
    })).json();
    if (r && r.ok) {
      settingsState = r;
      renderSettingsProfiles();
      $("settings-dot")?.classList.toggle("hidden", !!r.api_key_configured);
      $("st-nav-key-dot")?.classList.toggle("hidden", !!r.api_key_configured);
      pushNotice(`已切换配置方案 "${formatProfileDisplayName(r.active_profile)}"`, "info");
    }
  } catch (_) {}
}

function renderSettingsProfiles() {
  const listEl = $("st-prov-list");
  if (!listEl) return;
  const editor = $("st-prov-editor");
  const addBtn = $("st-prov-add");
  // Detach editor safely before clearing listEl so we never destroy its DOM/listeners
  if (editor && editor.parentNode === listEl && addBtn && addBtn.parentNode) {
    addBtn.parentNode.insertBefore(editor, addBtn);
  }
  listEl.innerHTML = "";
  const profiles = (settingsState && settingsState.profiles) || {};
  const active = settingsState?.active_profile || "";
  // Only show configured providers (with API key) — hide unconfigured template entries
  const names = Object.keys(profiles).filter((n) => {
    const p = profiles[n];
    return Boolean(p && p.api_key_configured) || n === editingProfileName;
  });

  if (!names.length) {
    listEl.appendChild(el("div", "st-hint", "暂未配置模型提供商，点击下方「+ 添加模型提供商」开始配置。"));
    return;
  }

  // Put active profile first for clarity
  names.sort((a, b) => (a === active ? -1 : b === active ? 1 : a.localeCompare(b)));

  names.forEach((n) => {
    const p = profiles[n];
    const isActive = n === active;
    const card = el("div", "st-prov-card" + (isActive ? " active" : ""));

    const left = el("div", "st-prov-left");
    left.appendChild(el("span", "st-prov-name", formatProfileDisplayName(n)));
    left.appendChild(el("span", "st-prov-dot" + (p.api_key_configured ? " ok" : "")));
    if (isActive && p.api_key_configured) {
      left.appendChild(el("span", "st-prov-state", "当前使用"));
    }

    const acts = el("div", "st-prov-acts");
    if (!isActive) {
      const useBtn = el("button", "btn ghost sm", "使用");
      useBtn.type = "button";
      useBtn.addEventListener("click", () => activateProviderProfile(n));
      acts.appendChild(useBtn);
    }
    const editBtn = el("button", "btn ghost sm", editingProfileName === n ? "收起" : "编辑");
    editBtn.type = "button";
    editBtn.addEventListener("click", () => {
      if (editingProfileName === n) closeProviderEditor();
      else openProviderEditor(n);
    });
    acts.appendChild(editBtn);

    card.appendChild(left);
    card.appendChild(acts);
    listEl.appendChild(card);

    // Mount the inline editor directly underneath the card being edited
    if (editingProfileName === n && editor) {
      listEl.appendChild(editor);
    }
  });
}

async function openSettingsModal(initialTab = null, pluginName = null) {
  $("settings-modal").classList.remove("hidden");
  if (typeof initialTab === "string" && initialTab) {
    switchSettingsTab(initialTab, pluginName);
  }
  setSettingsFeedback("");
  setGeneralFeedback("");
  setPluginFeedback("");
  if (typeof loadWorkspaceProfileSettings === "function") loadWorkspaceProfileSettings();
  const api = desktopApi();
  const note = $("st-security-note");
  if (api && typeof api.getVaultInfo === "function") {
    try {
      settingsVaultInfo = await api.getVaultInfo();
    } catch (_) {
      settingsVaultInfo = null;
    }
  } else {
    settingsVaultInfo = null;
  }
  if (note) {
    if (settingsVaultInfo && settingsVaultInfo.available) {
      note.textContent = "API Key 通过系统 DPAPI 加密存入本机凭据库，绝不以明文写入磁盘；非敏感配置保存至 ~/.codelet/settings.json。";
    } else {
      note.textContent = "当前为浏览器模式：新输入的 API Key 仅保存在当前后端进程内存中（不写明文文件），非敏感配置保存至 ~/.codelet/settings.json。";
    }
  }

  // Desktop closeBehavior, openAtLogin, autoUpdate & version sync
  let desktopClosePref = null;
  let desktopOpenAtLogin = null;
  let desktopAutoUpdate = null;
  if ($("st-gen-autologin-row")) $("st-gen-autologin-row").classList.toggle("hidden", !api);
  if ($("st-about-autoupdate-sec")) $("st-about-autoupdate-sec").classList.toggle("hidden", !api);
  if (api) {
    if (typeof api.getDesktopPrefs === "function") {
      try {
        const prefs = await api.getDesktopPrefs();
        if (prefs && prefs.closeBehavior) desktopClosePref = prefs.closeBehavior;
        if (prefs && typeof prefs.openAtLogin === "boolean") desktopOpenAtLogin = prefs.openAtLogin;
        if (prefs && typeof prefs.autoUpdate === "boolean") desktopAutoUpdate = prefs.autoUpdate;
      } catch (_) {}
    }
    if (typeof api.getVersion === "function") {
      try { cachedDesktopVersion = await api.getVersion(); } catch (_) {}
    }
  }

  const data = await safe("/api/settings");
  if (data) {
    settingsState = data;
    if (Array.isArray(data.plugins)) livePluginsCache = data.plugins;
    closeProviderEditor();
    populateGeneralSettings(data.general);
    populateAutonomySettings(data.autonomy);
    populateJevCard(data);
    populateAboutSection();
    if (desktopClosePref && $("st-gen-close")) {
      $("st-gen-close").value = desktopClosePref;
    }
    if (desktopOpenAtLogin !== null && $("st-gen-open-at-login")) {
      $("st-gen-open-at-login").checked = desktopOpenAtLogin;
    }
    if (desktopAutoUpdate !== null && $("st-about-auto-update")) {
      $("st-about-auto-update").checked = desktopAutoUpdate;
    }
    $("settings-dot")?.classList.toggle("hidden", !!data.api_key_configured);
    $("st-nav-key-dot")?.classList.toggle("hidden", !!data.api_key_configured);
    if (!data.api_key_configured) {
      openProviderEditor(data.active_profile || null);
    }
    const chosenTab = (typeof initialTab === "string" && initialTab)
      ? initialTab
      : (!data.api_key_configured ? "models" : (activeSettingsTab || "general"));
    switchSettingsTab(chosenTab, pluginName);
  } else {
    populateAboutSection();
    if (desktopClosePref && $("st-gen-close")) $("st-gen-close").value = desktopClosePref;
    switchSettingsTab(typeof initialTab === "string" ? initialTab : (activeSettingsTab || "general"), pluginName);
  }
}

$("open-settings")?.addEventListener("click", () => openSettingsModal());
$("open-extensions")?.addEventListener("click", () => openSettingsModal("plugins"));
$("open-automations")?.addEventListener("click", () => setMainView("automations"));
$("st-close-x")?.addEventListener("click", () => { requestCloseSettingsModal(); });
$("st-cancel")?.addEventListener("click", closeProviderEditor);
$("settings-modal").addEventListener("click", (e) => { if (e.target === $("settings-modal")) requestCloseSettingsModal(); });

// ---------- Fast Decision Model (System-1 / Jev) Card ----------
function setJevFeedback(msg, cls = "") {
  const box = $("st-jev-feedback");
  if (!box) return;
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
    box.className = "st-feedback hidden";
    return;
  }
  box.className = `st-feedback ${cls}`.trim();
  box.textContent = msg;
  box.classList.remove("hidden");
}

function syncJevSourceUI() {
  const src = $("st-jev-source")?.value || "profile";
  $("st-jev-profile-wrap")?.classList.toggle("hidden", src !== "profile");
  $("st-jev-custom-wrap")?.classList.toggle("hidden", src !== "custom");
}

function populateJevCard(data) {
  const dm = (data && data.decision_model) || {};
  const profiles = (data && data.profiles) || {};
  const enabled = Boolean(dm.enabled);
  const configured = Boolean(dm.api_key_configured);

  const card = $("st-jev-card");
  if (card) card.classList.toggle("active", enabled && configured);
  const dot = $("st-jev-dot");
  if (dot) dot.className = "st-prov-dot" + (enabled && configured ? " ok" : "");
  const state = $("st-jev-state");
  if (state) {
    if (enabled && configured) {
      state.textContent = `已启用 · ${dm.model || "typesafe/jev-1.14"}`;
    } else if (enabled) {
      state.textContent = "已启用（未配置密钥）";
    } else {
      state.textContent = "未启用";
    }
  }

  if ($("st-jev-enabled")) $("st-jev-enabled").checked = enabled;
  if ($("st-jev-source")) $("st-jev-source").value = dm.source === "custom" ? "custom" : "profile";

  const profSel = $("st-jev-profile");
  if (profSel) {
    profSel.innerHTML = "";
    const names = Object.keys(profiles).filter((n) => profiles[n] && profiles[n].api_key_configured);
    if (!names.length && data?.active_profile) names.push(data.active_profile);
    if (!names.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "（暂无已配置提供商）";
      profSel.appendChild(opt);
    } else {
      names.forEach((n) => {
        const opt = document.createElement("option");
        opt.value = n;
        opt.textContent = formatProfileDisplayName(n);
        profSel.appendChild(opt);
      });
    }
    const want = dm.profile_name || data?.active_profile || names[0] || "";
    if (want) profSel.value = want;
  }

  if ($("st-jev-base-url")) $("st-jev-base-url").value = dm.base_url || "";
  if ($("st-jev-api-key")) $("st-jev-api-key").value = "";
  if ($("st-jev-key-status")) {
    $("st-jev-key-status").textContent = dm.api_key_preview ? `当前：${dm.api_key_preview}` : "";
  }
  if ($("st-jev-model")) $("st-jev-model").value = dm.model || "typesafe/jev-1.14";
  if ($("st-jev-protocol")) $("st-jev-protocol").value = dm.protocol || "auto";
  if ($("st-jev-threshold")) $("st-jev-threshold").value = String(dm.confidence_threshold ?? 0.8);
  if ($("st-jev-timeout")) $("st-jev-timeout").value = String(dm.timeout_s ?? 6.0);

  const feats = dm.features || {};
  if ($("st-jev-f-router")) $("st-jev-f-router").checked = feats.intent_router !== false;
  if ($("st-jev-f-effort")) $("st-jev-f-effort").checked = feats.dynamic_effort !== false;
  if ($("st-jev-f-bash")) $("st-jev-f-bash").checked = feats.safe_readonly_bash !== false;

  syncJevSourceUI();
  setJevFeedback("");
}

function collectJevForm() {
  const dmPrev = settingsState?.decision_model || {};
  return {
    enabled: Boolean($("st-jev-enabled")?.checked),
    source: $("st-jev-source")?.value || "profile",
    profile_name: $("st-jev-profile")?.value || "",
    base_url: ($("st-jev-base-url")?.value || "").trim(),
    api_key: ($("st-jev-api-key")?.value || "").trim(),
    model: ($("st-jev-model")?.value || "typesafe/jev-1.14").trim(),
    protocol: $("st-jev-protocol") ? ($("st-jev-protocol").value || "auto") : (dmPrev.protocol || "auto"),
    confidence_threshold: $("st-jev-threshold") ? Number($("st-jev-threshold").value || 0.8) : (dmPrev.confidence_threshold ?? 0.8),
    timeout_s: $("st-jev-timeout") ? Number($("st-jev-timeout").value || 6.0) : (dmPrev.timeout_s ?? 6.0),
    features: {
      intent_router: Boolean($("st-jev-f-router")?.checked),
      dynamic_effort: Boolean($("st-jev-f-effort")?.checked),
      safe_readonly_bash: Boolean($("st-jev-f-bash")?.checked),
    },
  };
}

$("st-route-save")?.addEventListener("click", async () => {
  const btn = $("st-route-save");
  const fb = $("st-route-feedback");
  if (btn) btn.disabled = true;
  if (fb) fb.textContent = currentLang === "en" ? "Saving…" : "正在保存…";
  try {
    const payload = {
      aux_model: ($("st-gen-aux-model")?.value || "").trim(),
      turn_cost_limit_usd: Number($("st-gen-cost-limit")?.value ?? 0),
      subagent_model: ($("st-gen-sub-model")?.value || "").trim(),
      subagent_reasoning_effort: $("st-gen-sub-effort")?.value || "low",
      compact_model: ($("st-gen-compact-model")?.value || "").trim(),
    };
    const r = await (await workspaceFetch("/api/settings/general", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })).json();
    if (!r || !r.ok) {
      if (fb) fb.textContent = "✕ " + ((r && r.error) || "保存失败");
      return;
    }
    settingsState = r;
    if (fb) fb.textContent = currentLang === "en" ? "✓ Model routing saved" : "✓ 已保存并生效";
  } catch (err) {
    if (fb) fb.textContent = "✕ " + String(err.message || err);
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("st-jev-toggle-btn")?.addEventListener("click", () => {
  const ed = $("st-jev-editor");
  if (!ed) return;
  const open = ed.classList.toggle("hidden");
  $("st-jev-toggle-btn").textContent = open ? "配置" : "收起";
});
$("st-jev-cancel")?.addEventListener("click", () => {
  $("st-jev-editor")?.classList.add("hidden");
  if ($("st-jev-toggle-btn")) $("st-jev-toggle-btn").textContent = "配置";
});
$("st-jev-source")?.addEventListener("change", syncJevSourceUI);

$("st-jev-test")?.addEventListener("click", async () => {
  const btn = $("st-jev-test");
  if (btn) btn.disabled = true;
  setJevFeedback("正在测试快速决策模型连接…");
  try {
    const res = await workspaceFetch("/api/settings/decision-model/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectJevForm()),
    });
    const out = await res.json();
    if (out && out.ok) {
      const endpoint = out.url ? ` · ${out.url}` : "";
      setJevFeedback(`连接成功 · 协议 ${out.protocol}${endpoint} · 延迟 ${fmtMs(out.latency_ms)}（判定：${out.value}，置信度 ${Math.round((out.confidence || 0) * 100)}%）`, "ok");
    } else {
      setJevFeedback((out && out.error) || "连接失败，请检查配置。", "err");
    }
  } catch (e) {
    setJevFeedback(`测试失败：${e}`, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("st-jev-save")?.addEventListener("click", async () => {
  const btn = $("st-jev-save");
  if (btn) btn.disabled = true;
  setJevFeedback("正在保存…");
  try {
    const res = await workspaceFetch("/api/settings/decision-model", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectJevForm()),
    });
    const out = await res.json();
    if (out && out.ok) {
      settingsState = out;
      populateJevCard(out);
      setJevFeedback("已保存并生效。", "ok");
    } else {
      setJevFeedback((out && out.error) || "保存失败。", "err");
    }
  } catch (e) {
    setJevFeedback(`保存失败：${e}`, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
});

document.querySelectorAll(".st-nav-item[data-st-tab]").forEach((btn) => {
  btn.addEventListener("click", () => switchSettingsTab(btn.dataset.stTab, null));
});

$("st-gen-theme")?.addEventListener("change", () => {
  const val = $("st-gen-theme").value;
  try {
    if (val === "light" || val === "dark") localStorage.setItem("codelet_theme", val);
    else localStorage.removeItem("codelet_theme");
  } catch (_) {}
  applyTheme(val === "system" ? null : val);
});

async function selectColorPalette(raw) {
  const val = VALID_PALETTES.has(raw) ? raw : "warm";
  try { localStorage.setItem("codelet_palette", val); } catch (_) {}
  applyPalette(val);
  try {
    const r = await (await workspaceFetch("/api/settings/general", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ color_palette: val }),
    })).json();
    if (r && r.ok) {
      settingsState = r;
      setGeneralFeedback("✓ 配色方案已切换并保存", "ok");
    }
  } catch (_) {}
}
$("st-gen-palette")?.addEventListener("change", () => selectColorPalette($("st-gen-palette").value));
document.querySelectorAll("#st-gen-palette-cards .st-pal-card").forEach((btn) => {
  btn.addEventListener("click", () => selectColorPalette(btn.dataset.palette));
});
document.querySelectorAll("#st-gen-fontsize-seg .st-seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const key = btn.dataset.fontsize || "standard";
    try { localStorage.setItem("codelet_font_size", key); } catch (_) {}
    applyFontSize(key);
  });
});
// Mark General settings dirty when manual-save fields change.
[
  "st-gen-startup-view", "st-gen-open-at-login", "st-gen-windows-wake",
  "st-gen-followup-mode", "st-gen-pred-mode", "st-gen-pred-inline",
  "st-gen-max-turns", "st-gen-auto-continue", "st-gen-auto-refresh"
].forEach((id) => {
  const node = $(id);
  if (!node) return;
  node.addEventListener("input", () => setGeneralDirty(true));
  node.addEventListener("change", () => setGeneralDirty(true));
});

$("st-gen-lang")?.addEventListener("change", async () => {
  const val = $("st-gen-lang").value === "en" ? "en" : "zh";
  try { localStorage.setItem("codelet_lang", val); } catch (_) {}
  applyLanguage(val);
  try {
    const r = await (await workspaceFetch("/api/settings/general", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ language: val }),
    })).json();
    if (r && r.ok) {
      settingsState = r;
      setGeneralFeedback(val === "en" ? "✓ Language switched to English" : "✓ 已切换为简体中文", "ok");
    }
  } catch (_) {}
});

$("st-gen-queue-seg")?.addEventListener("click", async (e) => {
  const btn = e.target.closest(".st-seg-btn[data-queue-mode]");
  if (!btn) return;
  const val = btn.dataset.queueMode === "immediate" ? "immediate" : "queue";
  applyQueueBehaviorUI(val);
  try {
    const r = await (await workspaceFetch("/api/settings/general", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ queued_message_behavior: val }),
    })).json();
    if (r && r.ok) {
      settingsState = r;
      setGeneralFeedback(
        currentLang === "en" ? "✓ Queued message behavior updated" : "✓ 已更新运行中发送消息行为",
        "ok"
      );
    }
  } catch (_) {}
});
applyQueueBehaviorUI(queuedMessageBehavior);

$("st-gen-close")?.addEventListener("change", async () => {
  const val = $("st-gen-close").value;
  try {
    const api = desktopApi();
    if (api && typeof api.setDesktopPrefs === "function") {
      await api.setDesktopPrefs({ closeBehavior: val });
    }
    const r = await (await workspaceFetch("/api/settings/general", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ close_behavior: val }),
    })).json();
    if (r && r.ok) {
      settingsState = r;
      setGeneralFeedback(
        currentLang === "en" ? "✓ Window close behavior updated" : "✓ 已更新关闭主窗口行为（已写入通用设置）",
        "ok"
      );
    } else {
      setGeneralFeedback("✕ " + ((r && r.error) || "保存失败"), "err");
    }
  } catch (err) {
    setGeneralFeedback((currentLang === "en" ? "Update failed: " : "更新失败: ") + err.message, "err");
  }
});

function openExternalUrl(url) {
  const api = desktopApi();
  if (api && typeof api.openExternal === "function") api.openExternal(url);
  else window.open(url, "_blank", "noopener");
}

$("st-about-auto-update")?.addEventListener("change", async () => {
  const on = Boolean($("st-about-auto-update").checked);
  const api = desktopApi();
  if (!api || typeof api.setDesktopPrefs !== "function") return;
  try {
    await api.setDesktopPrefs({ autoUpdate: on });
    setAboutFeedback(
      on
        ? (currentLang === "en" ? "✓ Background auto-updates enabled" : "✓ 已开启后台自动更新（就绪后将在右上角提示重启更新）")
        : (currentLang === "en" ? "Background auto-updates paused (manual check still works)" : "已关闭后台自动更新（仍可随时手动检查更新）"),
      on ? "ok" : ""
    );
  } catch (err) {
    setAboutFeedback((currentLang === "en" ? "Update failed: " : "保存失败: ") + err.message, "err");
  }
});

$("st-about-check-update")?.addEventListener("click", async () => {
  const api = desktopApi();
  if (api && typeof api.checkForUpdates === "function") {
    setAboutFeedback(currentLang === "en" ? "Checking GitHub Releases for updates…" : "正在向 GitHub Releases 检查更新…");
    try {
      await api.checkForUpdates();
    } catch (err) {
      setAboutFeedback((currentLang === "en" ? "Update check failed: " : "检查更新失败: ") + err.message, "err");
    }
    return;
  }
  setAboutFeedback(
    currentLang === "en"
      ? "Browser mode cannot self-update — opening GitHub Releases page."
      : "浏览器模式不支持自动安装更新，正在打开 GitHub Releases 页面查看最新版本。"
  );
  openExternalUrl("https://github.com/muamuauh/codelet/releases");
});
$("st-about-releases")?.addEventListener("click", () => openExternalUrl("https://github.com/muamuauh/codelet/releases"));
$("st-about-repo")?.addEventListener("click", () => openExternalUrl("https://github.com/muamuauh/codelet"));

$("st-gen-save")?.addEventListener("click", async () => {
  const btn = $("st-gen-save");
  btn.disabled = true;
  setGeneralFeedback(currentLang === "en" ? "Saving general settings…" : "正在保存通用设置…");
  try {
    const closeVal = $("st-gen-close") ? $("st-gen-close").value : "ask";
    const langVal = $("st-gen-lang") ? ($("st-gen-lang").value === "en" ? "en" : "zh") : currentLang;
    const startupViewVal = $("st-gen-startup-view") && $("st-gen-startup-view").value === "home" ? "home" : "last_session";
    const openAtLoginVal = Boolean($("st-gen-open-at-login")?.checked);
    const windowsWakeVal = Boolean($("st-gen-windows-wake")?.checked);
    const api = desktopApi();
    if (api && typeof api.setDesktopPrefs === "function") {
      await api.setDesktopPrefs({ closeBehavior: closeVal, openAtLogin: openAtLoginVal });
    }
    const followupMode = $("st-gen-followup-mode")?.value || (inputPredictionCfg.enabled ? "ghost" : "off");
    const payload = {
      language: langVal,
      color_palette: ($("st-gen-palette") && VALID_PALETTES.has($("st-gen-palette").value)) ? $("st-gen-palette").value : "warm",
      startup_view: startupViewVal,
      close_behavior: closeVal,
      windows_wake: windowsWakeVal,
      queued_message_behavior: queuedMessageBehavior,
      max_turns: Number($("st-gen-max-turns")?.value ?? 60),
      models_auto_refresh: Boolean($("st-gen-auto-refresh") ? $("st-gen-auto-refresh").checked : true),
      auto_continue: Boolean($("st-gen-auto-continue")?.checked),
      proactive_suggestions_enabled: followupMode === "chips",
      input_prediction: {
        enabled: followupMode === "ghost",
        mode: $("st-gen-pred-mode")?.value || inputPredictionCfg.mode,
        inline_ai_enabled: $("st-gen-pred-inline") ? Boolean($("st-gen-pred-inline").checked) : inputPredictionCfg.inline_ai_enabled,
      },
    };
    if (selectedCompactPreset && _COMPACT_PRESETS[selectedCompactPreset]) {
      const cp = _COMPACT_PRESETS[selectedCompactPreset];
      payload.compact_threshold_ratio = cp.ratio;
      payload.compact_keep_recent = cp.keep_recent;
      payload.compact_keep_recent_tokens = cp.keep_tok;
      payload.compact_clear_max_tokens = cp.clear_max;
      payload.max_context_messages = cp.max_msgs;
    }
    const r = await (await workspaceFetch("/api/settings/general", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })).json();
    if (!r.ok) {
      setGeneralFeedback("✕ " + (r.error || (currentLang === "en" ? "Save failed" : "保存失败")), "err");
      return;
    }
    settingsState = r;
    populateGeneralSettings(r.general);
    if (r.autonomy) populateAutonomySettings(r.autonomy);
    setGeneralFeedback(currentLang === "en" ? "✓ General settings saved and applied" : "✓ 通用设置已保存并立即生效", "ok");
  } catch (err) {
    setGeneralFeedback((currentLang === "en" ? "✕ Request failed: " : "✕ 保存请求失败: ") + err.message, "err");
  } finally {
    btn.disabled = false;
  }
});

// Unified save for Security & Network tab (Sandbox + Web Search + Workspace Profile)
$("st-sec-save")?.addEventListener("click", async () => {
  const btn = $("st-sec-save");
  if (btn) btn.disabled = true;
  setBoxFeedback("st-sec-feedback", currentLang === "en" ? "Saving security & network settings…" : "正在保存安全与联网设置…");
  const errors = [];
  try {
    let latestState = settingsState;
    if ($("st-sbx-backend")) {
      const sbxRes = await (await workspaceFetch("/api/settings/sandbox", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(_readSandboxFormPayload()),
      })).json();
      if (sbxRes && sbxRes.ok) {
        latestState = sbxRes;
        if (sbxRes.sandbox) populateSandboxSection(sbxRes.sandbox);
      } else {
        errors.push("沙盒: " + ((sbxRes && sbxRes.error) || "保存失败"));
      }
    }
    if ($("st-ws-provider")) {
      const wsSaved = await _saveWebSearchSettings({ silent: true });
      if (wsSaved) latestState = wsSaved;
      else errors.push("联网搜索保存失败");
    }
    if ($("st-wsp-python")) {
      const wspRes = await (await workspaceFetch("/api/workspace/profile", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(_readWorkspaceProfilePayload()),
      })).json();
      if (!wspRes || !wspRes.ok) {
        errors.push("工作区覆盖: " + ((wspRes && wspRes.error) || "保存失败"));
      }
    }
    if (latestState) settingsState = latestState;
    if (errors.length) {
      setBoxFeedback("st-sec-feedback", "✕ " + errors.join("；"), "err");
    } else {
      setBoxFeedback("st-sec-feedback", currentLang === "en" ? "✓ Security & network settings saved" : "✓ 安全、联网与工作区设置已保存并立即生效", "ok");
    }
  } catch (err) {
    setBoxFeedback("st-sec-feedback", "✕ 保存失败: " + String(err.message || err), "err");
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("st-pl-back")?.addEventListener("click", () => switchSettingsTab("plugins", null));

$("st-pl-denable")?.addEventListener("change", () => {
  if (!activeSettingsPlugin) return;
  const on = $("st-pl-denable").checked;
  send({ type: "set_plugin_enabled", name: activeSettingsPlugin, enabled: on });
});

async function submitPluginConfig(name, config, okMessage, secrets = null) {
  const saveBtn = $("st-pl-save");
  const resetBtn = $("st-pl-reset");
  if (saveBtn) saveBtn.disabled = true;
  if (resetBtn) resetBtn.disabled = true;
  setPluginFeedback("正在保存插件配置…");
  try {
    const r = await (await workspaceFetch("/api/settings/plugin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(secrets && Object.keys(secrets).length ? { name, config, secrets } : { name, config }),
    })).json();
    if (!r.ok) {
      setPluginFeedback("✕ " + (r.error || "保存失败"), "err");
      return;
    }
    settingsState = r;
    if (Array.isArray(r.plugins)) livePluginsCache = r.plugins;
    renderSettingsPluginsNav();
    openPluginSettingsDetail(name);
    setPluginFeedback(
      okMessage || (r.reloaded ? "✓ 插件设置已保存并热生效" : "✓ 插件设置已保存（启用该插件后生效）"),
      "ok"
    );
  } catch (err) {
    setPluginFeedback("✕ 保存失败: " + err.message, "err");
  } finally {
    if (saveBtn) saveBtn.disabled = false;
    if (resetBtn) resetBtn.disabled = false;
  }
}

$("st-pl-save")?.addEventListener("click", async () => {
  if (!activeSettingsPlugin) return;
  const plugin = getSettingsPlugins().find((x) => x.name === activeSettingsPlugin);
  if (!plugin) return;
  const collected = collectPluginSettingsForm(plugin);
  if (collected.error) {
    setPluginFeedback("✕ " + collected.error, "err");
    return;
  }
  await submitPluginConfig(plugin.name, collected.config, undefined, collected.secrets);
});

$("st-pl-reset")?.addEventListener("click", async () => {
  if (!activeSettingsPlugin) return;
  const ok = await askConfirm({
    title: `恢复 "${activeSettingsPlugin}" 默认配置？`,
    message: "将清除此插件在 ~/.codelet/settings.json 中的自定义参数并恢复为默认值。",
    okText: "恢复默认",
  });
  if (!ok) return;
  await submitPluginConfig(activeSettingsPlugin, {}, "✓ 已恢复默认配置");
});

$("st-prov-add")?.addEventListener("click", () => openProviderEditor(null));

document.querySelectorAll("#st-pmode-tabs .st-mode-tab").forEach((btn) => {
  btn.addEventListener("click", () => setEditorProviderMode(btn.dataset.pmode, { applyPreset: true }));
});

$("st-preset-select")?.addEventListener("change", () => {
  applyBuiltinPresetToForm($("st-preset-select").value);
});

$("st-key-env")?.addEventListener("input", () => {
  const cur = editingProfileName ? settingsState?.profiles?.[editingProfileName] : null;
  updateKeyEnvHint(Boolean(cur && cur.api_key_configured && cur.api_key_env === $("st-key-env").value.trim()), cur?.api_key_preview || "");
});

$("st-prof-del")?.addEventListener("click", async () => {
  const target = editingProfileName;
  if (!target || target === "_env") {
    setSettingsFeedback("当前默认环境变量方案不可删除。", "err");
    return;
  }
  const ok = await askConfirm({ title: "删除模型提供商？", message: `确定删除配置 "${formatProfileDisplayName(target)}" 吗？（不会自动删除其他方案共享的密钥）`, okText: "删除", danger: true });
  if (!ok) return;
  try {
    const r = await (await workspaceFetch("/api/settings/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ delete_profile: target }),
    })).json();
    if (r.ok) {
      settingsState = r;
      closeProviderEditor();
      pushNotice(`已删除模型配置 "${formatProfileDisplayName(target)}"`, "info");
    } else {
      setSettingsFeedback(r.error || "删除失败", "err");
    }
  } catch (err) {
    setSettingsFeedback("请求失败: " + err.message, "err");
  }
});

$("st-add-model").addEventListener("click", () => {
  settingsModelsDraft.push({ id: "", display_name: "" });
  renderSettingsModels();
  const inputs = $("st-models-list").querySelectorAll(".st-mid");
  if (inputs.length) inputs[inputs.length - 1].focus();
});

$("st-fetch-models").addEventListener("click", async () => {
  const btn = $("st-fetch-models");
  btn.disabled = true;
  setSettingsFeedback("正在从接口拉取模型列表…");
  try {
    const r = await (await workspaceFetch("/api/settings/discover-models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: $("st-provider").value,
        base_url: $("st-base-url").value.trim(),
        model: $("st-model").value.trim(),
        api_key_env: $("st-key-env").value.trim(),
        api_key: $("st-api-key").value.trim(),
        use_llm: false,
      }),
    })).json();
    if (r.ok && Array.isArray(r.models)) {
      const existingMap = new Map(collectSettingsModels().map((m) => [m.id, m.display_name]));
      r.models.forEach((m) => { if (!existingMap.has(m.id)) existingMap.set(m.id, m.display_name || m.id); });
      settingsModelsDraft = [...existingMap.entries()].map(([id, display_name]) => ({ id, display_name }));
      renderSettingsModels();
      setSettingsFeedback("✓ " + (r.message || `已拉取 ${r.models.length} 个模型`) + "，可编辑显示名称后保存。", "ok");
    } else {
      setSettingsFeedback("✕ " + (r.error || "接口未返回模型列表"), "err");
    }
  } catch (err) {
    setSettingsFeedback("✕ 拉取失败: " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
});

function setDiscoverStatus(msg, kind = "") {
  const box = $("disc-status");
  if (!msg) { box.className = "st-feedback hidden"; box.textContent = ""; return; }
  box.className = "st-feedback" + (kind ? " " + kind : "");
  box.textContent = msg;
}

function openDiscoverModal(ctx) {
  discoverContext = ctx;
  let hostLabel = ctx.base_url || "当前中转站";
  try { hostLabel = new URL(ctx.base_url).host || hostLabel; } catch (_) {}
  $("disc-desc").textContent =
    `检测到你配置了中转站（${hostLabel}）与默认模型 "${ctx.model}"。是否使用该模型自动阅读中转站文档并结合 /models 接口，提取所有可用模型填充到模型目录？`;
  $("disc-docs-url").value = "";
  setDiscoverStatus("");
  $("disc-run").disabled = false;
  $("discover-modal").classList.remove("hidden");
}

$("st-discover-models").addEventListener("click", () => {
  const model = $("st-model").value.trim();
  const base_url = $("st-base-url").value.trim();
  if (!model) {
    setSettingsFeedback("请先填写「默认模型」，再使用该模型自动阅读文档。", "err");
    $("st-model").focus();
    return;
  }
  openDiscoverModal({
    profile: $("st-name").value.trim() || "default",
    provider: $("st-provider").value,
    base_url,
    model,
    api_key_env: $("st-key-env").value.trim(),
    api_key: $("st-api-key").value.trim(),
    autoSave: false,
  });
});

$("disc-skip").addEventListener("click", () => $("discover-modal").classList.add("hidden"));
$("discover-modal").addEventListener("click", (e) => { if (e.target === $("discover-modal")) $("discover-modal").classList.add("hidden"); });

$("disc-run").addEventListener("click", async () => {
  if (!discoverContext) return;
  const btn = $("disc-run");
  btn.disabled = true;
  setDiscoverStatus(`正在探测文档并调用 ${discoverContext.model} 提取可用模型（可能需要数秒）…`);
  try {
    const r = await (await workspaceFetch("/api/settings/discover-models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: discoverContext.provider,
        base_url: discoverContext.base_url,
        model: discoverContext.model,
        api_key_env: discoverContext.api_key_env,
        api_key: discoverContext.api_key || undefined,
        docs_url: $("disc-docs-url").value.trim(),
        use_llm: true,
      }),
    })).json();
    if (!r.ok || !Array.isArray(r.models) || !r.models.length) {
      setDiscoverStatus("✕ " + (r.error || "未发现可用模型"), "err");
      btn.disabled = false;
      return;
    }

    // Merge discovered models into Settings modal draft
    const merged = new Map(collectSettingsModels().map((m) => [m.id, m.display_name]));
    r.models.forEach((m) => {
      if (!merged.has(m.id)) merged.set(m.id, m.display_name || m.id);
    });
    const nextModels = [...merged.entries()].map(([id, display_name]) => ({ id, display_name }));
    settingsModelsDraft = nextModels;
    renderSettingsModels();

    // If triggered right after saving a relay, immediately persist the discovered directory too
    if (discoverContext.autoSave) {
      const saveRes = await (await workspaceFetch("/api/settings/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          profile: discoverContext.profile,
          provider: discoverContext.provider,
          base_url: discoverContext.base_url,
          model: discoverContext.model,
          api_key_env: discoverContext.api_key_env,
          models: nextModels,
        }),
      })).json();
      if (saveRes && saveRes.ok) {
        settingsState = saveRes;
        renderSettingsProfiles(saveRes.active_profile);
      }
    }

    $("discover-modal").classList.add("hidden");
    $("settings-modal").classList.remove("hidden");
    switchSettingsTab("models");
    if (discoverContext.autoSave && discoverContext.profile) {
      openProviderEditor(discoverContext.profile);
    }
    if ($("st-adv-details")) $("st-adv-details").open = true;
    setSettingsFeedback(
      "✓ " + (r.message || `已发现 ${r.models.length} 个模型`) + (discoverContext.autoSave ? "，已自动写入模型目录（可继续微调显示名称后再次保存）。" : "，请核对显示名称后点击「保存」。"),
      "ok"
    );
    $("st-models-list").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "nearest" });
  } catch (err) {
    setDiscoverStatus("✕ 自动发现失败: " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
});

$("st-key-eye").addEventListener("click", () => {
  const inp = $("st-api-key");
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  $("st-key-eye").textContent = show ? "隐藏" : "显示";
});

$("st-key-clear").addEventListener("click", () => {
  settingsClearKeyPending = true;
  $("st-api-key").value = "";
  const stEl = $("st-key-status");
  stEl.textContent = "待清除（点击保存后生效）";
  stEl.className = "st-key-status mono warn";
  updateKeyEnvHint(false, "");
});

$("st-test").addEventListener("click", async () => {
  const btn = $("st-test");
  btn.disabled = true;
  setSettingsFeedback("正在测试接口连通性…");
  try {
    const payload = {
      provider: $("st-provider").value,
      base_url: $("st-base-url").value.trim(),
      model: $("st-model").value.trim(),
      api_key_env: $("st-key-env").value.trim(),
      api_key: $("st-api-key").value.trim(),
    };
    const r = await (await workspaceFetch("/api/settings/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })).json();
    if (r.ok) setSettingsFeedback("✓ " + (r.message || "连接成功"), "ok");
    else setSettingsFeedback("✕ " + (r.error || "连接失败"), "err");
  } catch (err) {
    setSettingsFeedback("✕ 测试请求失败: " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
});

$("st-save").addEventListener("click", async () => {
  const btn = $("st-save");
  const profile = $("st-name").value.trim() || "default";
  const provider = $("st-provider").value;
  const base_url = $("st-base-url").value.trim();
  const model = $("st-model").value.trim();
  const api_key_env = $("st-key-env").value.trim() || (provider === "anthropic" ? "ANTHROPIC_API_KEY" : "LLM_API_KEY");
  const rawKey = $("st-api-key").value.trim();

  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(api_key_env)) {
    setSettingsFeedback("密钥标识名必须为合法环境变量名（字母/下划线开头，仅含字母数字下划线）", "err");
    return;
  }

  btn.disabled = true;
  setSettingsFeedback("正在安全保存并应用配置…");
  try {
    const api = desktopApi();
    if (api && settingsVaultInfo && settingsVaultInfo.available) {
      if (settingsClearKeyPending && !rawKey && typeof api.deleteSecret === "function") {
        await api.deleteSecret(api_key_env);
      } else if (rawKey && typeof api.saveSecret === "function") {
        const sr = await api.saveSecret(api_key_env, rawKey);
        if (!sr || !sr.ok) {
          setSettingsFeedback("DPAPI 加密保存失败: " + (sr?.error || "未知错误"), "err");
          btn.disabled = false;
          return;
        }
      }
    }

    const customModels = collectSettingsModels();
    const shouldPromptRelayDiscover =
      isRelayEndpoint(base_url) &&
      Boolean(model) &&
      customModels.length === 0;

    const r = await (await workspaceFetch("/api/settings/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        profile,
        provider,
        base_url,
        model,
        api_key_env,
        api_key: rawKey || undefined,
        clear_api_key: settingsClearKeyPending && !rawKey,
        models: customModels,
        cost_source: $("st-cost-source")?.value || "auto",
      }),
    })).json();

    if (!r.ok) {
      setSettingsFeedback("保存失败: " + (r.error || "未知错误"), "err");
      btn.disabled = false;
      return;
    }

    settingsState = r;
    settingsClearKeyPending = false;
    $("st-api-key").value = "";
    if ($("settings-dot")) $("settings-dot").classList.toggle("hidden", !!r.api_key_configured);
    if ($("st-nav-key-dot")) $("st-nav-key-dot").classList.toggle("hidden", !!r.api_key_configured);
    pushNotice(`已切换配置方案 "${formatProfileDisplayName(r.active_profile)}"${r.model ? " (" + r.model + ")" : ""}`, "info");

    if (shouldPromptRelayDiscover && r.api_key_configured) {
      closeProviderEditor();
      $("settings-modal").classList.add("hidden");
      openDiscoverModal({
        profile: r.active_profile,
        provider,
        base_url,
        model,
        api_key_env,
        api_key: "",
        autoSave: true,
      });
    } else {
      closeProviderEditor();
    }
  } catch (err) {
    setSettingsFeedback("保存请求失败: " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
});

// ---------- Plan Mode Review & Inline Annotations ----------
const msgEntryMap = new WeakMap();
const allPlanEntries = [];
let planCommentSeq = 0;
let pendingPlanSel = null; // { entry, range, quote, rect }

function hidePlanOverlays() {
  $("plan-sel-bar")?.classList.add("hidden");
  $("plan-comment-pop")?.classList.add("hidden");
  pendingPlanSel = null;
}

function resetPlanReviewState() {
  allPlanEntries.length = 0;
  hidePlanOverlays();
}

function clampPopoverPos(left, top, width, height) {
  const pad = 12;
  const maxL = Math.max(pad, window.innerWidth - width - pad);
  const maxT = Math.max(pad, window.innerHeight - height - pad);
  return {
    left: Math.min(maxL, Math.max(pad, Math.round(left))),
    top: Math.min(maxT, Math.max(pad, Math.round(top))),
  };
}

function wrapRangeWithMark(range, cid, bubbleEl) {
  const nodes = [];
  const walker = document.createTreeWalker(bubbleEl, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_SKIP;
      if (node.parentElement && node.parentElement.closest(".plan-hl-tag")) return NodeFilter.FILTER_REJECT;
      try {
        return range.intersectsNode(node) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
      } catch (_) {
        return NodeFilter.FILTER_SKIP;
      }
    },
  });
  let cur;
  while ((cur = walker.nextNode())) nodes.push(cur);
  if (!nodes.length) return [];

  const marks = [];
  nodes.forEach((node) => {
    let target = node;
    const isStart = node === range.startContainer;
    const isEnd = node === range.endContainer;
    let startOff = isStart ? range.startOffset : 0;
    let endOff = isEnd ? range.endOffset : target.nodeValue.length;
    if (endOff <= startOff) return;
    if (endOff < target.nodeValue.length) {
      target.splitText(endOff);
    }
    if (startOff > 0) {
      target = target.splitText(startOff);
    }
    if (!target.nodeValue) return;
    const mark = document.createElement("mark");
    mark.className = "plan-hl";
    mark.dataset.cid = cid;
    target.parentNode.insertBefore(mark, target);
    mark.appendChild(target);
    marks.push(mark);
  });

  if (marks.length) {
    const last = marks[marks.length - 1];
    const tag = document.createElement("sup");
    tag.className = "plan-hl-tag";
    tag.dataset.cid = cid;
    tag.textContent = "#";
    last.parentNode.insertBefore(tag, last.nextSibling);
  }
  return marks;
}

function unwrapCommentMarks(bubbleEl, cid) {
  if (!bubbleEl || !cid) return;
  bubbleEl.querySelectorAll(`sup.plan-hl-tag[data-cid="${cid}"]`).forEach((n) => n.remove());
  bubbleEl.querySelectorAll(`mark.plan-hl[data-cid="${cid}"]`).forEach((mark) => {
    const parent = mark.parentNode;
    if (!parent) return;
    while (mark.firstChild) parent.insertBefore(mark.firstChild, mark);
    parent.removeChild(mark);
    parent.normalize();
  });
}

function pulseEl(node) {
  if (!node) return;
  node.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "center" });
  node.classList.remove("flash");
  void node.offsetWidth;
  node.classList.add("flash");
  setTimeout(() => node.classList.remove("flash"), 1000);
}

function formatPlanReviewPrompt(comments, { approve = false } = {}) {
  const isEn = currentLang === "en";
  const lines = [];
  if (approve) {
    if (!comments.length) {
      return isEn
        ? "Plan approved. Please proceed with implementing the plan step by step."
        : "方案已批准，请按上述计划逐步开始实施。";
    }
    lines.push(
      isEn
        ? "Plan approved. Please begin implementing the plan while incorporating these final notes:"
        : "方案已批准，请开始按计划实施，并在实现时落实以下补充意见："
    );
  } else {
    lines.push(
      isEn
        ? "Please revise the plan based on the following review comments (stay in Plan mode; do not edit files yet):"
        : "请根据以下对方案的审阅意见修订计划（仍保持在 Plan 模式，暂不修改文件）："
    );
  }
  lines.push("");
  comments.forEach((c, idx) => {
    const num = idx + 1;
    if (c.quote) {
      const q = c.quote.replace(/\s+/g, " ").trim();
      const shortQ = q.length > 360 ? q.slice(0, 359) + "…" : q;
      if (isEn) {
        lines.push(`${num}. Regarding excerpt:`);
        lines.push(`   > "${shortQ}"`);
        lines.push(`   Comment: ${c.comment}`);
      } else {
        lines.push(`${num}. 针对片段：`);
        lines.push(`   > 「${shortQ}」`);
        lines.push(`   评论：${c.comment}`);
      }
    } else {
      if (isEn) {
        lines.push(`${num}. [Overall Plan Comment]`);
        lines.push(`   Comment: ${c.comment}`);
      } else {
        lines.push(`${num}. [整体计划评论]`);
        lines.push(`   评论：${c.comment}`);
      }
    }
    lines.push("");
  });
  if (!approve) {
    lines.push(isEn ? "Please output the revised complete plan." : "请输出修订后的完整计划。");
  }
  return lines.join("\n").trim();
}

function dispatchPlanPrompt(text, { switchMode = null } = {}) {
  if (busy) {
    pushNotice(currentLang === "en" ? "Wait for the current turn to finish first." : "请等待当前轮次完成后再提交。", "warn");
    return false;
  }
  if (switchMode && switchMode !== activeMode) {
    updateModeUI(switchMode);
    send({ type: "set_mode", mode: switchMode });
  }
  const b = addMessage("user");
  renderUserBubbleText(b, text);
  current = null;
  setBusy(true);
  send({ type: "prompt", text, attachments: [] });
  scroll(true);
  return true;
}

function syncPlanMarks(entry) {
  if (!entry || !entry.bubble) return;
  entry.planComments.forEach((c, idx) => {
    const label = `#${idx + 1}`;
    entry.bubble.querySelectorAll(`mark.plan-hl[data-cid="${c.id}"]`).forEach((m) => {
      m.classList.toggle("submitted", Boolean(c.submitted));
    });
    entry.bubble.querySelectorAll(`sup.plan-hl-tag[data-cid="${c.id}"]`).forEach((s) => {
      s.textContent = label;
      s.classList.toggle("submitted", Boolean(c.submitted));
    });
  });
}

function renderPlanReview(entry) {
  if (!entry || !entry.planUi) return;
  const ui = entry.planUi;
  syncPlanMarks(entry);

  // Update header badge
  ui.badge.classList.toggle("approved", Boolean(entry.planApproved));
  ui.badge.innerHTML =
    (entry.planApproved ? SVG_CHECK : MODE_ICONS.plan) +
    `<span>${escHtml(t(entry.planApproved ? "plan.approved" : "plan.badge"))}</span>`;

  // Render comment cards
  ui.list.innerHTML = "";
  const pending = entry.planComments.filter((c) => !c.submitted);
  ui.list.classList.toggle("hidden", entry.planComments.length === 0);

  entry.planComments.forEach((c, idx) => {
    const item = el(
      "div",
      "plan-c-item" + (c.quote ? "" : " general") + (c.submitted ? " submitted" : "")
    );
    item.dataset.cid = c.id;

    const top = el("div", "plan-c-top");
    top.appendChild(el("span", "plan-c-num", `#${idx + 1}`));
    top.appendChild(el("span", "plan-c-kind", t(c.quote ? "plan.kind_inline" : "plan.kind_general")));
    if (c.submitted) {
      top.appendChild(el("span", "plan-c-status", t("plan.submitted")));
    } else {
      const ops = el("div", "plan-c-ops");
      const editBtn = el("button", "plan-c-op");
      editBtn.type = "button";
      editBtn.title = t("plan.edit");
      editBtn.innerHTML = SVG_PENCIL;
      editBtn.onclick = () => { c._editing = true; renderPlanReview(entry); };

      const delBtn = el("button", "plan-c-op del");
      delBtn.type = "button";
      delBtn.title = t("plan.delete");
      delBtn.innerHTML = SVG_TRASH;
      delBtn.onclick = () => {
        if (c.quote) unwrapCommentMarks(entry.bubble, c.id);
        entry.planComments = entry.planComments.filter((x) => x.id !== c.id);
        renderPlanReview(entry);
      };
      ops.appendChild(editBtn);
      ops.appendChild(delBtn);
      top.appendChild(ops);
    }
    item.appendChild(top);

    if (c.quote) {
      const qEl = el("blockquote", "plan-c-quote", c.quote);
      qEl.title = currentLang === "en" ? "Jump to highlighted text" : "定位到正文高亮处";
      qEl.onclick = () => {
        const mark = entry.bubble.querySelector(`mark.plan-hl[data-cid="${c.id}"]`);
        if (mark) pulseEl(mark);
      };
      item.appendChild(qEl);
    }

    if (c._editing && !c.submitted) {
      const wrap = el("div", "plan-c-edit-wrap");
      const ta = el("textarea", "plan-c-edit-ta");
      ta.value = c.comment;
      const acts = el("div", "plan-c-edit-acts");
      const cancelB = el("button", "btn ghost sm", t("common.cancel"));
      cancelB.type = "button";
      cancelB.onclick = () => { c._editing = false; renderPlanReview(entry); };
      const saveB = el("button", "btn primary sm", t("common.save"));
      saveB.type = "button";
      const commitEdit = () => {
        const v = ta.value.trim();
        if (!v) return;
        c.comment = v;
        c._editing = false;
        renderPlanReview(entry);
      };
      saveB.onclick = commitEdit;
      ta.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); commitEdit(); }
        if (e.key === "Escape") { e.preventDefault(); c._editing = false; renderPlanReview(entry); }
      });
      acts.appendChild(cancelB);
      acts.appendChild(saveB);
      wrap.appendChild(ta);
      wrap.appendChild(acts);
      item.appendChild(wrap);
      setTimeout(() => ta.focus(), 0);
    } else {
      item.appendChild(el("div", "plan-c-text", c.comment));
    }

    ui.list.appendChild(item);
  });

  // Update footer buttons & hints
  ui.genBtn.textContent = t("plan.add_general");
  ui.genTa.placeholder = t("plan.gen_ph");
  ui.genCancel.textContent = t("common.cancel");
  ui.genSave.textContent = t("plan.add_btn");

  if (pending.length > 0) {
    ui.tip.classList.add("hidden");
    ui.cntPill.classList.remove("hidden");
    ui.cntPill.textContent = t("plan.pending_cnt").replace("{n}", String(pending.length));
  } else {
    ui.cntPill.classList.add("hidden");
    ui.tip.classList.remove("hidden");
    ui.tip.textContent = t("plan.tip");
  }

  ui.reviseBtn.disabled = pending.length === 0 || busy;
  ui.reviseBtn.classList.toggle("revise-ready", pending.length > 0);
  ui.reviseBtn.textContent =
    pending.length > 0
      ? `${t("plan.revise_btn")} (${pending.length})`
      : t("plan.revise_btn");

  ui.approveBtn.disabled = busy;
  ui.approveBtn.innerHTML = SVG_CHECK + `<span>${escHtml(t("plan.approve_btn"))}</span>`;
  ui.approveAutoBtn.disabled = busy;
  ui.approveAutoBtn.textContent = t("plan.approve_auto");
  ui.actions.classList.toggle("hidden", Boolean(entry.planApproved));
}

function attachPlanReview(entry) {
  if (!entry || entry.isPlan) return;
  entry.isPlan = true;
  entry.msg.classList.add("plan-card");
  allPlanEntries.push(entry);

  // Add subtle Plan badge + "View in sidebar" shortcut next to assistant name
  const badge = el("span", "plan-badge");
  const openSideBtn = el("button", "plan-open-side", t("plan.open_side"));
  openSideBtn.type = "button";
  openSideBtn.onclick = () => {
    if (!activePlan && entry.text && entry.text.trim()) {
      const st = entry.planApproved ? "approved" : "draft";
      send({ type: "save_plan", content: entry.text, status: st });
    }
    openInspector("plan");
  };
  _insertBeforeMsgActs(entry.head, badge);
  _insertBeforeMsgActs(entry.head, openSideBtn);

  // Clicking any inline highlight jumps to the matching comment in the tray
  entry.bubble.addEventListener("click", (e) => {
    const target = e.target.closest("mark.plan-hl, sup.plan-hl-tag");
    if (!target || !target.dataset.cid || !entry.planUi) return;
    const card = entry.planUi.list.querySelector(`.plan-c-item[data-cid="${target.dataset.cid}"]`);
    if (card) pulseEl(card);
  });

  const box = el("div", "plan-review-box");
  const list = el("div", "plan-comments-list hidden");

  // Inline general-comment composer
  const genCompose = el("div", "plan-gen-compose hidden");
  const genTa = el("textarea", "plan-gen-ta");
  genTa.rows = 2;
  const genFoot = el("div", "plan-gen-foot");
  genFoot.appendChild(el("span", "plan-pop-hint mono", "Ctrl+Enter"));
  const genActs = el("div", "plan-pop-acts");
  const genCancel = el("button", "btn ghost sm");
  genCancel.type = "button";
  const genSave = el("button", "btn primary sm");
  genSave.type = "button";
  const commitGeneral = () => {
    const txt = genTa.value.trim();
    if (!txt) return;
    entry.planComments.push({
      id: `pc-${++planCommentSeq}`,
      quote: "",
      comment: txt,
      submitted: false,
    });
    genTa.value = "";
    genCompose.classList.add("hidden");
    renderPlanReview(entry);
  };
  genCancel.onclick = () => { genTa.value = ""; genCompose.classList.add("hidden"); };
  genSave.onclick = commitGeneral;
  genTa.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); commitGeneral(); }
    if (e.key === "Escape") { e.preventDefault(); genCompose.classList.add("hidden"); }
  });
  genActs.appendChild(genCancel);
  genActs.appendChild(genSave);
  genFoot.appendChild(genActs);
  genCompose.appendChild(genTa);
  genCompose.appendChild(genFoot);

  // Footer action bar
  const actions = el("div", "plan-actions");
  const left = el("div", "plan-acts-left");
  const genBtn = el("button", "plan-btn ghost");
  genBtn.type = "button";
  genBtn.onclick = () => {
    const willShow = genCompose.classList.contains("hidden");
    genCompose.classList.toggle("hidden", !willShow);
    if (willShow) genTa.focus();
  };
  const cntPill = el("span", "plan-cnt-pill hidden");
  const tip = el("span", "plan-tip");
  left.appendChild(genBtn);
  left.appendChild(cntPill);
  left.appendChild(tip);

  const right = el("div", "plan-acts-right");
  const reviseBtn = el("button", "plan-btn");
  reviseBtn.type = "button";
  reviseBtn.onclick = () => {
    const pending = entry.planComments.filter((c) => !c.submitted);
    if (!pending.length) return;
    const prompt = formatPlanReviewPrompt(pending, { approve: false });
    if (dispatchPlanPrompt(prompt)) {
      pending.forEach((c) => { c.submitted = true; c._editing = false; });
      genCompose.classList.add("hidden");
      renderPlanReview(entry);
    }
  };

  const runApprove = (targetMode) => {
    const pending = entry.planComments.filter((c) => !c.submitted);
    const prompt = formatPlanReviewPrompt(pending, { approve: true });
    if (dispatchPlanPrompt(prompt, { switchMode: targetMode })) {
      pending.forEach((c) => { c.submitted = true; c._editing = false; });
      entry.planApproved = true;
      genCompose.classList.add("hidden");
      renderPlanReview(entry);
      send({ type: "set_plan_status", status: "approved" });
    }
  };

  const approveBtn = el("button", "plan-btn primary");
  approveBtn.type = "button";
  approveBtn.onclick = () => runApprove("ask");

  const approveAutoBtn = el("button", "plan-btn");
  approveAutoBtn.type = "button";
  approveAutoBtn.onclick = () => runApprove("auto");

  right.appendChild(reviseBtn);
  right.appendChild(approveBtn);
  right.appendChild(approveAutoBtn);
  actions.appendChild(left);
  actions.appendChild(right);

  box.appendChild(list);
  box.appendChild(genCompose);
  box.appendChild(actions);
  entry.body.appendChild(box);
  entry.planUi = {
    badge, box, list, genCompose, genTa, genCancel, genSave,
    actions, genBtn, cntPill, tip, reviseBtn, approveBtn, approveAutoBtn,
  };
  renderPlanReview(entry);
}

function refreshAllPlanCardsI18n() {
  allPlanEntries.forEach((e) => {
    renderPlanReview(e);
    const btn = e.head && e.head.querySelector(".plan-open-side");
    if (btn) btn.textContent = t("plan.open_side");
  });
  if (typeof renderPlanPane === "function") renderPlanPane(activePlan);
}

function detectPlanTextSelection() {
  const selBar = $("plan-sel-bar");
  const pop = $("plan-comment-pop");
  if (!selBar || !pop || !pop.classList.contains("hidden")) return;
  if (busy) { selBar.classList.add("hidden"); return; }

  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) {
    selBar.classList.add("hidden");
    return;
  }
  const quote = sel.toString().trim();
  if (!quote) {
    selBar.classList.add("hidden");
    return;
  }
  const range = sel.getRangeAt(0);
  const startEl = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement;
  const endEl = range.endContainer.nodeType === 1 ? range.endContainer : range.endContainer.parentElement;
  if (!startEl || !endEl) { selBar.classList.add("hidden"); return; }

  const bubble = startEl.closest(".msg.assistant .bubble.md");
  if (!bubble || endEl.closest(".msg.assistant .bubble.md") !== bubble) {
    selBar.classList.add("hidden");
    return;
  }
  const msgEl = bubble.closest(".msg.assistant");
  const entry = msgEl ? msgEntryMap.get(msgEl) : null;
  if (!entry || !entry.finalized || (!entry.isPlan && activeMode !== "plan")) {
    selBar.classList.add("hidden");
    return;
  }

  const rect = range.getBoundingClientRect();
  if (!rect || (rect.width === 0 && rect.height === 0)) {
    selBar.classList.add("hidden");
    return;
  }
  pendingPlanSel = { entry, range: range.cloneRange(), quote, rect };
  selBar.classList.remove("hidden");
  const barRect = selBar.getBoundingClientRect();
  const pos = clampPopoverPos(
    rect.left + rect.width / 2 - (barRect.width || 110) / 2,
    rect.top - (barRect.height || 34) - 8,
    barRect.width || 110,
    barRect.height || 34
  );
  selBar.style.left = pos.left + "px";
  selBar.style.top = pos.top + "px";
}

function openPlanCommentPopover() {
  if (!pendingPlanSel) return;
  const { quote, rect } = pendingPlanSel;
  $("plan-sel-bar")?.classList.add("hidden");
  const pop = $("plan-comment-pop");
  const qEl = $("plan-pop-quote");
  const inp = $("plan-pop-input");
  if (!pop || !qEl || !inp) return;

  qEl.textContent = quote.length > 260 ? quote.slice(0, 259) + "…" : quote;
  inp.value = "";
  pop.classList.remove("hidden");
  const popRect = pop.getBoundingClientRect();
  const preferTop = rect.bottom + 10 + (popRect.height || 210) <= window.innerHeight - 12
    ? rect.bottom + 10
    : rect.top - (popRect.height || 210) - 10;
  const pos = clampPopoverPos(
    rect.left + rect.width / 2 - (popRect.width || 380) / 2,
    preferTop,
    popRect.width || 380,
    popRect.height || 210
  );
  pop.style.left = pos.left + "px";
  pop.style.top = pos.top + "px";
  inp.focus();
}

function commitPlanInlineComment() {
  if (!pendingPlanSel) return;
  const inp = $("plan-pop-input");
  const text = (inp?.value || "").trim();
  if (!text) return;
  const { entry, range, quote } = pendingPlanSel;
  if (!entry.isPlan) attachPlanReview(entry);
  const cid = `pc-${++planCommentSeq}`;
  wrapRangeWithMark(range, cid, entry.bubble);
  entry.planComments.push({ id: cid, quote, comment: text, submitted: false });
  hidePlanOverlays();
  try { window.getSelection()?.removeAllRanges(); } catch (_) {}
  renderPlanReview(entry);
}

transcript?.addEventListener("mouseup", () => setTimeout(detectPlanTextSelection, 0));
transcript?.addEventListener("keyup", (e) => {
  if (e.shiftKey) setTimeout(detectPlanTextSelection, 0);
});
scroller?.addEventListener("scroll", () => {
  $("plan-sel-bar")?.classList.add("hidden");
});
$("plan-sel-btn")?.addEventListener("mousedown", (e) => {
  // Prevent mousedown from collapsing the active text selection before click fires
  e.preventDefault();
});
$("plan-sel-btn")?.addEventListener("click", () => openPlanCommentPopover());
$("plan-pop-close")?.addEventListener("click", () => hidePlanOverlays());
$("plan-pop-cancel")?.addEventListener("click", () => hidePlanOverlays());
$("plan-pop-add")?.addEventListener("click", () => commitPlanInlineComment());
$("plan-pop-input")?.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); commitPlanInlineComment(); }
  if (e.key === "Escape") { e.preventDefault(); hidePlanOverlays(); }
});
document.addEventListener("mousedown", (e) => {
  const selBar = $("plan-sel-bar");
  const pop = $("plan-comment-pop");
  if (selBar && !selBar.classList.contains("hidden") && !selBar.contains(e.target)) {
    selBar.classList.add("hidden");
  }
  if (pop && !pop.classList.contains("hidden") && !pop.contains(e.target)) {
    hidePlanOverlays();
  }
});

// ---------- Interactive Clarifying Questions (Claude Code-style Plan mode) ----------
const activeQuestionCards = new Map();

function showUserQuestion(ev) {
  const reqId = String(ev.id || "");
  const questions = Array.isArray(ev.questions) ? ev.questions : [];
  if (!reqId || !questions.length) return;
  const existingQ = activeQuestionCards.get(reqId);
  if (existingQ && existingQ.card && existingQ.card.isConnected) return;
  activeQuestionCards.delete(reqId);

  const a = ensureAssistant();
  clearThinking(a);
  const isEn = currentLang === "en";
  const states = questions.map(() => ({ selected: new Set(), custom: "" }));
  let activeIdx = 0;
  let submitted = false;

  const card = el("div", "uq-card");
  card.dataset.qid = reqId;
  a.body.insertBefore(card, a.bubble);

  function isAnswered(i) {
    return states[i].selected.size > 0 || Boolean(states[i].custom.trim());
  }

  function renderResolved(skipped, answersObj) {
    submitted = true;
    card.classList.add("resolved");
    card.innerHTML = "";
    const head = el("div", "uq-res-head");
    const badge = el("span", "uq-badge done");
    badge.innerHTML = SVG_CHECK + `<span>${skipped ? (isEn ? "Skipped (using defaults)" : "已跳过，按推荐继续") : (isEn ? "Choices confirmed" : "已确认方案偏好")}</span>`;
    head.appendChild(badge);
    card.appendChild(head);

    if (!skipped && answersObj && typeof answersObj === "object" && Object.keys(answersObj).length) {
      const list = el("div", "uq-res-list");
      questions.forEach((q) => {
        const ans = answersObj[q.id] || {};
        const parts = [];
        if (Array.isArray(ans.selected)) parts.push(...ans.selected);
        if (ans.custom && String(ans.custom).trim()) parts.push(String(ans.custom).trim());
        const row = el("div", "uq-res-row");
        row.appendChild(el("span", "uq-res-h", q.header || "Q"));
        row.appendChild(el("span", "uq-res-v", parts.length ? parts.join(" · ") : (isEn ? "Default" : "按推荐默认")));
        list.appendChild(row);
      });
      card.appendChild(list);
    }
  }

  function submitAnswers(skipped) {
    if (submitted) return;
    const answers = {};
    if (!skipped) {
      questions.forEach((q, idx) => {
        const st = states[idx];
        answers[q.id] = {
          selected: [...st.selected],
          custom: st.custom.trim(),
        };
      });
    }
    renderResolved(skipped, answers);
    activeQuestionCards.delete(reqId);
    const payload = { type: "answer_question", id: reqId, skipped: Boolean(skipped), answers };
    const sent = send(payload);
    if (!sent) {
      // Fallback over HTTP POST when WebSocket is transiently reconnecting.
      workspaceFetch(`/api/questions/${encodeURIComponent(reqId)}/answer`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ skipped: Boolean(skipped), answers }),
      })
        .then((r) => {
          if (r.status === 404) onQuestionExpired({ id: reqId });
        })
        .catch(() => onQuestionExpired({ id: reqId }));
    }
    if (atBottom()) scroll();
  }

  function renderBody() {
    if (submitted) return;
    card.innerHTML = "";
    const q = questions[activeIdx];
    const st = states[activeIdx];
    const answeredCount = questions.filter((_, i) => isAnswered(i)).length;

    const isPlanMode = activeMode === "plan";
    const head = el("div", "uq-head");
    head.appendChild(el(
      "span",
      "uq-badge",
      isPlanMode
        ? (isEn ? "Clarify before planning" : "生成计划前请确认")
        : (isEn ? "Confirm before executing" : "执行前请确认")
    ));
    head.appendChild(el(
      "span",
      "uq-progress mono",
      isEn ? `${answeredCount}/${questions.length} answered` : `已选 ${answeredCount}/${questions.length}`
    ));
    card.appendChild(head);

    if (questions.length > 1) {
      const tabs = el("div", "uq-tabs");
      questions.forEach((item, i) => {
        const tb = el("button", "uq-tab" + (i === activeIdx ? " active" : "") + (isAnswered(i) ? " done" : ""));
        tb.type = "button";
        tb.appendChild(el("span", "uq-tab-dot", isAnswered(i) ? "✓" : String(i + 1)));
        tb.appendChild(el("span", null, item.header || `Q${i + 1}`));
        tb.onclick = () => { activeIdx = i; renderBody(); };
        tabs.appendChild(tb);
      });
      card.appendChild(tabs);
    }

    const qWrap = el("div", "uq-qwrap");
    const qMeta = el("div", "uq-qmeta");
    if (questions.length === 1 && q.header) qMeta.appendChild(el("span", "uq-chip", q.header));
    if (q.multiSelect) qMeta.appendChild(el("span", "uq-multi-hint", isEn ? "Multi-select" : "可多选"));
    if (qMeta.childNodes.length) qWrap.appendChild(qMeta);
    qWrap.appendChild(el("div", "uq-question", q.question || ""));
    card.appendChild(qWrap);

    const optsBox = el("div", "uq-opts");
    (q.options || []).forEach((opt, oi) => {
      const isSel = st.selected.has(opt.label);
      const btn = el("button", "uq-opt" + (isSel ? " selected" : ""));
      btn.type = "button";

      const ind = el("span", "uq-ind" + (q.multiSelect ? " multi" : ""), isSel ? (q.multiSelect ? "✓" : "●") : "");
      const body = el("div", "uq-opt-body");
      const top = el("div", "uq-opt-top");
      top.appendChild(el("span", "uq-opt-idx mono", String(oi + 1)));
      top.appendChild(el("span", "uq-opt-lbl", opt.label));
      if (opt.recommended) top.appendChild(el("span", "uq-rec", isEn ? "Recommended" : "推荐"));
      body.appendChild(top);
      if (opt.description) body.appendChild(el("div", "uq-opt-desc", opt.description));

      btn.appendChild(ind);
      btn.appendChild(body);
      btn.onclick = () => {
        if (q.multiSelect) {
          if (st.selected.has(opt.label)) st.selected.delete(opt.label);
          else st.selected.add(opt.label);
        } else {
          st.selected = new Set([opt.label]);
        }
        renderBody();
      };
      optsBox.appendChild(btn);
    });
    card.appendChild(optsBox);

    const otherRow = el("div", "uq-other");
    const inp = document.createElement("input");
    inp.type = "text";
    inp.className = "uq-other-input";
    inp.placeholder = isEn ? "Other / custom note (optional)…" : "其他想法或补充说明（可选）…";
    inp.value = st.custom;
    inp.addEventListener("input", () => {
      st.custom = inp.value;
      const doneNow = questions.filter((_, i) => isAnswered(i)).length;
      const prog = card.querySelector(".uq-progress");
      if (prog) prog.textContent = isEn ? `${doneNow}/${questions.length} answered` : `已选 ${doneNow}/${questions.length}`;
      const tabEls = card.querySelectorAll(".uq-tab");
      if (tabEls[activeIdx]) {
        const ok = isAnswered(activeIdx);
        tabEls[activeIdx].classList.toggle("done", ok);
        const dot = tabEls[activeIdx].querySelector(".uq-tab-dot");
        if (dot) dot.textContent = ok ? "✓" : String(activeIdx + 1);
      }
    });
    inp.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        if (activeIdx < questions.length - 1) { activeIdx += 1; renderBody(); }
        else submitAnswers(false);
      }
    });
    otherRow.appendChild(inp);
    card.appendChild(otherRow);

    const foot = el("div", "uq-foot");
    const skipBtn = el("button", "plan-btn ghost", isEn ? "Skip (use defaults)" : "跳过，按推荐继续");
    skipBtn.type = "button";
    skipBtn.onclick = () => submitAnswers(true);

    const rightActs = el("div", "uq-foot-right");
    if (questions.length > 1 && activeIdx > 0) {
      const prevBtn = el("button", "plan-btn", isEn ? "Back" : "上一题");
      prevBtn.type = "button";
      prevBtn.onclick = () => { activeIdx -= 1; renderBody(); };
      rightActs.appendChild(prevBtn);
    }
    if (questions.length > 1 && activeIdx < questions.length - 1) {
      const nextBtn = el("button", "plan-btn primary", isEn ? "Next →" : "下一题 →");
      nextBtn.type = "button";
      nextBtn.onclick = () => { activeIdx += 1; renderBody(); };
      rightActs.appendChild(nextBtn);
    } else {
      const subBtn = el(
        "button",
        "plan-btn primary",
        isPlanMode
          ? (isEn ? "Submit & Generate Plan" : "确认选择并生成计划")
          : (isEn ? "Confirm & Execute" : "确认并继续执行")
      );
      subBtn.type = "button";
      subBtn.onclick = () => submitAnswers(false);
      rightActs.appendChild(subBtn);
    }

    foot.appendChild(skipBtn);
    foot.appendChild(rightActs);
    card.appendChild(foot);
  }

  activeQuestionCards.set(reqId, {
    card,
    resolveUI: (rev) => {
      if (submitted) return;
      const hasAnswers = Boolean(rev && rev.answers && typeof rev.answers === "object" && Object.keys(rev.answers).length);
      const skipped = rev && typeof rev.skipped === "boolean" ? rev.skipped : false;
      renderResolved(skipped, hasAnswers ? rev.answers : {});
    },
  });
  renderBody();
  scroll(true);
}

function onUserQuestionResolved(ev) {
  const entry = activeQuestionCards.get(String((ev && ev.id) || ""));
  if (entry) {
    entry.resolveUI(ev || {});
    activeQuestionCards.delete(String((ev && ev.id) || ""));
  }
}

function onQuestionExpired(ev) {
  const reqId = String((ev && ev.id) || "");
  activeQuestionCards.delete(reqId);
  if (current) {
    const card = current._openTools?.finish({ name: "ask_user_question" });
    if (card) {
      card.classList.remove("is-running");
      const badge = card.querySelector(".badge");
      if (badge) { badge.className = "badge err"; badge.textContent = "expired"; }
    }
    flushAssistantMarkdown(current);
    finalizeAssistantTurn(current, { cancelled: true });
    current = null;
  }
  setBusy(false);
  pushNotice(
    currentLang === "en"
      ? "Connection was interrupted while waiting for your selection; the previous turn ended. Please resend to continue."
      : "等待选择期间连接曾断开，原等待中的提问已失效。请重新发送或继续对话。",
    "warn"
  );
}

// ---------- Claude Code-style interactive ExitPlanMode approval card ----------
const activePlanApprovalCards = new Map();

function showPlanApprovalCard(ev) {
  const reqId = String(ev.id || "");
  const title = String(ev.title || (currentLang === "en" ? "Implementation Plan" : "实施方案"));
  const planMd = String(ev.plan || "");
  const summary = String(ev.summary || "");
  const version = Number(ev.version || 1);
  const targetMode = ["auto", "normal", "ask"].includes(String(ev.target_mode || "").toLowerCase())
    ? String(ev.target_mode).toLowerCase()
    : "auto";
  const isEn = currentLang === "en";

  const card = el("div", "pa-card");
  card.dataset.reqId = reqId;
  if (current && current.body) {
    // Supersede earlier resolved plan cards in the same turn so v3/v4/v5 don't pile up
    // (full version history remains browsable in the right-hand Artifacts/Plan drawer).
    current.body.querySelectorAll(":scope > .pa-card.is-resolved").forEach((old) => old.remove());
    current.body.appendChild(card);
  } else {
    appendTransientNote(card);
  }

  let submitted = false;
  let revising = false;
  let feedbackText = "";
  let chosenTarget = targetMode;

  function dismissCardNow() {
    if (!card.isConnected || card.classList.contains("is-fading")) return;
    card.classList.add("is-fading");
    setTimeout(() => { if (card.isConnected) card.remove(); }, 380);
  }

  function renderResolved(decision, fb, modeUsed) {
    submitted = true;
    card.classList.add("is-resolved");
    card.dataset.version = String(version);
    card.innerHTML = "";
    const head = el("div", "pa-head");
    const badgeCls = decision === "approve"
      ? "pa-badge is-approved"
      : (decision === "revise" ? "pa-badge is-revise" : (decision === "reject" ? "pa-badge" : "pa-badge is-approved"));
    const badgeTxt = decision === "approve"
      ? (isEn ? `✓ Plan v${version} approved · ${modeUsed.toUpperCase()}` : `✓ 方案 v${version} 已批准 · 切至 ${modeUsed.toUpperCase()} 执行`)
      : decision === "revise"
        ? (isEn ? `✎ Revision requested (v${version})` : `✎ 已退回修订方案（v${version}）`)
        : decision === "reject"
          ? (isEn ? `Staying in PLAN mode (v${version})` : `暂不执行，留在 Plan 模式（v${version}）`)
          : (isEn ? `✓ Plan v${version} resolved` : `✓ 方案 v${version} 已处理`);
    head.appendChild(el("span", badgeCls, badgeTxt));
    head.appendChild(el("span", "pa-title-sm", title));
    if (planMd.trim()) {
      const viewBtn = el("button", "plan-btn ghost", isEn ? "View Plan" : "查看方案");
      viewBtn.type = "button";
      viewBtn.style.marginLeft = "auto";
      viewBtn.onclick = () => {
        let preview = card.querySelector(":scope > .pa-body");
        if (preview) {
          preview.remove();
          card.classList.remove("is-expanded");
          viewBtn.textContent = isEn ? "View Plan" : "查看方案";
        } else {
          preview = el("div", "pa-body md");
          preview.innerHTML = renderMarkdown(planMd);
          wireCodeCopies(preview);
          card.appendChild(preview);
          card.classList.add("is-expanded");
          viewBtn.textContent = isEn ? "Hide Plan" : "收起方案";
        }
      };
      head.appendChild(viewBtn);
    }
    const closeBtn = el("button", "pa-dismiss", "×");
    closeBtn.type = "button";
    closeBtn.title = isEn ? "Dismiss" : "关闭提示";
    closeBtn.setAttribute("aria-label", isEn ? "Dismiss" : "关闭提示");
    closeBtn.onclick = dismissCardNow;
    head.appendChild(closeBtn);
    card.appendChild(head);
    if (fb) {
      card.appendChild(el("div", "pa-resolved-note", (isEn ? "Note: " : "意见：") + fb));
    }
  }

  function submitDecision(decision) {
    if (submitted) return;
    const fb = feedbackText.trim();
    renderResolved(decision, fb, chosenTarget);
    activePlanApprovalCards.delete(reqId);
    const payload = {
      type: "plan_approval_response",
      id: reqId,
      decision,
      target_mode: chosenTarget,
      feedback: fb,
    };
    const sent = send(payload);
    if (!sent) {
      workspaceFetch(`/api/plan-approvals/${encodeURIComponent(reqId)}/respond`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decision, target_mode: chosenTarget, feedback: fb }),
      })
        .then((r) => {
          if (r.status === 404) onPlanApprovalExpired({ id: reqId });
        })
        .catch(() => onPlanApprovalExpired({ id: reqId }));
    }
    if (atBottom()) scroll();
  }

  function renderBody() {
    if (submitted) return;
    card.innerHTML = "";

    const head = el("div", "pa-head");
    head.appendChild(el("span", "pa-badge", isEn ? `Plan Ready · v${version}` : `方案待审批 · v${version}`));
    head.appendChild(el("span", "pa-title", title));
    card.appendChild(head);

    if (summary) {
      card.appendChild(el("div", "pa-summary", summary));
    }

    const body = el("div", "pa-body md");
    body.innerHTML = renderMarkdown(planMd);
    wireCodeCopies(body);
    card.appendChild(body);

    if (revising) {
      const revBox = el("div", "pa-revise-box");
      const ta = el("textarea", "pa-revise-ta");
      ta.rows = 2;
      ta.placeholder = isEn ? "Describe what to adjust in the plan..." : "输入你希望调整的地方（Enter 提交修订）…";
      ta.value = feedbackText;
      ta.oninput = () => { feedbackText = ta.value; };
      ta.onkeydown = (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          submitDecision("revise");
        }
      };
      revBox.appendChild(ta);
      card.appendChild(revBox);
      setTimeout(() => ta.focus(), 0);
    }

    const foot = el("div", "pa-foot");
    const leftActs = el("div", "pa-foot-left");
    const stayBtn = el("button", "plan-btn ghost", isEn ? "Keep in Plan" : "暂不执行");
    stayBtn.type = "button";
    stayBtn.onclick = () => submitDecision("reject");
    leftActs.appendChild(stayBtn);

    const revBtn = el("button", "plan-btn", revising ? (isEn ? "Send Revision" : "发送修改意见") : (isEn ? "Request Changes" : "提修改意见"));
    revBtn.type = "button";
    revBtn.onclick = () => {
      if (!revising) {
        revising = true;
        renderBody();
      } else {
        submitDecision("revise");
      }
    };
    leftActs.appendChild(revBtn);

    const rightActs = el("div", "pa-foot-right");
    const modeSel = el("select", "pa-mode-sel");
    modeSel.title = isEn ? "Mode after approval" : "批准后切换至模式";
    [
      { v: "auto", l: "AUTO" },
      { v: "normal", l: "NORMAL" },
      { v: "ask", l: "ASK" },
    ].forEach((opt) => {
      const o = el("option", null, opt.l);
      o.value = opt.v;
      if (opt.v === chosenTarget) o.selected = true;
      modeSel.appendChild(o);
    });
    modeSel.onchange = () => { chosenTarget = modeSel.value; };
    rightActs.appendChild(modeSel);

    const approveBtn = el(
      "button",
      "plan-btn primary",
      isEn ? "Approve & Execute Now" : "批准并立即执行"
    );
    approveBtn.type = "button";
    approveBtn.onclick = () => submitDecision("approve");
    rightActs.appendChild(approveBtn);

    foot.appendChild(leftActs);
    foot.appendChild(rightActs);
    card.appendChild(foot);
  }

  activePlanApprovalCards.set(reqId, {
    card,
    resolveUI: (rev) => {
      if (submitted) return;
      const dec = rev && rev.decision ? String(rev.decision) : "";
      const mode = rev && rev.target_mode ? String(rev.target_mode) : chosenTarget;
      const fb = rev && rev.feedback ? String(rev.feedback) : "";
      if (!dec) {
        if (activeMode && activeMode !== "plan") {
          renderResolved("approve", fb, activeMode);
        } else {
          card.dataset.inferred = "1";
          renderResolved("", fb, mode);
        }
      } else {
        delete card.dataset.inferred;
        renderResolved(dec, fb, mode);
      }
    },
  });
  renderBody();
  scroll(true);
}

function onPlanApprovalResolved(ev) {
  const entry = activePlanApprovalCards.get(String((ev && ev.id) || ""));
  if (entry) {
    entry.resolveUI(ev || {});
    activePlanApprovalCards.delete(String((ev && ev.id) || ""));
  }
}

function onPlanApprovalExpired(ev) {
  const reqId = String((ev && ev.id) || "");
  activePlanApprovalCards.delete(reqId);
  if (current) {
    const card = current._openTools?.finish({ name: "exit_plan_mode" });
    if (card) {
      card.classList.remove("is-running");
      const badge = card.querySelector(".badge");
      if (badge) { badge.className = "badge err"; badge.textContent = "expired"; }
    }
    flushAssistantMarkdown(current);
    finalizeAssistantTurn(current, { cancelled: true });
    current = null;
  }
  setBusy(false);
  pushNotice(
    currentLang === "en"
      ? "Connection was interrupted while waiting for plan approval; please resend to continue."
      : "等待方案审批期间连接曾断开，原审批卡片已失效。请重新发送或继续对话。",
    "warn"
  );
}

// ---------- Right Inspector: persistent Plan tab ----------
let activePlan = null;
let selectedPlanVer = null;

function planVersionsList(plan) {
  if (!plan || !plan.content) return [];
  const hist = Array.isArray(plan.history) ? plan.history : [];
  const all = [
    ...hist.map((h) => ({
      version: Number(h.version || 1),
      status: h.status || "draft",
      title: h.title || plan.title || "Plan",
      content: h.content || "",
      updated_at: h.updated_at || "",
      isLatest: false,
    })),
    {
      version: Number(plan.version || 1),
      status: plan.status || "draft",
      title: plan.title || "Plan",
      content: plan.content || "",
      updated_at: plan.updated_at || "",
      isLatest: true,
    },
  ];
  return all.sort((a, b) => b.version - a.version);
}

function getDisplayedPlanEntry() {
  const vers = planVersionsList(activePlan);
  if (!vers.length) return null;
  if (selectedPlanVer != null) {
    const found = vers.find((v) => v.version === Number(selectedPlanVer));
    if (found) return found;
  }
  return vers[0];
}

function planCollapseStorageKey(ver) {
  return `codelet_plan_collapsed_${activeSession || "live"}_v${ver || 1}`;
}

function isPlanCollapsed(cur) {
  if (!cur) return false;
  const st = cur.status || "draft";
  if (st !== "approved" && st !== "completed") return false;
  try {
    const saved = localStorage.getItem(planCollapseStorageKey(cur.version));
    if (saved === "1") return true;
    if (saved === "0") return false;
  } catch (_) {}
  return st === "completed";
}

function setPlanCollapsed(ver, collapsed) {
  try {
    localStorage.setItem(planCollapseStorageKey(ver), collapsed ? "1" : "0");
  } catch (_) {}
}

let sessionArtifacts = [];
let selectedArtifactId = null; // "__plan__" | "art_..."
let artifactViewMode = "preview"; // "preview" | "source"
let _loadedArtifactData = null;
let _artifactFetchSeq = 0;
const _ARTIFACT_EXT_RE = /\.(md|markdown|html|htm|svg|png|jpe?g|webp|gif|csv|tsv)$/i;

function isPreviewableArtifactPath(p) {
  const s = String(p || "").split(/[?#]/)[0].trim();
  return Boolean(s && _ARTIFACT_EXT_RE.test(s));
}

function _artifactKindIcon(kind) {
  switch (kind) {
    case "html": return "🌐";
    case "markdown": return "📄";
    case "svg": return "📐";
    case "image": return "🖼";
    case "csv": return "📊";
    default: return "📎";
  }
}

function _artifactKindLabel(kind) {
  switch (kind) {
    case "html": return "HTML";
    case "markdown": return "MD";
    case "svg": return "SVG";
    case "image": return "IMG";
    case "csv": return "CSV";
    default: return "FILE";
  }
}

function _buildSvgSrcdoc(svgText) {
  return `<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;padding:12px;width:100%;height:100%;box-sizing:border-box;display:flex;align-items:center;justify-content:center;background:#faf9f5;overflow:auto;}
svg{max-width:100%;height:auto;}
</style></head><body>${svgText}</body></html>`;
}

function _parseDelimitedRows(text, delimiter) {
  const rows = [];
  let row = [];
  let cell = "";
  let inQuotes = false;
  const src = String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  for (let i = 0; i < src.length; i++) {
    const ch = src[i];
    if (inQuotes) {
      if (ch === '"' && src[i + 1] === '"') { cell += '"'; i++; }
      else if (ch === '"') inQuotes = false;
      else cell += ch;
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === delimiter) {
      row.push(cell); cell = "";
    } else if (ch === "\n") {
      row.push(cell); rows.push(row); row = []; cell = "";
      if (rows.length >= 201) break;
    } else {
      cell += ch;
    }
  }
  if (cell.length > 0 || row.length > 0) {
    row.push(cell);
    if (row.some((c) => c.trim() !== "")) rows.push(row);
  }
  return rows;
}

function _renderCsvTableEl(text, filename = "") {
  const delim = /\.tsv$/i.test(String(filename || "")) ? "\t" : ",";
  const rows = _parseDelimitedRows(text, delim);
  const wrap = el("div", "art-csv-wrap");
  if (!rows.length) {
    wrap.appendChild(el("div", "muted", currentLang === "en" ? "(Empty table)" : "（空表格）"));
    return wrap;
  }
  const table = document.createElement("table");
  table.className = "art-csv-table";
  const thead = document.createElement("thead");
  const headTr = document.createElement("tr");
  rows[0].forEach((h) => headTr.appendChild(el("th", "", h)));
  thead.appendChild(headTr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  rows.slice(1, 201).forEach((r) => {
    const tr = document.createElement("tr");
    r.forEach((c) => tr.appendChild(el("td", "", c)));
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  if (rows.length > 200) {
    wrap.appendChild(el("div", "art-csv-more muted", currentLang === "en"
      ? "Showing first 200 rows. Switch to Source or Open External for full file."
      : "仅预览前 200 行；完整内容请切换源码或点击外部打开。"));
  }
  return wrap;
}

function openArtifactModal(data) {
  if (!data) return;
  const kind = data.kind || "text";
  const title = data.title || data.rel_path || "Artifact";
  const subtitle = data.path || data.rel_path || "";
  if (kind === "markdown") {
    openMarkdownReader({
      title,
      subtitle,
      markdown: data.content || "",
      filename: (data.rel_path || "report.md").split("/").pop(),
    });
    return;
  }
  const modal = $("md-reader-modal");
  const body = $("md-reader-body");
  if (!modal || !body) return;
  _mdReaderState = {
    markdown: String(data.content || ""),
    filename: (data.rel_path || "artifact.txt").split("/").pop(),
  };
  $("md-reader-title").textContent = title;
  const subEl = $("md-reader-sub");
  if (subEl) {
    subEl.textContent = subtitle;
    subEl.classList.toggle("hidden", !subtitle);
  }
  body.innerHTML = "";
  if (kind === "html") {
    const iframe = document.createElement("iframe");
    iframe.className = "art-html-frame art-modal-frame";
    iframe.setAttribute("sandbox", "allow-scripts");
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.srcdoc = String(data.content || "");
    body.appendChild(iframe);
  } else if (kind === "svg") {
    const iframe = document.createElement("iframe");
    iframe.className = "art-html-frame art-modal-frame";
    iframe.setAttribute("sandbox", "");
    iframe.srcdoc = _buildSvgSrcdoc(String(data.content || ""));
    body.appendChild(iframe);
  } else if (kind === "image" && data.raw_url) {
    const imgWrap = el("div", "art-img-wrap art-modal-img");
    const img = document.createElement("img");
    img.src = data.raw_url;
    img.alt = title;
    imgWrap.appendChild(img);
    body.appendChild(imgWrap);
  } else if (kind === "csv") {
    body.appendChild(_renderCsvTableEl(data.content || "", data.rel_path || ""));
  } else {
    const pre = el("pre", "art-source-pre mono", String(data.content || ""));
    body.appendChild(pre);
  }
  body.scrollTop = 0;
  modal.classList.remove("hidden");
}

function _renderArtifactBody(data) {
  const bodyEl = $("art-pane-body");
  const badgeEl = $("art-kind-badge");
  const segEl = $("art-mode-seg");
  const pathEl = $("art-pane-path");
  const copyBtn = $("art-copy-btn");
  if (!bodyEl) return;

  if (!data || !data.ok) {
    bodyEl.innerHTML = "";
    bodyEl.className = "art-pane-body";
    bodyEl.appendChild(el("div", "art-error muted", (data && data.error) || (currentLang === "en" ? "Unable to load artifact." : "无法读取该产物文件。")));
    return;
  }

  const kind = data.kind || "text";
  if (badgeEl) {
    badgeEl.textContent = _artifactKindLabel(kind);
    badgeEl.className = `art-kind-badge mono kind-${kind}`;
  }
  if (pathEl) {
    pathEl.textContent = data.rel_path || data.path || "";
    pathEl.title = data.path || "";
    pathEl.classList.toggle("hidden", !(data.rel_path || data.path));
  }
  const hasModeToggle = kind === "html" || kind === "svg" || kind === "csv";
  if (segEl) {
    segEl.classList.toggle("hidden", !hasModeToggle);
    const pBtn = $("art-mode-preview");
    const sBtn = $("art-mode-source");
    if (pBtn) {
      pBtn.classList.toggle("active", artifactViewMode === "preview");
      pBtn.setAttribute("aria-selected", String(artifactViewMode === "preview"));
    }
    if (sBtn) {
      sBtn.classList.toggle("active", artifactViewMode === "source");
      sBtn.setAttribute("aria-selected", String(artifactViewMode === "source"));
    }
  }
  if (copyBtn) copyBtn.classList.toggle("hidden", kind === "image");

  bodyEl.innerHTML = "";
  const showSource = hasModeToggle && artifactViewMode === "source";
  if (showSource || kind === "text") {
    bodyEl.className = "art-pane-body is-source";
    bodyEl.appendChild(el("pre", "art-source-pre mono", String(data.content || "")));
  } else if (kind === "markdown") {
    bodyEl.className = "art-pane-body md";
    bodyEl.innerHTML = renderMarkdown(String(data.content || ""));
    wireCodeCopies(bodyEl);
  } else if (kind === "html") {
    bodyEl.className = "art-pane-body is-frame";
    const iframe = document.createElement("iframe");
    iframe.className = "art-html-frame";
    iframe.setAttribute("sandbox", "allow-scripts");
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.title = data.title || "HTML Preview";
    iframe.srcdoc = String(data.content || "");
    bodyEl.appendChild(iframe);
  } else if (kind === "svg") {
    bodyEl.className = "art-pane-body is-frame";
    const iframe = document.createElement("iframe");
    iframe.className = "art-html-frame art-svg-frame";
    iframe.setAttribute("sandbox", "");
    iframe.title = data.title || "SVG Preview";
    iframe.srcdoc = _buildSvgSrcdoc(String(data.content || ""));
    bodyEl.appendChild(iframe);
  } else if (kind === "image") {
    bodyEl.className = "art-pane-body is-image";
    const wrap = el("div", "art-img-wrap");
    const img = document.createElement("img");
    img.src = data.raw_url || "";
    img.alt = data.title || "Image";
    wrap.appendChild(img);
    bodyEl.appendChild(wrap);
  } else if (kind === "csv") {
    bodyEl.className = "art-pane-body is-csv";
    bodyEl.appendChild(_renderCsvTableEl(data.content || "", data.rel_path || ""));
  }
  if (data.truncated) {
    bodyEl.appendChild(el("div", "art-trunc-note muted", currentLang === "en"
      ? "File exceeded 2 MB preview cap (truncated)."
      : "文件超过 2 MB 预览上限，已截断显示；可点击「外部打开」查看完整文件。"));
  }
}

async function loadAndRenderSelectedArtifact(force = false) {
  const entry = sessionArtifacts.find((a) => a.id === selectedArtifactId);
  if (!entry) return;
  if (!force && _loadedArtifactData && _loadedArtifactData._artifactId === entry.id) {
    _renderArtifactBody(_loadedArtifactData);
    return;
  }
  const bodyEl = $("art-pane-body");
  if (bodyEl) {
    bodyEl.className = "art-pane-body";
    bodyEl.innerHTML = `<div class="muted" style="padding:14px 4px;font-size:12.5px;">${currentLang === "en" ? "Loading preview…" : "正在加载预览…"}</div>`;
  }
  const seq = ++_artifactFetchSeq;
  try {
    const r = await fetch(`/api/artifacts/content?path=${encodeURIComponent(entry.path)}`);
    const data = await r.json();
    if (seq !== _artifactFetchSeq) return;
    data._artifactId = entry.id;
    _loadedArtifactData = data;
    _renderArtifactBody(data);
  } catch (err) {
    if (seq !== _artifactFetchSeq) return;
    _renderArtifactBody({ ok: false, error: String(err) });
  }
}

function renderArtifactsHub() {
  const barEl = $("art-switcher-bar");
  const selEl = $("art-select");
  const emptyEl = $("plan-empty");
  const planEl = $("plan-active");
  const artEl = $("artifact-active");
  if (!emptyEl || !planEl || !artEl) return;

  const hasPlan = Boolean(activePlan);
  const hasArts = sessionArtifacts.length > 0;
  const totalCount = (hasPlan ? 1 : 0) + sessionArtifacts.length;
  setInspectorBadge("artifacts", totalCount);

  if (!hasPlan && !hasArts) {
    selectedArtifactId = null;
    _loadedArtifactData = null;
    if (barEl) barEl.classList.add("hidden");
    emptyEl.classList.remove("hidden");
    planEl.classList.add("hidden");
    artEl.classList.add("hidden");
    return;
  }

  // Keep current selection valid; default to Plan when present, else newest artifact.
  const validSel = (selectedArtifactId === "__plan__" && hasPlan)
    || sessionArtifacts.some((a) => a.id === selectedArtifactId);
  if (!validSel) {
    selectedArtifactId = hasPlan ? "__plan__" : sessionArtifacts[0].id;
  }

  if (barEl && selEl) {
    selEl.innerHTML = "";
    if (hasPlan) {
      const st = activePlan.status || "draft";
      const stLbl = st === "completed" ? t("plan.pane_completed") : (st === "approved" ? t("plan.pane_approved") : t("plan.pane_draft"));
      const opt = document.createElement("option");
      opt.value = "__plan__";
      opt.textContent = `📋 ${currentLang === "en" ? "Implementation Plan" : "实施计划"} (v${activePlan.version || 1} · ${stLbl})`;
      if (selectedArtifactId === "__plan__") opt.selected = true;
      selEl.appendChild(opt);
    }
    sessionArtifacts.forEach((a) => {
      const opt = document.createElement("option");
      opt.value = a.id;
      opt.textContent = `${_artifactKindIcon(a.kind)} ${a.title || a.rel_path}`;
      opt.title = a.rel_path || a.path || "";
      if (selectedArtifactId === a.id) opt.selected = true;
      selEl.appendChild(opt);
    });
    barEl.classList.toggle("hidden", totalCount === 0);
  }

  emptyEl.classList.add("hidden");
  if (selectedArtifactId === "__plan__") {
    planEl.classList.remove("hidden");
    artEl.classList.add("hidden");
  } else {
    planEl.classList.add("hidden");
    artEl.classList.remove("hidden");
    loadAndRenderSelectedArtifact();
  }
}

function onArtifactsFrame(ev) {
  if (!ev || !Array.isArray(ev.artifacts)) return;
  sessionArtifacts = ev.artifacts.slice();
  const latestId = ev.latest_id || (sessionArtifacts[0] ? sessionArtifacts[0].id : null);
  const draftPlanWaiting = Boolean(activePlan && (activePlan.status || "draft") === "draft");
  if (latestId && (!draftPlanWaiting || selectedArtifactId !== "__plan__")) {
    selectedArtifactId = latestId;
    _loadedArtifactData = null;
  }
  renderArtifactsHub();
  if (ev.auto_wake && latestId) {
    autoWakeInspectorTab("plan");
  }
}

async function openFileArtifact(rawPath, { pin = true, wake = true } = {}) {
  const cleaned = String(rawPath || "").trim();
  if (!cleaned) return;
  try {
    const r = await fetch(`/api/artifacts/content?path=${encodeURIComponent(cleaned)}`);
    const data = await r.json();
    if (!data || !data.ok) {
      showAppToast((data && data.error) || (currentLang === "en" ? "Cannot preview file" : "无法预览该文件"), "warn");
      return;
    }
    const existing = sessionArtifacts.find((a) => a.path === data.path || a.rel_path === data.rel_path);
    const entry = existing || {
      id: `art_local_${Date.now().toString(36)}`,
      title: data.title || data.rel_path || cleaned,
      path: data.path,
      rel_path: data.rel_path || cleaned,
      kind: data.kind || "markdown",
      source: "manual",
    };
    if (!existing) {
      sessionArtifacts = [entry, ...sessionArtifacts.filter((a) => a.path !== entry.path)].slice(0, 30);
    }
    selectedArtifactId = entry.id;
    artifactViewMode = "preview";
    data._artifactId = entry.id;
    _loadedArtifactData = data;
    renderArtifactsHub();
    if (wake) openInspector("plan");
    if (pin) send({ type: "pin_artifact", path: data.path, title: data.title });
  } catch (err) {
    showAppToast(String(err), "warn");
  }
}

function renderPlanPane(plan) {
  activePlan = plan && typeof plan === "object" && plan.content ? plan : null;
  const emptyEl = $("plan-empty");
  const activeEl = $("plan-active");
  if (!emptyEl || !activeEl) return;

  if (!activePlan) {
    selectedPlanVer = null;
    setInspectorBadge("planStatus", "");
    renderArtifactsHub();
    return;
  }

  const vers = planVersionsList(activePlan);
  if (selectedPlanVer == null || !vers.some((v) => v.version === Number(selectedPlanVer))) {
    selectedPlanVer = vers[0].version;
  }
  const cur = getDisplayedPlanEntry() || vers[0];
  const latestStatus = activePlan.status || "draft";
  const curStatus = cur.status || "draft";
  const isApproved = latestStatus === "approved" || latestStatus === "completed";
  const canCollapse = curStatus === "approved" || curStatus === "completed";
  const collapsed = canCollapse && isPlanCollapsed(cur);

  setInspectorBadge("planStatus", latestStatus);
  renderArtifactsHub();

  const stEl = $("plan-pane-status");
  if (stEl) {
    const cls = curStatus === "completed" ? "completed" : (curStatus === "approved" ? "approved" : "draft");
    const lbl = curStatus === "completed" ? t("plan.pane_completed") : (curStatus === "approved" ? t("plan.pane_approved") : t("plan.pane_draft"));
    stEl.className = "plan-pane-status " + cls;
    stEl.textContent = `${lbl} · v${cur.version}`;
  }

  const collapseBtn = $("plan-collapse-btn");
  if (collapseBtn) {
    collapseBtn.classList.toggle("hidden", !canCollapse);
    collapseBtn.textContent = collapsed ? t("plan.pane_expand") : t("plan.pane_collapse");
  }

  const completeBtn = $("plan-complete-btn");
  if (completeBtn) {
    completeBtn.classList.toggle("hidden", !(curStatus === "approved" && cur.isLatest));
  }

  const sel = $("plan-ver-select");
  if (sel) {
    sel.innerHTML = "";
    vers.forEach((v) => {
      const opt = document.createElement("option");
      opt.value = String(v.version);
      opt.textContent = v.isLatest ? `v${v.version} (latest)` : `v${v.version}`;
      if (v.version === cur.version) opt.selected = true;
      sel.appendChild(opt);
    });
    sel.classList.toggle("hidden", vers.length <= 1);
  }

  const pathEl = $("plan-pane-path");
  if (pathEl) {
    if (activePlan.path && !collapsed) {
      pathEl.textContent = activePlan.path;
      pathEl.title = activePlan.path;
      pathEl.classList.remove("hidden");
    } else {
      pathEl.classList.add("hidden");
    }
  }

  const collapsedEl = $("plan-pane-collapsed");
  const bodyEl = $("plan-pane-body");
  if (collapsedEl && bodyEl) {
    if (collapsed) {
      bodyEl.classList.add("hidden");
      collapsedEl.classList.remove("hidden");
      collapsedEl.innerHTML = "";
      const row = el("div", "plan-collapsed-row");
      row.innerHTML = `<svg class="ic plan-collapsed-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg>`;
      const textWrap = el("div", "plan-collapsed-text");
      textWrap.appendChild(el("div", "plan-collapsed-title", cur.title || "Plan"));
      const lines = (cur.content || "").split(/\r?\n/).filter((l) => l.trim()).length;
      const meta = currentLang === "en"
        ? `${lines} lines · ${t("plan.pane_collapsed_hint")}`
        : `共 ${lines} 行 · ${t("plan.pane_collapsed_hint")}`;
      textWrap.appendChild(el("div", "plan-collapsed-sub", meta));
      row.appendChild(textWrap);
      collapsedEl.appendChild(row);
    } else {
      collapsedEl.classList.add("hidden");
      bodyEl.classList.remove("hidden");
      bodyEl.innerHTML = renderMarkdown(cur.content || "");
      wireCodeCopies(bodyEl);
    }
  }

  const footEl = $("plan-pane-foot");
  if (footEl) {
    const showApprove = !isApproved && cur.isLatest;
    footEl.classList.toggle("hidden", !showApprove);
    const appBtn = $("plan-pane-approve");
    const autoBtn = $("plan-pane-approve-auto");
    if (appBtn) appBtn.disabled = busy;
    if (autoBtn) autoBtn.disabled = busy;
  }
}

function onPlanFrame(ev) {
  const prevVer = activePlan ? activePlan.version : 0;
  const nextPlan = ev && ev.plan ? ev.plan : null;
  selectedPlanVer = nextPlan ? Number(nextPlan.version || 1) : null;
  if (nextPlan) selectedArtifactId = "__plan__";
  renderPlanPane(nextPlan);
  if (nextPlan && Number(nextPlan.version || 1) > prevVer) {
    // Open the Artifacts/Plan tab automatically when a brand-new or updated plan arrives.
    autoWakeInspectorTab("plan");
  }
}

if ($("art-select")) {
  $("art-select").addEventListener("change", (e) => {
    selectedArtifactId = e.target.value || null;
    artifactViewMode = "preview";
    renderArtifactsHub();
  });
}
if ($("art-refresh-btn")) {
  $("art-refresh-btn").addEventListener("click", () => {
    if (selectedArtifactId === "__plan__") {
      renderPlanPane(activePlan);
    } else {
      loadAndRenderSelectedArtifact(true);
    }
  });
}
if ($("art-mode-preview")) {
  $("art-mode-preview").addEventListener("click", () => {
    artifactViewMode = "preview";
    if (_loadedArtifactData) _renderArtifactBody(_loadedArtifactData);
  });
}
if ($("art-mode-source")) {
  $("art-mode-source").addEventListener("click", () => {
    artifactViewMode = "source";
    if (_loadedArtifactData) _renderArtifactBody(_loadedArtifactData);
  });
}
if ($("art-copy-btn")) {
  $("art-copy-btn").addEventListener("click", async () => {
    if (!_loadedArtifactData || !_loadedArtifactData.content) return;
    try {
      await navigator.clipboard.writeText(String(_loadedArtifactData.content));
      const btn = $("art-copy-btn");
      btn.textContent = t("plan.pane_copied");
      setTimeout(() => { btn.textContent = t("plan.pane_copy"); }, 1400);
    } catch (_) {}
  });
}
if ($("art-expand-btn")) {
  $("art-expand-btn").addEventListener("click", () => {
    if (_loadedArtifactData && _loadedArtifactData.ok) openArtifactModal(_loadedArtifactData);
  });
}
if ($("art-ext-btn")) {
  $("art-ext-btn").addEventListener("click", async () => {
    const entry = sessionArtifacts.find((a) => a.id === selectedArtifactId);
    const targetPath = (_loadedArtifactData && _loadedArtifactData.path) || (entry && entry.path);
    if (!targetPath) return;
    try {
      const r = await fetch("/api/artifacts/open-external", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: targetPath }),
      });
      const res = await r.json();
      if (!res || !res.ok) {
        showAppToast((res && res.error) || (currentLang === "en" ? "Open external failed" : "外部打开失败"), "warn");
      }
    } catch (err) {
      showAppToast(String(err), "warn");
    }
  });
}
if ($("art-remove-btn")) {
  $("art-remove-btn").addEventListener("click", () => {
    if (!selectedArtifactId || selectedArtifactId === "__plan__") return;
    const rid = selectedArtifactId;
    sessionArtifacts = sessionArtifacts.filter((a) => a.id !== rid);
    if (_loadedArtifactData && _loadedArtifactData._artifactId === rid) _loadedArtifactData = null;
    selectedArtifactId = null;
    renderArtifactsHub();
    send({ type: "remove_artifact", id: rid });
  });
}
// Click-to-preview: intercept previewable local file links (file:///... or relative .md/.html/.svg/.png/.csv) in main chat.
transcript?.addEventListener("click", (e) => {
  const a = e.target?.closest?.("a[href]");
  if (!a) return;
  const href = String(a.getAttribute("href") || "").trim();
  if (!href || /^https?:\/\//i.test(href) || /^mailto:/i.test(href) || href.startsWith("#")) return;
  let localPath = href;
  if (/^file:\/\//i.test(href)) {
    localPath = decodeURIComponent(href.replace(/^file:\/\//i, ""));
    if (/^\/[A-Za-z]:\//.test(localPath)) localPath = localPath.slice(1);
    localPath = localPath.split("#")[0].split("?")[0];
  } else {
    localPath = decodeURIComponent(href.split("#")[0].split("?")[0]);
  }
  if (!isPreviewableArtifactPath(localPath)) return;
  e.preventDefault();
  openFileArtifact(localPath, { pin: true, wake: true });
});

if ($("plan-ver-select")) {
  $("plan-ver-select").addEventListener("change", (e) => {
    selectedPlanVer = Number(e.target.value) || null;
    renderPlanPane(activePlan);
  });
}
if ($("plan-enter-mode")) {
  $("plan-enter-mode").addEventListener("click", () => {
    send({ type: "set_mode", mode: "plan" });
    updateModeUI("plan");
    $("input")?.focus();
  });
}
if ($("plan-collapse-btn")) {
  $("plan-collapse-btn").addEventListener("click", () => {
    const cur = getDisplayedPlanEntry();
    if (!cur) return;
    setPlanCollapsed(cur.version, !isPlanCollapsed(cur));
    renderPlanPane(activePlan);
  });
}
if ($("plan-pane-collapsed")) {
  const expandFromCard = () => {
    const cur = getDisplayedPlanEntry();
    if (!cur) return;
    setPlanCollapsed(cur.version, false);
    renderPlanPane(activePlan);
  };
  $("plan-pane-collapsed").addEventListener("click", expandFromCard);
  $("plan-pane-collapsed").addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); expandFromCard(); }
  });
}
if ($("plan-complete-btn")) {
  $("plan-complete-btn").addEventListener("click", () => {
    const cur = getDisplayedPlanEntry();
    if (!activePlan || !cur) return;
    setPlanCollapsed(cur.version, true);
    send({ type: "set_plan_status", status: "completed" });
  });
}
if ($("plan-expand-btn")) {
  $("plan-expand-btn").addEventListener("click", () => {
    const cur = getDisplayedPlanEntry();
    if (!cur || !cur.content) return;
    openMarkdownReader({
      title: `Plan · v${cur.version}`,
      subtitle: activePlan?.path || "",
      markdown: cur.content,
      filename: activeSession ? `plan-${activeSession}-v${cur.version}.md` : `plan-v${cur.version}.md`,
    });
  });
}
if ($("plan-copy-btn")) {
  $("plan-copy-btn").addEventListener("click", async () => {
    const cur = getDisplayedPlanEntry();
    if (!cur || !cur.content) return;
    try {
      await navigator.clipboard.writeText(cur.content);
      const btn = $("plan-copy-btn");
      btn.textContent = t("plan.pane_copied");
      setTimeout(() => { btn.textContent = t("plan.pane_copy"); }, 1400);
    } catch (_) {}
  });
}
if ($("plan-dl-btn")) {
  $("plan-dl-btn").addEventListener("click", () => {
    const cur = getDisplayedPlanEntry();
    if (!cur || !cur.content) return;
    const fname = activeSession ? `plan-${activeSession}-v${cur.version}.md` : `plan-v${cur.version}.md`;
    downloadMarkdown(fname, cur.content);
  });
}
if ($("plan-export-ws-btn")) {
  $("plan-export-ws-btn").addEventListener("click", () => {
    if (!activePlan) return;
    send({ type: "export_plan_workspace", filename: "PLAN.md" });
  });
}
if ($("plan-clear-btn")) {
  $("plan-clear-btn").addEventListener("click", () => {
    if (!activePlan) return;
    send({ type: "clear_plan" });
  });
}
if ($("plan-pane-approve")) {
  $("plan-pane-approve").addEventListener("click", () => {
    if (busy || !activePlan) return;
    const prompt = formatPlanReviewPrompt([], { approve: true });
    if (dispatchPlanPrompt(prompt, { switchMode: "ask" })) {
      send({ type: "set_plan_status", status: "approved" });
    }
  });
}
if ($("plan-pane-approve-auto")) {
  $("plan-pane-approve-auto").addEventListener("click", () => {
    if (busy || !activePlan) return;
    const prompt = formatPlanReviewPrompt([], { approve: true });
    if (dispatchPlanPrompt(prompt, { switchMode: "auto" })) {
      send({ type: "set_plan_status", status: "approved" });
    }
  });
}

// Persist collapse state for General Settings sections
document.querySelectorAll("details.st-sec-collapsible[data-st-sec]").forEach((det) => {
  const secKey = "codelet_st_sec_" + det.dataset.stSec;
  try {
    const saved = localStorage.getItem(secKey);
    if (saved === "0") det.open = false;
    else if (saved === "1") det.open = true;
  } catch (_) {}
  det.addEventListener("toggle", () => {
    try { localStorage.setItem(secKey, det.open ? "1" : "0"); } catch (_) {}
  });
});

// ---------- bootstrap ----------
try {
  applyTheme(localStorage.getItem("codelet_theme"));
  applyLanguage(localStorage.getItem("codelet_lang") || "zh");
  try {
    const cachedUi = JSON.parse(localStorage.getItem("codelet_ui_overrides") || "null");
    if (cachedUi && typeof cachedUi === "object") applyUiOverrides(cachedUi, { persist: false });
  } catch (_) {}
  const savedSideW = Number(localStorage.getItem("codelet_side_w"));
  if (savedSideW >= 200 && savedSideW <= 520) setPaneWidth("--side-w", savedSideW);
  const savedInspW = Number(localStorage.getItem("codelet_insp_w"));
  if (savedInspW >= 300 && savedInspW <= MAX_INSP_W) setPaneWidth("--insp-w", savedInspW);
  else syncInspectorExpandBtn();
  if (localStorage.getItem("codelet_side_collapsed") === "1") $("app").classList.add("side-collapsed");
  syncPaneLayout();
  const savedTab = localStorage.getItem("codelet_insp_tab");
  if (savedTab && savedTab !== "tasks") activeInspectorTab = savedTab;
  syncInspectorTabsDOM();
  if (!$("app").classList.contains("overlay-right") && localStorage.getItem("codelet_insp_open") === "1") openInspector(activeInspectorTab);
} catch (_) {
  applyTheme(null);
  applyLanguage("zh");
}
syncPaneLayout();
// Sync language & color palette preference from backend settings.json on initial load
safe("/api/settings").then((d) => {
  if (d && d.general) {
    if (d.general.language === "en" || d.general.language === "zh") {
      try { localStorage.setItem("codelet_lang", d.general.language); } catch (_) {}
      if (d.general.language !== currentLang) applyLanguage(d.general.language);
    }
    if (VALID_PALETTES.has(d.general.color_palette)) {
      try { localStorage.setItem("codelet_palette", d.general.color_palette); } catch (_) {}
      applyPalette(d.general.color_palette);
    }
    if (d.general.input_prediction && typeof d.general.input_prediction === "object") {
      const ip = d.general.input_prediction;
      inputPredictionCfg = {
        enabled: ip.enabled !== false,
        mode: ip.mode === "cache_fork" ? "cache_fork" : "aux",
        inline_ai_enabled: Boolean(ip.inline_ai_enabled),
      };
    }
  }
});
updateModeUI("ask");
connect();
loadSessions();
toggleEmpty();


// ---------- P3: Cross-bucket Session Search (Ctrl+Shift+F), Fork & Background Notify ----------
let _chatSearchTimer = 0;
let _turnStartedAt = 0;

function ensureChatSearchBar() {
  let bar = $("chat-search-bar");
  if (bar) return bar;
  const host = transcript && transcript.parentElement;
  if (!host) return null;
  bar = document.createElement("div");
  bar.id = "chat-search-bar";
  bar.className = "chat-search-bar hidden";
  bar.innerHTML = `
    <div class="chat-search-row">
      <input id="chat-search-input" type="text" placeholder="搜索当前会话（穿透按天/按周折叠历史与备注）…" autocomplete="off" />
      <span id="chat-search-count" class="muted mono"></span>
      <button id="chat-search-close" class="btn ghost sm" type="button">关闭</button>
    </div>
    <div id="chat-search-results" class="chat-search-results hidden"></div>
  `;
  host.insertBefore(bar, transcript);

  const inp = $("chat-search-input");
  const closeBtn = $("chat-search-close");
  closeBtn.addEventListener("click", closeChatSearch);
  inp.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeChatSearch();
  });
  inp.addEventListener("input", () => {
    clearTimeout(_chatSearchTimer);
    _chatSearchTimer = setTimeout(runChatSearch, 180);
  });
  return bar;
}

function openChatSearch(initialQuery = "") {
  const bar = ensureChatSearchBar();
  if (!bar) return;
  bar.classList.remove("hidden");
  const inp = $("chat-search-input");
  if (inp) {
    if (typeof initialQuery === "string" && initialQuery.trim()) {
      inp.value = initialQuery.trim();
      runChatSearch();
    }
    inp.focus();
    inp.select();
  }
}

function closeChatSearch() {
  const bar = $("chat-search-bar");
  if (bar) bar.classList.add("hidden");
  const res = $("chat-search-results");
  if (res) { res.innerHTML = ""; res.classList.add("hidden"); }
}

let _chatSearchSeq = 0;
async function runChatSearch() {
  const inp = $("chat-search-input");
  const cnt = $("chat-search-count");
  const list = $("chat-search-results");
  if (!inp || !list) return;
  const q = inp.value.trim();
  if (!q || !activeSession) {
    if (cnt) cnt.textContent = !activeSession && q ? "请先打开一个会话" : "";
    list.innerHTML = "";
    list.classList.add("hidden");
    return;
  }
  const seq = ++_chatSearchSeq;
  const data = await safe(`/api/sessions/${encodeURIComponent(activeSession)}/search?q=${encodeURIComponent(q)}&limit=30`);
  if (seq !== _chatSearchSeq) return;
  const matches = (data && Array.isArray(data.matches)) ? data.matches : [];
  if (cnt) cnt.textContent = `${matches.length} 条命中`;
  list.innerHTML = "";
  if (!matches.length) {
    list.appendChild(el("div", "chat-search-empty muted", "没有匹配的历史记录"));
    list.classList.remove("hidden");
    return;
  }
  matches.forEach((m) => {
    const row = el("button", "chat-search-hit");
    row.type = "button";
    const meta = [m.date_key || "", m.role || ""].filter(Boolean).join(" · ");
    row.appendChild(el("span", "chat-search-meta mono", meta));
    row.appendChild(el("span", "chat-search-snip", m.snippet || ""));
    row.addEventListener("click", async () => {
      const needle = (m.snippet || q || "").replace(/^…|…$/g, "").trim().slice(0, 32).toLowerCase();
      const buckets = [...document.querySelectorAll(".hist-bucket")];
      const hitBucket = m.date_key
        ? buckets.find((b) => (b.dataset.bucketKey || b.textContent || "").includes(m.date_key))
        : null;
      if (hitBucket) {
        hitBucket.open = true;
        hitBucket.dispatchEvent(new Event("toggle"));
        hitBucket.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "start" });
        hitBucket.classList.add("chat-search-flash");
        setTimeout(() => hitBucket.classList.remove("chat-search-flash"), 1000);
        closeChatSearch();
        return;
      }
      const msgs = [...transcript.querySelectorAll(".msg, .plugin-note")];
      const hitEl = msgs.find((elNode) => (elNode.textContent || "").toLowerCase().includes(needle || q.toLowerCase()));
      if (hitEl) {
        hitEl.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "center" });
        hitEl.classList.add("chat-search-flash");
        setTimeout(() => hitEl.classList.remove("chat-search-flash"), 1000);
      }
      closeChatSearch();
    });
    list.appendChild(row);
  });
  list.classList.remove("hidden");
}

async function forkActiveSession() {
  if (!activeSession) return;
  try {
    const res = await workspaceFetch(`/api/sessions/${encodeURIComponent(activeSession)}/fork`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const out = await res.json();
    if (out && out.ok && out.session_id) {
      rememberLastSession(out.session_id);
      send({ type: "resume", id: out.session_id });
      if (typeof loadSessions === "function") loadSessions();
      showToast(currentLang === "en" ? "Conversation forked" : "已分叉并切换到新会话", { level: "info" });
    }
  } catch (_) {}
}

document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === "F" || e.key === "f")) {
    e.preventDefault();
    openChatSearch();
  }
});

// Track long-turn elapsed time and emit a desktop notification when finished in background.
if (typeof setBusy === "function") {
  const _origSetBusy = setBusy;
  setBusy = function (isBusy) {
    if (isBusy) {
      _turnStartedAt = Date.now();
    } else if (_turnStartedAt > 0) {
      const elapsedSec = (Date.now() - _turnStartedAt) / 1000;
      _turnStartedAt = 0;
      if (elapsedSec >= 10 && document.hidden && typeof Notification !== "undefined" && Notification.permission === "granted") {
        try {
          new Notification("codelet 任务已完成", {
            body: `本轮耗时 ${Math.round(elapsedSec)} 秒，可切回查看结果。`,
          });
        } catch (_) {}
      }
    }
    return _origSetBusy.apply(this, arguments);
  };
}


// Compaction strategy one-click presets in General Settings (presets defined above populateGeneralSettings)
document.querySelectorAll(".st-cp-preset").forEach((btn) => {
  btn.addEventListener("click", () => {
    const key = btn.dataset.cp;
    const p = _COMPACT_PRESETS[key];
    if (!p) return;
    selectedCompactPreset = key;
    _highlightCompactPreset(key);
    if ($("st-gen-compact-ratio")) $("st-gen-compact-ratio").value = String(p.ratio);
    if ($("st-gen-keep-recent")) $("st-gen-keep-recent").value = String(p.keep_recent);
    if ($("st-gen-keep-recent-tok")) $("st-gen-keep-recent-tok").value = String(p.keep_tok);
    if ($("st-gen-clear-max-tok")) $("st-gen-clear-max-tok").value = String(p.clear_max);
    if ($("st-gen-max-ctx-msgs")) $("st-gen-max-ctx-msgs").value = String(p.max_msgs);
    setGeneralDirty(true);
    if (typeof setGeneralFeedback === "function") {
      setGeneralFeedback(`已选择「${p.label}」压缩策略，点击「保存通用设置」生效。`, "ok");
    }
  });
});

// ═══════════════════════════════════════════════════════════
// Scheduled Tasks (user schedules and read-only plugin views)
// ═══════════════════════════════════════════════════════════
function _fmtSchedTime(ts) {
  if (ts == null) return "—";
  try {
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  } catch (_) {
    return "—";
  }
}

function _schedExprSummary(job) {
  if (!job) return "";
  const expr = String(job.expr || "");
  if (job.kind === "cron") return `cron: ${expr}`;
  if (job.kind === "interval") {
    const sec = Number(expr || 0);
    if (sec >= 3600 && sec % 3600 === 0) return `每 ${sec / 3600} 小时`;
    if (sec >= 60 && sec % 60 === 0) return `每 ${sec / 60} 分钟`;
    return `每 ${sec} 秒`;
  }
  return `一次性: ${expr}`;
}

async function loadSchedules() {
  const data = await safe("/api/schedules");
  const jobs = (data && Array.isArray(data.jobs)) ? data.jobs : [];
  const pluginJobs = (data && Array.isArray(data.plugin_jobs)) ? data.plugin_jobs : [];
  renderSchedulesList(jobs, pluginJobs);
  if (typeof renderMainAutomationsSchedules === "function") {
    renderMainAutomationsSchedules(jobs, pluginJobs);
  }
}

function renderSchedulesList(jobs, pluginJobs = []) {
  const cntEl = $("tab-schedules-cnt");
  const activeCnt = [...jobs, ...pluginJobs].filter((j) => j && j.enabled).length;
  setInspectorBadge("schedules", activeCnt);
  if (cntEl) {
    cntEl.textContent = String(activeCnt);
    cntEl.classList.toggle("hidden", activeCnt === 0);
  }
  const list = $("sched-list");
  if (!list) return;
  list.innerHTML = "";
  if (!jobs.length && !pluginJobs.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.style.padding = "18px 8px";
    empty.style.textAlign = "center";
    empty.innerHTML = "暂无定时任务。<br/>点击右上角「+ 新建」，或在对话里直接说「每天早上 9 点帮我总结工作日志」。";
    list.appendChild(empty);
    return;
  }

  const rows = [...jobs.map((job) => [job, false]), ...pluginJobs.map((job) => [job, true])];
  for (const [job, pluginOwned] of rows) {
    const card = document.createElement("div");
    card.className = "sched-card" + (job.enabled ? "" : " paused");

    const top = document.createElement("div");
    top.className = "sched-top";
    const title = document.createElement("div");
    title.className = "sched-name";
    title.textContent = job.name || job.id;
    const badge = document.createElement("span");
    badge.className = "sched-expr mono";
    badge.textContent = pluginOwned ? `Plugin: ${job.owner} · ${job.expr}` : `${job.mode || "auto"} · ${_schedExprSummary(job)}`;
    top.appendChild(title);
    top.appendChild(badge);
    card.appendChild(top);

    if (!pluginOwned) {
      const promptEl = document.createElement("div");
      promptEl.className = "sched-prompt";
      promptEl.textContent = job.prompt || "";
      card.appendChild(promptEl);
    }

    const meta = document.createElement("div");
    meta.className = "sched-meta mono";
    const nextTxt = job.enabled ? _fmtSchedTime(job.next_run_at) : "已暂停";
    const status = job.last_status || (pluginOwned ? "" : "ok");
    const hasLast = pluginOwned ? job.last_run_at != null || Boolean(status) : Boolean(job.last_run_at);
    const stateName = currentLang === "en" ? status : ({
      running: "运行中", queued: "已排队", waiting: "等待确认", error: "失败", ok: "完成", cancelled: "已取消"
    })[status] || status;
    const lastTxt = hasLast ? `${_fmtSchedTime(job.last_run_at)}${status ? ` (${stateName})` : ""}` : "尚未运行";
    meta.textContent = `下次: ${nextTxt} · 上次: ${lastTxt}`;
    card.appendChild(meta);
    if (job.last_error) card.appendChild(el("div", "note error", job.last_error));

    if (pluginOwned) {
      list.appendChild(card);
      continue;
    }

    const acts = document.createElement("div");
    acts.className = "sched-acts";

    const runBtn = document.createElement("button");
    runBtn.type = "button";
    runBtn.className = "ck-mini-btn";
    runBtn.textContent = "立即运行";
    runBtn.addEventListener("click", async () => {
      runBtn.disabled = true;
      try {
        await workspaceFetch(`/api/schedules/${encodeURIComponent(job.id)}/run`, { method: "POST" });
        await loadSchedules();
        if (typeof loadSessions === "function") loadSessions();
      } finally {
        runBtn.disabled = false;
      }
    });

    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "ck-mini-btn";
    toggleBtn.textContent = job.enabled ? "暂停" : "启用";
    toggleBtn.addEventListener("click", async () => {
      toggleBtn.disabled = true;
      try {
        await workspaceFetch(`/api/schedules/${encodeURIComponent(job.id)}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !job.enabled }),
        });
        await loadSchedules();
      } finally {
        toggleBtn.disabled = false;
      }
    });

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "ck-mini-btn";
    delBtn.style.color = "var(--err)";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", async () => {
      const ok = await askConfirm({
        title: "删除定时任务",
        message: `确定删除定时任务「${job.name || job.id}」吗？`,
        okText: "删除",
        danger: true,
      });
      if (!ok) return;
      delBtn.disabled = true;
      try {
        await workspaceFetch(`/api/schedules/${encodeURIComponent(job.id)}`, { method: "DELETE" });
        await loadSchedules();
      } finally {
        delBtn.disabled = false;
      }
    });

    acts.appendChild(runBtn);
    acts.appendChild(toggleBtn);
    acts.appendChild(delBtn);
    card.appendChild(acts);
    list.appendChild(card);
  }
}

$("sched-kind")?.addEventListener("change", () => {
  const kind = $("sched-kind").value;
  const expr = $("sched-expr");
  if (!expr) return;
  if (kind === "cron") {
    expr.placeholder = "0 9 * * 1-5";
  } else if (kind === "interval") {
    expr.placeholder = "3600（秒，最少 60）";
  } else {
    expr.placeholder = "2026-12-04T09:00:00";
  }
});

$("sched-new-toggle")?.addEventListener("click", () => {
  $("sched-create-form")?.classList.toggle("hidden");
  $("sched-form-err")?.classList.add("hidden");
});
$("sched-cancel-btn")?.addEventListener("click", () => {
  $("sched-create-form")?.classList.add("hidden");
  $("sched-form-err")?.classList.add("hidden");
});
$("sched-refresh")?.addEventListener("click", () => loadSchedules());

$("sched-save-btn")?.addEventListener("click", async () => {
  const errEl = $("sched-form-err");
  const showErr = (m) => {
    if (!errEl) return;
    errEl.textContent = m;
    errEl.classList.remove("hidden");
  };
  if (errEl) errEl.classList.add("hidden");

  const name = ($("sched-name")?.value || "").trim();
  const kind = $("sched-kind")?.value || "cron";
  const expr = ($("sched-expr")?.value || "").trim();
  const prompt = ($("sched-prompt")?.value || "").trim();
  const mode = $("sched-mode")?.value || "auto";
  const grace = Number($("sched-grace")?.value ?? 60);

  if (!name || !prompt || !expr) {
    showErr("请填写任务名称、时间表达式和执行指令。");
    return;
  }
  const payload = {
    name,
    kind,
    expr,
    prompt,
    mode,
    missed_grace_minutes: Number.isFinite(grace) ? grace : 60,
  };

  const btn = $("sched-save-btn");
  btn.disabled = true;
  try {
    const res = await workspaceFetch("/api/schedules", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      showErr(data.error || "创建失败，请检查表达式格式。");
      return;
    }
    if ($("sched-name")) $("sched-name").value = "";
    if ($("sched-expr")) $("sched-expr").value = "";
    if ($("sched-prompt")) $("sched-prompt").value = "";
    $("sched-create-form")?.classList.add("hidden");
    await loadSchedules();
  } catch (err) {
    showErr("请求失败: " + err.message);
  } finally {
    btn.disabled = false;
  }
});

// Populate initial schedule badge count silently on startup
loadSchedules();

// ---------- Autonomy & Proactivity Settings (Phases 1-4) ----------
function setAutonomyFeedback(msg, kind = "") { setBoxFeedback("st-auto-feedback", msg, kind); }

function populateAutonomySettings(cfg) {
  const a = cfg || {};
  const setChk = (id, val) => { const elx = $(id); if (elx) elx.checked = Boolean(val); };
  const setVal = (id, val) => { const elx = $(id); if (elx) elx.value = val != null ? String(val) : ""; };
  setChk("st-auto-sv-on", a.supervisor_enabled);
  setVal("st-auto-sv-level", a.supervisor_level || "balanced");
  setVal("st-auto-sv-model", a.supervisor_model || "");
  setVal("st-auto-sv-conf", a.supervisor_min_confidence ?? 0.80);
  setVal("st-auto-sv-max-deny", a.max_supervisor_denies_per_turn ?? 3);
  setChk("st-auto-sv-sbx", a.supervisor_allow_sandbox_retry);
  setChk("st-auto-sv-plugin", a.supervisor_allow_plugin_confirm);
  setChk("st-auto-mem-on", a.approval_memory_enabled !== false);
  setChk("st-auto-cp-on", a.auto_checkpoint_enabled);
  setChk("st-auto-sug-on", a.proactive_suggestions_enabled);
  setVal("st-auto-sug-model", a.proactive_suggestions_model || "");
  setChk("st-auto-pulse-on", a.workspace_pulse_enabled);
  setChk("st-auto-stuck-on", a.stuck_detector_enabled);
  setVal("st-auto-stuck-th", a.stuck_repeat_threshold ?? 3);
  setChk("st-auto-mid-nudge-on", a.mid_turn_nudge_enabled);
  setVal("st-auto-mid-nudge-int", a.mid_turn_nudge_interval ?? 12);
  setChk("st-auto-nudge-on", a.inline_nudges_enabled);
  setChk("st-auto-verify-on", a.verify_before_finish_enabled);
  setVal("st-auto-verify-cmd", a.verify_command || "");
  setVal("st-auto-verify-retries", a.verify_max_retries ?? 2);
  setChk("st-auto-goals-on", a.goal_runs_enabled);
  setVal("st-auto-goal-budget", a.goal_default_budget_usd ?? 2.0);
  setVal("st-auto-goal-turns", a.goal_default_max_turns ?? 40);
  setChk("st-auto-audit-on", a.autonomy_audit_enabled !== false);
  setChk("st-auto-reflect-on", a.auto_reflect_enabled);
  setChk("st-auto-watch-on", a.watchers_enabled);
  if (typeof renderAutonomyWatchers === "function") {
    renderAutonomyWatchers(Array.isArray(a.watchers) ? a.watchers : []);
  }
}

function collectAutonomySettings() {
  const chk = (id, fb = false) => ($(id) ? Boolean($(id).checked) : fb);
  const str = (id) => ($(id)?.value || "").trim();
  const num = (id, fb) => {
    const v = Number($(id)?.value);
    return Number.isFinite(v) ? v : fb;
  };
  // Only transmit fields present in the slimmed Autonomy UI so backend preserves
  // hidden/JSON-only knobs (e.g. stuck_detector_enabled, proactive_suggestions_enabled,
  // mid_turn_nudge_*, verify_max_retries, supervisor_model, etc.).
  return {
    supervisor_enabled: chk("st-auto-sv-on", false),
    supervisor_level: str("st-auto-sv-level") || "balanced",
    supervisor_allow_sandbox_retry: chk("st-auto-sv-sbx", false),
    supervisor_allow_plugin_confirm: chk("st-auto-sv-plugin", false),
    approval_memory_enabled: chk("st-auto-mem-on", true),
    auto_checkpoint_enabled: chk("st-auto-cp-on", false),
    verify_before_finish_enabled: chk("st-auto-verify-on", false),
    verify_command: str("st-auto-verify-cmd"),
    workspace_pulse_enabled: chk("st-auto-pulse-on", false),
    auto_reflect_enabled: chk("st-auto-reflect-on", false),
    goal_runs_enabled: chk("st-auto-goals-on", false),
    goal_default_budget_usd: num("st-auto-goal-budget", 2.0),
    goal_default_max_turns: Math.round(num("st-auto-goal-turns", 40)),
    watchers_enabled: chk("st-auto-watch-on", false),
  };
}

async function loadAutonomyRules() {
  const box = $("st-auto-rules-list");
  if (!box) return;
  try {
    const r = await (await workspaceFetch("/api/autonomy/rules")).json();
    const rules = Array.isArray(r.rules) ? r.rules : [];
    box.innerHTML = "";
    if (!rules.length) {
      box.appendChild(el("div", "st-hint", "暂无记住的规则（审批弹窗点击「批准并记住」即可添加）"));
      return;
    }
    rules.forEach((rule) => {
      const row = el("div", "st-auto-item");
      const info = el("div", "st-auto-item-info");
      info.appendChild(el("code", "mono", `${rule.tool}: ${rule.pattern}`));
      info.appendChild(el("small", "", `命中 ${rule.hits || 0} 次${rule.note ? " · " + rule.note : ""}`));
      const del = el("button", "btn ghost sm", "撤销");
      del.type = "button";
      del.addEventListener("click", async () => {
        await workspaceFetch(`/api/autonomy/rules/${encodeURIComponent(rule.id)}`, { method: "DELETE" });
        await loadAutonomyRules();
      });
      row.appendChild(info);
      row.appendChild(del);
      box.appendChild(row);
    });
  } catch (err) {
    box.innerHTML = "";
    box.appendChild(el("div", "st-hint", "加载规则失败: " + err.message));
  }
}

async function loadAutonomyCheckpoints() {
  const box = $("st-auto-cp-list");
  if (!box) return;
  try {
    const r = await (await workspaceFetch("/api/autonomy/checkpoints")).json();
    const cps = Array.isArray(r.checkpoints) ? r.checkpoints : [];
    box.innerHTML = "";
    if (!cps.length) {
      box.appendChild(el("div", "st-hint", "暂无检查点（开启自动检查点后，首次改文件前会自动创建）"));
      return;
    }
    cps.forEach((cp) => {
      const row = el("div", "st-auto-item");
      const info = el("div", "st-auto-item-info");
      const dt = cp.ts ? new Date(cp.ts * 1000).toLocaleString() : "";
      info.appendChild(el("code", "mono", `${cp.id} · ${cp.label || "checkpoint"}`));
      info.appendChild(el("small", "", `${dt} · HEAD ${(cp.head || "").slice(0, 7)}${cp.clean_tracked ? " · 干净快照" : " · 含未提交修改"}`));
      const rb = el("button", "btn ghost sm", "回滚至此");
      rb.type = "button";
      rb.addEventListener("click", async () => {
        const ok = await askConfirm({
          title: `回滚到检查点 ${cp.id}？`,
          message: `将把当前工作区恢复至「${cp.label || cp.id}」创建前的状态，并清理此后新增的未跟踪文件。`,
          okText: "确认回滚",
          danger: true,
        });
        if (!ok) return;
        const res = await (await workspaceFetch("/api/autonomy/checkpoints/rollback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: cp.id }),
        })).json();
        setAutonomyFeedback(res.ok ? ("✓ " + res.message) : ("✕ " + (res.message || res.error || "回滚失败")), res.ok ? "ok" : "err");
      });
      row.appendChild(info);
      row.appendChild(rb);
      box.appendChild(row);
    });
  } catch (err) {
    box.innerHTML = "";
    box.appendChild(el("div", "st-hint", "加载检查点失败: " + err.message));
  }
}

$("st-auto-rules-refresh")?.addEventListener("click", loadAutonomyRules);
$("st-auto-cp-refresh")?.addEventListener("click", loadAutonomyCheckpoints);
$("st-auto-save")?.addEventListener("click", async () => {
  const btn = $("st-auto-save");
  if (btn) btn.disabled = true;
  setAutonomyFeedback("正在保存自主与主动设置…");
  try {
    const payload = collectAutonomySettings();
    const r = await (await workspaceFetch("/api/settings/autonomy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })).json();
    if (!r.ok) {
      setAutonomyFeedback("✕ " + (r.error || "保存失败"), "err");
      return;
    }
    settingsState = r;
    populateAutonomySettings(r.autonomy);
    if (typeof loadWorkspacePulse === "function") loadWorkspacePulse();
    setAutonomyFeedback("✓ 自主与主动设置已保存并立即生效", "ok");
  } catch (err) {
    setAutonomyFeedback("✕ 保存失败: " + err.message, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
});

// ---------- Phase 2: Proactive Suggestions, Inline Nudges & Workspace Pulse ----------
function clearProactiveBars() {
  document.querySelectorAll(".next-steps-bar, .inline-nudges-bar").forEach((n) => n.remove());
}

function triggerProactivePrompt(promptText, slashCmd = "", fillOnly = false) {
  clearProactiveBars();
  if (slashCmd) {
    send({ type: "slash", line: slashCmd });
    return;
  }
  const text = String(promptText || "").trim();
  if (!text) return;
  input.value = text;
  input.dispatchEvent(new Event("input"));
  if (fillOnly) {
    input.focus();
    return;
  }
  submit({ fromStopButton: false });
}

// ---------- Three-Tier Input Prediction (L0 Local + L1 Post-turn + L2 Inline AI) ----------
let ghostSuggestion = "";
let ghostSource = ""; // "reply" | "pred" | "llm"
let inlineGhostSuffix = "";
let inlineGhostBase = "";
let inlineGhostSource = ""; // "history" | "ai"
let inputIsComposing = false;
let _inlinePredTimer = null;
let _inlinePredAbort = null;
let _inlinePredSeq = 0;

const INPUT_HISTORY_MAX = 200;

function _inputHistoryStorageKey() {
  const ws = String(activeWorkspace || "__default__").trim() || "__default__";
  return `codelet_input_history_v1:${ws}`;
}

function loadInputHistory() {
  try {
    const raw = localStorage.getItem(_inputHistoryStorageKey());
    if (!raw) return [];
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? arr.filter((x) => typeof x === "string" && x.trim()) : [];
  } catch (_) {
    return [];
  }
}

function recordInputHistory(text) {
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (clean.length < 2 || clean.length > 140 || clean.startsWith("/")) return;
  try {
    const list = loadInputHistory().filter((item) => item !== clean);
    list.unshift(clean);
    if (list.length > INPUT_HISTORY_MAX) list.length = INPUT_HISTORY_MAX;
    localStorage.setItem(_inputHistoryStorageKey(), JSON.stringify(list));
  } catch (_) {}
}

function matchInputHistoryPrefix(prefix, historyList) {
  const raw = String(prefix || "");
  if (raw.trim().length < 2 || raw.includes("\n") || raw.lstrip?.()?.startsWith?.("/") || raw.trimStart().startsWith("/")) {
    return "";
  }
  const low = raw.toLowerCase();
  for (const item of historyList || []) {
    if (typeof item !== "string" || item.length <= raw.length) continue;
    if (item.toLowerCase().startsWith(low)) {
      return item.slice(raw.length);
    }
  }
  return "";
}

function takeNextPredictionChunk(suffix) {
  const s = String(suffix || "");
  if (!s) return "";
  // English word / identifier / punctuation chunk
  const en = s.match(/^(\s*[A-Za-z0-9_./:-]+[\s,.;:!?]*)/);
  if (en && en[1]) return en[1];
  // Chinese / CJK phrase up to punctuation or 3 chars
  const zh = s.match(/^(\s*[^\sA-Za-z0-9]{1,3}[，。、；：！？,\s]?)/);
  if (zh && zh[1]) return zh[1];
  return s.slice(0, 1);
}

function advanceInlineSuffix(prevBase, prevSuffix, newVal) {
  if (!prevSuffix || !newVal || newVal.length <= prevBase.length) return "";
  if (!newVal.startsWith(prevBase)) return "";
  const typed = newVal.slice(prevBase.length);
  if (prevSuffix.startsWith(typed) && typed.length < prevSuffix.length) {
    return prevSuffix.slice(typed.length);
  }
  return "";
}

function _isCaretAtEnd(inp) {
  if (!inp) return false;
  const len = (inp.value || "").length;
  return inp.selectionStart === len && inp.selectionEnd === len;
}

function extractReplySuggestion(assistantText) {
  const raw = String(assistantText || "").trim();
  if (!raw) return "";
  // Strip fenced code blocks so code comments/examples never trigger suggestions.
  const noCode = raw.replace(/```[\s\S]*?```/g, "").replace(/~~~[\s\S]*?~~~/g, "").trim();
  if (!noCode) return "";
  const tail = noCode.slice(-450);

  // 1. Explicit Chinese reply cue: 回复「继续修」 / 回一句『执行』 / 说"确认" / 输入 `继续`
  const zhCue = /(?:回复|回一句|回个|输入|发送|说(?:一声|个|一句)?|敲|打)\s*(?:「([^」]{1,24})」|『([^』]{1,24})』|“([^”]{1,24})”|"([^"]{1,24})"|`([^`]{1,24})`|'([^']{1,24})')/g;
  let m;
  let firstCue = "";
  while ((m = zhCue.exec(tail)) !== null) {
    const cand = (m[1] || m[2] || m[3] || m[4] || m[5] || m[6] || "").trim();
    if (!cand || /^https?:\/\//i.test(cand) || /[\\/]/.test(cand) && !cand.startsWith("/")) continue;
    firstCue = cand;
    break;
  }
  if (firstCue) return firstCue;

  // 2. Explicit English reply cue: reply "proceed" / say 'yes' / type `continue`
  const enCue = /\b(?:reply|say|type|send)\s+(?:"([^"]{1,28})"|'([^']{1,28})'|`([^`]{1,28})`)/i.exec(tail);
  if (enCue) {
    const cand = (enCue[1] || enCue[2] || enCue[3] || "").trim();
    if (cand && !/^https?:\/\//i.test(cand)) return cand;
  }

  // 3. Common end-of-turn confirmation questions (check last 3 non-empty lines).
  const lastLines = tail.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).slice(-3).join(" ");
  const asksConfirm = /[?？]\s*$/.test(lastLines)
    || /(?:确认后|确认的话|认可的话|没问题的话|如果可以)/.test(lastLines);
  if (!asksConfirm) return "";

  if (/(?:提交并推送|commit\s+and\s+push)/i.test(lastLines)) return "提交并推送吧";
  if (/(?:要我推送|需要推送|是否推送|推送到\s*`?origin|push\s+to\s+origin)/i.test(lastLines)) return "推送吧";
  if (/(?:要我提交|需要提交|是否提交|本地提交)/.test(lastLines)) return "提交吧";
  if (/(?:要继续吗|是否继续|继续吗[?？]|shall\s+i\s+continue)/i.test(lastLines)) return "继续";
  if (/(?:(?:要不要|要|需要|是否)我.*?(?:改|修|做|加|补|写|列|压缩|整理|执行|实施|实现|开始|处理|发版)|确认后.*?(?:执行|开始|实施)|want\s+me\s+to\s+(?:fix|apply|implement|proceed|do)|shall\s+i\s+(?:proceed|apply|implement|fix))/i.test(lastLines)) {
    return "确认，按你说的做吧";
  }
  return "";
}

function _renderGhostUI() {
  const ghost = $("input-ghost");
  const ghostPrefix = $("input-ghost-prefix");
  const ghostTxt = $("input-ghost-text");
  const ghostHint = $("input-ghost-hint");
  const inp = $("input");
  const wrap = inp?.closest?.(".input-ghost-wrap");
  if (!ghost || !ghostTxt || !inp) return;

  const val = inp.value || "";
  const postActive = Boolean(ghostSuggestion && !val && !busy);
  const inlineActive = Boolean(
    !postActive
    && inlineGhostSuffix
    && val
    && val === inlineGhostBase
    && !inputIsComposing
    && _isCaretAtEnd(inp)
  );
  const active = postActive || inlineActive;

  ghost.classList.toggle("hidden", !active);
  ghost.classList.toggle("is-inline", inlineActive);
  if (wrap) wrap.classList.toggle("has-ghost", active);
  if (!active) return;

  if (inlineActive) {
    if (ghostPrefix) ghostPrefix.textContent = val;
    ghostTxt.textContent = inlineGhostSuffix;
    if (ghostHint) {
      ghostHint.innerHTML = "<kbd>Tab</kbd>";
    }
    ghost.scrollTop = inp.scrollTop;
  } else {
    if (ghostPrefix) ghostPrefix.textContent = "";
    ghostTxt.textContent = ghostSuggestion;
    if (ghostHint) {
      ghostHint.innerHTML = currentLang === "en"
        ? "<kbd>Tab</kbd> fill"
        : "<kbd>Tab</kbd> 填入";
    }
    ghost.scrollTop = 0;
  }
}

function setGhostSuggestion(text, source = "reply") {
  if (!inputPredictionCfg.enabled && source !== "reply") return;
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (!clean) return;
  // Priority: reply > pred > llm
  const rank = { reply: 3, pred: 2, llm: 1 };
  if (ghostSuggestion && (rank[source] || 0) < (rank[ghostSource] || 0)) return;
  const inp = $("input");
  if (inp && inp.value.trim()) return;
  ghostSuggestion = clean;
  ghostSource = source;
  _renderGhostUI();
}

function clearGhostSuggestion() {
  ghostSuggestion = "";
  ghostSource = "";
  _renderGhostUI();
}

function clearInlineGhost({ abortPending = true } = {}) {
  if (abortPending) {
    clearTimeout(_inlinePredTimer);
    _inlinePredTimer = null;
    if (_inlinePredAbort) {
      try { _inlinePredAbort.abort(); } catch (_) {}
      _inlinePredAbort = null;
    }
    _inlinePredSeq += 1;
  }
  inlineGhostSuffix = "";
  inlineGhostBase = "";
  inlineGhostSource = "";
  _renderGhostUI();
}

function setInlineGhost(base, suffix, source = "history") {
  const inp = $("input");
  if (!inp || inp.value !== base || !suffix || inputIsComposing || !_isCaretAtEnd(inp)) return;
  inlineGhostBase = base;
  inlineGhostSuffix = suffix;
  inlineGhostSource = source;
  _renderGhostUI();
}

function scheduleInlinePrediction() {
  clearTimeout(_inlinePredTimer);
  _inlinePredTimer = null;
  if (_inlinePredAbort) {
    try { _inlinePredAbort.abort(); } catch (_) {}
    _inlinePredAbort = null;
  }

  const inp = $("input");
  if (!inp || busy || inputIsComposing || !inputPredictionCfg.enabled) {
    clearInlineGhost({ abortPending: false });
    return;
  }
  const val = inp.value || "";
  const menuOpen = !$("slash-menu")?.classList.contains("hidden");
  if (!val || menuOpen || val.trimStart().startsWith("/") || !_isCaretAtEnd(inp)) {
    clearInlineGhost({ abortPending: false });
    return;
  }

  // Smoothly preserve suffix when user types the exact leading chars of current suggestion
  const advanced = advanceInlineSuffix(inlineGhostBase, inlineGhostSuffix, val);
  if (advanced) {
    setInlineGhost(val, advanced, inlineGhostSource);
    return;
  }

  // L0: Instant local workspace history prefix match (0ms)
  const histSuffix = matchInputHistoryPrefix(val, loadInputHistory());
  if (histSuffix) {
    setInlineGhost(val, histSuffix, "history");
    return;
  }

  clearInlineGhost({ abortPending: false });

  // L2: Debounced mid-typing AI suffix completion
  if (!inputPredictionCfg.inline_ai_enabled || val.trim().length < 4 || val.length > 400) return;
  // Skip when actively typing an `@file` token at the end
  if (/(?:^|\s)@[^\s]*$/.test(val)) return;

  const seq = ++_inlinePredSeq;
  const snapshotVal = val;
  const snapshotSid = activeSession || "";
  _inlinePredTimer = setTimeout(async () => {
    const cur = $("input");
    if (!cur || cur.value !== snapshotVal || busy || inputIsComposing || !_isCaretAtEnd(cur) || seq !== _inlinePredSeq) {
      return;
    }
    const ctrl = new AbortController();
    _inlinePredAbort = ctrl;
    try {
      const res = await workspaceFetch("/api/input/predict", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: snapshotSid, prefix: snapshotVal }),
        signal: ctrl.signal,
      });
      if (!res.ok) return;
      const data = await res.json();
      if (seq !== _inlinePredSeq || ctrl.signal.aborted) return;
      const suffix = String((data && data.suffix) || "");
      if (suffix) {
        setInlineGhost(snapshotVal, suffix, "ai");
      }
    } catch (_) {
      // AbortError or network timeout -- stay silent
    } finally {
      if (_inlinePredAbort === ctrl) _inlinePredAbort = null;
    }
  }, 380);
}

function acceptInlineGhost({ wordOnly = false } = {}) {
  const inp = $("input");
  if (!inp || !inlineGhostSuffix || inp.value !== inlineGhostBase) return;
  const chunk = wordOnly ? takeNextPredictionChunk(inlineGhostSuffix) : inlineGhostSuffix;
  if (!chunk) return;
  const remaining = inlineGhostSuffix.slice(chunk.length);
  const nextVal = inp.value + chunk;
  inp.value = nextVal;
  inp.style.height = "auto";
  inp.style.height = Math.min(inp.scrollHeight, 220) + "px";
  inp.focus();
  inp.setSelectionRange(nextVal.length, nextVal.length);
  updateComposerTokens();
  updateQueueSendBtn();
  if (remaining) {
    setInlineGhost(nextVal, remaining, inlineGhostSource);
  } else {
    clearInlineGhost();
  }
}

function acceptGhostSuggestion({ sendNow = false } = {}) {
  const text = ghostSuggestion;
  const inp = $("input");
  if (!text || !inp) return;
  clearGhostSuggestion();
  clearInlineGhost();
  clearNextStepSuggestions();
  inp.value = text;
  inp.style.height = "auto";
  inp.style.height = Math.min(inp.scrollHeight, 220) + "px";
  updateComposerTokens();
  updateQueueSendBtn();
  if (sendNow) {
    submit();
  } else {
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
  }
}

function clearNextStepSuggestions() {
  clearGhostSuggestion();
  clearInlineGhost();
  const dock = $("next-steps-dock");
  if (!dock) return;
  dock.innerHTML = "";
  dock.classList.add("hidden");
}
$("input-ghost-hint")?.addEventListener("click", (e) => {
  e.preventDefault();
  e.stopPropagation();
  if (inlineGhostSuffix) acceptInlineGhost({ wordOnly: false });
  else acceptGhostSuggestion({ sendNow: false });
});

function renderNextStepSuggestions(items) {
  const dock = $("next-steps-dock");
  if (!dock) return;
  dock.innerHTML = "";
  if (!Array.isArray(items) || !items.length) {
    dock.classList.add("hidden");
    return;
  }
  dock.appendChild(el("span", "ns-lbl", currentLang === "en" ? "Next:" : "下一步："));
  items.slice(0, 3).forEach((item) => {
    const btn = el("button", "next-step-chip", item.label || (currentLang === "en" ? "Continue" : "继续"));
    btn.type = "button";
    const fullPrompt = String(item.prompt || "");
    btn.title = fullPrompt + (currentLang === "en"
      ? "\n(Click to fill composer · Shift+Click to send immediately)"
      : "\n（点击填入输入框微调 · Shift+点击直接发送）");
    btn.addEventListener("click", (e) => {
      clearNextStepSuggestions();
      const sendNow = Boolean(e.shiftKey || e.ctrlKey || e.metaKey);
      triggerProactivePrompt(fullPrompt, "", !sendNow);
      if (!sendNow) {
        const inp = $("input");
        if (inp) {
          inp.focus();
          inp.setSelectionRange(inp.value.length, inp.value.length);
        }
      }
    });
    dock.appendChild(btn);
  });
  const dismiss = el("button", "ns-dismiss", "×");
  dismiss.type = "button";
  dismiss.title = currentLang === "en" ? "Dismiss suggestions" : "收起建议";
  dismiss.addEventListener("click", clearNextStepSuggestions);
  dock.appendChild(dismiss);
  dock.classList.remove("hidden");
}
$("input")?.addEventListener("input", () => {
  if (($("input")?.value || "").trim()) {
    clearGhostSuggestion();
    const dock = $("next-steps-dock");
    if (dock) {
      dock.innerHTML = "";
      dock.classList.add("hidden");
    }
  }
});

function renderInlineNudges(items) {
  document.querySelectorAll(".inline-nudges-bar").forEach((n) => n.remove());
  if (!Array.isArray(items) || !items.length) return;
  const bar = el("div", "inline-nudges-bar");
  items.forEach((n) => {
    const row = el("div", "inline-nudge" + (n.level === "warn" ? " warn" : ""));
    row.appendChild(el("span", "in-msg", n.message || ""));
    if (n.action_label && (n.action_prompt || n.action_slash)) {
      const act = el("button", "btn ghost sm", n.action_label);
      act.type = "button";
      act.addEventListener("click", () => {
        row.remove();
        triggerProactivePrompt(n.action_prompt || "", n.action_slash || "", false);
      });
      row.appendChild(act);
    }
    const x = el("button", "ns-dismiss", "×");
    x.type = "button";
    x.addEventListener("click", () => {
      row.remove();
      if (!bar.children.length) bar.remove();
    });
    row.appendChild(x);
    bar.appendChild(row);
  });
  transcript.appendChild(bar);
  if (atBottom()) scroll();
}

async function loadWorkspacePulse() {
  const box = $("workspace-pulse");
  if (!box) return;
  try {
    const r = await (await workspaceFetch("/api/autonomy/pulse")).json();
    if (!r.ok || !r.enabled || !r.pulse) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const p = r.pulse;
    box.innerHTML = "";
    const head = el("div", "ws-pulse-head");
    head.appendChild(el("span", "ws-pulse-title", `⚡ 工作区脉搏 · ${p.workspace_name || ""}`));
    const metaParts = [];
    if (p.git_branch) metaParts.push(`分支 ${p.git_branch}`);
    if (p.dirty_count > 0) metaParts.push(`${p.dirty_count} 处未提交改动`);
    else if (p.git_branch) metaParts.push("工作区干净");
    if (p.attention_sessions && p.attention_sessions.length) metaParts.push(`${p.attention_sessions.length} 个托管会话待关注`);
    if (p.failed_schedules && p.failed_schedules.length) metaParts.push(`${p.failed_schedules.length} 个定时任务异常`);
    head.appendChild(el("span", "ws-pulse-meta", metaParts.join(" · ")));
    box.appendChild(head);
    if (Array.isArray(p.actions) && p.actions.length) {
      const acts = el("div", "ws-pulse-acts");
      p.actions.forEach((a) => {
        const b = el("button", "next-step-chip", a.label || "");
        b.type = "button";
        b.addEventListener("click", () => triggerProactivePrompt(a.prompt || "", a.slash || "", false));
        acts.appendChild(b);
      });
      box.appendChild(acts);
    }
    box.classList.remove("hidden");
  } catch (_) {
    box.classList.add("hidden");
  }
}

// ---------- Phase 3: Cockpit Autonomy Audit Card ----------
function renderCockpitAutonomyAudit(audit) {
  const card = $("ckAutonomyCard");
  if (!card) return;
  if (!audit || typeof audit !== "object") {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  const total = Number(audit.total || 0);
  if ($("ckAutoTotal")) $("ckAutoTotal").textContent = `${total} 条`;
  if ($("ckAutoAllow")) $("ckAutoAllow").textContent = String(audit.ai_allowed || 0);
  if ($("ckAutoMem")) $("ckAutoMem").textContent = String(audit.memory_allowed || 0);
  if ($("ckAutoEsc")) $("ckAutoEsc").textContent = String(audit.escalated_to_human || 0);
  if ($("ckAutoOps")) {
    const ops = Number(audit.checkpoints || 0) + Number(audit.stuck_interventions || 0) + Number(audit.verify_runs || 0);
    $("ckAutoOps").textContent = String(ops);
  }
  const listEl = $("ckAutoList");
  if (!listEl) return;
  listEl.innerHTML = "";
  const recent = Array.isArray(audit.recent) ? audit.recent.slice(0, 6) : [];
  if (!recent.length) {
    listEl.appendChild(el("div", "muted", "本会话暂无自主决策记录"));
    return;
  }
  recent.forEach((e) => {
    const row = el("div", "ck-auto-row");
    const badge = el("span", "ck-auto-badge " + (e.decision === "allow" || e.decision === "passed" ? "ok" : (e.decision === "deny" || e.decision === "failed" ? "err" : "warn")), e.decision || e.kind || "op");
    const txt = el("span", "ck-auto-txt", `${e.tool ? e.tool + " · " : ""}${e.reason || ""}`);
    row.appendChild(badge);
    row.appendChild(txt);
    listEl.appendChild(row);
  });
}

// ---------- Phase 4: Auto-Reflect Proposal & Watcher Alert Cards ----------
function _reflectTargetPath(scope, key) {
  const safeKey = String(key || "lesson").trim() || "lesson";
  return scope === "inv" ? `~/.codelet/experience/${safeKey}.md` : `.codelet/experience/${safeKey}.md`;
}

function renderReflectProposal(proposal) {
  if (!proposal || !proposal.key) return;
  const state = {
    id: proposal.id || "",
    key: String(proposal.key || ""),
    scope: String(proposal.scope || "dom").toLowerCase() === "inv" ? "inv" : "dom",
    category: String(proposal.category || "workflow"),
    cue: String(proposal.cue || ""),
    lesson: String(proposal.lesson || ""),
    evidence: String(proposal.evidence || "auto-reflect"),
    confidence: String(proposal.confidence || "medium"),
    workspace: String(proposal.workspace || ""),
    existing: proposal.existing || null,
  };
  let expanded = false;
  let editing = false;

  const pill = el("div", "reflect-pill");
  const bar = el("div", "reflect-bar");
  const scopeBadge = el("span", "rf-scope-badge" + (state.scope === "inv" ? " inv" : ""), state.scope.toUpperCase());
  const keyEl = el("code", "rf-key", state.key);
  const prevEl = el("span", "rf-preview", state.lesson || state.cue);
  prevEl.title = `${state.cue}\n${state.lesson}`;

  const barActs = el("div", "rf-bar-acts");
  const toggleBtn = el("button", "rf-mini-btn", "展开");
  toggleBtn.type = "button";
  const quickAcceptBtn = el("button", "rf-mini-btn primary", state.existing ? "更新入库" : "入库");
  quickAcceptBtn.type = "button";
  const dismissBtn = el("button", "ns-dismiss", "×");
  dismissBtn.type = "button";
  dismissBtn.title = "忽略此建议";
  barActs.append(toggleBtn, quickAcceptBtn, dismissBtn);
  bar.append(el("span", null, "🧠"), scopeBadge, keyEl, prevEl, barActs);
  pill.appendChild(bar);

  const detail = el("div", "reflect-detail hidden");
  pill.appendChild(detail);

  const syncHeader = () => {
    scopeBadge.textContent = state.scope.toUpperCase();
    scopeBadge.classList.toggle("inv", state.scope === "inv");
    keyEl.textContent = state.key;
    prevEl.textContent = state.lesson || state.cue;
    toggleBtn.textContent = expanded ? "收起" : "展开";
  };

  const renderDone = (res) => {
    pill.innerHTML = "";
    const row = el("div", "reflect-done-row");
    row.appendChild(el("span", "rf-ok", "✓"));
    row.appendChild(el("span", null, `${res.existed ? "已更新" : "已入库"} ${String(res.scope || state.scope).toUpperCase()}`));
    row.appendChild(el("code", null, res.key || state.key));
    row.appendChild(el("span", "rf-done-path mono", `→ ${res.display_path || _reflectTargetPath(res.scope || state.scope, res.key || state.key)}`));

    const viewBtn = el("button", "rf-mini-btn", "查看");
    viewBtn.type = "button";
    viewBtn.onclick = () => {
      openMarkdownReader({
        title: `${String(res.scope || state.scope).toUpperCase()} 经验卡 · ${res.key || state.key}`,
        subtitle: res.display_path || res.path || "",
        markdown: res.markdown || `**触发场景**：${state.cue}\n\n**经验规则**：${state.lesson}`,
        filename: `${res.key || state.key}.md`,
      });
    };

    const undoBtn = el("button", "rf-mini-btn", "撤销");
    undoBtn.type = "button";
    undoBtn.onclick = async () => {
      undoBtn.disabled = true;
      try {
        const u = await (await workspaceFetch("/api/autonomy/reflect/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            workspace: state.workspace || activeWorkspace,
            key: res.key || state.key,
            scope: res.scope || state.scope,
            previous_markdown: res.previous_markdown ?? null,
          }),
        })).json();
        if (u.ok) {
          showToast(u.message || "已撤销入库", { level: "info" });
          pill.remove();
        } else {
          undoBtn.disabled = false;
          showToast("撤销失败: " + (u.message || u.error || ""), { level: "warn" });
        }
      } catch (err) {
        undoBtn.disabled = false;
        showToast("撤销失败: " + err.message, { level: "warn" });
      }
    };
    row.append(viewBtn, undoBtn);
    pill.appendChild(row);
    refreshAutonomyInbox({ silent: true });
  };

  const doAccept = async (triggerBtn) => {
    if (triggerBtn) triggerBtn.disabled = true;
    quickAcceptBtn.disabled = true;
    try {
      const r = await (await workspaceFetch("/api/autonomy/reflect/accept", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ proposal: state, workspace: state.workspace || activeWorkspace }),
      })).json();
      if (r.ok) {
        renderDone(r);
      } else {
        if (triggerBtn) triggerBtn.disabled = false;
        quickAcceptBtn.disabled = false;
        showToast("入库失败: " + (r.message || r.error || ""), { level: "warn" });
      }
    } catch (err) {
      if (triggerBtn) triggerBtn.disabled = false;
      quickAcceptBtn.disabled = false;
      showToast("入库失败: " + err.message, { level: "warn" });
    }
  };

  const doDismiss = () => {
    pill.remove();
    workspaceFetch("/api/autonomy/reflect/dismiss", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: state.id, key: state.key }),
    }).then(() => refreshAutonomyInbox({ silent: true })).catch(() => {});
  };

  const renderDetail = () => {
    detail.innerHTML = "";
    const metaRow = el("div", "rf-meta-row");
    const seg = el("div", "rf-scope-seg");
    [["dom", "DOM · 项目级"], ["inv", "INV · 跨项目"]].forEach(([sc, lbl]) => {
      const b = el("button", "rf-scope-opt" + (state.scope === sc ? " active" : ""), lbl);
      b.type = "button";
      b.onclick = () => {
        state.scope = sc;
        syncHeader();
        renderDetail();
      };
      seg.appendChild(b);
    });
    const pathEl = el("span", "rf-path mono", `写入：${_reflectTargetPath(state.scope, state.key)}`);
    metaRow.append(seg, pathEl);
    detail.appendChild(metaRow);

    if (state.existing) {
      detail.appendChild(el("div", "rf-warn", `注意：已存在同名卡片 (${String(state.existing.scope || "").toUpperCase()} · ${state.existing.display_path || ""})，采纳将覆盖更新。`));
    }

    if (editing) {
      const form = el("div", "rf-edit-form");
      const kLbl = document.createElement("label");
      kLbl.appendChild(document.createTextNode("卡片标识 (kebab-case)"));
      const kIn = document.createElement("input");
      kIn.className = "mono";
      kIn.value = state.key;
      kIn.oninput = () => {
        state.key = kIn.value.trim();
        pathEl.textContent = `写入：${_reflectTargetPath(state.scope, state.key)}`;
        syncHeader();
      };
      kLbl.appendChild(kIn);

      const cLbl = document.createElement("label");
      cLbl.appendChild(document.createTextNode("触发场景"));
      const cIn = document.createElement("input");
      cIn.value = state.cue;
      cIn.oninput = () => { state.cue = cIn.value; };
      cLbl.appendChild(cIn);

      const lLbl = document.createElement("label");
      lLbl.appendChild(document.createTextNode("经验规则"));
      const lIn = document.createElement("textarea");
      lIn.value = state.lesson;
      lIn.oninput = () => { state.lesson = lIn.value; syncHeader(); };
      lLbl.appendChild(lIn);

      form.append(kLbl, cLbl, lLbl);
      detail.appendChild(form);
    } else {
      const cueLine = el("div", "rf-field-line");
      cueLine.append(el("b", null, "触发场景："), document.createTextNode(state.cue));
      const lesLine = el("div", "rf-field-line");
      lesLine.append(el("b", null, "经验规则："), document.createTextNode(state.lesson));
      detail.append(cueLine, lesLine);
    }

    const acts = el("div", "pc-acts");
    const editBtn = el("button", "rf-mini-btn", editing ? "完成编辑" : "编辑");
    editBtn.type = "button";
    editBtn.onclick = () => { editing = !editing; renderDetail(); };
    const okBtn = el("button", "rf-mini-btn primary", state.existing ? "更新并入库" : "采纳并入库");
    okBtn.type = "button";
    okBtn.onclick = () => doAccept(okBtn);
    const skipBtn = el("button", "rf-mini-btn", "忽略");
    skipBtn.type = "button";
    skipBtn.onclick = doDismiss;
    acts.append(editBtn, okBtn, skipBtn);
    detail.appendChild(acts);
  };

  toggleBtn.onclick = () => {
    expanded = !expanded;
    detail.classList.toggle("hidden", !expanded);
    if (expanded) renderDetail();
    syncHeader();
  };
  quickAcceptBtn.onclick = () => doAccept(quickAcceptBtn);
  dismissBtn.onclick = doDismiss;

  transcript.appendChild(pill);
  toggleEmpty();
  if (atBottom()) scroll();
  refreshAutonomyInbox({ silent: true });
}

function renderWatcherAlert(alert) {
  if (!alert) return;
  const card = el("div", "proactive-card watcher-card");
  const head = el("div", "pc-head");
  const wsTag = alert.workspace ? ` · ${alert.workspace.split(/[\\/]/).filter(Boolean).pop() || alert.workspace}` : "";
  head.appendChild(el("span", "pc-title", `👁 观察器预研告警 · ${alert.watcher_name || "watcher"}${wsTag}`));
  card.appendChild(head);
  card.appendChild(el("div", "pc-line", alert.diagnosis || alert.summary || ""));
  if (alert.excerpt) {
    card.appendChild(el("pre", "pc-pre mono", alert.excerpt));
  }
  const acts = el("div", "pc-acts");
  if (alert.suggested_prompt) {
    const runBtn = el("button", "btn primary sm", "一键排查处理");
    runBtn.type = "button";
    runBtn.addEventListener("click", () => {
      card.remove();
      triggerProactivePrompt(alert.suggested_prompt, "", false);
    });
    acts.appendChild(runBtn);
  }
  const skipBtn = el("button", "btn ghost sm", "忽略");
  skipBtn.type = "button";
  skipBtn.addEventListener("click", () => card.remove());
  acts.appendChild(skipBtn);
  card.appendChild(acts);
  transcript.appendChild(card);
  toggleEmpty();
  if (atBottom()) scroll();
}

function renderAutonomyWatchers(watchers) {
  const box = $("st-auto-watchers-list");
  if (!box) return;
  box.innerHTML = "";
  const list = Array.isArray(watchers) ? watchers : [];
  if (!list.length) {
    box.appendChild(el("div", "st-hint", "暂无观察器规则（点击右上角「+ 添加观察器」监听日志报错或分支变更）"));
    return;
  }
  list.forEach((w) => {
    const row = el("div", "st-auto-item");
    const info = el("div", "st-auto-item-info");
    info.appendChild(el("code", "mono", `${w.name || w.id} (${w.kind || "log_pattern"})`));
    info.appendChild(el("small", "", w.kind === "git_branch" ? "监听工作区 Git 分支切换" : `${w.path || ""} · 匹配 /${w.pattern || "ERROR"}/`));
    const del = el("button", "btn ghost sm", "删除");
    del.type = "button";
    del.addEventListener("click", async () => {
      const r = await (await workspaceFetch(`/api/autonomy/watchers/${encodeURIComponent(w.id)}`, { method: "DELETE" })).json();
      if (r.ok) renderAutonomyWatchers(r.watchers || []);
    });
    row.appendChild(info);
    row.appendChild(del);
    box.appendChild(row);
  });
}

function _syncWatcherFormKind() {
  const kind = $("st-w-kind")?.value || "log_pattern";
  const isLog = kind === "log_pattern";
  $("st-w-path")?.classList.toggle("hidden", !isLog);
  $("st-w-pattern")?.classList.toggle("hidden", !isLog);
}
$("st-w-kind")?.addEventListener("change", _syncWatcherFormKind);
$("st-auto-watch-add")?.addEventListener("click", () => {
  const form = $("st-auto-watch-form");
  if (!form) return;
  form.classList.toggle("hidden");
  if (!form.classList.contains("hidden")) {
    _syncWatcherFormKind();
    $("st-w-name")?.focus();
  }
});
$("st-w-cancel")?.addEventListener("click", () => {
  $("st-auto-watch-form")?.classList.add("hidden");
});
$("st-w-save")?.addEventListener("click", async () => {
  const name = ($("st-w-name")?.value || "").trim() || "应用报错监控";
  const kind = ($("st-w-kind")?.value || "log_pattern").trim();
  const path = ($("st-w-path")?.value || "").trim();
  const pattern = ($("st-w-pattern")?.value || "").trim() || "ERROR|Traceback|CRITICAL|FAILED";
  if (kind === "log_pattern" && !path) {
    setAutonomyFeedback("✕ 请填写要监听的日志文件路径", "err");
    $("st-w-path")?.focus();
    return;
  }
  try {
    const r = await (await workspaceFetch("/api/autonomy/watchers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, kind, path, pattern, enabled: true }),
    })).json();
    if (r.ok) {
      renderAutonomyWatchers(r.watchers || []);
      if ($("st-w-name")) $("st-w-name").value = "";
      if ($("st-w-path")) $("st-w-path").value = "";
      $("st-auto-watch-form")?.classList.add("hidden");
      setAutonomyFeedback(`✓ 已添加观察器「${r.watcher.name}」`, "ok");
    } else {
      setAutonomyFeedback("✕ " + (r.error || "添加失败"), "err");
    }
  } catch (err) {
    setAutonomyFeedback("✕ 添加观察器失败: " + err.message, "err");
  }
});

// ---------- Batch 3 & 4: Autonomy Inbox, Goals Board, Inline Checkpoints, Supervisor Override & Workspace Profile ----------
const _minimizedApprovals = new Map();

function _minimizeActiveApproval() {
  if (!_approvalActive) return;
  const ev = _approvalActive;
  _minimizedApprovals.set(ev.id, ev);
  $("modal")?.classList.add("hidden");
  _approvalActive = null;
  if (_approvalQueue.length > 0) _renderApprovalItem(_approvalQueue.shift());
  else restoreApprovalFocus();
  showToast("审批已收起到顶栏「自治收件箱」，可随时继续处理", { level: "info" });
  refreshAutonomyInbox({ silent: true });
}

function _enqueueBgApproval(ev) {
  if (!ev || !ev.id) return;
  _minimizedApprovals.set(ev.id, ev);
  const wsTag = ev.workspace_name ? `[${ev.workspace_name}] ` : "";
  showToast(`🔔 ${wsTag}后台会话请求审批：${ev.tool || "tool"}（请打开顶栏收件箱处理）`, { level: "warn" });
  refreshAutonomyInbox({ silent: true });
}

function attachInlineCheckpoint(cp) {
  if (!cp || !cp.id) return;
  const host = current?.body;
  if (!host || host.querySelector(`[data-cp-id="${CSS.escape(cp.id)}"]`)) return;
  const btn = el("button", "msg-cp-btn", `↩ 回滚本轮前 (${cp.id})`);
  btn.type = "button";
  btn.dataset.cpId = cp.id;
  btn.title = cp.label || "一键回滚到本轮 AI 修改之前的工作区状态";
  btn.addEventListener("click", async () => {
    const ok = await askConfirm({
      title: "回滚到本轮修改前",
      message: `确认将工作区回滚到检查点 ${cp.id}？本轮之后未提交的改动将被还原。`,
      okText: "确认回滚",
      danger: true,
    });
    if (!ok) return;
    btn.disabled = true;
    try {
      const r = await (await workspaceFetch("/api/autonomy/checkpoints/rollback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: cp.id }),
      })).json();
      if (r.ok) {
        showToast("✓ " + (r.message || "已回滚工作区"), { level: "ok" });
        loadGitChanges();
        if (typeof loadAutonomySettings === "function") loadAutonomySettings();
      } else {
        btn.disabled = false;
        showToast("✕ " + (r.message || "回滚失败"), { level: "warn" });
      }
    } catch (err) {
      btn.disabled = false;
      showToast("✕ 回滚失败: " + err.message, { level: "warn" });
    }
  });
  host.appendChild(btn);
}

function renderSupervisorDeniedCard(ev) {
  if (!ev) return;
  const card = el("div", "proactive-card reflect-card");
  const head = el("div", "pc-head");
  head.appendChild(el("span", "pc-title", `🤖 AI 审批官已拦截 · ${ev.tool || "tool"} (${ev.risk || "risk"})`));
  card.appendChild(head);
  card.appendChild(el("div", "pc-line", `拦截理由：${ev.reason || "存在风险"}`));
  if (ev.preview) card.appendChild(el("pre", "pc-pre mono", String(ev.preview).slice(0, 500)));
  const acts = el("div", "pc-acts");
  const overrideBtn = el("button", "btn primary sm", "我确认安全，继续执行");
  overrideBtn.type = "button";
  overrideBtn.addEventListener("click", () => {
    card.remove();
    triggerProactivePrompt(`我已人工核对刚才被 AI 审批官拦截的 ${ev.tool || "工具"} 操作并确认安全，请继续执行该步骤。`, "", false);
  });
  const dismissBtn = el("button", "btn ghost sm", "知道了");
  dismissBtn.type = "button";
  dismissBtn.addEventListener("click", () => card.remove());
  acts.appendChild(overrideBtn);
  acts.appendChild(dismissBtn);
  card.appendChild(acts);
  transcript.appendChild(card);
  toggleEmpty();
  if (atBottom()) scroll();
}

// Changes panel quick checkpoints dropdown
$("git-cp-btn")?.addEventListener("click", async (e) => {
  e.stopPropagation();
  const menu = $("git-cp-menu");
  if (!menu) return;
  const opening = menu.classList.contains("hidden");
  if (!opening) { menu.classList.add("hidden"); return; }
  menu.innerHTML = '<div class="muted" style="padding:6px 8px;font-size:12px;">加载检查点…</div>';
  menu.classList.remove("hidden");
  try {
    const r = await (await workspaceFetch("/api/autonomy/checkpoints")).json();
    const cps = (r && r.ok && Array.isArray(r.checkpoints)) ? r.checkpoints.slice(0, 6) : [];
    menu.innerHTML = "";
    if (!cps.length) {
      menu.appendChild(el("div", "muted", "暂无自动检查点"));
      return;
    }
    cps.forEach((cp) => {
      const item = el("button", "pl-more-item");
      item.type = "button";
      item.appendChild(el("span", null, `${cp.id} · ${(cp.label || "").slice(0, 22)}`));
      item.appendChild(el("span", "ia-state", "回滚"));
      item.onclick = async () => {
        menu.classList.add("hidden");
        const ok = await askConfirm({
          title: "回滚到检查点",
          message: `确认将当前工作区回滚到 ${cp.id}？`,
          okText: "确认回滚",
          danger: true,
        });
        if (!ok) return;
        const rr = await (await workspaceFetch("/api/autonomy/checkpoints/rollback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id: cp.id }),
        })).json();
        showToast(rr.ok ? ("✓ " + (rr.message || "已回滚")) : ("✕ " + (rr.message || "回滚失败")), { level: rr.ok ? "ok" : "warn" });
        if (rr.ok) loadGitChanges();
      };
      menu.appendChild(item);
    });
  } catch (_) {
    menu.innerHTML = '<div class="muted" style="padding:6px 8px;font-size:12px;">读取失败</div>';
  }
});
document.addEventListener("click", (e) => {
  if (!e.target.closest("#git-cp-btn") && !e.target.closest("#git-cp-menu")) {
    $("git-cp-menu")?.classList.add("hidden");
  }
});

// Automation panel subtabs: Schedules vs Background Goals
function switchTasksSubtab(which) {
  const isGoals = which === "goals";
  $("auto-tab-sched")?.classList.toggle("active", !isGoals);
  $("tasks-tab-goals")?.classList.toggle("active", isGoals);
  $("auto-sched-view")?.classList.toggle("hidden", isGoals);
  $("tasks-goals-view")?.classList.toggle("hidden", !isGoals);
  if (isGoals) loadGoalsBoard();
  else loadSchedules();
}
$("auto-tab-sched")?.addEventListener("click", () => switchTasksSubtab("sched"));
$("tasks-tab-goals")?.addEventListener("click", () => switchTasksSubtab("goals"));
$("goals-new-toggle")?.addEventListener("click", () => {
  $("goals-create-form")?.classList.toggle("hidden");
  if (!$("goals-create-form")?.classList.contains("hidden")) $("goal-prompt")?.focus();
});
$("goal-cancel-btn")?.addEventListener("click", () => $("goals-create-form")?.classList.add("hidden"));
$("goals-refresh")?.addEventListener("click", () => loadGoalsBoard());
$("goal-start-btn")?.addEventListener("click", async () => {
  const errEl = $("goal-form-err");
  const prompt = ($("goal-prompt")?.value || "").trim();
  const title = ($("goal-title")?.value || "").trim();
  const budget_usd = Number($("goal-budget")?.value || 2.0);
  const max_turns = Number($("goal-turns")?.value || 40);
  if (!prompt) {
    if (errEl) { errEl.textContent = "请填写后台目标指令"; errEl.classList.remove("hidden"); }
    return;
  }
  errEl?.classList.add("hidden");
  try {
    const r = await (await workspaceFetch("/api/autonomy/goals", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, prompt, budget_usd, max_turns }),
    })).json();
    if (!r.ok) {
      if (errEl) { errEl.textContent = r.error || "启动失败（请先在设置中启用后台自主目标）"; errEl.classList.remove("hidden"); }
      return;
    }
    if ($("goal-title")) $("goal-title").value = "";
    if ($("goal-prompt")) $("goal-prompt").value = "";
    $("goals-create-form")?.classList.add("hidden");
    showToast(`🎯 已启动后台目标：${r.goal?.title || ""}`, { level: "ok" });
    loadGoalsBoard();
    refreshAutonomyInbox({ silent: true });
  } catch (err) {
    if (errEl) { errEl.textContent = "启动失败: " + err.message; errEl.classList.remove("hidden"); }
  }
});

async function loadGoalsBoard() {
  const box = $("goals-list");
  if (!box) return;
  try {
    const r = await (await workspaceFetch("/api/autonomy/goals")).json();
    const goals = (r && r.ok && Array.isArray(r.goals)) ? r.goals : [];
    const activeCnt = goals.filter((g) => g.status === "running").length;
    const cntEl = $("tasks-goals-cnt");
    if (cntEl) {
      cntEl.textContent = String(activeCnt);
      cntEl.classList.toggle("hidden", activeCnt === 0);
    }
    box.innerHTML = "";
    if (!goals.length) {
      box.appendChild(el("div", "muted", r?.enabled ? "暂无后台目标任务（点击「+ 新建目标」或输入 /goal 启动）" : "后台目标尚未启用（可在 设置 → 自主与主动 开启）"));
      return;
    }
    goals.forEach((g) => {
      const card = el("div", "goal-card");
      const head = el("div", "goal-card-head");
      head.appendChild(el("span", null, g.title || g.id));
      const stMap = { running: "运行中", completed: "已完成", cancelled: "已取消", interrupted: "已中断" };
      const stCls = g.status === "running" ? "warn" : (g.status === "completed" ? "good" : "err");
      head.appendChild(el("span", `pl-idx-badge ${stCls}`, stMap[g.status] || g.status));
      card.appendChild(head);
      const costStr = g.cost_usd != null ? `$${Number(g.cost_usd).toFixed(3)} / $${Number(g.budget_usd || 0).toFixed(2)}` : `预算 $${Number(g.budget_usd || 0).toFixed(2)}`;
      const turnsStr = g.turns_used != null ? `${g.turns_used}/${g.max_turns || 40} 轮` : `最多 ${g.max_turns || 40} 轮`;
      const meta = el("div", "goal-card-meta mono");
      meta.appendChild(el("span", null, costStr));
      meta.appendChild(el("span", null, turnsStr));
      if (g.attention) meta.appendChild(el("span", "err", "⚠ 待审批"));
      card.appendChild(meta);
      const acts = el("div", "goal-card-acts");
      if (g.session_id) {
        const viewBtn = el("button", "ck-mini-btn", "查看会话");
        viewBtn.type = "button";
        viewBtn.onclick = () => send({ type: "resume", id: g.session_id });
        acts.appendChild(viewBtn);
      }
      if (g.status === "running") {
        const cancelBtn = el("button", "ck-mini-btn", "取消");
        cancelBtn.type = "button";
        cancelBtn.onclick = async () => {
          await workspaceFetch(`/api/autonomy/goals/${encodeURIComponent(g.id)}/cancel`, { method: "POST" });
          loadGoalsBoard();
          refreshAutonomyInbox({ silent: true });
        };
        acts.appendChild(cancelBtn);
      }
      card.appendChild(acts);
      box.appendChild(card);
    });
    if (typeof renderMainAutomationsGoals === "function") {
      renderMainAutomationsGoals(goals, Boolean(r?.enabled));
    }
  } catch (_) {}
}

// ---------- Main Stage View Router, Wide Automations Workspace & Sandboxed Plugin App Bridge ----------
// (State vars declared near top of inspector section so bootstrap/applyTheme never hit TDZ.)

function _collectHostThemeTokens() {
  const root = document.documentElement;
  const cs = getComputedStyle(root);
  const mode = root.getAttribute("data-theme")
    || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  const vars = ["--bg", "--panel", "--panel-2", "--text", "--muted", "--faint", "--border", "--accent", "--ok", "--warn", "--err"];
  const tokens = { mode };
  vars.forEach((k) => {
    const v = cs.getPropertyValue(k).trim();
    if (v) tokens[k] = v;
  });
  return tokens;
}

function broadcastThemeToPluginApps() {
  const tokens = _collectHostThemeTokens();
  for (const [iframe] of _sandboxedAppFrames.entries()) {
    if (!iframe.isConnected) {
      _sandboxedAppFrames.delete(iframe);
      continue;
    }
    try {
      iframe.contentWindow?.postMessage({ type: "codelet_theme", tokens }, "*");
    } catch (_) {}
  }
}

window.addEventListener("message", async (e) => {
  const d = e.data;
  if (!d || typeof d !== "object") return;
  let matchedFrame = null;
  let matchedMeta = null;
  for (const [iframe, meta] of _sandboxedAppFrames.entries()) {
    if (!iframe.isConnected) {
      _sandboxedAppFrames.delete(iframe);
      continue;
    }
    if (iframe.contentWindow && e.source === iframe.contentWindow) {
      matchedFrame = iframe;
      matchedMeta = meta;
      break;
    }
  }
  if (!matchedFrame || !matchedMeta) return;

  if (d.type === "codelet_app_ready") {
    try {
      matchedFrame.contentWindow?.postMessage({ type: "codelet_theme", tokens: _collectHostThemeTokens() }, "*");
    } catch (_) {}
    return;
  }
  if (d.type === "codelet_rpc" && d.id) {
    const pid = matchedMeta.panelId;
    if (String(d.method || "").trim() === "host/notify") {
      const msg = String((d.params && d.params.message) || "").trim();
      const rawLvl = String((d.params && d.params.level) || "info").trim();
      const lvl = rawLvl === "error" ? "err" : rawLvl === "success" ? "ok" : rawLvl;
      if (msg && typeof showToast === "function") showToast(msg, { level: lvl });
      try {
        matchedFrame.contentWindow?.postMessage({ type: "codelet_rpc_result", id: d.id, payload: { ok: true } }, "*");
      } catch (_) {}
      return;
    }
    let payload = { ok: false, error: "RPC failed" };
    try {
      const resp = await workspaceFetch(`/api/panels/${encodeURIComponent(pid)}/rpc`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          method: String(d.method || ""),
          params: d.params && typeof d.params === "object" ? d.params : {},
        }),
      });
      payload = await resp.json();
    } catch (err) {
      payload = { ok: false, error: String(err) };
    }
    try {
      matchedFrame.contentWindow?.postMessage({ type: "codelet_rpc_result", id: d.id, payload }, "*");
    } catch (_) {}
    if (payload && payload.ui_action === "open_chat") {
      setMainView("chat");
    }
  }
});

async function loadSandboxedPluginApp(panelId, { force = false } = {}) {
  const key = "plugin:" + panelId;
  const pane = document.querySelector(`.insp-pane[data-pane="${CSS.escape(key)}"]`);
  const body = pane?.querySelector(".plugin-pane-body");
  if (!body) return;
  if (!force && _loadedAppPanels.has(panelId) && body.querySelector("iframe.pl-app-frame")) {
    broadcastThemeToPluginApps();
    return;
  }
  pane?.querySelector(".pl-refresh-btn")?.classList.add("spinning");
  try {
    const r = await workspaceFetch(`/api/panels/${encodeURIComponent(panelId)}/app`);
    const data = await r.json();
    if (!data || !data.ok || !data.html) {
      body.innerHTML = "";
      body.appendChild(el("div", "note error", (data && data.error) || "Failed to load plugin app."));
      return;
    }
    body.innerHTML = "";
    body.classList.add("is-app-host");
    const iframe = document.createElement("iframe");
    iframe.className = "pl-app-frame";
    iframe.setAttribute("sandbox", "allow-scripts");
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.title = panelId;
    iframe.srcdoc = String(data.html);
    _sandboxedAppFrames.set(iframe, { panelId });
    _loadedAppPanels.add(panelId);
    body.appendChild(iframe);
  } catch (err) {
    body.innerHTML = "";
    body.appendChild(el("div", "note error", String(err)));
  } finally {
    pane?.querySelector(".pl-refresh-btn")?.classList.remove("spinning");
  }
}

function _restoreMountedPluginPaneToInspector() {
  if (!_mountedPluginPaneId) return;
  const key = "plugin:" + _mountedPluginPaneId;
  const pane = $("ms-pl-mount")?.querySelector(`.insp-pane[data-pane="${CSS.escape(key)}"]`);
  const insp = $("inspector");
  if (pane && insp) {
    pane.classList.remove("is-main-stage");
    pane.classList.toggle("active", activeInspectorTab === key);
    insp.appendChild(pane);
  }
  _mountedPluginPaneId = null;
}

function renderSidePluginNav() {
  const host = $("side-plugin-nav");
  if (!host) return;
  const entries = (pluginPanelsMeta || []).filter((p) => p && (p.nav_entry || p.placement === "main"));
  host.innerHTML = "";
  if (!entries.length) {
    host.classList.add("hidden");
    return;
  }
  host.classList.remove("hidden");
  entries.forEach((p) => {
    const viewKey = "plugin:" + p.id;
    const btn = el("button", "side-nav-btn side-plugin-btn" + (activeMainView === viewKey ? " is-active" : ""));
    btn.type = "button";
    btn.dataset.mainView = viewKey;
    btn.title = p.description || p.title || p.id;
    if (p.icon) {
      btn.appendChild(el("span", "side-pl-ic", p.icon));
    } else {
      const svgWrap = document.createElement("span");
      svgWrap.className = "side-pl-ic";
      svgWrap.innerHTML = _PLUGIN_PANEL_SVG;
      btn.appendChild(svgWrap);
    }
    btn.appendChild(el("span", "side-pl-lbl", p.title || p.id));
    if (p.is_app) btn.appendChild(el("span", "nav-cnt mono", "App"));
    btn.onclick = () => openPluginInMainStage(p.id);
    host.appendChild(btn);
  });
}

function openPluginInMainStage(pid) {
  if (!pid) return;
  setMainView("plugin:" + pid);
}

function dockPluginToInspector(pid) {
  if (!pid) return;
  setMainView("chat");
  openInspector("plugin:" + pid);
}

function setMainView(view) {
  const target = String(view || "chat");
  const mainEl = $("main");
  const hostEl = $("main-stage-host");
  const autoView = $("stage-automations");
  const plView = $("stage-plugin");
  if (!mainEl || !hostEl) return;

  if (_mountedPluginPaneId && target !== "plugin:" + _mountedPluginPaneId) {
    _restoreMountedPluginPaneToInspector();
  }
  activeMainView = target;

  const isChat = target === "chat";
  mainEl.classList.toggle("is-stage-view", !isChat);
  hostEl.classList.toggle("hidden", isChat);
  autoView?.classList.toggle("hidden", target !== "automations");
  plView?.classList.toggle("hidden", !target.startsWith("plugin:"));

  // Highlight active left sidebar nav button
  $("open-automations")?.classList.toggle("is-active", target === "automations");
  document.querySelectorAll("#side-plugin-nav .side-plugin-btn").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.mainView === target);
  });

  if (target === "automations") {
    if (isInspectorOpen() && activeInspectorTab === "schedules") closeInspector();
    if (typeof loadSchedules === "function") loadSchedules();
    if (typeof loadGoalsBoard === "function") loadGoalsBoard();
  } else if (target.startsWith("plugin:")) {
    const pid = target.slice(7);
    const meta = (pluginPanelsMeta || []).find((p) => p.id === pid);
    if (!meta) {
      setMainView("chat");
      return;
    }
    if (isInspectorOpen() && activeInspectorTab === target) closeInspector();
    if ($("ms-pl-icon")) $("ms-pl-icon").textContent = meta.icon || (meta.is_app ? "⚡" : "🧩");
    if ($("ms-pl-title")) $("ms-pl-title").textContent = meta.title || meta.id;
    if ($("ms-pl-desc")) $("ms-pl-desc").textContent = meta.description || (meta.plugin ? `插件 · ${meta.plugin}` : "");
    const badge = $("ms-pl-badge");
    if (badge) {
      badge.textContent = meta.is_app
        ? (currentLang === "en" ? "Sandboxed App" : "沙盒 App")
        : (currentLang === "en" ? "Declarative" : "声明式主栏");
      badge.classList.remove("hidden");
    }
    const dockBtn = $("ms-pl-dock");
    if (dockBtn) {
      dockBtn.classList.toggle("hidden", meta.placement === "main");
      dockBtn.onclick = () => dockPluginToInspector(pid);
    }
    const refBtn = $("ms-pl-refresh");
    if (refBtn) {
      refBtn.onclick = () => requestPluginPanel(pid, null, { forceVisible: true });
    }
    const pane = document.querySelector(`.insp-pane[data-pane="${CSS.escape(target)}"]`);
    const mount = $("ms-pl-mount");
    if (pane && mount) {
      pane.classList.add("is-main-stage", "active");
      mount.innerHTML = "";
      mount.appendChild(pane);
      _mountedPluginPaneId = pid;
      requestPluginPanel(pid, null, { forceVisible: true });
    }
  }
  if (compactLeft && !isChat) dismissDrawer();
}

$("ms-auto-back")?.addEventListener("click", () => setMainView("chat"));
$("ms-pl-back")?.addEventListener("click", () => setMainView("chat"));
$("ms-auto-refresh")?.addEventListener("click", () => {
  if (typeof loadSchedules === "function") loadSchedules();
  if (typeof loadGoalsBoard === "function") loadGoalsBoard();
});

// --- Wide Automations Master-Detail Controller ---

function _msBuildCronFromVisual(freq, timeVal) {
  const [hh, mm] = String(timeVal || "09:00").split(":").map((n) => Math.max(0, parseInt(n, 10) || 0));
  if (freq === "weekdays") return { kind: "cron", expr: `${mm} ${hh} * * 1-5` };
  if (freq === "daily") return { kind: "cron", expr: `${mm} ${hh} * * *` };
  if (freq === "weekly") return { kind: "cron", expr: `${mm} ${hh} * * 0` };
  if (freq === "interval") return { kind: "interval", expr: "14400" };
  if (freq === "once") {
    const dt = new Date(Date.now() + 3600 * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    return { kind: "once", expr: `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(hh)}:${pad(mm)}:00` };
  }
  return null;
}

function _msDetectFreq(kind, expr) {
  if (kind === "interval") return "interval";
  if (kind === "once") return "once";
  const parts = String(expr || "").trim().split(/\s+/);
  if (parts.length === 5 && /^\d+$/.test(parts[0]) && /^\d+$/.test(parts[1])) {
    if (parts[2] === "*" && parts[3] === "*" && parts[4] === "1-5") return "weekdays";
    if (parts[2] === "*" && parts[3] === "*" && parts[4] === "*") return "daily";
    if (parts[2] === "*" && parts[3] === "*" && parts[4] === "0") return "weekly";
  }
  return "custom";
}

function _msSyncFreqButtons(freq) {
  _msFreqPreset = freq;
  document.querySelectorAll("#ms-freq-bar .ms-freq-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.freq === freq);
  });
  const timeEl = $("ms-ed-time");
  if (timeEl) timeEl.classList.toggle("hidden", freq === "interval" || freq === "custom");
}

function _msSyncCronBadge() {
  const b = $("ms-ed-cron-badge");
  const kind = $("ms-ed-kind")?.value || "cron";
  const expr = ($("ms-ed-expr")?.value || "").trim();
  if (b) b.textContent = kind === "cron" ? (expr || "0 9 * * 1-5") : `${kind}: ${expr}`;
}

document.querySelectorAll("#ms-freq-bar .ms-freq-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const f = btn.dataset.freq || "custom";
    _msSyncFreqButtons(f);
    const built = _msBuildCronFromVisual(f, $("ms-ed-time")?.value || "09:00");
    if (built) {
      if ($("ms-ed-kind")) $("ms-ed-kind").value = built.kind;
      if ($("ms-ed-expr")) $("ms-ed-expr").value = built.expr;
    }
    _msSyncCronBadge();
  });
});
$("ms-ed-time")?.addEventListener("change", () => {
  const built = _msBuildCronFromVisual(_msFreqPreset, $("ms-ed-time").value);
  if (built) {
    if ($("ms-ed-kind")) $("ms-ed-kind").value = built.kind;
    if ($("ms-ed-expr")) $("ms-ed-expr").value = built.expr;
    _msSyncCronBadge();
  }
});
$("ms-ed-expr")?.addEventListener("input", () => _msSyncCronBadge());
$("ms-ed-kind")?.addEventListener("change", () => _msSyncCronBadge());

function _msSetAutoSubtab(tab) {
  const isSched = tab !== "goals";
  $("ms-atab-sched")?.classList.toggle("active", isSched);
  $("ms-atab-sched")?.setAttribute("aria-selected", String(isSched));
  $("ms-atab-goals")?.classList.toggle("active", !isSched);
  $("ms-atab-goals")?.setAttribute("aria-selected", String(!isSched));
  $("ms-auto-sched-panel")?.classList.toggle("hidden", !isSched);
  $("ms-auto-goals-panel")?.classList.toggle("hidden", isSched);
  if (!isSched && typeof loadGoalsBoard === "function") loadGoalsBoard();
}
$("ms-atab-sched")?.addEventListener("click", () => _msSetAutoSubtab("sched"));
$("ms-atab-goals")?.addEventListener("click", () => _msSetAutoSubtab("goals"));

function _msOpenNewScheduleForm() {
  _msSetAutoSubtab("sched");
  _msSelectedSchedId = "__new__";
  renderMainAutomationsSchedules(_msSchedCache.jobs, _msSchedCache.pluginJobs);
  $("ms-ed-name")?.focus();
}
$("ms-auto-new")?.addEventListener("click", _msOpenNewScheduleForm);
$("ms-ed-empty-new")?.addEventListener("click", _msOpenNewScheduleForm);

function _msLoadEditorForSelection() {
  const emptyEl = $("ms-ed-empty");
  const cardEl = $("ms-ed-card");
  if (!emptyEl || !cardEl) return;

  const all = [
    ..._msSchedCache.jobs.map((j) => ({ ...j, _plugin: false })),
    ..._msSchedCache.pluginJobs.map((j) => ({ ...j, _plugin: true })),
  ];
  const isNew = _msSelectedSchedId === "__new__";
  const cur = isNew ? null : all.find((x) => x.id === _msSelectedSchedId);
  if (!isNew && !cur) {
    emptyEl.classList.remove("hidden");
    cardEl.classList.add("hidden");
    return;
  }

  emptyEl.classList.add("hidden");
  cardEl.classList.remove("hidden");
  $("ms-ed-err")?.classList.add("hidden");

  const isPlugin = Boolean(cur && cur._plugin);
  $("ms-ed-plugin-note")?.classList.toggle("hidden", !isPlugin);
  $("ms-ed-run")?.classList.toggle("hidden", isNew || isPlugin);
  $("ms-ed-toggle")?.classList.toggle("hidden", isNew || isPlugin);
  $("ms-ed-del")?.classList.toggle("hidden", isNew || isPlugin);
  $("ms-ed-save")?.classList.toggle("hidden", isPlugin);

  if (isNew) {
    if ($("ms-ed-heading")) $("ms-ed-heading").textContent = "新建自动化任务";
    if ($("ms-ed-source")) $("ms-ed-source").textContent = "user";
    if ($("ms-ed-save")) $("ms-ed-save").textContent = "创建任务";
    if ($("ms-ed-name")) $("ms-ed-name").value = "";
    if ($("ms-ed-mode")) $("ms-ed-mode").value = "auto";
    if ($("ms-ed-grace")) $("ms-ed-grace").value = "60";
    if ($("ms-ed-time")) $("ms-ed-time").value = "09:00";
    if ($("ms-ed-kind")) $("ms-ed-kind").value = "cron";
    if ($("ms-ed-expr")) $("ms-ed-expr").value = "0 9 * * 1-5";
    if ($("ms-ed-prompt")) $("ms-ed-prompt").value = "";
    _msSyncFreqButtons("weekdays");
    _msSyncCronBadge();
    $("ms-ed-status-card")?.classList.add("hidden");
  } else {
    if ($("ms-ed-heading")) $("ms-ed-heading").textContent = cur.name || cur.id;
    if ($("ms-ed-source")) $("ms-ed-source").textContent = isPlugin ? `plugin: ${cur.owner || "plugin"}` : "user";
    if ($("ms-ed-save")) $("ms-ed-save").textContent = "保存修改";
    if ($("ms-ed-toggle")) $("ms-ed-toggle").textContent = cur.enabled ? "暂停" : "启用";
    if ($("ms-ed-name")) $("ms-ed-name").value = cur.name || "";
    if ($("ms-ed-mode")) $("ms-ed-mode").value = cur.mode || "auto";
    if ($("ms-ed-grace")) $("ms-ed-grace").value = String(cur.missed_grace_minutes ?? 60);
    const kind = cur.kind || "cron";
    const expr = cur.expr || "";
    if ($("ms-ed-kind")) $("ms-ed-kind").value = kind;
    if ($("ms-ed-expr")) $("ms-ed-expr").value = expr;
    if ($("ms-ed-prompt")) $("ms-ed-prompt").value = cur.prompt || "";
    const detFreq = _msDetectFreq(kind, expr);
    if (kind === "cron") {
      const p = expr.trim().split(/\s+/);
      if (p.length === 5 && /^\d+$/.test(p[0]) && /^\d+$/.test(p[1]) && $("ms-ed-time")) {
        $("ms-ed-time").value = `${String(p[1]).padStart(2, "0")}:${String(p[0]).padStart(2, "0")}`;
      }
    }
    _msSyncFreqButtons(detFreq);
    _msSyncCronBadge();

    const stCard = $("ms-ed-status-card");
    if (stCard) {
      stCard.classList.remove("hidden");
      stCard.innerHTML = "";
      const nextTxt = cur.enabled ? _fmtSchedTime(cur.next_run_at) : "已暂停";
      const lastTxt = cur.last_run_at ? `${_fmtSchedTime(cur.last_run_at)} (${cur.last_status || "ok"})` : "尚未运行";
      const row = el("div", "ms-status-grid mono");
      row.appendChild(el("div", null, `下次触发：${nextTxt}`));
      row.appendChild(el("div", null, `上次运行：${lastTxt}`));
      stCard.appendChild(row);
      if (cur.last_error) stCard.appendChild(el("div", "note error", cur.last_error));
    }
  }

  ["ms-ed-name", "ms-ed-mode", "ms-ed-grace", "ms-ed-time", "ms-ed-kind", "ms-ed-expr", "ms-ed-prompt"].forEach((id) => {
    const inp = $(id);
    if (inp) inp.disabled = isPlugin;
  });
}

function renderMainAutomationsSchedules(jobs, pluginJobs = []) {
  _msSchedCache = { jobs: Array.isArray(jobs) ? jobs : [], pluginJobs: Array.isArray(pluginJobs) ? pluginJobs : [] };
  const all = [
    ..._msSchedCache.jobs.map((j) => ({ ...j, _plugin: false })),
    ..._msSchedCache.pluginJobs.map((j) => ({ ...j, _plugin: true })),
  ];
  const enabledCnt = all.filter((j) => j && j.enabled).length;
  if ($("ms-sched-cnt")) $("ms-sched-cnt").textContent = String(all.length);
  if ($("ms-master-summary")) $("ms-master-summary").textContent = `${enabledCnt} / ${all.length} 启用`;
  if ($("ms-auto-stats")) $("ms-auto-stats").textContent = `共 ${all.length} 个定时任务（${enabledCnt} 启用）`;

  const upcoming = all
    .filter((j) => j.enabled && j.next_run_at)
    .sort((a, b) => Number(a.next_run_at) - Number(b.next_run_at))[0];
  if ($("ms-next-run-lbl")) {
    $("ms-next-run-lbl").textContent = upcoming
      ? `下次触发：${_fmtSchedTime(upcoming.next_run_at)} · ${upcoming.name || upcoming.id}`
      : "";
  }

  if (_msSelectedSchedId !== "__new__" && !all.some((j) => j.id === _msSelectedSchedId)) {
    _msSelectedSchedId = all.length ? all[0].id : null;
  }

  const list = $("ms-sched-list");
  if (list) {
    list.innerHTML = "";
    if (!all.length) {
      list.appendChild(el("div", "muted ms-list-empty", "暂无定时任务，点右上角「＋ 新建自动化」创建。"));
    } else {
      all.forEach((job) => {
        const item = el("div", "ms-sched-item" + (job.id === _msSelectedSchedId ? " is-selected" : "") + (job.enabled ? "" : " is-paused"));
        const head = el("div", "ms-si-head");
        const dot = el("span", "ms-si-dot" + (job.enabled ? " on" : ""));
        head.appendChild(dot);
        head.appendChild(el("span", "ms-si-name", job.name || job.id));
        head.appendChild(el("span", "ms-si-src mono", job._plugin ? (job.owner || "plugin") : (job.mode || "auto")));
        item.appendChild(head);
        item.appendChild(el("div", "ms-si-meta mono", job._plugin ? (job.expr || "") : _schedExprSummary(job)));
        item.onclick = () => {
          _msSelectedSchedId = job.id;
          renderMainAutomationsSchedules(_msSchedCache.jobs, _msSchedCache.pluginJobs);
        };
        list.appendChild(item);
      });
    }
  }
  _msLoadEditorForSelection();
}

$("ms-ed-save")?.addEventListener("click", async () => {
  const errEl = $("ms-ed-err");
  const showErr = (m) => { if (errEl) { errEl.textContent = m; errEl.classList.remove("hidden"); } };
  errEl?.classList.add("hidden");

  const name = ($("ms-ed-name")?.value || "").trim();
  const kind = $("ms-ed-kind")?.value || "cron";
  const expr = ($("ms-ed-expr")?.value || "").trim();
  const prompt = ($("ms-ed-prompt")?.value || "").trim();
  const mode = $("ms-ed-mode")?.value || "auto";
  const grace = Number($("ms-ed-grace")?.value ?? 60);
  if (!name || !expr || !prompt) {
    showErr("请填写任务名称、触发表达式与执行指令。");
    return;
  }
  const btn = $("ms-ed-save");
  btn.disabled = true;
  try {
    const isNew = _msSelectedSchedId === "__new__";
    const url = isNew ? "/api/schedules" : `/api/schedules/${encodeURIComponent(_msSelectedSchedId)}`;
    const method = isNew ? "POST" : "PATCH";
    const resp = await workspaceFetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name, kind, expr, prompt, mode,
        missed_grace_minutes: Number.isFinite(grace) ? grace : 60,
      }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      showErr(data.error || "保存失败，请检查表达式格式。");
      return;
    }
    if (isNew && data.job && data.job.id) _msSelectedSchedId = data.job.id;
    showAppToast(isNew ? `已创建「${name}」` : `已保存「${name}」`, "info");
    await loadSchedules();
  } catch (err) {
    showErr("请求失败：" + err.message);
  } finally {
    btn.disabled = false;
  }
});

$("ms-ed-run")?.addEventListener("click", async () => {
  if (!_msSelectedSchedId || _msSelectedSchedId === "__new__") return;
  const btn = $("ms-ed-run");
  btn.disabled = true;
  try {
    await workspaceFetch(`/api/schedules/${encodeURIComponent(_msSelectedSchedId)}/run`, { method: "POST" });
    showAppToast("已触发立即试跑", "info");
    await loadSchedules();
    if (typeof loadSessions === "function") loadSessions();
  } finally {
    btn.disabled = false;
  }
});

$("ms-ed-toggle")?.addEventListener("click", async () => {
  if (!_msSelectedSchedId || _msSelectedSchedId === "__new__") return;
  const cur = _msSchedCache.jobs.find((j) => j.id === _msSelectedSchedId);
  if (!cur) return;
  await workspaceFetch(`/api/schedules/${encodeURIComponent(cur.id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled: !cur.enabled }),
  });
  await loadSchedules();
});

$("ms-ed-del")?.addEventListener("click", async () => {
  if (!_msSelectedSchedId || _msSelectedSchedId === "__new__") return;
  const cur = _msSchedCache.jobs.find((j) => j.id === _msSelectedSchedId);
  if (!cur) return;
  const ok = await askConfirm({
    title: "删除定时任务",
    message: `确定删除定时任务「${cur.name || cur.id}」吗？`,
    okText: "删除",
    danger: true,
  });
  if (!ok) return;
  await workspaceFetch(`/api/schedules/${encodeURIComponent(cur.id)}`, { method: "DELETE" });
  _msSelectedSchedId = null;
  await loadSchedules();
});

function renderMainAutomationsGoals(goals, enabled) {
  const list = $("ms-goals-list");
  if (!list) return;
  const activeCnt = goals.filter((g) => g.status === "running").length;
  const cntEl = $("ms-goals-cnt");
  if (cntEl) {
    cntEl.textContent = String(activeCnt);
    cntEl.classList.toggle("hidden", activeCnt === 0);
  }
  list.innerHTML = "";
  if (!goals.length) {
    list.appendChild(el("div", "muted ms-list-empty", enabled ? "暂无后台自主目标任务" : "后台目标尚未启用（可在 设置 → 自主能力 中开启）"));
    return;
  }
  goals.forEach((g) => {
    const card = el("div", "goal-card");
    const head = el("div", "goal-card-head");
    head.appendChild(el("span", null, g.title || g.id));
    const stMap = { running: "运行中", completed: "已完成", cancelled: "已取消", interrupted: "已中断" };
    const stCls = g.status === "running" ? "warn" : (g.status === "completed" ? "good" : "err");
    head.appendChild(el("span", `pl-idx-badge ${stCls}`, stMap[g.status] || g.status));
    card.appendChild(head);
    const meta = el("div", "goal-card-meta mono");
    meta.appendChild(el("span", null, g.cost_usd != null ? `$${Number(g.cost_usd).toFixed(3)} / $${Number(g.budget_usd || 0).toFixed(2)}` : `预算 $${Number(g.budget_usd || 0).toFixed(2)}`));
    meta.appendChild(el("span", null, g.turns_used != null ? `${g.turns_used}/${g.max_turns || 40} 轮` : `最多 ${g.max_turns || 40} 轮`));
    card.appendChild(meta);
    const acts = el("div", "goal-card-acts");
    if (g.session_id) {
      const vb = el("button", "ck-mini-btn", "查看会话");
      vb.type = "button";
      vb.onclick = () => send({ type: "resume", id: g.session_id });
      acts.appendChild(vb);
    }
    if (g.status === "running") {
      const cb = el("button", "ck-mini-btn", "取消");
      cb.type = "button";
      cb.onclick = async () => {
        await workspaceFetch(`/api/autonomy/goals/${encodeURIComponent(g.id)}/cancel`, { method: "POST" });
        loadGoalsBoard();
      };
      acts.appendChild(cb);
    }
    card.appendChild(acts);
    list.appendChild(card);
  });
}

$("ms-goal-start")?.addEventListener("click", async () => {
  const errEl = $("ms-goal-err");
  errEl?.classList.add("hidden");
  const prompt = ($("ms-goal-prompt")?.value || "").trim();
  if (!prompt) {
    if (errEl) { errEl.textContent = "请输入目标描述"; errEl.classList.remove("hidden"); }
    return;
  }
  try {
    const r = await (await workspaceFetch("/api/autonomy/goals", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: ($("ms-goal-title")?.value || "").trim(),
        prompt,
        budget_usd: Number($("ms-goal-budget")?.value || 2.0),
        max_turns: Number($("ms-goal-turns")?.value || 40),
      }),
    })).json();
    if (!r || !r.ok) {
      if (errEl) { errEl.textContent = (r && r.error) || "启动失败"; errEl.classList.remove("hidden"); }
      return;
    }
    if ($("ms-goal-title")) $("ms-goal-title").value = "";
    if ($("ms-goal-prompt")) $("ms-goal-prompt").value = "";
    showAppToast("已启动后台目标任务", "info");
    loadGoalsBoard();
  } catch (err) {
    if (errEl) { errEl.textContent = "启动失败：" + err.message; errEl.classList.remove("hidden"); }
  }
});

// Topbar Autonomy Inbox
async function refreshAutonomyInbox({ silent = false } = {}) {
  try {
    const r = await (await workspaceFetch("/api/autonomy/inbox")).json();
    if (!r || !r.ok) return;
    const serverApprovals = Array.isArray(r.pending_approvals) ? r.pending_approvals : [];
    const mergedApprovals = new Map();
    serverApprovals.forEach((a) => { if (a && a.id) mergedApprovals.set(a.id, a); });
    _minimizedApprovals.forEach((a, id) => { if (!mergedApprovals.has(id)) mergedApprovals.set(id, a); });
    const approvals = [...mergedApprovals.values()];
    const runningGoals = (r.goals || []).filter((g) => g.status === "running");
    const alerts = Array.isArray(r.watcher_alerts) ? r.watcher_alerts : [];
    const reflections = Array.isArray(r.reflections) ? r.reflections : [];
    const totalCount = approvals.length + runningGoals.length + alerts.length + reflections.length;
    const badge = $("inbox-badge");
    if (badge) {
      badge.textContent = String(totalCount);
      badge.classList.toggle("hidden", totalCount === 0);
    }
    if (silent && $("inbox-popover")?.classList.contains("hidden")) return;

    const body = $("inbox-body");
    if (!body) return;
    body.innerHTML = "";

    if (approvals.length) {
      const sec = el("div", "inbox-sec");
      sec.appendChild(el("div", "inbox-sec-title", `待处理审批 (${approvals.length})`));
      approvals.forEach((ap) => {
        const item = el("div", "inbox-item warn");
        const h = el("div", "inbox-item-head");
        h.appendChild(el("span", null, `${ap.tool || "tool"}${ap.workspace_name ? ` · ${ap.workspace_name}` : ""}`));
        item.appendChild(h);
        item.appendChild(el("div", "inbox-item-sub mono", String(ap.diff || "").slice(0, 120)));
        const acts = el("div", "inbox-item-acts");
        const openBtn = el("button", "btn primary sm", "立即审批");
        openBtn.type = "button";
        openBtn.onclick = () => {
          $("inbox-popover")?.classList.add("hidden");
          _minimizedApprovals.delete(ap.id);
          showDiff(ap);
        };
        acts.appendChild(openBtn);
        if (ap.session_id && ap.session_id !== activeSession) {
          const jumpBtn = el("button", "btn ghost sm", "切到会话");
          jumpBtn.type = "button";
          jumpBtn.onclick = () => {
            $("inbox-popover")?.classList.add("hidden");
            send({ type: "resume", id: ap.session_id });
          };
          acts.appendChild(jumpBtn);
        }
        item.appendChild(acts);
        sec.appendChild(item);
      });
      body.appendChild(sec);
    }

    if (runningGoals.length) {
      const sec = el("div", "inbox-sec");
      sec.appendChild(el("div", "inbox-sec-title", `运行中后台目标 (${runningGoals.length})`));
      runningGoals.forEach((g) => {
        const item = el("div", "inbox-item");
        item.appendChild(el("div", "inbox-item-head", g.title || g.id));
        item.appendChild(el("div", "inbox-item-sub mono", `已用 ${g.turns_used || 0}/${g.max_turns || 40} 轮 · $${Number(g.cost_usd || 0).toFixed(3)} / $${Number(g.budget_usd || 0).toFixed(2)}`));
        const acts = el("div", "inbox-item-acts");
        if (g.session_id) {
          const vb = el("button", "btn ghost sm", "查看进度");
          vb.type = "button";
          vb.onclick = () => { $("inbox-popover")?.classList.add("hidden"); send({ type: "resume", id: g.session_id }); };
          acts.appendChild(vb);
        }
        const cb = el("button", "btn ghost sm", "取消");
        cb.type = "button";
        cb.onclick = async () => {
          await workspaceFetch(`/api/autonomy/goals/${encodeURIComponent(g.id)}/cancel`, { method: "POST" });
          refreshAutonomyInbox();
        };
        acts.appendChild(cb);
        item.appendChild(acts);
        sec.appendChild(item);
      });
      body.appendChild(sec);
    }

    if (alerts.length) {
      const sec = el("div", "inbox-sec");
      sec.appendChild(el("div", "inbox-sec-title", `观察器告警 (${alerts.length})`));
      alerts.slice(0, 6).forEach((al) => {
        const item = el("div", "inbox-item err");
        const wsNm = al.workspace ? al.workspace.split(/[\\/]/).filter(Boolean).pop() : "";
        item.appendChild(el("div", "inbox-item-head", `${al.watcher_name || "watcher"}${wsNm ? ` · ${wsNm}` : ""}`));
        item.appendChild(el("div", "inbox-item-sub", al.diagnosis || al.summary || ""));
        const acts = el("div", "inbox-item-acts");
        if (al.suggested_prompt) {
          const goBtn = el("button", "btn primary sm", "排查处理");
          goBtn.type = "button";
          goBtn.onclick = () => {
            $("inbox-popover")?.classList.add("hidden");
            if (al.workspace && activeWorkspace && al.workspace.toLowerCase() !== activeWorkspace.toLowerCase()) {
              send({ type: "set_workspace", path: al.workspace });
            }
            setTimeout(() => triggerProactivePrompt(al.suggested_prompt, "", false), 150);
          };
          acts.appendChild(goBtn);
        }
        item.appendChild(acts);
        sec.appendChild(item);
      });
      body.appendChild(sec);
    }

    if (reflections.length) {
      const sec = el("div", "inbox-sec");
      sec.appendChild(el("div", "inbox-sec-title", `待审阅经验建议 (${reflections.length})`));
      reflections.slice(0, 6).forEach((prop) => {
        const item = el("div", "inbox-item");
        const sc = String(prop.scope || "dom").toUpperCase();
        item.appendChild(el("div", "inbox-item-head", `[${sc}] ${prop.key || ""}`));
        item.appendChild(el("div", "inbox-item-sub", prop.lesson || prop.cue || ""));
        const acts = el("div", "inbox-item-acts");
        const okBtn = el("button", "btn primary sm", "采纳入库");
        okBtn.type = "button";
        okBtn.onclick = async () => {
          okBtn.disabled = true;
          try {
            const res = await (await workspaceFetch("/api/autonomy/reflect/accept", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ proposal: prop, workspace: prop.workspace || activeWorkspace }),
            })).json();
            showToast(res.ok ? (res.message || "经验卡已入库") : ("入库失败: " + (res.message || "")), { level: res.ok ? "info" : "warn" });
            refreshAutonomyInbox({ silent: false });
          } catch (err) {
            okBtn.disabled = false;
            showToast("入库失败: " + err.message, { level: "warn" });
          }
        };
        const skipBtn = el("button", "btn ghost sm", "忽略");
        skipBtn.type = "button";
        skipBtn.onclick = async () => {
          await workspaceFetch("/api/autonomy/reflect/dismiss", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: prop.id, key: prop.key }),
          }).catch(() => {});
          refreshAutonomyInbox({ silent: false });
        };
        acts.append(okBtn, skipBtn);
        item.appendChild(acts);
        sec.appendChild(item);
      });
      body.appendChild(sec);
    }

    if (!body.children.length) {
      body.appendChild(el("div", "muted", "暂无待处理审批、经验建议、运行中目标或告警"));
    }
  } catch (_) {}
}

$("inbox-btn")?.addEventListener("click", (e) => {
  e.stopPropagation();
  const pop = $("inbox-popover");
  if (!pop) return;
  const open = pop.classList.toggle("hidden") === false;
  $("inbox-btn").setAttribute("aria-expanded", open ? "true" : "false");
  if (open) refreshAutonomyInbox({ silent: false });
});
$("inbox-refresh")?.addEventListener("click", () => refreshAutonomyInbox({ silent: false }));
document.addEventListener("click", (e) => {
  const wrap = $("inbox-wrap");
  if (wrap && !wrap.contains(e.target)) {
    $("inbox-popover")?.classList.add("hidden");
    $("inbox-btn")?.setAttribute("aria-expanded", "false");
  }
});

// Per-workspace Safety & Runtime Profile in Security Settings
function _readWorkspaceProfilePayload() {
  const payload = {
    python_path: ($("st-wsp-python")?.value || "").trim(),
    verify_command: ($("st-wsp-verify")?.value || "").trim(),
    sandbox_mode: $("st-wsp-sbx")?.value || "",
    tool_preset: $("st-wsp-tool-preset")?.value || "",
    extra_allowed_domains: ($("st-wsp-domains")?.value || "").trim(),
    risk_tier: $("st-wsp-risk-tier")?.value || "standard",
    protected_paths: ($("st-wsp-protected-paths")?.value || "").trim(),
  };
  if ($("st-wsp-sv-cap")) payload.supervisor_level_cap = $("st-wsp-sv-cap").value || "";
  if ($("st-wsp-perm-cap")) payload.permission_mode_cap = $("st-wsp-perm-cap").value || "";
  if ($("st-wsp-confirm-patterns")) payload.confirm_patterns = ($("st-wsp-confirm-patterns").value || "").trim();
  if ($("st-wsp-denied-patterns")) payload.denied_patterns = ($("st-wsp-denied-patterns").value || "").trim();
  if ($("st-wsp-trusted")) payload.trusted = Boolean($("st-wsp-trusted").checked);
  return payload;
}

async function loadWorkspaceProfileSettings() {
  try {
    const r = await (await workspaceFetch("/api/workspace/profile")).json();
    if (!r || !r.ok) return;
    const p = r.profile || {};
    if ($("st-wsp-python")) $("st-wsp-python").value = p.python_path || "";
    if ($("st-wsp-verify")) $("st-wsp-verify").value = p.verify_command || "";
    if ($("st-wsp-sbx")) $("st-wsp-sbx").value = p.sandbox_mode || "";
    if ($("st-wsp-sv-cap")) $("st-wsp-sv-cap").value = p.supervisor_level_cap || "";
    if ($("st-wsp-tool-preset")) $("st-wsp-tool-preset").value = p.tool_preset || "";
    if ($("st-wsp-domains")) $("st-wsp-domains").value = Array.isArray(p.extra_allowed_domains) ? p.extra_allowed_domains.join(", ") : "";
    if ($("st-wsp-risk-tier")) $("st-wsp-risk-tier").value = p.risk_tier || "standard";
    if ($("st-wsp-perm-cap")) $("st-wsp-perm-cap").value = p.permission_mode_cap || "";
    if ($("st-wsp-protected-paths")) $("st-wsp-protected-paths").value = Array.isArray(p.protected_paths) ? p.protected_paths.join(", ") : "";
    if ($("st-wsp-confirm-patterns")) $("st-wsp-confirm-patterns").value = Array.isArray(p.confirm_patterns) ? p.confirm_patterns.join(", ") : "";
    if ($("st-wsp-denied-patterns")) $("st-wsp-denied-patterns").value = Array.isArray(p.denied_patterns) ? p.denied_patterns.join(", ") : "";
    if ($("st-wsp-trusted")) $("st-wsp-trusted").checked = Boolean(p.trusted);
  } catch (_) {}
}
$("st-wsp-save")?.addEventListener("click", async () => {
  const fb = $("st-wsp-feedback");
  if (fb) fb.textContent = "保存中…";
  try {
    const r = await (await workspaceFetch("/api/workspace/profile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(_readWorkspaceProfilePayload()),
    })).json();
    if (fb) fb.textContent = r.ok ? "✓ 已保存并立即应用于当前工作区" : ("✕ " + (r.error || "保存失败"));
  } catch (err) {
    if (fb) fb.textContent = "✕ 保存失败: " + err.message;
  }
});
// Pull inbox badge on boot
setTimeout(() => refreshAutonomyInbox({ silent: true }), 1200);

Activity.init();
