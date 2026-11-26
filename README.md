# Codex Roundtable · 本地多 AI 圆桌

一个类似 Chatbox 的本地 Web 应用：多个 AI 角色围坐一桌自由讨论，每个角色由**独立的本地 Codex CLI 线程**驱动，并且可以把任务派给任意成员，让它在工作区里真正执行。

## 功能

- **多 AI 自由对话**：选择 2 位以上成员，设定轮数，自动轮流发言。
- **@ 点名接话**：AI 在回复末尾写 `@成员名`，下一位就由该成员接话；否则按圆桌顺序轮询。
- **@ 成员选择器**：输入 `@` 自动弹出当前圆桌成员，支持按名字过滤、↑↓ 选择、Enter/Tab 插入、Esc 关闭和鼠标点击。
- **每个 AI 独立角色**：名字、头像、颜色、角色设定、模型、发言长度都可以单独配置。
- **独立 Codex 线程**：每位成员在每个会话里拥有自己的 Codex 线程，保留上下文记忆。
- **聊天 / 派活双模式**：
  - 聊天模式：`read-only` 沙箱，只讨论、不改文件。
  - 派活模式：`workspace-write` 沙箱，Codex 可以读写工作区、运行命令，并把工具调用实时显示在右侧面板。
- **实时执行面板**：命令、输出、退出码、线程状态、Token 使用量都会显示。
- **用量统计**：左下角显示当前会话用量，进入独立统计页后可按会话、角色、轮次筛选，并查看 Token 和估算金额。
- **文件改动面板**：Codex 执行中新增/修改/删除的文件会按会话记录，显示路径、类型和来源角色，支持一键复制路径。
- **运行控制**：运行中可暂停/继续；停止后可把原提示词放回输入框再修改重发。
- **消息操作**：删除单条消息（删除提问会连带删除其后的 AI 回复）、运行完成后重新生成。
- **会话级工作区**：每个圆桌可以单独指定工作区，不填则跟随全局设置。
- **发言模式**：自由发言、被 @ 才发言、自己选择发言时机、只观察。
- **主理人**：判断任务难度和团队缺口，自动增删成员、调整发言模式、派生子代理。
- **子代理**：有权限的角色可以把独立子任务拆给临时子代理，结果自动回到圆桌记录。
- **长期记忆**：会议滚动摘要、每个角色的独立记忆卡、钉住消息、SQLite FTS5 + 本地向量混合检索、时间知识图谱。
- **本地持久化**：会话、成员、消息、线程映射保存在 `data/state.json`；记忆台账独立保存在 `data/memory/`。
- **纯本地 Web UI**：FastAPI + WebSocket + 原生 JS，无构建步骤，无外部 CDN。
- **Claude 风格界面**：暖米色纸感背景、陶土色强调、衬线标题和轻量卡片。

## 快速开始

```powershell
cd path\to\codex-roundtable
.\start.bat
```

或：

```powershell
cd path\to\codex-roundtable
.\start.ps1
```

浏览器打开 <http://127.0.0.1:8899>。

启动前确认：

```powershell
codex --version
python -c "import fastapi, uvicorn, playwright; print('ok')"
```

依赖已安装可跳过；否则：

```powershell
python -m pip install -r requirements.txt
```

## 使用方式

### 1. 配置工作区

打开左下角「设置」，确认：

- **工作区目录**：派活时 Codex 的 `-C` 目录，默认使用项目的上级目录。
- **Codex 可执行文件**：默认 `codex`；如果 PATH 里找不到，填 `codex.exe` 的完整路径。
- **CODEX_HOME**：默认 `%USERPROFILE%\.codex`。Windows 上如果启动时报 “Could not find home directory”，必须显式填这个值。
- **派活沙箱**：默认 `workspace-write`；不要在不可信工作区使用 `danger-full-access`。
- **单轮超时**：默认 300 秒。
- **上下文消息数**：默认 28 条，越大越贵。
- **用量金额**：选择 CNY 或 USD，并为使用过的模型填写每百万 Token 的输入、缓存输入和输出单价。

