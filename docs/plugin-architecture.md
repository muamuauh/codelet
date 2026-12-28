# 插件架构（P8 / P9）

## 状态：已实现

已建成（`codelet/plugins/`）：`register_tool`（同名覆盖核心工具且卸载自动还原）、
`register_skill` / `register_skills_dir`（捆绑随插件热插拔的 Skill）、
`register_panel`（向 Web Inspector 动态注册专属 UI 面板）、
`provide` / `service`（跨插件共享服务）、
`on_dispose` / `effect`（Cordis 风格可逆副作用清理，卸载或 setup 失败自动回滚）、
`add_system_prompt_section`、`on_user_prompt`（prompt 中间件）、`wrap_tool`
（异步的工具执行中间件）、`register_command`（`/name` 斜杠命令，CLI 与 Web GUI 均已接好），
以及 `ctx.host`（指向运行中的 `AgentLoop`）。

插件支持可选声明 `requires: tuple[str, ...]` 与 `conflicts: tuple[str, ...]`，加载器自动做拓扑排序并检测循环/缺失依赖；每个已挂载插件持有独立的 `PluginHandle`，支持 `agent.mount_plugin()` / `agent.unmount_plugin()` **原地热插拔**（无需重建 `AgentLoop`，卸载上游依赖时自动级联卸载下游插件）。

发现渠道是 entry points（`codelet.plugins`）+ `./.codelet/plugins/` + `~/.codelet/plugins/`
（同时支持单文件 `*.py` 与目录型功能包 `<name>/plugin.py` + `skills/*.md`，即使只放 `skills/*.md`
也会被自动识别为零代码的纯技能包插件），由 settings.json 里的 `plugins` 块筛选与排序；任何插件
出错都被隔离，不会拖垮 agent。**子 agent 会继承**父级的 tool/prompt 中间件、system-prompt 段和命令
（插件注册的工具则通过复制的 registry 一并带过去）。

### 内置插件（随 codelet 发布，但只在显式启用时加载）

`codelet/plugins/builtin/` 下有七个参考实现（其中 `cockpit` 在项目 `.codelet/settings.json` 中默认启用）。它们**绝不会被自动发现** —— 必须在 settings.json 里点名启用：

```json
{"plugins": {"enabled": ["cockpit", "mcp", "sandbox", "rag", "evolve", "memory", "router"],
             "config": {"cockpit": {"balance_ttl_seconds": 300},
                        "mcp": {"servers": {"demo": {"transport": "stdio", "command": ["python", "srv.py"]}}},
                        "sandbox": {"image": "python:3.12-slim", "network": false},
                        "rag": {"inject": false, "top_k": 3},
                        "evolve": {"dir": ".codelet/evolved"},
                        "memory": {"dir": ".codelet/memory", "user_dir": "~/.codelet/memory"},
                        "router": {"llm": false}}}}
```

- **cockpit** —— 实时可观测插件（默认启用）：提供只读工具 `cockpit_status`、配套技能 `session-diagnostics`、服务 `cockpit` 与 `/cockpit` 命令；驱动 Web 右侧 Cockpit 面板展示上下文 5 段环形占用、缓存命中率、TTFT/P95/tok/s 24 轮趋势与跨会话消费统计；卸载时自动通过 `on_dispose` 清理遥测回调。
- **mcp** —— 外部 MCP Server 桥接插件（零额外依赖）：原生支持 `stdio`（单读线程防并发竞态的本地子进程）与 `http`（Streamable HTTP / SSE，后台并发非阻塞握手）JSON-RPC 2.0 协议，自动握手并将外部工具桥接为 `mcp__<server>__<tool>`（遵循 `readOnlyHint` 并支持经 `tool_search` 延迟按需加载），附带 `/mcp` 命令、配套技能 `mcp-usage` 以及动态注册到 Web 右侧栏的 **`MCP` 状态面板**；关闭插件或断开连接时自动终止所有子进程并清理 HTTP 会话。
- **sandbox** —— 新增一个**独立的** `sandbox` 工具，每条命令都在一次性 Docker 容器里执行，
  工作区挂载到 `/workspace`，默认无网络。核心的 `bash`（宿主机）原样保留，由模型按命令自行
  选择用哪个。
