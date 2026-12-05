# 12 · DSH 规格对照（2026-10-16 通读所得）

**参照物 = 本机安装的 DeepSeek Harness 桌面应用**（用户天天看的界面）：
`C:\Users\Administrator\AppData\Local\Programs\DeepSeek Harness\resources\app.asar`（121MB）

**可读规格已解包在 `D:\Agent\dsh-ref-asar\`（保留，不删不进 tmp）：**
- `_readable\theme-all-pretty.css` —— 设计令牌真身（theme 包 8 张样式表，743 行）
- `_readable\components\*.css` —— 42 个组件包的 module.css（147 块，含 chat/conversation/trajectory/sidebar/workspace）
- `_readable\index-BPHePDI__pretty.css` —— 主前端产物 CSS（2998 行组件样式）
- 主前端包：`dsh\node_modules\@deepseek-ai\dsh-web-frontend\dist\`（index.html + JS + CSS）

## 一、令牌真值（浅色，body 默认；深色走 `body[data-ds-dark-theme]`）

### 色板（static）
| 令牌 | 值 | 用途 |
|---|---|---|
| `--dsw-static-neutral-bluish-00` | `#fff` | 基底 |
| `…-bluish-50` | `#f9fafb` | **侧栏底 / 代码块底** |
| `…-bluish-60` | `#f5f6f7` | 平台模块底 / add 按钮 |
| `…-bluish-75` | `#f1f3f5` | hover-solid |
| `…-bluish-100` | `#ebeef2` | ghost-active |
| `…-bluish-400` | `#adb2b8` | caption |
| `…-bluish-500` | `#979da6` | — |
| `…-bluish-600` | `#81858c` | **三级文字** |
| `…-bluish-700` | `#61666b` | **二级文字** |
| `…-bluish-750` | `#43454a` | 主按钮 hover |
| `…-bluish-1000` | `#0f1115` | **主文字 = 品牌主色（黑）** |
| `…-bluish-950` | `#151517` | 深色基底 |
| `--dsw-static-deepseek-50/100/200/400/450/500` | `#edf3fe / #e4edfd / #d3e2ff / #7aaaff / #5686fe / #4176e6` | 气泡/链接/发送钮 |
| green-500 `#22c55e` · amber-500 `#f59e0b` · red-600 `#ec1313` | | 状态色 |

### 关键 alias（浅色）
- `--dsw-alias-bg-base` = bluish-00 `#fff`；`--dsw-specific-sidebar-fill` = bluish-50 `#f9fafb`
- 文字：primary `#0f1115` · secondary `#61666b` · tertiary `#81858c` · caption `#adb2b8`
- 边框：l1 `#0000000a` · l2 `#0000001a` · l3 `#0000001f` · l4 `#00000029`（全黑透明阶梯）
- **`--dsw-alias-brand-primary` = `#0f1115`（黑！主按钮是黑底白字）**；发送/链接用 `--dsw-alias-button-info-fill` = deepseek-500 `#4176e6`（蓝）
- hover 底：`--dsw-alias-interactive-bg-hover` = `#2631480f`（带蓝调黑 6%）
- 用户气泡：`--dsw-specific-bubble` = deepseek-50 `#edf3fe`
- 菜单浮层：`--dsw-menu-surface-fill` = `#f8f9fa94` + `backdrop-filter:blur(40px) saturate(150%)`
- 思考渐隐：`--dsw-linear-gradient-think: linear-gradient(180deg,#fff 20.19%,#fff0 100%)`
- 阴影：`--dsw-elevation-stroke: 0 0 0 .5px <border-l4>`；panel = stroke + `0 3px 8px #00000008, 0 0 16px #00000005`；prominent 更重；soft = stroke + `0 4px 16px #00000008, 0 0 24px #00000008`

### 几何
- 圆角：xs 4 / sm 8 / md 12 / lg 16 / xl 20 / **panel 28（composer 卡）**
- **`@supports (corner-shape:superellipse(1.5))` → 全局 `corner-shape:superellipse(1.5)`**（连续圆角，DSH 观感核心之一）
- 滚动条 5px、thumb `neutral-200 #e5e5e5`、`background-clip:content-box`
- 动效：`.2s` 默认 / slow `.3s`，`cubic-bezier(.4,0,.2,1)`；拖拽/`prefers-reduced-motion` 全关
- 字体栈：`-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", …`；代码：`"SF Mono","JetBrains Mono","Fira Code",Consolas,…,"Microsoft YaHei"`；品牌 Montserrat
- 字号：正文 14/24（secondary 13），markdown h1 21/30 · h2 19/28 · h3 18/26 · h4 14/24；代码块 11/19；表格 13/22

## 二、结构规格（对照我方 index.html）

### AppFrame（ui-layout）
- grid `sidebar | center | rightbar`；`[data-animating]` 列过渡 `.3s`，`[data-dragging]` 关
- 侧栏列：bg sidebar-fill、右缘 `.5px solid border-l3`；handle：宽 8px、`margin-left:-4px`、col-resize
- Windows 标题栏模式：frame bg = sidebar-fill，centerCol 左上角 16px 圆角

### SidebarRoot（ui-sidebar）
- padding `6px 12px`；topStrip 52px（仅折叠态）→ logoRow **60px**（logo + 折叠钮 28px）
- **新建会话钮**：高 38px、radius-md、白底 `button-elevated-fill` + `.5px border-l3`、500 字重、
  hover 显示 `Ctrl K` 快捷键（mask 渐隐标题）