### 2. 编辑 AI 成员

左侧「AI 成员」点击任意成员即可编辑：

- 角色设定会写入该成员每一轮的第一条 Codex 提示词，并随线程保留。
- 指定模型留空则继承 Codex 的默认模型。
- 「允许把任务委托给本地 Codex 执行」关闭后，该成员不会显示「派活」按钮。

### 角色文件权限与审批

每个 Codex 角色可以多选文件权限：

- **可读**：允许检查文件与运行只读命令。
- **受限制的写入**：只允许修改当前会话工作区。
- **完全写入**：允许访问整个本机文件系统，仅在信任该角色时启用。

多选时按最高权限执行。聊天模式仍固定为只读；这些权限只影响派活、子代理和本地执行。

开启「敏感操作需要我在主对话中确认」后，该角色的工作轮会走 Codex app-server 的审批通道。跨沙箱、网络访问或文件写入等操作会暂停，并在主对话中显示命令、原因和工作目录。你可以拒绝、允许本次或允许本会话；未处理时任务会等待，直到超时取消。

### 用量统计与金额

每个 Codex 角色回答下方显示：

- 本条回答消耗的总 Token。
- 该角色在当前会话中的累计 Token。

鼠标悬停可查看输入、输出、缓存、推理输出和金额明细。左下角「用量统计」显示当前会话汇总；点击后进入独立页面，可按会话、角色和轮次组合筛选。

统计规则：

- 直接使用 Codex 返回的真实 usage，不按文本长度猜测。
- Gemini 网页端不计入统计。
- 子 Agent 的消耗归到发起它的角色。
- 轮次按用户消息划分；用户一次发送开启新一轮，后续角色回答归入该轮。
- 金额只在配置单价后显示，并明确标为估算值；没有配置单价的模型显示「未配置」。

内置价格表按 **USD / 百万 Token** 计，核对日期为 **2026-11-26**。优先使用模型厂商官方 API 定价页；官方没有公开 Token 单价时使用 Artificial Analysis。Qwen 系列和 Tencent HY 按要求未配置；Muse Wonder Full 没有公开 Token API 价格，保持未配置。Gemini 网页端仍不参与统计，所填 Gemini 价格仅对应 Developer API 参考价。

主要价格来源：

- OpenAI 与 GitHub Copilot：<https://platform.openai.com/docs/models>、<https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing>
- Anthropic：<https://platform.claude.com/docs/en/about-claude/pricing>
- Google Gemini：<https://ai.google.dev/gemini-api/docs/pricing>
- xAI：<https://docs.x.ai/developers/pricing>
- DeepSeek：<https://api-docs.deepseek.com/quick_start/pricing>
- GLM：<https://docs.z.ai/guides/overview/pricing>
- Kimi：<https://platform.kimi.com/docs/pricing>
- 蚂蚁百灵 Ling：<https://developer.ant-ling.com/zh-CN/docs/models/price/>
- 小米 MiMo：<https://mimo.mi.com/docs/en-US/price/pay-as-you-go>
- Thinking Machines：<https://thinkingmachines.ai/tinker/pricing/>
- Artificial Analysis：<https://artificialanalysis.ai/>

价格口径：

- DeepSeek 使用官方峰时价格；Grok 使用短上下文价格；Claude Haiku 使用不超过 100K prompt 的价格。
- Kimi 和 Ling 官网只公布 CNY 价格，为保持统一币种，当前使用 Artificial Analysis 的 USD 对照价。
- K2 Horizon 的 USD 0 价格来自 Artificial Analysis，尚未找到厂商官方逐 Token 价格页。
- Gemini 4 Carbon 当前填写 2026-11-26 至 2026-11-30 的官方价格；官方页面列明 2026-12-01 起调整，届时应手动更新。
- 当前价格表每个模型只有一组单价，不能自动处理超长上下文阶梯、峰谷时段或缓存写入档位；这些模型的金额属于近似估算。