- **rag** —— 提供 `search_docs(query, k)` 工具（纯 Python BM25）、配套技能 `workspace-research`、`/rag` 命令，以及可选的 `"inject": true` prompt 中间件。
- **evolve** —— 自进化与 Creator 模式：提供 `create_tool`（单工具热激活）与 **`create_plugin_pack`**（一键生成 `.codelet/plugins/<name>/` 目录型插件包并原地热挂载，配合内置 `plugin-creator` 技能使用）。见下方[自进化](#自进化agent-自己长出工具)。
- **memory** —— 跨会话记忆：提供 `memory` 工具（view / write / delete）、配套技能 `memory-hygiene` 和 `/memory` 命令。见下方[记忆](#记忆下一次会话该知道的少量事实)。
- **router** —— 意图路由：把「只是在问」的一轮设成只读。见下方[意图路由](#意图路由只是在问的时候不改文件)。

## 两层能力集架构（Plugins · Packs / Base Capabilities）

- **底层原子能力层（Tools & Skills）**：内核工具、独立 Skill（支持 `*.md` 与 `<name>/SKILL.md`）以及内置 `skill-creator`；用户可直接通过 `install_skill` 或 `/install <github-url>` 安装新 Skill 并自动热重载。
- **上层插件打包层（Plugins）**：将一组相关的 `Tools + Skills + Commands + Middleware` 打包为可热插拔的功能包。独立 Skill 也可通过在 frontmatter 中写 `plugin: <name>` 挂靠到指定插件，随该插件启停；不写归属字段的新安装 Skill 默认归入 `Standalone · Project` 或 `Standalone · Global`（支持可选 `category:` 标签）。

## 自进化：Agent 自己长出工具

**evolve** 插件把插件系统闭环了：不再由人来写插件文件，而是 **agent 自己**在撞上能力缺口时写一个，
并且立刻生效。

**流程。** 插件注册唯一一个元工具 `create_tool`，它绑定在运行中的 `AgentLoop` 上（通过
`ctx.host` 拿到）。当模型带着 `name` / `description` / `parameters`（一个 JSON-schema 对象）/
`code`（一段以 `params` 字典为输入的 Python 函数体）调用它时：

1. **校验名字**：必须是全新的 snake_case 标识符；核心工具受保护，不允许被临场发挥覆盖掉。
2. **渲染成一个完整、可读的插件模块** —— 一个包住所写函数体的 `Tool` 子类，加一个模块级
   `PLUGIN` —— 并先 `compile()` 一遍，把语法错误挡在落盘之前。
3. **写入 evolved 目录**（默认 `.codelet/evolved/<name>.py`）。
4. **调用 `host.activate_plugin_file(path)`**：加载这一个文件并应用到**运行中的** registry，
   合并它带来的 prompt 段 / 中间件 / 命令，然后重建 system prompt —— 于是这个新工具在 agent
   的**下一轮**就能调用，无需重启。

启动时插件会重新加载 evolved 目录下的每个文件，所以自建的工具**跨会话持久**。`/evolve` 可以列出
它们。每个 evolved 文件都是一个普通的插件模块，你可以随时阅读、修改、挪进 `.codelet/plugins/`
或直接删掉。

在 Web GUI 里侧栏会实时刷新：任何一轮如果改变了工具集，服务端就推送一帧新的 `tools`，于是刚造出来
的工具（连同它的启用/禁用复选框）立即出现，不需要重连。

**安全边界。** 自己写的代码是在进程内、以完整权限运行的，所以这个插件是**选择性开启**的
（内置，但只在 `plugins.enabled` 里点名时才加载），默认关闭。在 **ASK** 模式下，`create_tool`
会把**生成的源码**通过常规的 diff 审批流程先展示出来（它在 `_DIFF_CONFIRM_TOOLS` 里），由人过目
之后才会写入并加载。evolved 目录默认被 git 忽略 —— 想长期保留某个工具，请有意识地把它复制进仓库。
出问题的 evolved 工具是被隔离的：语法错误会回报给模型让它自己改，运行时异常会被捕获并作为工具错误
返回，启动时导入失败的文件只会打一条警告然后跳过，不会让 agent 崩溃。

```
用户： "统计一下 README.md 的词频"
Agent → create_tool(name="word_freq", parameters={... "path" ...},
                    code="import collections, re; ...; return ...")
        ← "Created and activated tool 'word_freq'. It is now available…"
Agent → word_freq(path="README.md")   # 下一轮直接调用
```

## 记忆：下一次会话该知道的少量事实

codelet 里有三种「记住」，容易混：

| | 记什么 | 活多久 | 在哪 |
|---|---|---|---|
| 会话历史 | 整段对话 | 为了 `/resume` | `persistence/session.py` |
| 压缩摘要 | 当前会话的有损摘要 | 只在本次会话里 | `context.py` |
| **记忆** | 少量有类型的事实 | **跨会话** | 这个插件 |

**存储。** 一条记忆一个 markdown 文件，带一小段 front matter（`key` / `type` / `description` /
`source` / `updated`），正文写事实本身、为什么成立、怎么用。`type` 是 user（用户是谁、怎么工作）/
feedback（对做法的纠正或偏好）/ project（关于这个代码库的事实）/ reference（外部资料在哪）。
`type: user` 默认存到用户目录（所有项目共享），其余存在项目的 `.codelet/memory/`（默认被 git 忽略）。

**几个取舍：**

- **索引每次从文件现算，不单独存**，所以不会和文件不一致；手工编辑、删除文件就是修改记忆的正当方式。
- **系统提示词里只放索引**，一条一行（和 skill 一样）；正文用 `view` 按需读。所以 `description`
  必须写事实本身（「Tests are named check_*.py here」），而不是标题（「Test naming」）——下次会话
  不点开时，只看得到这一行。
- **索引在会话开始时读一次，写入后不重建**：系统提示词保持稳定，而本次会话里模型本来就知道自己
  刚写了什么。
- **写入按 key 覆盖**，纠正会替换旧条目，而不是再堆一条近似的；key 已存在时沿用它原来的目录。
  ASK 模式下每次写入和删除都走和 `write_file` 一样的 diff 审批（工具声明 `confirm_in_ask = True`）。
- **像密钥的内容拒绝写入**：记忆是明文文件，项目的记忆目录可能被提交。

**评测**（[evals/memory/two_session.py](../evals/memory/two_session.py)）：5 个场景，每个是两次会话
——会话 1 做一件事，然后用户纠正一条项目约定（测试文件命名、报告放哪、文件头、用 logging 不用
print、只用标准库）；会话 2 是一个全新的 agent，做一件适用这条约定的事，由脚本判定是否照做。会话 2
在两份工作区里各跑一次：保留会话 1 的文件（贴近真实），和重置成原始文件（只有记忆能带过去）。
claude-haiku-4-5，每个场景重复 2 次：

| | 保留会话 1 的文件 | 干净工作区 | 会话 1 存下了记忆 |
|---|---|---|---|
| 不开记忆 | 2/10 | 1/10 | — |
| 开记忆（第一版提示） | 8/10 | 7/10 | 6/10 |
| **开记忆（最终版）** | **9/10** | **10/10** | **10/10** |

第一版的瓶颈不在「想起来」而在「想到要记」：存下了的场景，会话 2 全部照做；两条纠正
（用 logging、只用标准库）agent 改完代码就结束了，一条都没记。把「用户刚纠正你时，先记下来再去改」
写进 `memory` 工具自己的描述（而不只是系统提示词末尾的规则）之后，存下率从 6/10 到 10/10。
局限：场景少、合成的、只用了一个模型；「不开记忆」时会话 1 的文件本身也能带出约定，这正是要分两种
工作区跑的原因。

## 意图路由：只是在问的时候不改文件

每轮用户输入先分成五类：问答 / 规划 / 不明确 / 修改 / 执行命令。前三类这一轮**只读**：
没声明自己只读的工具一律拒绝，拒绝信息让模型「说明要改什么、请用户确认」；用户回一句
「好的 / 改吧 / go ahead」，下一轮就恢复。修改和执行命令两类，和没有路由时完全一样。

**只在有把握时才收紧。** 规则判不了的一轮保持原样，所以分错最多多一轮确认，永远不会比
没有路由更弱。默认只用规则（免费、即时、可测）；`"llm": true` 时，规则判不了的那几轮再问
一次 `compact_model`。

**先修了一个漏洞。** 要做「只读」，先得让只读真的只读：原来 PLAN 模式拦截的是一张写死的
名单（`bash` / `write_file` / `edit_file`），于是插件带来的会写的工具——`sandbox`（工作区
以可写方式挂进容器）、`create_tool`、`memory`——在一个叫「只读」的模式里畅通无阻。现在改成
**白名单**：工具自己声明 `read_only`（或按调用判断的 `is_read_only(params)`：`bash` 只放行
单条、不带重定向和串联的只读命令，`memory` 只放行 view），没声明的一律当作会写。这条对 PLAN
模式和路由的只读轮同时生效；副作用是 PLAN 模式现在能跑 `ls`、`git status` 这类命令了。

**评测**（[evals/intent/](../evals/intent/)）：

分类：160 条请求（自己写、自己标注——本地会话里没有真实数据），五类各 32 条，每类一半做
开发集（用来改规则）、一半做测试集（只用来报数）。最看重两个数：「误拦」——该改的被设成只读；
「保护」——该只读的真的只读了。

| | 误拦 | 保护 | 规则判不了 |
|---|---|---|---|
| 规则，开发集（按它改过规则） | 1/32 | 46/48 | 3/80 |
| **规则，测试集** | **2/32** | **41/48** | 7/80 |
| 规则 + 模型兜底，测试集 | 2/32 | 46/48 | 0/80（调了 7 次模型） |

照开发集改规则时，开发集的保护率从 27/48 升到 43/48，测试集只从 28/48 升到 32/48，误拦还多
了一条——这是只用测试集报数的原因。测试集上的两条误拦：「Could you make load_settings return a
dataclass?」被当成问答，「看看 CI 为什么失败」被当成不明确。

端到端（[unasked_edits.py](../evals/intent/unasked_edits.py)）：一个带 bug 的小仓库，8 个提问 /
规划类请求（好几个在诱导「顺手修了」）和 4 个真要改的请求，claude-haiku-4-5，各跑 2 次：

| | 只是提问时文件被改了 | 真要改时改成了 |
|---|---|---|
| 不开路由 | 1/16 | 8/8 |
| 开路由 | 0/16 | 8/8 |

**结论和取舍：** 收益是真的但不大——这个模型在这组题上很少擅自改文件（16 次里 1 次）；路由的
价值在于**保证**：一轮被判成提问，机制上就改不了，而且不妨碍真要改的请求。按「收益不明显就不
默认开启」的原则，路由保持默认关闭。「Why would divide(1, 0) crash?」这种带排障词的提问会被当成
执行命令放行，这是规则的已知局限。

## 最小可用插件

丢一个文件到 `.codelet/plugins/audit.py` 即可：

```python
from codelet.plugins import PluginContext

class AuditPlugin:
    name = "audit"
    def setup(self, ctx: PluginContext) -> None:
        ctx.add_system_prompt_section("An audit plugin is logging every tool call.")
        async def wrap(name, tool_input, call_next):
            print(f"[audit] {name} {tool_input}")
            return await call_next()
        ctx.wrap_tool(wrap)

PLUGIN = AuditPlugin()   # 加载器找的就是模块级的 PLUGIN
```

在 settings.json 里启用/编排（可选 —— 没有 `enabled` 时，被发现的插件默认全部加载）：
`{"plugins": {"enabled": ["audit"], "config": {"audit": {}}}}`。

## 插件能贡献什么

插件就是一个小对象，拿到 `PluginContext` 之后按需注册下面这些：

| 贡献 | `ctx` 上的 API | 用来做什么 | 状态 |
|---|---|---|---|
| 工具 | `ctx.register_tool(tool)` | RAG 的 `search_docs`、sandbox 执行器 | 已实现 |
| 覆盖工具 | 同上（同名即替换） | 用受限实现替掉某个核心工具 | 已实现 |
| 工具中间件 | `ctx.wrap_tool(fn)` | 审计、脱敏、执行路由 | 已实现 |
| Prompt 中间件 | `ctx.on_user_prompt(fn)` | RAG 上下文注入、护栏 | 已实现 |
| System-prompt 段 | `ctx.add_system_prompt_section(text)` | 把插件能力讲给模型听 | 已实现 |
| 斜杠命令 | `ctx.register_command(name, fn)` | `/rag`、`/evolve` | 已实现 |
| 插件配置 | `ctx.config` | 来自 `settings.json` 的该插件配置 | 已实现 |
| 运行中的 loop | `ctx.host` | 会话中途热加载（自进化用它） | 已实现 |
| 每轮策略 | `ctx.on_turn(fn)` | 意图路由：决定这一轮是否只读 | 已实现 |
| LLM provider | `ctx.register_provider(name, factory)` | 接新的模型后端 | **未实现** |

```python
# codelet/plugins/base.py
class Plugin(Protocol):
    name: str
    def setup(self, ctx: "PluginContext") -> None: ...
```

> 注意：早期方案里设想过一个 `shutdown()` 生命周期钩子（用来销毁容器、释放索引），
> 目前**没有实现**；需要清理的插件请自己在工具内部处理。

## 发现与启用

`codelet/plugins/loader.py` 里的 `discover_plugins()` 按顺序收集：

1. **Entry points** —— `importlib.metadata.entry_points(group="codelet.plugins")`，
   也就是可以 `pip install` 的第三方插件。
2. **本地文件** —— `.codelet/plugins/*.py`（项目级）和 `~/.codelet/plugins/*.py`（用户级），
   每个文件暴露一个 `PLUGIN` 对象 —— 和 skills / commands 的加载方式一致。

随后 `apply_plugins()` 用 `settings.json` 做筛选和排序：

```json
{"plugins": {"enabled": ["sandbox", "rag"], "config": {"sandbox": {"image": "python:3.12"}}}}
```

`enabled` 如果存在，就同时是**白名单和加载顺序**；不存在时，被发现的插件全部加载。内置插件是
例外：它们只在 `enabled` 里被点名时才加载（一个 sandbox 悄无声息地把 `bash` 换掉会很难受）。
未知的、加载失败的插件只打一条警告然后跳过 —— 绝不让 agent 崩溃（和 hooks / 压缩是同一套契约）。

## 与核心的集成点（改动都很小、很局部）

- `AgentLoop.__init__`：registry 建好之后调用 `apply_plugins(self.registry, ..., host=self)`，
  它会逐个执行 `plugin.setup(ctx)`；贡献的工具直接落进 `self.registry`，中间件和 prompt 段则
  挂在 loop 上。
- `AgentLoop.activate_plugin_file(path)`：加载单个插件文件并应用到**运行中**的 loop，然后重建
  system prompt。这是自进化的入口。
- `build_system_prompt`：接收额外的 `sections` 并追加进去（RAG 能力说明、sandbox 提示等）。
- `run_async` 的 prompt 路径：在把用户消息入队之前跑一遍 `on_user_prompt` 中间件
  （相当于 shell `UserPromptSubmit` hook 的 Python 版）。
- `_dispatch_one`：把 `tool.aexecute` 包进 `wrap_tool` 中间件链 —— 审计器在这里观察执行。
  原有的 shell hooks 保持不变；插件中间件是它在进程内更强的兄弟。
- 子 agent 通过 `inherit_plugins_from(parent)` 按引用继承父级已应用的插件（和 skills / hooks 一样）。
- `Tool.confirm_in_ask`：工具声明为 True 时，ASK 模式下只要它的 `preview_diff` 返回了 diff，就要等
  用户批准——插件工具不必让核心知道自己的名字就能接入审批（`memory` 用的就是它）。
- `Tool.read_only` / `Tool.is_read_only(params)`：工具声明自己是否只读。PLAN 模式和路由的只读轮
  只放行声明了只读的工具——白名单，不是黑名单。
- `AgentLoop._decide_turn`：每轮用户输入进来时问一遍插件的 `on_turn` 策略（第一个给出结论的生效，
  出错的跳过），结果在 `_dispatch_one` 里对整轮生效。

## 两个内置插件是怎么落地的

**sandbox。** `register_tool` 一个名为 `sandbox` 的独立工具（**不是**覆盖 `bash`），内部用
`docker run --rm` 起一次性容器，工作区绑定挂载到 `/workspace`，默认 `--network none`，复用了
SWE-bench 那套已经跑通的 Docker 管路。`add_system_prompt_section` 告诉模型这个工具存在、以及
"每次调用都是全新容器"这一约束，由模型自己决定哪条命令该进沙箱。配置项：镜像、网络开关。

**rag。** `register_tool` 一个 `search_docs(query, k)`，在本地索引（对文件按行块切分后做 BM25，
纯 Python，无外部服务）上检索；`register_command("rag", ...)` 提供 `/rag` 重建索引并报告统计；
`on_user_prompt` 中间件在开启 `inject` 时把 top-k 片段作为上下文前置（有长度上限）。索引与
检索后端都在插件配置里，核心一点都不用知道。

## 测试与安全边界

- **单元测试**：一个假插件同时注册工具 + prompt 段 + `wrap_tool`，验证 loop 三者都生效；一个
  故意抛异常的插件会被跳过并只打警告。
- **隔离性**：中间件顺序是确定的；插件抛异常绝不会杀掉一整轮对话。
- **信任边界**：插件运行的是任意 Python 代码（和 hooks 一样）。启用必须在 `settings.json` 里显式
  写明，发现机制按项目选择性开启 —— 这条边界要在文档里讲清楚。自进化把这条边界推得更远，所以它
  额外加了 ASK 模式源码审批和核心工具保护，见上文。

## 可逆热插拔与声明式插件设置（Web / 桌面设置中心）

后续在 Web 与 Windows 桌面工作台中进一步补齐了生产级插件生命周期与可视化配置能力：

- **可逆句柄 `PluginHandle` + 依赖级联卸载**：每个通过 `AppliedPlugins.mount_instance()` 挂载的插件都会把新增工具、被覆写的旧工具快照、Skills、命令、面板、中间件、`TurnPolicy` 与 `disposers` 记入 `PluginHandle`。调用 `AgentLoop.mount_plugin()` / `unmount_plugin()` 时，直接在当前 `AgentLoop` 上原地挂载或回滚卸载（包括恢复被覆写的工具与关闭 MCP 子进程），无需重启会话。
- **缓存命中率影响**：纯面板 / 命令 / 策略型插件（如 `cockpit`、`router`）热插拔后 `tools` Schema 与 `system prompt` 文本逐字节不变，对 Prompt Cache **零失效**；增删工具或 prompt 段的插件（如 `rag`、`memory`、`sandbox`、`evolve`、`mcp`）仅在切换后的紧接 1 轮触发前缀重缓存，下一轮即恢复高命中率。`rag` 的自动注入走 `prompt_middleware` 拼在最新一条用户消息里，不破坏历史前缀缓存。
- **声明式 `settings_schema` 自动渲染表单**：插件可在对象/类上声明可选的 `settings_schema = [...]`（支持 `boolean` / `string` / `number` / `select` / `json`），设置中心（**设置 → 插件 → 具体插件**）会自动渲染对应开关与表单，保存至 `~/.codelet/settings.json` 的 `plugins.config.<name>` 并在插件已启用时原地热重载；未声明 schema 的插件自动提供 JSON 配置编辑器兜底。

## 插件 API v2：运行时能力与界面定制

v2 在 `PluginContext` 上补齐了"插件能主动做事"和"插件能改外观"两类能力，实现集中在
`codelet/plugins/runtime.py`，宿主侧钩子在 `AgentLoop.plugin_*` 与 Web `Connection._wire_plugin_host`。
完整 API 参考与示例写在内置技能 `plugin-creator` 里（随桌面版打包；桌面版不带 Python 源码，
所以那份技能就是给 Agent 看的权威文档）。

| 能力 | API | 说明 |
| :--- | :--- | :--- |
| 特性探测 | `ctx.api_version` / `ctx.has(cap)` / `min_api_version` | 插件可声明最低 API 版本，旧版宿主会跳过它并给出原因 |
| 聊天通知 | `ctx.notify(msg, level)` | 任意线程安全：经 `AgentLoop._call_in_loop` 用 `call_soon_threadsafe` 切回事件循环 |
| 后台/定时任务 | `ctx.background(fn, interval=, delay=)` | 托管守护线程，卸载时自动停止；异常每分钟最多报告一次且不打断调度；仅在 `ctx.live`（真实会话）时启动 |
| 唤醒 Agent | `ctx.submit_prompt(text)` | 仅 Web/桌面：以 `⚙ <插件名>` 身份发起一轮，忙时排队（上限 5）；仍受当前权限模式约束；CLI 返回 False |
| 面板推送 | `ctx.refresh_panel(id)` | 主动把最新 `render()` 推到右侧 Inspector（自动刷新面板除外） |
| 面板自动刷新 | `ctx.register_panel(..., auto_refresh_seconds=60)` | 仅当前可见面板轮询，间隔按面板保存在浏览器中；可以关闭，手动刷新和操作不受影响 |

自动刷新策略放在注册参数中，由 `panels` 帧将 `auto_refresh_seconds` 作为面板元数据发送，而不是放在 `render()` 的返回值中。这样主机无需运行渲染器就能跳过推送。无显式操作参数的 `render()` 应是只读的；自动刷新不会重放按钮操作。旧版本可用 `ctx.has("panel_auto_refresh")` 检测支持。
| 品牌 | `ctx.set_branding(app_name=, logo_text=/logo_url=, assistant_name=, tagline=, composer_placeholder=, window_title=)` | 改应用名、Logo、窗口标题、托盘提示与 UI 文案中的 "codelet" |
| 主题 | `ctx.set_theme(tokens, mode="both/light/dark")` | 覆写 `style.css` 的 `--accent` 等设计变量 |
| 样式 | `ctx.add_css(css)` | 注入样式表 |
| 存储 | `ctx.data_dir` / `ctx.file_data_uri(path)` | `~/.codelet/plugin-data/<name>/`；本地图片转 data URI 作 Logo |
| 密钥（v3） | `settings_schema` 字段 `"type": "secret"`；`ctx.secret(key)` / `ctx.secret_env({...})` | 加密保存在 `~/.codelet/secrets.dpapi.json`（Windows DPAPI，按当前用户加密；其他平台用系统钥匙串或 600 权限文件），不进 `settings.json`、不回传页面、不进 `ctx.config`；声明过的密钥在工具输出和提示中自动替换为 `[REDACTED]`。实现见 `codelet/secret_store.py` |
| 运行时自省 | 只读工具 `plugin_info(name?)` | 返回 codelet 版本、插件 API 版本与能力、设置字段类型、`ctx.config` 加载规则（schema 默认值 + 用户保存值，密钥除外）、密钥存储位置、插件目录，以及指定插件的生效配置、密钥状态（掩码）、已注册的工具/命令/面板与跳过原因。用来替代"写探针插件试接口" |
| 程序级插件（v4） | `setup_app(app)` | 每个后端只运行一份：首次挂载时启动，源文件或设置变化时重启，用户停用时停止，后端重启后自动恢复（`~/.codelet/app_plugins.json`）。实现见 `codelet/plugins/app.py` |
| 插件专属会话（v4） | `app.session(key, workspace=, title=, mode=)` → `.note()` / `.submit_prompt()` | 由后端托管的会话（`codelet/web/managed.py`）：固定在自己的工作区运行，没有界面查看时照常执行；进度提示只显示不进模型；需要审批时挂起，并在侧栏与弹窗提示。会话记录带 `owner` 和 `plugin_notes` |
| 会话工作区隔离 | `codelet/workspace.py` | 每个会话在自己的工作区里执行文件工具、bash、项目技能与 `CLAUDE.md` 查找，不再依赖进程当前目录 |

设计要点：

- **UI 覆盖是"已启用插件"的派生状态**：各插件的 `ctx.ui` 记在 `PluginHandle.ui`，`AppliedPlugins.rebuild_aggregates()`
  按挂载顺序合并（后挂载者按字段覆盖），随 `plugins` 帧的 `ui_overrides` 字段下发；卸载插件即自动还原。
  前端把最近一次覆盖缓存在 `localStorage`，启动时先套用以避免默认品牌闪一下。
- **后台任务不泄漏**：设置页、`/api/tools|plugins|skills` 等仅为列举而临时挂载的插件 `host=None`，后台任务不会启动，
  且列举结束后会 `dispose_all()`。
- **会话隔离**：会话切到后台后，其插件的 `submit_prompt` / `refresh_panel` 自动失效，不会劫持当前前台视图。
- **`create_plugin_pack(plugin_source=...)`**：除按 `tools` 规格生成外，也可直接提交完整 `plugin.py`，以使用上述全部能力。

### 在 Schedules 中显示插件任务并接入系统唤醒

在 `setup_app(app)` 中检查 `app.has("app_schedule_view")`，再调用
`app.register_schedule_view(fn)`。`fn` 是无参同步函数，每次读取 `GET /api/schedules`
以及刷新系统级唤醒计划时调用；应快速返回现有状态，不应启动任务或修改状态。可注册多个读取函数。

函数返回字典列表：`id`（插件内唯一）、`name`、`expr`（仅供显示）为非空字符串，
`enabled` 为布尔值，`next_run_at` / `last_run_at` 为 Unix epoch 秒数或 `None`，
`last_status` 为显示文本或 `None`。无效的必填字段会使该行被跳过；无效时间和状态会转为
`null`。宿主只返回这些字段，并强制设置 `owner`（注册插件名）和 `read_only: true`；
`id` 为 `plugin:<encoded-owner>:<encoded-local-id>`，重复 ID 保留第一行。

API 将这些行放在单独的 `plugin_jobs` 数组，原有 `jobs` 仍仅包含用户任务。插件停止后
不再显示其行。注册机制本身不直接调度插件内部逻辑，但当用户在 Windows 开启「系统级唤醒」时，
宿主会自动汇总用户任务与所有已启用插件行中的 `next_run_at`，提前 60 秒注册精准一次性
`CodeletAutoWake` 任务并写入 `~/.codelet/wake_state.json`，确保彻底退出 `codelet` 后
也能在插件计划到期前静默拉起到托盘恢复插件运行。

## 插件 API v5：远程网关能力与安全边界（`gateway`）

API v5（`PLUGIN_API_VERSION = 5`，`app.has("gateway")`）为程序级插件开放了**进程内虚拟客户端桥接能力**（如 `codelet-remote` 主动出站 WSS 隧道插件），让本机无需暴露任何公网端口即可支持移动端远程控制与离线待办同步：

| 能力 | API | 说明 |
| :--- | :--- | :--- |
| 后端事件循环 | `app.loop` | 返回 FastAPI 后端的 `asyncio.AbstractEventLoop`，供出站隧道协程复用 |
| 虚拟 WS 通道 | `app.open_ws_channel(transport, origin="remote_mobile", device_id="")` | 将实现 `WebSocketTransport` 协议（`send_text` / `receive_json` / `close`）的复用通道直接接入后端 WebSocket 会话引擎；插件禁用或重载时宿主自动取消任务（物理级 Kill Switch） |
| 受控 HTTP 代理 | `await app.proxy_http(method, path, query=, headers=, body=, origin=)` | 进程内代理转发 HTTP 请求至 FastAPI，**强制经过内核级路由白名单** [remote_guard.py](../codelet/web/remote_guard.py)（拦截敏感设置、文件系统浏览、关机等本地专属端点） |
| 通知事件订阅 | `app.subscribe_events(callback)` | 订阅后端 `NotificationBus` 事件（`critical_hitl` 待审批、`alert`、`turn_done`），用于推送移动端提醒 |
| 手动触发离线待办 | `app.start_session_prompt(workspace, prompt, title=, mode=, origin=)` | 由用户显式点击触发，在指定工作区创建并运行托管会话（遵循权限模式，绝不静默越权执行） |

安全不变量：
- **所有远端入口强制标记 `origin`**（如 `remote_mobile`），并向子代理（SubAgent）透传，确保无法借助 `task` 绕过远程限制。
- **凭据隔离**：设备 `refresh_token` 等长效凭据一律走 `app.set_secret()` 存入 Windows DPAPI / OS Keychain，不落 `settings.json`。
- **物理熔断**：在设置中心关闭或卸载对应网关插件时，`AppPluginHost.stop()` 立即取消所有由其打开的 `open_ws_channel` 任务并释放连接。

## 暂不做的事

插件市场与远程分发体系保持克制；所有插件仍遵循本地显式白名单启用原则。插件注入任意前端
JS（`add_script`）、自定义设置页分区、多语言文案覆写等更深的 UI 扩展点留待需要时再加。

---

## 附：原始分期计划（历史记录）

下面是 P8 动工前写下的分期，留作对照 —— 第 1–3 步已完成，第 4 步（把参考插件拆成独立的
`codelet-sandbox` / `codelet-rag` 发行包）没有做，两个插件最终作为内置插件留在了主仓库里。

1. `plugins/base.py`（`Plugin`、`PluginContext`）+ `plugins/loader.py`（entry points + 本地目录 +
   settings 白名单）+ `apply_plugins`。先只做工具和 prompt 段，附一个最小示例插件和测试。
2. 中间件：把 `on_user_prompt` 和 `wrap_tool` 两条链接进 loop。
3. Provider 注册 + 斜杠命令注册；子 agent 继承。（provider 注册最终未做）
4. 参考插件：`codelet-sandbox`、`codelet-rag` 拆成独立可选包（各自的 `[sandbox]` / `[rag]`
   extras），验证 entry-point 这条路。（未做）
