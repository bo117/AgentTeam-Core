# MCP 接入 —— 从 GitHub 扒现成的，别自己造

> 一句话：**3 个 server、41 个工具，浏览器真能开网页截图、文件真能读写。**
> 全部现成扒的，我只写了管道（`wda/mcp.py`）。

## 现在接了什么

| server | 来自 | 工具 | 能干什么 |
|---|---|---|---|
| **浏览器** | `@playwright/mcp` | 25 | 开网页、点按钮、填表、读内容、截图、执行 JS |
| **文件** | `@modelcontextprotocol/server-filesystem` | 14 | 读写改文件、建目录、列目录（限在授权目录内） |
| 自检 | 自带的（`wda/mcp_demo_server.py`） | 2 | 验证 MCP 链路本身通不通 |

## 怎么验的（可复跑）

```bash
.venv/Scripts/python.exe 脚本/MCP验收.py
```

它**只读配置文件，不硬编码任何 server** —— 验的就是你实际会走的路径。
最近一次：3 个全 OK、浏览器截图落盘 41 KB、文件写入读回一致、退出码 0。

想看当时的截图：`D:/Agent/mcp-runtime/output/`

## 加一个 MCP server

编辑 `配置/配置.yaml`：

```yaml
mcp:
  servers:
    你的名字:
      command: C:/Users/Administrator/.workbuddy/binaries/node/versions/22.22.2-6/npx.cmd
      args: ["-y", "@某个/server"]
      env:
        SOME_KEY: ${SOME_KEY}     # 从环境变量取，别写明文
      output_dir: D:/Agent/mcp-runtime/output   # 截图这类产物放哪
      enabled: true
```

然后：面板「MCP 接入」点**自测**，或跑 `脚本/MCP验收.py`。

## 三个必须知道的坑

1. **Node 不用装。** 本机已有（22.22.2，workbuddy 自带），路径见上面配置。
2. **浏览器必须显式 `--browser chromium`。** `@playwright/mcp` 默认去找系统Chrome，
   这台机器没有，只有 `D:/Agent/mcp-runtime/browsers` 里那份。
   不写就报 `Chromium distribution 'chrome' is not found`。
3. **`enabled` 默认应该是 false。** MCP server 是本机子进程，
   不该一装上就全跑。

## 边界（说清楚，别指望过头）

- **文件 server 只能碰配置里给的目录**（现在是 `D:/Agent`），出不了这个范围。
- **浏览器 server 操控的是它自己拉起的 Chromium**，不是你正在用的那个浏览器 ——
  不会偷看你已开的标签页和登录态。要操控真实桌面是另一套东西（`desktop_ops`）。
- **这些都是"能调用"，不等于"模型每次都会正确调用"**。工具好不好用，
  一半取决于提示词怎么写。