### 3. 自由对话

1. 在会话顶部选择轮数。
2. 点击「开始自由对话」。
3. 成员按顺序发言；如果某条回复包含 `@成员名`，下一位会跳到该成员。
4. 运行中可以随时「停止」。

### 4. 派活给某个成员

两种入口：

- 右侧执行面板里点某位成员的「派活」。
- 任意 AI 消息底部点「派活」，会把该消息内容预填到任务框。

派活会启动该成员自己的 `work` 线程，使用 `workspace-write` 沙箱，执行过程实时显示在右侧。

也可以在输入框选择一位成员，打开「允许执行」，直接发送任务。

## 它是怎么工作的

```text
浏览器 UI
  │  WebSocket / REST
  ▼
FastAPI (app.py)
  │
  ▼
RoundtableEngine (engine.py)
  │  每个 turn 启动一个子进程
  ▼
codex exec --json --sandbox read-only|workspace-write -C <workspace> -
  │
  ├─ thread.started      -> 保存 thread_id，用于下一次 resume
  ├─ item.completed      -> 提取 agent_message / command_execution
  └─ turn.completed      -> 记录 usage
```

- 每个成员 × 每种模式（chat/work）× 每个会话，对应一个 `thread_id`。
- 下一轮用 `codex exec resume <thread_id> --json -` 继续该线程。
- 聊天模式首次创建线程时使用 `--sandbox read-only`；派活模式使用 `workspace-write`。
- 因为 `resume` 会继承首次创建线程时的沙箱策略，所以聊天和派活使用**不同的线程**。
- 共享上下文通过每轮提示词里的「最近对话」传递；每个成员自己的线程还保留自己的历史。
- 前端只做展示和调度；真正的模型调用、工具执行全部由本机 Codex CLI 完成。

## 长期记忆：滚动摘要 + 角色记忆卡 + 检索 + 知识图谱

当前默认启用三层本地记忆，不依赖外部向量数据库：

```text
原始消息（data/state.json，唯一事实源）
   │
   ├─ 会议滚动摘要（summary.json）
   │    ├─ 近期讨论 / 关键决策 / 未解决问题 / 约束 / 术语
   │    └─ 每 8 条新消息自动增量更新，也可以手动立即总结
   │
   ├─ 角色长期记忆卡（personas/<persona_id>.json）
   │    ├─ 角色焦点、已知事实、承诺、支持的决定、待办、协作关系
   │    └─ 每个角色只注入自己的卡片，不共享私密备注
   │
   ├─ 钉住消息（pins.json）
   │    └─ 用户指定的关键内容，优先级高于普通历史
   │
   ├─ SQLite FTS5 + 本地哈希向量（index.sqlite）
   │    ├─ 中文 bigram 词法检索
   │    ├─ 512 维稀疏哈希向量
   │    └─ 词法 + 向量 + 最近时间混合排序
   │
   └─ 时间知识图谱（graph.json）
        ├─ 决策/问题/约束/术语/事实/承诺节点
        ├─ 来源消息、角色、@ 关系、派生关系边
        └─ 可按时间线查看
```

### 提示词注入顺序

```text
钉住消息 / 角色记忆卡 / 会议摘要 / 相关历史片段 > 最近对话
```

建议预算：

- 会议摘要 ≤ 4000 字符
- 角色记忆卡 ≤ 1800 字符
- 钉住消息 ≤ 2000 字符
- 相关历史检索 ≤ 2600 字符
- 最近对话仍受 `max_context_messages` 控制

在「记忆中枢 → 注入预览」里可以看到下一次真正注入的完整内容与字符占比。

### 存储位置

```text
data/memory/<conversation_id>/
├─ summary.json           会议滚动摘要 + 决策/问题/约束/术语
├─ personas/<id>.json     角色长期记忆卡
├─ pins.json              钉住消息
├─ index.sqlite           FTS5 + 向量 + 文档表
├─ graph.json             时间知识图谱
└─ events.jsonl           记忆写入/编辑/重建日志
```

