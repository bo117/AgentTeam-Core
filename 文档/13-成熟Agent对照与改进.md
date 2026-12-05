# 成熟 Agent 对照表 —— 我们每一块差在哪，这一轮补了什么

> 写于 2026-11-22。用户的要求：
> 「去网上对比目前世界上最成熟的一些，找到要对比的东西，
> 告诉我们每一块、每一个地方哪里可以改善，你自己再去找一找改一改。」
> 「系统提示词你不用自己写，可以去网上找成熟 Agent 的开源提示词。」
>
> **只引用开源（Apache-2.0 / MIT）实现和官方文档。**
> 网上流传的闭源产品「泄露提示词」一律不用：版权有问题，版本也对不上。

## 一页看完

| 面 | 世界上的成熟做法 | 本项目原来 | 这一轮 |
|---|---|---|---|
| 系统提示词 | 角色 + **迭代循环** + **完成要有证据** + 工具失败处理（Cline / OpenHands / SWE-agent 都有这几段） | 只有「怎么说话」，没有「怎么干活」 | 已按这套骨架重写 `GENERAL_CHAT_SYSTEM` |
| 工具权限 | Plan / Act 分离；每一步可审、可回退（Cline） | 有确认闸门，但没有「计划态」 | 提示词里加了「先想清第一步 + 做完核对」；确认闸门仍在服务端 |
| 插件 / 连接器 | 市场里每个条目**先告诉你能不能装**，装完当场验证 | 7 个 MCP 预置全是 npm 包，没 Node 时点了才知道失败；工具域有 16 个死名字 | 上一轮已加「装得上几个」；死名字已从模型清单里摘掉，界面仍显示（未修完） |
| 账号授权 | OAuth：跳转对方页面 → 用户同意 → 回调/轮询拿令牌（GitHub Device Flow、MCP OAuth 2.1） | **完全没有**，只有邮箱填授权码 | 新增 `wda/connectors.py`：GitHub/GitLab 设备码 + Gitee 私人令牌 |
| 多智能体 | 主 Agent 派活、按板块审阅、失败只打回那一块（OpenHands / Anthropic 的子 Agent 指南） | 已有 `domain.dispatch` + 服务端审阅 | 不变（这块本来就领先于「一个模型全干」） |
| 记忆 | 分层记忆、按需召回（Letta/MemGPT 一类） | 档案常驻 + 相关记忆 top-k | 不变 |
| 可观测 / 评测 | 轨迹、token 用量、每一步工具回执（OpenHands 的事件流） | 有轨迹与用量面板，但**没有可自动跑的评测集** | 未做（见「下一步排序」） |
| 安装体验 | 一条命令 / 一个安装包，缺依赖时启动即报 | 需要 `装环境.py`，缺 Node 时 MCP 整排不可用 | 上一轮已把「缺什么」搬到界面；仍未做到一键 |

## 二、逐块说明

### 1. 系统提示词：从「怎么说话」补到「怎么干活」

成熟实现里反复出现的不是漂亮话，而是几条**行为约束**：

▸ **迭代，而不是一次性长篇输出。** 想一步 → 调工具 → 看结果 → 再决定。
▸ **完成必须有证据。** 工具回执、文件真的存在、命令有输出；否则说「没验证」。
▸ **工具失败要原样带回**，并禁止「同样的调用连试三次」。
▸ **该问与该做的界线**：不可逆、缺关键参数、口径有歧义才问。
▸ **不要声称自己做了没做的事。**

出处（都能公开读到）：
- Cline（Apache-2.0）的 system prompt 把这套循环写进了每一轮：
  <https://github.com/cline/cline>
- OpenHands（MIT）的 CodeAct 提示词强调「动作 + 观察」的循环与工具回执：
  <https://github.com/All-Hands-AI/OpenHands>
- SWE-agent 的 ACI（agent-computer interface）论文与实现：
  <https://github.com/SWE-agent/SWE-agent>
- VS Code 的 Agent 最佳实践（先计划、再实现、给验证标准）：
  <https://code.visualstudio.com/docs/agents/best-practices>