- panelRow（导航行）：min-height 36px、radius-md、hover `interactive-bg-hover`
- 会话行（workspace 包）：**32px 高**、radius-md、title 14/20、time 10px、
  hover 显示行内操作并隐藏时间、选中/悬停同 hover 底

### ConversationRoot（ui-conversation）
- header：`min-height:76px`、`grid-template-columns:auto 1fr`、下缘 `.5px l3`、`padding:10px 28px 0 20px`；无页签时 10px 底 padding；面包屑 crumb 14px、当前项 500 加粗
- **内容列宽 `--dsh-chat-content-width = clamp(680px, 列宽×.64, 920px)`**（随窗口自适应，非定值 748）
- composer 卡宽 = 内容宽 +32px；`side-clearance:16px`、`dock-inset:8px`
- 活动期 composerSeat `position:sticky; bottom:0` + 顶部 36px 渐变到透明遮罩
- 空态（HeroShell）：居中、**headline 26px/32px weight 500** + 鲸鱼图标、previewBadge 胶囊

### ChatView / MessageItem（ui-chat）
- scroll padding `16px + 侧距`；flow gap：6px 常规 / 12px 组间 / 16px 过程后
- **用户消息**：右对齐、气泡 `#edf3fe`、**radius-xl 20px**、padding `10px 16px`、
  `max-width:min(内容宽×.702, 82%)`
- AI 消息：无气泡，markdown 全宽 14/24
- **运行中指示**：deep-diving 蓝渐变 shimmer 文字 + 鲸鱼图标；响应前有 `.5px` 分隔线
- **ReasoningRow（思考行）**：收起高 24px；summary 13px；流式时右端 48px 渐隐 mask；
  展开体缩进 22px
- **TurnProcessNodeView（过程行）**：高 33px、下缘 `.5px` 边框、chevron 180° 翻转、
  时长用 mono tabular-nums
- **命令/工具卡**：标题行（图标 16px + 13px 标题 + 2px 分隔点 + 13px 摘要）+
  代码体（radius-lg、代码块底、11px mono、max-height 260px）
- toBottom：34px 圆钮、floating-fill、elevation-panel、bottom 16px
- **TurnNavigator（右侧轮次导航轨）**：宽 28px、右距 12px、mark 20×2px 横线（active 全长变黑）、
  hover 预览卡 300px；内容列 ≤900px 时隐藏

### InputBar（composer，ui-conversation）
- **卡片 radius-panel 28px**、bg input-major（白）、**elevation-soft**、gap 12px、padding-top 8px
- input min-height 36px（空态 52px）、`padding:4px 8px 0 14px`、caret 蓝
- 行内：**add 28px 圆钮（bluish-60 底）** · 模型 select 28px/13px/500 secondary ·
  上下文圆环表（stroke l3 底 + tertiary 弧，13px tabular-nums）·
  **send 34px 圆钮 `#4176e6`、白图标、`translateY(-2px)`**
- 底部提示行 12px tertiary；TodoPanel/QueueDock 浮卡（radius-lg + menu 底 + blur）

### 右栏（ui-sidebar-right）
- panel 绝对定位右滑入（`.3s` translateX）；GuideBody 引导卡 380px/56px/radius-xl
- 关闭钮 28px、图标 15px

### Trajectory（ui-trajectory）——用户点名复刻的核心
- root：bg layer-1、**toolbar 高 32px**（sticky、border-bottom、小开关 20×10、搜索框 164px）
- **时间轴 50px**：44px 标签列 + 泳道（行距 14px、条高 8px）：
  user 蓝 / context 绿 / message 紫（ttft 渐变）/ tool 琥珀 / error 红；
  hover 竖线 2px 蓝、选区 12% 蓝 + 双侧 3px 边
- **表格**：30px 行高、sticky 表头（bg sidebar-fill）、event 列 122px（中文 84px）、
  **kindTag 19px 分类标签**（10px/650）：user 蓝 / tool 琥珀 / assistant 紫红混 / system 中性 / context 绿；
  turnRail 左缘 2px 竖线（蓝 22%）+ turnLabel 8px mono 徽标；subtool 缩进 26px；
  折叠行 20px；tool 行 mono 12px
- **详情面板**：右侧 `clamp(320px,38%,440px)`、border-left、42px 头、
  **页签 34px 下划线式（active 蓝 2px）**、overview 94px 标签列 grid、
  JSON 树（`#881391/#c41a16/#1c00cf` 浅色语法色）

## 三、落实方式

1. 装配脚本 head 令牌区：注入全套 `--dsw-` 真值（static + alias 浅色 + `body[data-ds-dark-theme]` 深色），原有 `--xb-` 令牌改为**引用对应 DSH 变量**（别名桥反转：桥从 DSH 指向我方语义名，值不再自造）。
2. 新界面样式.css 组件层按第二节逐块重写对齐。
3. 观感断言随真值更新（如发送钮 `#4176e6`、侧栏 `#f9fafb`、气泡 `#edf3fe`、圆角 28/20）。

## 四、教训记录

- **参照物必须问「用户对照的是哪一个」**：用户对照的是他装的桌面应用，不是 GitHub 仓库快照。
- 上一轮「抽规格」只抽了布局常量，令牌值全是自配 → 「不像」。令牌值必须抄真值，一个 hex 都不要自己配。
- `dsh-client-ui-theme` 的 CSS 以 `const css$N = "..."` 内嵌在 lib/client.js（双引号 JS 串，需转义还原）；
  组件 DOM 结构在同文件 JSX 部分可读。