所有记忆都可以在 UI 中编辑、重建或清空。删除消息时会同步清理被删除消息派生的记忆引用；清空/删除会话时记忆目录会移入 `data/memory/_trash/`，不会直接物理删除原始台账。

### 主要 API

```text
GET    /api/conversations/{id}/memory
GET    /api/conversations/{id}/memory/preview?persona_id=&q=
GET    /api/conversations/{id}/memory/search?q=
GET    /api/conversations/{id}/memory/timeline
GET    /api/conversations/{id}/memory/graph
POST   /api/conversations/{id}/memory/summarize
POST   /api/conversations/{id}/memory/rebuild
PATCH  /api/conversations/{id}/memory/summary
PATCH  /api/conversations/{id}/memory/personas/{persona_id}
POST   /api/conversations/{id}/memory/pins
DELETE /api/conversations/{id}/memory/pins/{message_id}
DELETE /api/conversations/{id}/memory
```

### 记忆边界

- Codex 线程负责“执行连续性”；本地记忆层负责“可检查、可编辑、可迁移的长期上下文”，两者不是同一个东西。
- 摘要只是压缩投影，不替代原始消息。所有自动提取的决策/问题/约束都尽量保留 `source_message_ids`。
- 聊天线程和派活线程仍然分离；记忆层会同时给两个模式注入同一份摘要与角色卡，因此记忆比线程更稳定。
- 本地哈希向量不需要下载模型，优点是零依赖、离线可用；它不是语义嵌入模型，复杂同义改写仍可能漏检，后续可替换为本地 sentence-transformers / API embedding。
- Google/Gemini 网页自动化不是官方 API，Google 改版后可能失效；记忆层本身不依赖 Gemini。

## 关键文件

```text
codex-roundtable/
├─ app.py                 FastAPI + WebSocket + 导出/Gemini 登录 API
├─ engine.py              Codex/Gemini provider、线程、对话调度
├─ gemini_support.py      Gemini 登录抓 Cookie + 网页调用
├─ model_catalog.py       读取 Codex 模型目录
├─ memory.py              摘要 / 角色卡 / FTS5 + 向量 / 知识图谱
├─ start.ps1 / start.bat  启动脚本
├─ web/
│  ├─ index.html
│  ├─ styles.css
│  └─ app.js
├─ tests/
│  └─ test_memory.py      记忆层单元测试
└─ data/
   ├─ state.json          运行后自动生成
   └─ memory/             记忆台账（按会话隔离）
```

## 安全说明

- 服务只绑定 `127.0.0.1`，不要改成 `0.0.0.0`。
- 派活模式会在工作区执行模型生成的命令。默认 `workspace-write` 仍然可能修改/删除工作区内文件，**请只在你信任的目录里使用**。
- 多 AI 对话存在交叉提示注入风险：一个 AI 可能诱导另一个 AI 执行命令。聊天模式强制 `read-only`，派活模式请人工检查右侧命令输出。
- `danger-full-access` 会跳过沙箱限制，只应在一次性容器/虚拟机里使用。
- `data/state.json` 可能包含对话内容和线程 id，不要提交到公开仓库。

## 已知限制

- Codex JSONL 目前不会逐 token 推送，UI 显示的是「思考中 / 工具调用 / 最终消息」，不是逐字流式。
- 一个会话同一时间只允许一个 turn；不同会话可以并行，但默认最多 2 个 Codex 子进程。
- 长对话仍受上下文预算限制；超过窗口的原始消息不会全部进入每轮提示词，但会通过滚动摘要、角色记忆卡、钉住消息和混合检索被压缩或召回。
- Codex 线程恢复失败时会自动新建线程重试一次；此时该成员的局部记忆会丢失，但共享对话仍会通过提示词带上。
- 本项目不是 Google/OpenAI 官方产品，依赖本机已安装并登录的 Codex CLI。

## 常见问题

