---
name: 依赖体检
title: 依赖体检
description: 检查依赖冲突、过期包、安全漏洞（pip audit / npm audit），给出升级建议
version: 1.0.0
author: built-in
triggers:
  - 依赖体检
  - 依赖冲突
  - 包冲突
  - 依赖过期
  - 有没有漏洞
  - 安全漏洞
  - npm audit
  - pip 检查
  - 依赖检查
always: false
needs_code: true
builtin: true
---

## 什么时候用它

用户说这些话时直接用：依赖体检、依赖冲突、包冲突、依赖过期 等。

## 铁律

1. **不确认不改**。写文件、提交、装东西一律先问。
2. **数字是真的**，实时读系统，不估算。
3. **说人话**，结论先行，最后一句能直接回答下一步。

## 输出格式

先结论，再明细，最后给一个能直接回答的下一步。
