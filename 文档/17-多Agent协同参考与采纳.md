# 多 Agent 协同：外部参考与采纳记录

> 目的：用户说「他们的协同不好」。不去凭感觉改，先看成熟系统怎么做，
> 只采纳能落到我们这套「主管 + 6 个执行者 + 黑板」上的部分。
>
> 协议检查：下面参考的代码仓库均为 MIT；规范/文章不涉及代码复制。
> **没有引入任何 GPL/AGPL 或无协议代码。**

## 一、参考了什么

### 1. MetaGPT（MIT）——按角色订阅，而不是把消息全推给所有人

- 仓库：<https://github.com/FoundationAgents/MetaGPT>
- 关键实现：
  - `metagpt/schema.py::Message` 有 `send_to` 和 `cause_by`；
  - `metagpt/memory/memory.py` 按 `cause_by` 建索引；
  - `metagpt/roles/role.py::_observe` 过滤：
    `n for n in news if (n.cause_by in self.rc.watch or self.name in n.send_to)`
- 它解决的问题：黑板可以广播，但每个角色**只取自己订阅的部分**。
  自由把全部上下文推给所有人，是最容易让 A 的猜测变成 B 前提的做法。
- 我们采纳：
  - `ContextBus` 条目新增 `audience`：空=全局，`all`=全员，
    `supervisor`=仅主管，其余按板块 id 定向；
  - 员工读板时 `digest(audience=<板块>)`，只拿全局 + 点名给自己的；
  - 主管拍板 `team.decide` 支持 `for_boards`，可以把只跟财务有关的口径
    只发给数据板块，不发给写文档的板块。
- 没采纳：完整的 `cause_by` 动作索引。我们的事件类型没有 MetaGPT 那么细，
  目前按「条目类型 + 可见范围」够用，再加一层会变成第二套权限模型。

### 2. Magentic-One / AutoGen（MIT）——任务台账 + 进度台账 + 停滞重规划

- 仓库：<https://github.com/microsoft/autogen>
- 关键文件：
  `autogen_agentchat/teams/_group_chat/_magentic_one/_prompts.py`
  与 `_magentic_one_orchestrator.py`。
- 它的做法：
  - task ledger：给定事实、待查事实、待推导事实、猜测、计划；
  - progress ledger：任务是否完成、是否在原地打转、是否有进展、
    下一个该谁说话、要给它什么指令；
  - `max_stalls`：连续停滞就重新规划，而不是无限重试。
- 我们采纳：
  - 审阅调用除了逐板块结论，还要求一个整批 `progress`：
    `making_progress` / `in_loop` / `reason` / `next`；
  - `_orchestrate` 在以下任一情况**提前停止自动返工**：
    审阅说在原地打转、说没有进展、或同一板块连续两次被打回原因完全一样；
  - 汇报里写清「停在哪、为什么、审阅建议的下一步」，
    让用户决定改目标/换做法/人工处理，而不是继续烧 token。
- 没采纳：每轮都单独调一次进度模型。我们把它并进已有的独立审阅调用，
  少一次调用；代价是审阅输出更复杂一点，但格式有严格校验。
- 没采纳：外层「全量重规划」循环。我们的批次通常只有几块活，
  返工上限 + 停滞早停已经覆盖；全量重规划需要保存并恢复执行上下文，
  当前收益不够。

### 3. Anthropic 多 Agent 研究系统（工程文章）——任务信封

- 文章：<https://www.anthropic.com/engineering/multi-agent-research-system>
- 关键结论（原文意思）：
  - 子任务必须有**目标、输出格式、工具/来源指引、清晰边界**，
    否则执行者会重复劳动、留缺口；
  - 子 Agent 的输出先摘要，只把结论和关键证据交回主管；
  - 大量产出走文件系统，只把轻量引用交回主管，减少「传话游戏」；
  - 多 Agent 的 token 消耗约为普通对话的 15 倍，必须控制规模。
- 我们采纳：
  - `domain.dispatch` 的每个板块新增 `not_do`（不要做什么）和
    `output_format`（交付成什么样），随任务一起进执行者提示词和审阅材料；
  - **主 Agent 自己写 `acceptance`**（3-6 条能逐条打勾的标准）；
    不写 acceptance 也没有 done_when 会被服务端直接拒派；
    审阅必须逐条回 `criteria`，服务端兜底：漏一条或任一条 false 就整块不过；
  - 汇报/黑板只放截断后的结论与产物路径（已有）；
  - 保持「只派需要的板块」、并发上限、返工上限。
- 没采纳：CitationAgent 式的二次引用校验。我们是本地执行场景，
  证据主要是文件路径/命令输出，已在审阅里检查产物是否真的在磁盘上。

### 4. LangGraph Supervisor / CrewAI（均为 MIT）——层级而不是自由讨论

- 仓库：<https://github.com/langchain-ai/langgraph-supervisor-py>、
  <https://github.com/crewAIInc/crewAI>
- 共同点：Supervisor 负责路由/分派/验收，Worker 只做单点任务；
  交接时传的是**过滤后的消息或结构化任务**，不是全部上下文；
  CrewAI 的层级流程还要求任务有 `expected_output`，由 manager 验收。
- 我们已有：主管派活 + 独立审阅 + 不过打回；这次补上任务信封，
  与 `expected_output` 对齐。
- 没采纳：自由讨论/Swarm 作为默认协作方式。
  公开讨论里的一致结论是：生产环境优先 Supervisor 模式，
  自由讨论成本高、结果不稳定；我们只把讨论留在「聊天室」这个显式入口。

### 5. 公开论坛/实践文章的共识

- 共享黑板要有结构约定，否则「黑板变成一锅粥」→ 我们限定 five kinds + key；
- 子 Agent 输出要摘要化，不要把完整推理拼给汇总者 → 我们只发结论/产物；
- 不让 Supervisor 看到所有 Worker 的完整工具清单 → 我们按岗位过滤工具；
- 决策与进度要外置成可恢复的记录，不能只存在对话里 → `team.decide` + 批次/审阅结论。

## 二、最终形成的协作规则

1. 用户 = CEO；主 Agent = 主管；板块员工 = 执行者。
2. 主 Agent（主管）定目标、验收清单、边界、交付格式、共享范围；
   执行者不扩范围、不改方向。没有验收标准的活服务端不派。
3. 共享分档：`approved` / `brief` / `none`；条目再按 `audience` 定向。
4. 未审阅结论不入共享上下文；审阅逐条过验收清单后才进黑板。
5. 审阅说「原地打转/没进展」时提前停，不在同一个失败上反复烧 token。
6. 凭据永不入板；推理过程、工具原始输出、草稿永不共享。

## 三、没有照搬的部分（以及原因）

| 做法 | 为什么不用 |
|---|---|
| 所有 Agent 共享完整上下文 | A 的猜测会变成 B 的前提，错误会被放大成集体结论 |
| 自由讨论/辩论作为默认流程 | token 成本高、结论不稳定；需要时走显式「聊天室」 |
| 子 Agent 再开子 Agent | 递归烧 token，且责任链断掉；默认禁止 |
| 每轮单独调进度模型 | 多一次调用；并进审阅更省，格式已严格校验 |
| 完整的动作类型订阅索引 | 当前板块粒度足够；再细会变成第二套权限模型 |

## 四、验证

- `脚本/共享上下文自测.py` 覆盖：可见范围隔离、任务信封、停滞早停、
  未审隔离、拍板越权拒绝等，全部通过。
- 这些改动不改变既有安全边界：员工仍拿不到员工管理/自定守则工具，
  子会话仍不能拍板，命令仍走确认闸门。