**Q: 点击开始时提示至少需要 2 位成员？**
A: 在会话右上角「⋯」里编辑圆桌，勾选至少 2 位成员。

**Q: 派活后右侧一直没有输出？**
A: 检查设置里的 `codex_bin` 和 `CODEX_HOME`；先在普通 PowerShell 里运行 `codex exec --json "回复 OK"` 确认 CLI 本身可用。

**Q: 报 “Could not find home directory”？**
A: Windows 下给服务进程显式设置 `CODEX_HOME`。本项目默认已经设置，若你改过路径请检查设置页。

**Q: 提示 “thread not found”，然后自动重试？**
A: 正常兜底逻辑。Codex 会话文件被清理或切换了 `CODEX_HOME` 时会触发，重试会创建新线程。

**Q: 能不能接 Gemini / Claude 网页？**
A: 现在支持 Gemini 网页版：用 Playwright 驱动已登录的网页，不依赖逆向 API。模型和思考深度都从 Gemini 网页的实际菜单读取并点击应用。Claude 网页尚未接入；也可以给 Codex 成员指定不同的 Codex 模型。


## 把整场讨论交给 Codex 继续

圆桌讨论到一定程度后，点击顶部「交给 Codex」：

1. 可选填一句补充要求，例如「按刚才的方案直接改代码」。
2. 应用会把最近的完整讨论记录（最多 80 条）打包成一个 handoff 任务。
3. 以「Codex 执行者」身份启动一个独立的 `work` 线程，使用 `workspace-write` 沙箱。
4. 它会判断已达成的共识和缺口，直接在工作区执行下一步，并在聊天流里汇报做了什么、改了哪些文件、如何验证。
5. handoff 线程会持久化；下一次再点「交给 Codex」会继续同一个执行线程。

这不是简单复制一段摘要，而是把整场多 AI 讨论作为上下文交给 Codex，让它接着干活。

## 能不能内嵌到 Codex 里？

可以分三个层次看：

### 1. 视觉内嵌：Codex 内置浏览器侧栏（当前已支持）

Codex Desktop 有内置浏览器面板。把 `http://127.0.0.1:8899` 打开在右侧面板，就可以在 Codex 里直接使用这个圆桌 UI，不需要切到外部浏览器。

这是目前最稳、成本最低的“内嵌”方式。

### 2. 控制内嵌：MCP 桥接（可继续扩展）

Codex 的公开扩展点主要是 MCP、Skills、Plugins。可以再加一个本地 MCP server：

```text
Codex 聊天
  └─ MCP 工具 (roundtable_send / start / stop / handoff)
       └─ http://127.0.0.1:8899
```

这样你可以在 Codex 聊天框里直接说：

- 「让架构师发言」
- 「开一轮 3 人讨论」
- 「把当前圆桌交给 Codex 接手」

圆桌 UI 仍然可以开在侧栏，Codex 负责调度。普通 MCP 工具只能“控制”，不能自己渲染一个多角色聊天面板。

### 3. 原生 UI 内嵌：MCP App / 客户端插件

如果要做成 Codex 内部的原生 tab，而不是浏览器面板，需要把你的 UI 包装成 MCP App（如果当前 Codex 构建支持侧栏 UI 资源），或者修改/定制 Codex 客户端。前者是可行方向，后者不建议，因为桌面客户端不是为任意 UI 注入设计的。

结论：

- **只是用起来像内嵌**：内置浏览器侧栏，已经可以。
- **想让 Codex 聊天框直接控制圆桌**：加 MCP 桥接。
- **想做成 Codex 原生面板**：需要 MCP App 或改客户端，不是普通 MCP 工具能做到的。

## 导出聊天记录

顶部「导出」支持三种方式：

- **Markdown**：适合归档、复习、粘贴进 Codex 或其他文档。
- **JSON**：保留完整字段，适合脚本处理或二次分析。
- **复制 Markdown**：直接复制到剪贴板。

导出内容包含：