**这一轮改了什么**：`wda/ai/prompts.py` 的 `GENERAL_CHAT_SYSTEM` 重写，
保留原来的中文语气规范（`OUTPUT_STYLE` 与 `配置/人格.md`），
新增「工作循环 / 什么算做完 / 工具纪律 / 该问与该做 / 安全边界」五节。
没有整段照抄：一是许可之外还要适配本项目的工具名与闸门，
二是抄来的提示词会带别人的工具约定，模型会去调我们根本没有的工具。

**还差**：没有「Plan 模式」（只调研不动手）。现在的替代是提示词里的第 2 步，
但那只是建议，不是结构。真做要像 Cline 那样把「计划」变成一种不能写文件的运行态。

### 2. 工具权限与确认：我们其实比多数开源项目严

Cline 的做法是「每一步都可批准 / 自动批准」；我们的做法是
`security.py` 的 `ACTION_RISK_TAGS` + 服务端闸门，改文件/发邮件/发消息都过同一道门。
这一轮没有削弱它，反而把三处「看着有门其实没门」补上了（见 `变更记录.md` 同一天那两条：
`sandbox` 名单从来没被调用、`ToolPlugin` 的空壳 `call` 让死名字看起来能执行）。

**还差**：没有「计划态」（同上）；界面上也还不能逐步批准一个多步计划，
只能逐个动作确认。

### 3. 插件 / 连接器市场：从「有个市场」到「点了真能装」

成熟产品的共同点不是「市场大」，而是**每个条目在点之前就说清前提**。
我们上一轮已经给 7 个 MCP 预置加了 `blocker` / `remedy`，
并加了一个不需要 Node 的「自带自检」预置。

**还没修完的**（诚实记录）：文件/命令/办公/记忆四个工具域报了 16 个名字，
一个执行路径都没有。模型侧已经不会再看见它们（报空名的域整个不进清单），
但**界面上仍然显示**。修法写在 `交接-给接手的人.md` 第八节，
其中 12 个能直接转到动作表，`fs.stat` / `cmd.powershell` / `mem.*` 要单独写。

### 4. 账号授权：这一轮从零补上的那块

成熟做法（GitHub 官方文档 + MCP 授权规范）：

▸ **设备码流程**：应用拿 `client_id` 换 `device_code` + `user_code`，
用户在浏览器里输码同意，应用按 `interval` 轮询 `access_token`。
**不需要 `client_secret`** —— 官方文档原文：
「The client_secret is not needed for the device flow.」
<https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps>

▸ **MCP 的远程连接**已经统一到 OAuth 2.1：服务器是资源服务器、
客户端必须用 PKCE、令牌必须绑定受众（RFC 8707）、禁止令牌透传。
（2025-06 与 2026-07 两版规范；中文拆解见文末来源。）
这一条对我们**暂时用不上**：我们的 MCP 走 stdio 子进程，
凭据由 server 自己从环境变量读；真接了 HTTP MCP，再按这份规范做。

**这一轮改了什么**：
- `wda/connectors.py`：GitHub 设备码、GitLab 设备码（含自建地址）、
  Gitee 私人令牌；令牌存 `数据/连接/账号.json`，任何接口都不返回；
  `device_code` 只留在服务端内存里。
- `wda/plugins/github.py`：连上以后四个**只读**工具
  `whoami / repos / issues / file`。没连的账号不出现在模型清单里。
- 界面：MCP 页新增「连接账号」，显示 8 位码、打开授权页、
  自动轮询到「已连接」。密码输在对方页面上。

**为什么 Gitee 只给「粘贴私人令牌」**：Gitee 的网页授权要求自建应用 +
配回调地址，对个人使用这一步不值当；而私人令牌是官方支持、长期有效、
当场能验证的。GitLab 两种都给了（设备码两小时过期，长期用就粘私人令牌）。

**还差**：
- 写操作（建 issue、开 PR、推代码）一个都没做。它们改变别人能看到的东西，
  每一个都要单独设计确认流程；先给「看」比给一个没人审的「推」安全。
