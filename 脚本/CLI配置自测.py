# -*- coding: utf-8 -*-
"""一键改写 CLI 配置自测。

这类功能最危险的地方不是「写不进去」，是**把用户原来的配置弄坏**。
所以验收重点全在破坏性上：
  · 原有键还在吗（plugins / hooks / 注释）
  · 写之前备份了吗
  · 能恢复吗
  · 连写两次会不会把文件写成两段
  · 文件本身不合法时，是拒绝还是硬覆盖

所有测试都跑在临时家目录里（XIAOBAN_HOME），**绝不碰真实配置**。
这条是从项目教训里来的：拿真的启动文件去试能不能被移动，移走过一次。

跑法：
  .venv/Scripts/python.exe 脚本/CLI配置自测.py
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

PASS = 0
FAIL = 0
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  通过  {name}")
    else:
        FAIL += 1
        FAILED.append(name)
        print(f"  失败  {name}" + (f" —— {detail}" if detail else ""))


def main() -> int:
    print("=" * 68)
    print("一键改写 CLI 配置自测（临时家目录）")
    print("=" * 68)

    tmp = Path(tempfile.mkdtemp(prefix="cliconf-"))
    os.environ["XIAOBAN_HOME"] = str(tmp)
    try:
        # 每次改环境变量后要重载模块，避免它缓存了旧 home
        import importlib

        import wda.ai.cli_config as cc

        importlib.reload(cc)

        ROUTER = "http://127.0.0.1:15721"
        KEY = "sk-test-1234567890abcdef"

        # ---------------- 1 Claude Code ----------------
        print("\n[1] Claude Code：只动连接字段，别的原样保留")
        claude = cc.config_path("claude")
        claude.parent.mkdir(parents=True, exist_ok=True)
        claude.write_text(json.dumps({
            "env": {"EXISTING_KEEP": "yes"},
            "plugins": {"some-plugin": {"enabled": True}},
            "hooks": {"PreToolUse": [{"matcher": "*", "hooks": []}]},
            "permissions": {"allow": ["Bash(ls)"]},
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        original = claude.read_text(encoding="utf-8")

        r = cc.point_to("claude", base_url=ROUTER, api_key=KEY, model="deepseek-flash")
        check("写入成功", r.ok, r.detail)
        check("给了备份路径", bool(r.backup) and Path(r.backup).exists(), r.backup)

        data = json.loads(claude.read_text(encoding="utf-8"))
        env = data.get("env") or {}
        check("BASE_URL 写进去了", env.get("ANTHROPIC_BASE_URL") == ROUTER, str(env))
        check("AUTH_TOKEN 写进去了", env.get("ANTHROPIC_AUTH_TOKEN") == KEY)
        check("MODEL 写进去了", env.get("ANTHROPIC_MODEL") == "deepseek-flash")
        check("原有 env 键没被删", env.get("EXISTING_KEEP") == "yes", str(env))
        check("plugins 原样保留", data.get("plugins") == {"some-plugin": {"enabled": True}})
        check("hooks 原样保留", "hooks" in data)
        check("permissions 原样保留", data.get("permissions") == {"allow": ["Bash(ls)"]})

        # 幂等：再写一次
        cc.point_to("claude", base_url="http://127.0.0.1:9999", api_key=KEY, model="m2")
        data2 = json.loads(claude.read_text(encoding="utf-8"))
        check("第二次写入是更新不是追加",
              data2["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9999", str(data2["env"]))
        check("第二次写入没多出重复键",
              len([k for k in data2["env"] if k == "ANTHROPIC_BASE_URL"]) == 1)

        # 恢复
        cc.restore("claude", r.backup)
        check("能从备份恢复原样", claude.read_text(encoding="utf-8") == original)

        # ---------------- 2 拒绝覆盖坏文件 ----------------
        print("\n[2] 文件本身不合法时：拒绝，不许硬覆盖")
        claude.write_text("{这不是 JSON", encoding="utf-8")
        before = claude.read_text(encoding="utf-8")
        r = cc.point_to("claude", base_url=ROUTER, api_key=KEY)
        check("坏 JSON 被拒绝", not r.ok, r.detail)
        check("坏文件没被改动", claude.read_text(encoding="utf-8") == before)
        claude.unlink()

        # ---------------- 3 Codex ----------------
        print("\n[3] Codex：TOML 只插一个段，注释与旧键保留")
        codex = cc.config_path("codex")
        codex.parent.mkdir(parents=True, exist_ok=True)
        codex.write_text(
            '# 我自己写的注释，别动\n'
            'approval_policy = "never"\n'
            '\n'
            '[mcp_servers.filesystem]\n'
            'command = "npx"\n', encoding="utf-8")

        r = cc.point_to("codex", base_url=ROUTER, api_key=KEY, model="deepseek-flash")
        text = codex.read_text(encoding="utf-8")
        check("写入成功", r.ok, r.detail)
        check("原有注释还在", "# 我自己写的注释，别动" in text)
        check("原有键还在", 'approval_policy = "never"' in text)
        check("原有 mcp 段还在", "[mcp_servers.filesystem]" in text)
        check("插入了我们的 provider 段", "[model_providers.xiaoban-router]" in text)
        check("base_url 正确", f'base_url = "{ROUTER}"' in text, text[-200:])
        check("标记段成对出现",
              text.count(cc.MARK_BEGIN) == 1 and text.count(cc.MARK_END) == 1)

        cc.point_to("codex", base_url="http://127.0.0.1:8888", api_key=KEY)
        text2 = codex.read_text(encoding="utf-8")
        check("第二次写入不重复标记",
              text2.count(cc.MARK_BEGIN) == 1, str(text2.count(cc.MARK_BEGIN)))
        check("第二次写入更新了地址", "http://127.0.0.1:8888" in text2)
        check("第一次的旧地址没残留", ROUTER not in text2)

        # ---------------- 4 Gemini ----------------
        print("\n[4] Gemini CLI：.env 幂等")
        gem = cc.config_path("gemini")
        gem.parent.mkdir(parents=True, exist_ok=True)
        gem.write_text("EXISTING=1\n", encoding="utf-8")
        r = cc.point_to("gemini", base_url=ROUTER, api_key=KEY, model="gemini-2.5-pro")
        gtext = gem.read_text(encoding="utf-8")
        check("写入成功", r.ok, r.detail)
        check("原有变量还在", "EXISTING=1" in gtext)
        check("BASE_URL 写进去了", f"GOOGLE_GEMINI_BASE_URL={ROUTER}" in gtext)
        check("API_KEY 写进去了", f"GEMINI_API_KEY={KEY}" in gtext)
        cc.point_to("gemini", base_url=ROUTER, api_key=KEY, model="m3")
        gtext2 = gem.read_text(encoding="utf-8")
        check(".env 不重复标记", gtext2.count(cc.MARK_BEGIN) == 1)
        check(".env 只有一个 BASE_URL 行",
              gtext2.count("GOOGLE_GEMINI_BASE_URL=") == 1)

        # ---------------- 5 预览要脱敏 ----------------
        print("\n[5] 预览：Key 不许明文吐出来")
        cc.point_to("claude", base_url=ROUTER, api_key=KEY, model="deepseek-flash")
        info = cc.preview("claude")
        check("预览读得到地址", info.get("base_url") == ROUTER, str(info))
        masked = str(info.get("api_key") or "")
        check("预览里的 Key 被掩码", KEY not in masked and "…" in masked, masked)

        # ---------------- 6 非法输入 ----------------
        print("\n[6] 非法输入")
        bad = cc.point_to("vscode", base_url=ROUTER)
        check("不支持的工具被拒绝", not bad.ok, bad.detail)
        empty = cc.point_to("claude", base_url="")
        check("空地址被拒绝", not empty.ok, empty.detail)
        miss = cc.restore("claude", str(tmp / "不存在.bak"))
        check("恢复不存在的备份被拒绝", not miss.ok, miss.detail)

    finally:
        os.environ.pop("XIAOBAN_HOME", None)
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