- 圆桌标题、主题、导出时间
- 参与者及其角色设定
- 所有用户 / AI / 系统消息
- 每条消息的模式（CHAT / WORK）、模型、耗时、Token 使用量
- Codex 工具调用、命令、输出、退出码
- 错误信息

接口：

```text
GET /api/conversations/{id}/export?format=md
GET /api/conversations/{id}/export?format=json
```

## 运行控制、重新生成与工作区

### 暂停 / 继续

任务运行时顶部会出现「暂停」按钮：

- Codex 任务：后台会挂起 Codex 进程树，暂停期间不会继续消耗本地执行时间，超时计时也会暂停。
- Gemini 网页任务：暂停的是本地等待轮询；Google 网页可能仍在后台生成，继续后会读取最终结果。
- 「继续」恢复运行，「停止」结束任务。

### 停止后重新编辑提示词

手动发送的聊天/派活任务被停止时：

1. 原提示词会自动放回输入框。
2. 接收成员和聊天/派活模式会恢复。
3. 被中断的提问和占位回复会从记录中移除，避免重发后出现重复。
4. 修改提示词后直接重新发送即可。

自由对话和「交给 Codex」这类没有单一用户提示词的任务，停止时不会回填。

### 删除与重新生成

- 每条用户/AI 消息底部都有「删除」。
- 删除用户提问时，会连同它后面的 AI 回复一起删除，并清理对应线程会话。
- AI 回复底部有「重新生成」：删除这条回复，用同一条用户提示词重新执行，生成新的回复。
- 会话列表悬停时右侧有垃圾桶，可以直接删除整个会话。

接口：

```text
DELETE /api/conversations/{id}/messages/{message_id}
POST   /api/conversations/{id}/messages/{message_id}/regenerate
POST   /api/conversations/{id}/pause
POST   /api/conversations/{id}/resume
POST   /api/workspace/pick
```

### 会话级工作区

编辑圆桌时可以直接填写工作区，或点「浏览…」打开应用内目录浏览器（不依赖系统对话框）：

- 留空 = 跟随设置页里的全局工作区。
- 填了目录 = 这个圆桌的所有 Codex 执行、派活、Gemini 角色的 Codex 执行代理都使用该目录。
- 工作区变化后，该会话原来的 Codex 线程会自动失效并创建新线程，避免在错误目录里续接。
- 顶部圆桌栏会显示当前是「全局」还是「本会话」工作区，点击可切换。
- 目录浏览器支持主目录、项目目录、盘符、最近使用路径，以及直接输入绝对路径。

## 会话成员管理

右侧执行面板的「本会话成员」支持：

- 点 `＋` 打开「添加会议成员」，从已有角色里加入当前圆桌。
- 每个成员右侧有「发言」「派活」「✎ 编辑」「− 移出」。
- 「✎」修改的是角色本身，会影响所有使用这个角色的圆桌。
- 「−」只把成员移出当前圆桌，不会删除角色。
- 「新建角色」会创建角色并自动加入当前圆桌。
- 会话运行中禁止增删成员，避免线程状态错乱。
- 圆桌至少保留 1 位成员，最多 8 位。

接口：

```text
POST   /api/conversations/{id}/participants
DELETE /api/conversations/{id}/participants/{persona_id}
```

## 发言模式、主理人与子代理

### 发言模式

每个角色可以单独设置：

- **自由发言**：参与普通轮询，每轮都会获得发言机会，也会响应 `@`。
- **被 @ 才发言**：不参与普通轮询，只有用户或其他 AI 在消息里 `@` 这个角色时才发言。
- **自己选择发言时机**：每轮获得一次发言机会，模型认为没必要说话时只回复 `[[PASS]]`，本轮自动跳过。
- **只观察**：不进入自动轮询，也不会因为普通对话自动开口；手动发言、派活和 `@` 仍然可用。

自动对话的轮询只包含「自由发言」和「自己选择发言时机」的成员。被 `@` 的成员可以临时插入发言，不消耗正常轮次。

