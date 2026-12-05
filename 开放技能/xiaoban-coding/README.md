# xiaoban-coding —— 安装说明

## 这是什么

从「小办」（wechat-desktop-agent）抽出的 **Coding 方向技能包**，
按 openJiuwen / JiuwenSwarm 的 Skill 规范整理。

- 规范依据：`SKILL.md` + YAML frontmatter（`name` / `description` 必填）
- 目录结构：`SKILL.md` + `scripts/` + `references/`

## 安装到 WorkSwarm

**方式一：界面导入**

1. 打开 WorkSwarm → 技能管理页
2. 选「导入本地技能」
3. 指向本目录下的 `xiaoban-coding` 文件夹

**方式二：直接落盘**

技能装好后位于 `workspace/agent/skills/<技能名>/`。
把整个 `xiaoban-coding` 目录拷进去即可。

**方式三：发布到 Swarm Skills Hub**

提交到 https://swarmskills.openjiuwen.com/ 让社区使用。
注意：Hub 是团队协作用的 Swarm skill（5 文件结构：
SKILL.md / workflow.md / bind.md / dependencies.yaml / roles/），
**本包是单 Agent 技能，不是 Swarm skill**，两者规范不同，
直接发布到 Hub 需要先转换。

## frontmatter 说明

```yaml
name: xiaoban-coding        # 必填，kebab-case，与目录名一致（全局唯一标识）
description: ...            # 必填，触发匹配依据，写得越精准越好
version: 0.6.0
author: wechat-desktop-agent
tags: [coding, code-agent, verification, local-first, mcp]
allowed_tools: [read_file, write_file, edit_file, run_command, grep, list_files]
```

`allowed_tools` 声明本技能需要的工具权限。
实际能否调用以 Agent 工具配置与权限为准。

> **命名说明**：本项目内部按用户约定用中文目录名（`技能/Git仓库助手/`），
> 而 openJiuwen 要求 `name` 为 kebab-case 且与目录名一致。
> 两套规则冲突，因此**独立放在 `开放技能/` 目录**，互不影响。

## 独立使用

`scripts/detect_verify.py` 不依赖 openJiuwen，可单独运行：

```bash
python scripts/detect_verify.py <项目目录>              # 扫描整个项目
python scripts/detect_verify.py <项目目录> a.go b.py    # 指定改动文件
```

它会输出：
- 该项目应该跑哪些验证命令
- 哪些文件没有可用验证器，以及**具体缺什么工具**

退出码：`0` = 有可用验证命令；`1` = 无可用命令（应报「验证未完成」）；
`2` = 参数错误。

**这个脚本存在的意义**：让「验证不许跳过」从提示词里的建议
变成**可执行、可检查的**东西。提示词模型不一定照做，脚本会给出确定答案。

## 与原项目的关系

本技能包是**只读导出**，不参与原项目运行。
原项目保留完整实现（含 MCP 客户端、检查点、暂停恢复、
五层记忆、安全确认），能力严格强于本包。

| | 原项目 | 本技能 |
|---|---|---|
| 运行环境 | Windows 本地 | 任意 Agent 环境 |
| 通道 | 微信 / 浏览器控制台 | 由宿主 Agent 提供 |
| 验证能力 | 同 | 同（逻辑一致） |
| MCP 接入 | 有（自研客户端） | 由宿主提供 |
| 记忆 | 五层 | 无 |

## 版本

0.6.0 —— 对应原项目 v0.6.0，2026-10-13。