- 只有三家。加第四家就是往 `PROVIDERS` 表里加一行 —— 差异写在那里，不改别处。
- 令牌目前是明文文件（权限收到当前用户）。要做系统级保护得上 Windows DPAPI/凭据管理器，
  那是另一个工程；现在靠「文件不放同步目录 + 接口不回显 + 断开即删」三条。

### 5. 多智能体与委派：这块我们不用改

OpenHands 的多 Agent 委派、Anthropic 关于「什么时候把子 Agent 并回主循环」的指南，
核心都是：**主 Agent 掌握全局，子任务结果要能被审阅，不能各干各的**。
我们的 `domain.dispatch` + 服务端审阅闸门 + 「只打回失败的那一块」
正是这个形状，而且比多数 demo 多了「服务端审阅」这一层。

**可以改善的**：子 Agent 的「计划」不能给用户看，只能看结果。
OpenHands 有完整的事件流；我们只有轨迹面板。

### 6. 记忆

Letta / MemGPT 那一派做分层（核心记忆 / 归档 / 召回）；我们是
「档案常驻 + 相关记忆 top-k」，对个人助手够用。
真正该补的是**记忆的可见与可删**：用户应该能看见「它记住了我什么」并删掉。

### 7. 可观测与评测：最大的空白

成熟项目都有可重复跑的评测（OpenHands 直接带 15 个 benchmark）。
我们的自测脚本有 85 个，但**它们验的是函数，不是 Agent 的行为**：
没有「给一句话，看它会不会真的调工具、会不会谎报完成」的回归集。

建议的下一步（按性价比排序）：
1. 做一个 20 条的小评测：每条 = 一句话 + 期望的工具调用 / 期望的文件结果。
   跑真模型，打分只看「有没有调对工具、有没有拿到证据」。
2. 把「同一失败连试三次」做成运行时检测（现在只是提示词约束）。
3. 给工具失败加结构化字段（现在是一句话），评测才能自动判。

### 8. 安装体验

缺少 Node 是这台机器上最大的「明明有、却用不了」来源。
上一轮已经把结论搬到界面（7 个预置里现在装得上几个），
这一轮又加了一条**完全不需要 Node 的连接路径**（GitHub 设备码也是纯 HTTP）。

真正的「一键」还差：把 Python 运行时和依赖打进安装包。
这件事的风险不在技术，在「离线包会很大」和「杀毒软件误报」，需要单独决策。

## 三、来源

- GitHub《Authorizing OAuth apps》（设备码流程、错误码、`client_secret` 说明）：
  <https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps>
- GitHub《授权 OAuth 应用》（中文版）：
  <https://docs.github.com/zh/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps>
- MCP 授权规范拆解（2026-07-28 版，含 RFC 9728 / RFC 8707 / PKCE 强制）：
  <https://blog.csdn.net/PhilZhou/article/details/169725640>
- MCP 授权与安全（腾讯云开发者社区，2025-06 规范的分工：授权服务器独立）：
  <https://developer.cloud.tencent.com/article/2779058>
- MCP OAuth 2.1 生产检查单：
  <https://imasters.com/inteligencia-artificial/mcp-oauth-21-authorization-checklist-for-servers-without-authentication>
- Cline（Apache-2.0，Plan/Act、逐步批准）：
  <https://github.com/cline/cline>、<https://cline.bot>
- OpenHands（MIT，CodeAct、事件流、Docker 沙箱）：
  <https://github.com/All-Hands-AI/OpenHands>、<https://www.baike.com/item/OpenHands/67237854>
- SWE-agent（ACI，NeurIPS 2024）：
  <https://github.com/SWE-agent/SWE-agent>
- VS Code Agent 最佳实践（计划 → 实现 → 验证）：
  <https://code.visualstudio.com/docs/agents/best-practices>
- 开源 Harness / Agent 横向清单（Star 数与定位）：
  <https://github.com/mingqian0850/awesome_harness_agent>
- Anthropic 指南：何时把子智能体并回主 Agent 循环（中文转述）：
  <https://aihot.news/items/rtbm48num2azmqgrrzy2ep7il>

> 这些链接 2026-11-22 抓取核对过。产品会变，引用前请重新读一遍原文。