### 主理人

在成员编辑器里勾选「设为主理人」后：

- 圆桌顶部会出现「主理人评估」按钮。
- 圆桌编辑里可以勾选「开始自由对话前先让主理人评估团队」。
- 主理人会看到讨论主题、当前成员、子代理和最近记录，判断是否需要：
  - 新增成员
  - 移出成员
  - 调整发言模式
  - 派生临时子代理

主理人通过结构化动作块管理会议：

```text
[[ROUNDTABLE_ACTION]]
{"action":"add_agent","name":"性能工程师","emoji":"⚡","role":"负责性能建模和压测方案。","speak_mode":"mention_only","reason":"缺少性能专项能力"}
[[/ROUNDTABLE_ACTION]]
```

支持的动作：`add_agent`、`remove_agent`、`set_speak_mode`、`spawn_subagent`。动作块会从聊天正文里隐藏，执行结果以系统消息显示。

### 子代理

成员编辑器里勾选「允许调用子代理」后，该角色可以在回复中派出临时子代理：

```text
[[ROUNDTABLE_ACTION]]
{"action":"spawn_subagent","name":"代码审查员","role":"审查边界条件和失败场景。","task":"检查这个补丁的并发问题","mode":"chat"}
[[/ROUNDTABLE_ACTION]]
```

- 子代理使用独立 Codex 线程执行，不会加入会议成员列表。
- 执行过程显示在右侧「子代理」面板。
- 结果会作为一条 `父角色 · 子代理` 消息回到圆桌，后续成员可以在上下文中看到。
- 限制：每个会话最多 8 个子代理；单次最多处理 1-2 个动作。

### 参考设计

这套编排参考了几个开源多智能体项目的常见模式：

