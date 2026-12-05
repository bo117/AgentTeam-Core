# 技能商城与 MCP 接入

面向 Agent 赛道评分表里的两条：**技术实现**（工具调用含 MCP、可扩展）与**可落地性**（权限、数据安全、责任边界）。

## 1. 技能从哪来

商城的四种来源最终都落到同一个安装器 `SkillStore.install()`：

| 来源 | 写法示例 | 说明 |
|---|---|---|
| GitHub / Gitee 仓库 | `https://github.com/owner/repo` | `git clone --depth 1`，可在地址里带 `/tree/<ref>/<子目录>` |
| 下载直链 | `https://example.com/skill.zip` | 支持 zip / tar.gz / tgz / tar；解压后审计 |
| 本机目录 | `D:\skills\我的技能` | 自己改过的技能 |
| 本机压缩包 | `D:\downloads\skill.zip` | 同上 |

一个仓库里有多个 `SKILL.md` 时**不会**替用户挑一个：接口返回候选列表，必须指定子目录。这条是为了避免「装上了，但装的是另一个技能」。

## 2. 安装是一条两步链路

```text
POST /api/skills/preview   → 拉取来源 + 静态审计，不落盘
        ↓ 用户看清硬拦项 / 提醒项 / 候选
POST /api/skills/install {"confirm": true}
        ↓ 复制到 技能/，热加载，写来源记录
```

不传 `confirm` 时 `install` 等同于预览 —— 商城界面不存在「点一下直接装」。

### 审计口径

- **硬拦**：`subprocess`、`os.system`、`rmtree`、`eval/exec`、`ctypes`、`socket`、`winreg`、可执行文件
- **提醒**：读写文件、联网、复制/移动、读取系统时间
- 代码技能与 Agent 同进程、同权限，所以硬拦项**直接拒绝**，不给「我知道风险」的选项

### 压缩包安全

- 压缩包 ≤ 80MB，解压后 ≤ 300MB，文件数 ≤ 2000
- 拒绝绝对路径、`..`、符号链接 / 硬链接（防 zip-slip）
- 只写普通文件，不调用 `extractall`

## 3. 来源可追

安装成功后写入 `数据/技能安装记录.json`：

```json
{
  "items": {
    "excel-helper": {
      "source": "https://github.com/owner/repo",
      "subdir": "skills/excel",
      "ref": "main",
      "kind": "git",
      "installed_at": 1794753115
    }
  }
}
```

`/api/state` 的 `skills.provenance` 会把它带给界面，技能卡上直接显示「来源 …」。卸载时同步清理，避免「技能没了、记录还在」。

## 4. 接口

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/skills/market` | 分类、来源说明、已安装、来源记录 |
| POST | `/api/skills/preview` | 只审计，返回硬拦 / 提醒 / 候选 |
| POST | `/api/skills/install` | `confirm=true` 才落盘 |
| GET | `/api/skills/search` | GitHub / Gitee 仓库搜索（不含文件级搜索） |

均为本机接口（`_require_local`），不对外监听。

## 5. MCP

MCP 走的是「预置 + 一键装 + 开关即时生效」：

- `GET /api/mcp/presets`：预置清单与安装状态
- `POST /api/mcp/install`：写入配置并 `reset_manager()`，不用重启
- `POST /api/mcp/toggle`：开关单个 server，立刻停/起子进程

预置覆盖：GitHub、文件系统、SQLite、网页抓取、记忆、**浏览器（Playwright）**、**顺序思考**。后两条是为现场演示补的：浏览器能证明工具调用真的碰到外部世界，顺序思考让多步任务可回看。

数字员工默认**不继承**全部 MCP；只有员工配置里明确写出的 `mcp_tools` 全名才开放，且清单与执行处各查一次。

## 6. 已知边界

- 搜索只搜仓库，不搜仓库内文件（GitHub code search 需要登录）
- 不带 `GITHUB_TOKEN` 时 10 次/分钟；403 会明确提示限流
- 直链安装不做签名校验：来源可信度由用户判断，审计只回答「它要什么权限」
- 尚无「检查更新」：来源记录已具备，后续可按 ref 重新拉取比对
