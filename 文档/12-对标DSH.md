# 对标 DeepSeek Harness —— 第二轮：真的把内核换掉

> 用户原话：「模型工具、技能绘画、沙箱、存储循环调度、UI，你一个都没有」
> 上一版做了内核，但那些插件**没接管任何真实消息** —— 是死代码。
> 这一版把它们全挂上、接进消息流。
>
> 2026-10-15 · 对应 DSH v0.1（2026-08-13 发布，MIT）

---

## 一、DSH 真实规模（从 GitHub API 读的数据，不是宣传稿）

**`packages/` 下 52 个包**：

```
acp  api  attachment  boot  browser-use  bundle  client  compaction
computer-use  context  core  credentials  deliverables  document
experimental  extensions  feedback  fs  goal  guard  host  identity
interaction  jobs  llm  lsp  mcp  plan  preset  ptc-runtime
sandbox  schedule  sdk  session  session-query  settings  shell
skill  spill  ssh  storage  subagent  subprocess  telemetry
terminal  test-support  todo  typert  util  web  workflow  workspace
```

仓库根目录还有 `native/`、`python/`、`patches/`、`website/`、`benchmarks/`——
说明它有**原生二进制**和 Python 混合实现，不只是 TypeScript。

**我最该注意的一条**：`packages/web/` 下每个搜索服务商是一个独立插件：

```
web-search-deepseek  ·  web-search-exa  ·  web-search-perplexity
web-fetch-http      ·  tool-web        ·  web
```

这就是「万物皆插件」的实感 —— **同一个能力，换个服务商就是一个插件**。
而我们现在「换个浏览器」是改配置里的一行字符串。

---

## 二、本轮做完的（16 个插槽，37 个插件）

| 插槽 | 实现 | 状态 |
|---|---|---|
| model |内置 / 离线 / OpenAI 兼容端点 | ✅ 3 个 |
| **loop** | 路由 / 单轮 / **先问后做** / ReAct / **PTC** / Code | ✅ 6 个 |
| session | 进程内 | ✅ |
| transport | 占位（真通道仍在适配器里） | ⚠️ |
| **tool** | 文件 / 命令 / 办公 / 记忆 / 屏幕 / **绘图** / 图表 / **子 Agent** / **调研** | ✅ 9 个 |
| skill | 每个技能一个实例 | ✅ 19 个 |
| **subagent** | 子 Agent / 并行调研 | ✅ 2 个 |
| storage | 本机 / 内存 | ✅ |
| recycle | 回收站 | ✅ |
| **sandbox** | 无限制 / 不动屏幕 / 只读 | ✅ 3 个 |
| policy | 默认权限（薄委托，不重实现） | ✅ |
| **scheduler** | 进程内 / 系统任务 / 事件驱动 | ✅ 3 个 |
| registry | 工具清单 | ✅ |
| **trace** | append-only 可回放 | ✅ |
| trace_view | 轨迹视图 | ✅ |
| **ui** | Web 控制台（+ 组合轨迹视图） | ✅ |

**「绘画」这块之前完全没有** —— 现在有了，而且是两个不同的东西：
- :class:`ImagePlugin` —— 走**独立生图端点**（`/v1/images/generations`），
  不占对话模型。没配端点就**不出现**在模型清单里。
- :class:`ChartPlugin` —— **纯本地计算**，不出网、结果确定。
  把它和AI 生图分开是因为性质完全不同，混在一起会让人以为画图也是要发出去的。

---

## 三、真正接进消息流了

上一版的插件能挂能换，但 `app.py` 完全不知道它们存在。
这一版：

- `Agent.start()` → `_boot_kernel()` → `bootstrap()` 挂 37 个插件
- `Agent._handle()` 第 3.5 步：`_try_plugin_loop()`
- `Agent._schedule_tick()`：定时任务逻辑抽出来，调度插件和心跳**共用同一个函数**
- `Agent._on_progress_event()`：过程事件落进 trace
- `Agent._ui_sink()`：界面事件推到真实通道

### 一条重要的克制

> **默认的 `RouterLoop` 不接管，走老路。**

老路是回归基线，跑了很久。让默认循环也走新路径等于一次性改动整条主流程，
出问题分不清是「新代码写错了」还是「老逻辑本来就有的」。

**只有换了策略（先问后做 / ReAct / PTC）才接管** —— 那才是「内核不再知道循环长什么样」。

---

## 四、PTC：省的是中间往返（对标Code 模式）

普通模式：想→调工具→看结果→再想→再调。10 个工具 = **10 次模型往返**，
每次都要重发全部历史。

PTC：模型**一次**生成一段代码，那段代码里连续调多个工具。**1 次往返。**

### 它的攻击面（第一版漏了三处）

我先写完再测，一测就炸出三个：

1. **`os.system("ls")` 放过去了** —— 因为 `os` 只是个普通 Name，不在黑名单里。
   → **黑名单永远漏，白名单才靠得住。** 现在函数名和方法名都是白名单。