- [Microsoft AutoGen](https://github.com/microsoft/autogen)：GroupChatManager 选择下一位发言者、动态管理参与者。
- [CrewAI](https://github.com/crewAIInc/crewAI)：manager/worker 分层委托。
- [MetaGPT](https://github.com/FoundationAgents/MetaGPT)：角色专业化与 SOP。
- [ChatDev](https://github.com/OpenBMB/ChatDev)：按任务动态组建团队。
- [AgentVerse](https://github.com/OpenBMB/AgentVerse)：动态招募与多智能体协作。

本项目没有直接嵌入这些框架，而是把相同思路落到本地 Codex 线程和现有圆桌状态上。

## Codex 模型选择与思考强度

成员编辑器里的「模型」不再手填，而是直接读取 Codex 现有配置：

- `$CODEX_HOME/config.toml`
- `model_catalog_json` 指向的模型目录
- 默认模型、默认思考强度、各模型支持的 reasoning levels

选择「继承 Codex 默认」时，角色不传 `-m` / `-c model_reasoning_effort`，完全使用 Codex 当前配置。

选择具体模型时：

- 通过 `codex exec -m <model>` 指定模型。
- 通过 `-c model_reasoning_effort="high"` 指定思考强度。
- 思考强度选项来自模型目录里的 `supported_reasoning_levels`，例如 `low / medium / high / xhigh / max / ultra`。
- UI 风格按 Codex 的深色选择器实现，点击模型行切换，支持搜索。

接口：

```text
GET /api/models
```

### 模型兜底

每个角色可以单独配置「主模型」和「兜底模型」：

- 兜底列表不是“同系列模型”，而是所有 Codex 模型 + 所有当前可用的 Gemini 网页模型。
- 支持跨 Provider：Codex 主模型可以兜底到 Gemini，Gemini 主模型也可以兜底到 Codex。
- 主模型调用失败后，自动切换到兜底目标，并用新会话/线程重试。Codex 兜底会尽量沿用当前思考强度；若兜底模型不支持该等级，则使用它的默认等级。
- 兜底只会在本轮尚未执行工具/文件操作时触发，避免已经产生副作用的任务被重复执行。
- 用户主动停止、登录失效，以及已经执行过工具的任务不会触发兜底。
- 工作模式不会跨到 Gemini 文本模型，避免把“只回复文本、未执行本地任务”误报为完成；工作模式跨 Provider 兜底要求目标必须是 Codex。
- 成功切换后，消息头会显示「兜底」标记，并在元数据中记录 `fallback_from` / `fallback_provider` / `fallback_model`。
- 下一轮仍先尝试主模型；如果主模型恢复可用，会自动回到主模型。

## Gemini 网页账号登录

> 如果出现「Gemini 登录已失效」或长时间停在「正在输入」，先在设置里重新点「打开 Google 登录」。无头运行使用的是独立持久化 profile，Google 会话过期后必须重新登录一次。
> Gemini 的等待上限是独立设置，默认 600 秒，避免 4 Neon / 高思考等级被 300 秒误判为超时。


设置页和 Gemini 成员编辑器里都有「打开 Google 登录」按钮。

流程：

1. 点击按钮，后台用 Playwright 启动一个可见的 Edge/Chrome 窗口。
2. 使用独立 profile：`data/gemini-profile`。
3. 用户在窗口里完成 Google 登录和 2FA。
4. 后端轮询 `gemini.google.com` 的 Cookie 和输入框状态。
5. 检测到 `__Secure-1PSID` + `__Secure-1PSIDTS` 后自动保存到 `data/secrets.json`。
6. 状态变为「已登录」，之后 Gemini 角色就可以使用这个网页账号。

安全注意：

- `data/secrets.json` 包含完整登录 Cookie，等同于账号凭证，已加入 `.gitignore`。
- 不要提交、分享或截图这个文件。
- 建议使用备用 Google 账号，不要用主账号。
- Cookie 会过期；重新点击登录即可刷新。
- 这是非官方网页接口，可能受 Google 风控、网页改版和 ToS 影响。
- Gemini 网页角色不能直接运行本地命令；如果需要改代码，应用会自动把工作交给该角色的 Codex 执行代理。

相关接口：

```text
POST /api/gemini/login
GET  /api/gemini/login/status
POST /api/gemini/login/cancel
GET  /api/gemini/status
```

## Gemini 角色的执行方式

- `provider = codex`：正常使用 Codex 线程。
- `provider = gemini_web`：聊天发言走 Gemini 网页账号。
- 对 Gemini 角色点「派活」时，不会让网页 Gemini 直接执行命令，而是自动创建一个 `Gemini 名称 · Codex` 执行代理，使用 `workspace-write` 完成工作。
- 因此仍然是「Gemini 负责想，Codex 负责动手」。



### Gemini 模型与思考深度

Gemini 角色支持两层配置，界面与 Codex 模型选择器一致：

- **Gemini 模型**：点击选择器，模型列表直接来自当前登录的 Gemini 网页菜单（例如「自动 / 日常帮助 4 Hydrogen / 更深入的分析 4 Neon / 代码和复杂工作 4 Carbon」）。
- **思考深度**：默认 / 低 / 中 / 高，对应 Gemini 网页「思考等级」菜单。
- 网页菜单里带锁或 `upsell_` 标记的模型会显示「需升级」并禁用，避免选中账号没有权限的模型。

实现方式：

- 点「从网页刷新模型」时，后台用 Playwright 打开 Gemini 网页，读取真实菜单并缓存到 `data/gemini_modes.json`。
- 每次发言前，后台在无头浏览器里打开该角色自己的 Gemini 会话，按配置点击模型和思考等级，再输入内容、等待回复结束并提取文本。
- 会话 URL 保存到角色会话中，下一轮继续同一个 Gemini 对话。
- 保存字段：`gemini_model`、`gemini_thinking`（`low / medium / high / 留空`）。

相关接口：

```text
GET  /api/gemini/modes
POST /api/gemini/modes/refresh
```

注意：Gemini 网页改版后，菜单结构可能变化；若选择器失效，先点「从网页刷新模型」，仍失败则需要更新 `gemini_support.py` 的 DOM 选择器。
