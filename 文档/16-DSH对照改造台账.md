# DSH 对照改造台账

> 用户 2026-11-22 的要求：
> 「完全可以去参考 DeepSeek Harness，把它拉到 D 盘或 E 盘，做分析 ——
> 每个页面交互逻辑、每个功能，没有的就全部补上。有些技术要点没必要自己重写，
> 也可以直接照搬。尽量把体验拉起来。**用完参考完之后把 DSH 删了**，
> 然后每次都写好交接文档。」
>
> 这份文档就是台账：DSH 放在哪、参考了哪些、映射到本项目哪一块、
> 哪些已补、哪些没补、什么时候删。

## 一、DSH 位置与清理

| 项 | 值 |
|---|---|
| 包 | `@deepseek-ai/dsh` |
| 版本 | `0.2.2-rc.5` |
| 许可 | **MIT**（Copyright (c) 2026 DeepSeek）—— 可复用，引用时注明来源 |
| 落地位置 | `D:\dsh\package`（tgz 在 `D:\dsh\deepseek-ai-dsh-0.2.2-rc.5.tgz`） |
| 大小 | 解包 7.2MB（docs 7.0MB + src 69K） |
| **用完删除** | `rm -rf /d/dsh`（Windows 资源管理器直接删 D:\dsh 也行） |

> 删除前确认本文件「对照结果」一节已把要抄的点写下来 ——
> DSH 删掉之后，唯一还能查的就是这份台账和变更记录。
> 注意：MIT 允许照搬代码，但**必须在项目里保留版权与许可声明**。
> 真要成段抄某个文件，把原文件头部的 MIT 声明和出处一起带过来。

## 二、开源选型与许可（用户 2026-11-22 定的规矩）

复杂/易错的功能（聊天室、多 Agent 协作、压缩、OAuth）**优先找成熟开源实现**，
不硬写。但选型有一条硬门槛：**必须允许商用**。

白名单（可用）：
- MIT、Apache-2.0、BSD-2/3-Clause、ISC、MPL-2.0（MPL 只要求文件级开源，可用但要保留声明）
- 公有领域（CC0 / Unlicense）

黑名单（不用，哪怕代码再好）：
- GPL-2.0 / GPL-3.0、AGPL-3.0（传染性，商用分发风险大）
- SSPL、BSL、Elastic License、Commons Clause（限制商用/托管服务）
- **协议不明 / 没有 LICENSE 文件**的仓库（默认保留所有权利，不能抄）

落地规则：
1. 引入前先看 `LICENSE` 原文，不看 README 里的一句话说明。
2. 允许复用也**必须保留版权与许可声明**，并在本台账登记来源、版本、协议。
3. 只借「做法/结构」不复制代码的，也登记来源 —— 以后被问「这思路哪来的」有据可查。
4. DSH 本身是 **MIT**，符合门槛；它依赖的子包要逐个确认（`npm view <包> license`）。

## 三、DSH 里值得看的东西（按性价比排序）

| 文件 | 行数 | 为什么值得看 |
|---|---|---|
| `docs/architecture.zh.md` | 175 | 整体分层：CLI / profile / 插件 / 客户端怎么拼 |
| `docs/agent-lifecycle.zh.md` | 95 | 一次任务从创建到结束的状态机 —— 我们缺「计划态」和取消语义 |
| `docs/api-gateway.zh.md` | 178 | 本地 HTTP/WS 网关的接口约定，对照我们的 `adapters/local_ws.py` |
| `docs/capability-seams.zh.md` | 770 | **最有价值**：每个能力的接缝在哪、怎么换实现 |
| `docs/config-catalog.md` | — | 配置项清单，对照我们的 `配置.yaml` 有没有漏 |
| `docs/compaction*` 相关包 | — | 上下文压缩的两种策略（basic / tool-result-pruner） |
| `@deepseek-ai/dsh-agent-instructions` | — | 系统提示词怎么组装（对应我们的 `preamble.py`） |
| `@deepseek-ai/dsh-client-ui-*` | — | 客户端 UI 包（交互模型，对应我们的 `index.html`） |

依赖包没全部拉到本地，只有 `dsh` 本体。需要看某个子包时再
`npm pack @deepseek-ai/<包名>` 到 `D:\dsh\deps\`，同样用完删。

## 三、对照结果（边看边填）

| DSH 的做法 | 我们的实现 | 差距 / 动作 | 状态 |
|---|---|---|---|
| 任务状态机（agent-lifecycle） | `app.py` 的会话 + `tasks.py` | 缺「计划态」与统一取消语义 | 待补 |
| 压缩：basic + tool-result-pruner 两种 | `context.py` 单一摘要 | 工具回执先裁剪、再摘要；阈值已可配 | 待对照 |
| 指令组装（agent-instructions） | `preamble.py` 分段拼 | 看它怎么排优先级、怎么防注入 | 待对照 |
| 网关契约（api-gateway） | `local_ws.py` 手写 ASGI | 看它的错误码/事件格式是否更稳 | 待对照 |
| MCP 连接 | `wda/mcp.py` | **已端到端跑通**：6/7 server、57 工具、echo 调用成功；读仓库缺 Git 仓库路径 | 完成 |
| 能力接缝（capability-seams） | 插件槽 `kernel.py` | 看它怎么定义「可替换边界」 | 待对照 |
| 客户端 UI 交互 | `index.html` 单文件 | 逐入口对照（见文档 15） | 进行中 |

## 四、工作批次（每批交付：改动 + 验证路径 + 本台账更新）

1. **批次 1：交互对账收尾**（不依赖 DSH）
   按 `文档/15-界面入口审计.md` 的优先级：设置菜单重复映射、工具页假筛选、
   技能安装两个假按钮、微信提交静默失败。
2. **批次 2：生命周期与取消**
   读 `agent-lifecycle.zh.md` → 补「计划态 / 运行态 / 已取消 / 失败」的显式状态，
   前端按钮跟着状态变（现在很多时候只能靠文字猜）。
3. **批次 3：压缩策略**
   读 compaction 两个包 → 在摘要前先裁工具回执（大段 JSON/日志），
   阈值继续走设置里的三个数。
4. **批次 4：指令与安全**
   读 agent-instructions → 调整 `preamble.py` 的段落顺序与防注入措辞。
5. **批次 5：网关契约**
   读 api-gateway → 统一错误码与事件格式，前端按码显示人话。

**每批完成后**：更新本文件的「对照结果」+ `变更记录.md` 顶部一节，
写清「原来什么样 / 现在什么样 / 怎么验 / 哪一段是照 DSH 的思路改的」。

## 五、本机运行环境（2026-11-22 装好）

| 项 | 位置 | 版本 |
|---|---|---|
| Python | `D:\Python312`（已加入用户 PATH） | 3.12.10 |
| Node / npm | `D:\nodejs`（已加入用户 PATH） | 24.22.3 / 11.19.1 |
| 项目 venv | `E:\新建文件夹 (2)\pkg\AgentTeam\.venv` | 依赖已装（**wxauto 除外**：它不在 PyPI，只影响微信通道） |

验证命令：

```bat
cd /d "E:\新建文件夹 (2)\pkg\AgentTeam"
.venv\Scripts\python.exe -m compileall -q wda
.venv\Scripts\python.exe 脚本\连接器自测.py
.venv\Scripts\python.exe 脚本\邮箱自测.py
```

> 从这一版起，「代码没跑过」不再是一句免责声明 —— 有 venv 了，
> 每批改动必须先过 `compileall`，再跑对应自测，再开界面点。