2. **`tool` 未定义** —— `exec(compiled, ns)` 的 globals 是空的，
   函数体里 `await tool(...)` 直接 NameError。而外层 `except` 把它报成
   「代码跑不通」—— **看起来像模型写错了，其实是我没传环境。**
3. **`__builtins__` 取不到值** —— 模块里它可能是 dict 不是 module，
   `getattr` 全拿到 None。→ `import builtins` 取真源头。

现在 9 种攻击全拦住，且**每条都说了怎么改**（只说「不能用 import」，
模型会换个写法再试；告诉它「只能用 tool()」，它立刻知道往哪走）。

---

## 五、子 Agent：并发但有边界

- **并发上限必须有** —— 不限并发 = 一次开几十个，每个都在烧 token，
  而用户不会知道钱花在哪儿了。
- **不许嵌套** —— 递归开子 Agent 能烧到用户发现为止，而那时已经花完了。
- **超时要真的撤** —— 子任务死循环时父 Agent 不该陪着卡住。
- **没绑执行入口时不假装成功** —— 返回「还没接上」，
  而不是返回「已完成」让用户以为活干完了。

`DeepResearchPlugin` 里有一条：**冲突必须显式说出来**。
多路结论拼成一段顺滑的叙述 = 把不确定性藏起来了。

---

## 六、本轮修掉的真缺陷

| 缺陷 | 症状 |
|---|---|
| `RecycleBinPlugin` 和 `PolicyPlugin` 抢 `policy` 槽 | 后者被顶掉，权限策略消失 |
| `pluginstore` 日志说「技能 0 个」 | 19 个技能全标`builtin:true`，统计口径用了它 |
| 缺 `trace_view` 插槽声明 | 日志报警「未声明的插槽」 |
| `bootstrap` 里工具域那段代码**重复了两遍** | 后一份引用已删除的 import |
| `_schedule_tick` 重写时**丢了 `raw={"via":"schedule"}`** | 界面会显示成用户自己发的消息 |

最后一条最值得记：我在重写时漏了那两个字段，
**用户在不知道是自动触发的情况下，以为自己发的**。
原代码里有，注释里也有 —— 我还是漏了。

---

## 七、还没做的（诚实清单）

| 能力 | DSH 规模 | 我方|
|---|---|---|
| **LSP** | 有 `packages/lsp` | ❌ 完全没做 |
| **browser-use** | 有独立包 | ⚠️ 只有 MCP 浏览器 |
| **computer-use** | 有独立包 | ⚠️ 只有 GUI 动作 |
| **browser 自动抓页面** | `web-fetch-http` 插件 | ❌ |
| **guard** | 有独立包 | ⚠️ 权限做了，内容安全没做 |
| **goal / plan / todo** | 三个独立包 | ⚠️ 任务有，plan/todo 没拆 |
| **workflow** | 有独立包 | ❌ |
| **telemetry** | 有独立包 | ⚠️ 只能本地看 |
| **PTC 的 SDK** | `ptc-runtime` + `sdk` | ⚠️ 我只有执行器 |
| **Creator 模式** | 官方四种模式之一 | ❌ |
| **i18n** | 全仓库 `.i18n.yaml` | ❌ |
| 原生加速 | `native/` | ❌ |

**LSP 是最大缺口** —— 代码任务里「跳转定义」「查引用」是刚需，
没有它只能全文搜。

---

## 八、关于「扒 UI」

用户原话：「直接把他们的扒下来，改一改名字」。

**技术上不行**：它是 TypeScript + React + pnpm monorepo，
我们是零依赖单文件 HTML（`index.html` 5700+ 行原生 JS）。
把 React 组件拷过来**跑不起来**，得连整个构建链。

**法律上可以**：MIT 协议允许使用、修改、分发，
条件是**保留版权声明和许可证声明**。

**但商标有限制**（它开源的 `BRAND_GUIDELINES.md` 明确写了）：

> 「DeepSeek Harness」是 DeepSeek 的**注册商标**。未经授权在项目名里直接使用
> 容易导致误解，可能涉及商标侵权。建议用缩写 **"DSH"** 体现关联。

所以正确做法是：
- 项目名不蹭（我们是「Agent Team」，本来就不侵权）
- 描述里可以写「built on Cordis 的插件模型」这类**真实的**技术关联
- 代码抄可以，但必须保留 MIT 声明
- 宣传不能让人以为有官方背书

---

## 九、下一步（按比赛时间）

- **openJiuwen 初赛 10-31**（16 天）：内核 + PTC + 可追溯够演示了
- **WAICY 提交 11-29、决赛 12/4-6 现场答辩**：会问「凭什么这是万物皆插件」

按答辩说服力排：
1. **Creator 模式** —— 现场造一个新 Agent（组合技能 + 循环 + 模型）
2. **Trajectory 视图** —— 展示 append-only 轨迹（数据是真的）
3. **LSP** —— 代码任务是真用得上
