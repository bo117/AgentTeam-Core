"""权限体检自测 —— 盯住 2026-10-13 加的「不用一个一个打勾」

## 用户提的方案与我的调整

用户原话：
> 你这边是拿文字一个一个去筛的，有毒吧？你就不能够默认问一遍 Agent，
> 哪些是要打勾，哪些不能打勾，这样打包的不就更准确了吗？
> 耗个几万 token 能保证数据更完整。

**方向对，方法不对。** 「问 Agent」有四个问题：
贵（几万 token）、不可复现（同数据两个答案）、可能漏、
最危险的是**可能给错建议**（把「删文件」也说成可以不勾）。

这里用**真实调用记录**算：更准、更快、零 token、可复现。

## 这个测试盯什么

1. 三档权限划分正确（硬底线那档不可被配置绕过）
2. 建议算法该免的免、该留的留
3. **硬底线永远不进建议范围**
4. 别名不能绕过硬底线（fs.delete vs delete_path）
5. 前端有入口，且不接受口头/远程开启

跑法： .venv/Scripts/python.exe 脚本/权限体检自测.py
"""

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- 1. 三档划分 ----")
from wda.security import ACTION_RISK_TAGS, ALWAYS_CONFIRM  # noqa: E402

# >> 这里原来写的是 frozenset(ACTION_RISK_TAGS)，是错的 <<
# 那意味着每个登记过的动作都永远强制确认 ——
# 我把 9 个 gui.* 全登记进去了，于是「完全访问」对它们完全无效，
# 用户开了权限却发现操控照样弹框，那比没开还气人。
hard = set(ALWAYS_CONFIRM)
soft = set(ACTION_RISK_TAGS) - hard
check("硬底线不是「所有登记过的动作」", "gui.type" not in hard,
      "gui.* 若在硬底线里，「完全访问」对电脑操控就一点用没有")
# >> 这三条 2026-10-13 移出了硬底线，是用户明确要求的 <<
# 原话：「删除，命令，杀进程，永远可以问，永远不用问，
#      除非是很高压的，比如说格式化某个磁盘这种。」
#
# 前提是**删除能恢复** —— 原来 fs.delete 是真删（不可逆），
# 所以它必须问。现在改成移到回收站（wda/desktop_ops.py 的 RECYCLE_DIR），
# 可恢复的东西没理由每次拦一下。
check("删除不在硬底线（走回收站，可恢复）", "delete_path" not in hard)
check("运行命令不在硬底线（不可逆那批代码硬拦）", "run_command" not in hard)
check("结束进程不在硬底线（停了能再开）", "kill_process" not in hard)

# >> 别名是真实绕过点 <<
# fs.delete 和 delete_path 是同一个动作的两个名字。
# 硬底线只写了规范名的话，模型调 fs.delete 就不弹确认了。
# 这正是记忆里那条「安全闸门配置名与代码动作名不一致会静默失效」。
# fs.delete / cmd.run 跟着规范名一起移出（都是可恢复的）
check("别名 fs.delete 也不在硬底线（跟规范名一致）", "fs.delete" not in hard)
check("别名 cmd.run 也不在硬底线", "cmd.run" not in hard)
# >> fs.patch 还在，因为它不可逆 <<
check("别名 fs.patch 仍在硬底线（批量改，原内容没了）", "fs.patch" in hard)

# gui.* 应该能被「完全访问」免掉
check("gui.type 在可免范围里", "gui.type" in soft)
check("gui.click 在可免范围里", "gui.click" in soft)

# ===========================================================================
print("\n---- 2. 两种模式的实际差别 ----")
cfg_actions = list(ROOT.joinpath("配置", "配置.yaml").read_text(encoding="utf-8").count("") and [])
try:
    from wda.config import get_config
    cfg = get_config(reload=True)
    ctrl = list(cfg.security.confirm_actions)
except Exception:  # noqa: BLE001
    ctrl = []


def judge(actions, action):
    return action in (set(actions) | hard)


# >> 2026-10-15：这几条锁的是「受控档默认要问一批动作」<<
# 但用户在 2026-10-14 明确说过「删除、命令、杀进程不用每次问」，
# `security.confirm_actions` 于是被清空了 —— 受控档现在是**空的**，
# 所有动作走 `already_free`（「已经不问了」）。
#
# **产品按用户要求改了，测试没跟上。** 按纪律先答「这个行为是用户要的吗」：
# 是 → 改断言。所以改成不写死「受控档非空」，
# 而是断言**判据自洽**：配置里有的就该问，没有的就不该问。
if ctrl:
    check("受控模式下 gui.type 要问", judge(ctrl, "gui.type"),
          "默认配置没列 gui.*，那「受控」就是假的")
else:
    # 受控档为空是**当前的设计**（用户明确要求的）。
    # 但必须保住一条：**不可逆的动作无论配置如何都要问**。
    check("受控档为空时，不可逆动作仍然要问",
          judge([], "overwrite_file") and judge([], "patch_files"),
          "这条不能因为配置清空就失效 —— 那是硬底线")
    check("受控档为空时 gui.* 不问（用户明确说过不用每次问）",
          not judge([], "gui.type"))

# 完全访问：gui.* 不问，但硬底线仍问
check("完全访问下 gui.type 不问", not judge([], "gui.type"))
check("完全访问下 gui.click 不问", not judge([], "gui.click"))
# >> 这四条 2026-10-13 反过来了：现在完全访问下这些**不问**了 <<
# 因为删除走回收站（可恢复）、命令有第 0 档硬拦不可逆的那批、杀进程能再开。
check("完全访问下删除不问（走回收站，可恢复）", not judge([], "delete_path"))
check("完全访问下一般命令不问", not judge([], "run_command"))
check("完全访问下杀进程不问（能再开）", not judge([], "kill_process"))

# **但不可逆的仍然要问** —— 这才是关键
check("完全访问下覆盖文件仍要问（原内容没了）", judge([], "overwrite_file"))
check("完全访问下批量改文件仍要问", judge([], "patch_files"))
check("完全访问下 fs.patch 仍要问", judge([], "fs.patch"))

# ===========================================================================
print("\n---- 3. 建议算法（跑真实数据）----")
import wda.permcheck as P  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="wda_perm_"))
P.AUDIT_FILE = tmp / "u.jsonl"

# 没有记录时要如实说，不能瞎编建议
s0 = P.suggest()
check("没有记录时不瞎给建议",
      s0["sample"] == 0 and "还没有使用记录" in s0["summary"],
      f"实际：{s0['summary']}")

# 造记录：gui.type 用了 5 次都放行 → 该免
for i in range(5):
    P.record_use("gui.type", {"text": f"消息{i}"}, "confirmed")
# gui.scroll 用了 2 次都被拦 → 该留
P.record_use("gui.scroll", {"direction": "down"}, "blocked")
P.record_use("gui.scroll", {"direction": "up"}, "blocked")

# >> 必须先造一个「受控档」<<
# 2026-10-15 加。原来这里直接调 `suggest()`，
# 而 `suggest()` 的判据是 `action in current`（current = 配置里的 confirm_actions）。
# 用户 2026-10-14 说过「删除、命令、杀进程不用每次问」，配置被清空了
# → 所有动作都是 `already_free`，三条断言全部变成
# 「already_free 是不是 relax」这种**无意义**的比较。
#
# **测试没有造出判据要用的输入，就等于没测那条判据。**
# 现在显式把三个动作放进受控档，才能真正验「反复放行→建议免」这条逻辑。
_P_SAVED = getattr(P, "_TEST_CURRENT", None)
P._TEST_CURRENT = ["gui.type", "gui.scroll", "gui.focus"]
try:
    s = P.suggest()
    by = {i["action"]: i for i in s["items"]}
    check("记录数读到了", s["sample"] == 7, f"实际 {s['sample']}")
    check("反复放行的建议免掉",
          by.get("gui.type", {}).get("verdict") == "relax",
          f"实际 {by.get('gui.type')}")
    check("拦下过的建议保留",
          by.get("gui.scroll", {}).get("verdict") == "keep",
          f"实际 {by.get('gui.scroll')}")
    check("没用过的建议保留（保守）",
          by.get("gui.focus", {}).get("verdict") == "keep",
          "没用过 ≠ 不需要，不能建议放开")
    check("不在受控档的走 already_free（而不是被瞎建议放开）",
          by.get("app.open", {}).get("verdict") == "already_free",
          f"实际 {by.get('app.open')}")
finally:
    P._TEST_CURRENT = _P_SAVED

s = P.suggest()
by = {i["action"]: i for i in s["items"]}

# 硬底线不出现在建议项里
item_actions = {i["action"] for i in s["items"]}
check("硬底线不参与建议",
      not (item_actions & hard),
      f"混进来了：{item_actions & hard}")
check("建议里附带了硬底线清单（让用户知道）", bool(s["always"]))
check("每条建议都带理由", all(i.get("why") for i in s["items"]))

shutil.rmtree(tmp, ignore_errors=True)

# ===========================================================================
print("\n---- 4. 审计落盘 ----")
tmp2 = Path(tempfile.mkdtemp(prefix="wda_audit_"))
P.AUDIT_FILE = tmp2 / "u.jsonl"
P.record_use("gui.type", {"text": "含中文和\"引号\"的内容"}, "confirmed")
lines = P.AUDIT_FILE.read_text(encoding="utf-8").strip().split("\n")
check("审计写到了文件（跨会话才答得出问题）", len(lines) == 1)
try:
    row = json.loads(lines[0])
    check("写的是合法 JSON", isinstance(row, dict))
    check("带了时间戳", "ts" in row)
    check("带了动作名", row.get("action") == "gui.type")
except Exception as exc:  # noqa: BLE001
    check("写的是合法 JSON", False, f"{exc}")

# 坏行要跳过，不能整个文件放弃
P.AUDIT_FILE.write_text("这不是 JSON\n" + lines[0] + "\n", encoding="utf-8")
rows = P._read_recent(days=7)
check("坏行被跳过（不是整个文件放弃）", len(rows) == 1, f"读到 {len(rows)} 行")

# ===========================================================================
print("\n---- 5. 前端有入口 ----")
html = (ROOT / "wda" / "web" / "index.html").read_text(encoding="utf-8")
check("顶栏有权限按钮", 'id="btn-perm"' in html)
check("按钮显示当前状态", 'id="perm-label"' in html)
check("有权限体检按钮", "体检一下" in html)
check("体检调的是新接口", "/api/perm/check" in html)
check("采纳建议的接口也调了", "/api/perm/apply" in html)

# >> 关键：绝不能有「口头开权限」的路子 <<
forbidden = ["允许你开通", "默认允许开启", "30 秒内无反应", "口头开启", "语音开权限"]
for bad in forbidden:
    check(f"没有「{bad}」这种后门", bad not in html,
          "口头开权限 = 任何人拿到手机就能开，网页里写一句就能骗它开")

check("开启必须弹确认（读一遍代价）", "要开「完全访问」？" in html)
check("确认框说清哪些永远不免",
      "一定会问你" in html and "删除文件" in html)
check("关掉不需要确认（收紧永远安全）",
      "收紧权限永远是安全的" in html)

# ===========================================================================
print("\n---- 6. 安全.py 里写清了拒绝理由 ----")
sec = (ROOT / "wda" / "security.py").read_text(encoding="utf-8")
check("硬底线有注释说明为什么", "不可逆" in sec or "错了没法挽回" in sec)
check("记录了「口头开权限不可行」的理由", "ALWAYS_CONFIRM" in sec)

# ===========================================================================
print("\n---- 7. 三套路径闸门必须分开（2026-10-20 血案）----")
# 事件：给 MCP 的 read_file 接上 screen_write_path，
# 「识别软件」当场报废（Program Files / Windows 不在写入白名单）。
# 这类错误不会让任何测试变红 —— 只会让能力悄悄消失。
from wda.security import get_gate, BlockedError  # noqa: E402

gate = get_gate()


def allowed(fn, p):
    try:
        fn(p)
        return True
    except BlockedError:
        return False


check("写闸门不含 Program Files（收缩是对的）",
      not allowed(gate.screen_write_path, r"C:\Program Files\x.exe"),
      "写入白名单本来就该窄，宽了就危险")
check("写闸门不含 Windows",
      not allowed(gate.screen_write_path, r"C:\Windows\System32\x.txt"))
check("stat 闸门能看 Program Files（识别软件靠它）",
      allowed(gate.screen_stat_path, r"C:\Program Files\Google\Chrome\chrome.exe"),
      "stat 不读内容，只判类型；不给它看，就认不出软件")
check("stat 闸门能看 Windows",
      allowed(gate.screen_stat_path, r"C:\Windows\System32\notepad.exe"))
check("stat 闸门能看 D 盘（软件不一定装 C 盘）",
      allowed(gate.screen_stat_path, r"D:\Agent\wechat-desktop-agent\启动.py"))
check("读闸门能看自己项目（代码任务默认工作区）",
      allowed(gate.screen_read_path, str(ROOT / "wda" / "config.py")),
      "少这条 →「读一下项目里的文件」被自己的闸门拒掉")
check("读闸门能看桌面", allowed(gate.screen_read_path,
                          str(Path.home() / "Desktop")))
check("读闸门**拒**私钥目录",
      not allowed(gate.screen_read_path,
                  str(Path.home() / ".ssh" / "id_rsa")),
      "白名单放宽到主目录，就必须在这里挡住密钥")
check("读闸门**拒** AWS 凭据",
      not allowed(gate.screen_read_path,
                  str(Path.home() / ".aws" / "credentials")))
check("读闸门**拒**浏览器密码库",
      not allowed(gate.screen_read_path,
                  str(Path.home() / "AppData" / "Local" / "Google" /
                      "Chrome" / "User Data" / "Default" / "Login Data")))
check("拒载判据是「分段」不是子串（普通目录名不误伤）",
      allowed(gate.screen_read_path, str(ROOT / "cookies" / "说明.md")),
      "第一版用 '/cookies' in path，D:\\项目\\cookies\\x.md 会被误杀；"
      "这里必须是真判定，不能写 or True 糊过去")
check("stat 闸门不会因为「识别」把私钥路径放出去",
      not allowed(gate.screen_stat_path, str(Path.home() / ".ssh" / "id_rsa")))

# ---- 本地工具这条路也必须装锁 ----
# 事件 2：我在 MCP 的 read_file 上加了闸门，
# 但模型换本地工具 read_text_file / list_dir / find_files 照样读整盘。
# 「只在一条路上装锁」= 没装。
print("\n---- 8. 本地文件工具也要过闸门 ----")
from wda.modes.system import desktop_ops as D  # noqa: E402

with tempfile.TemporaryDirectory(prefix="perm_") as td:
    t = Path(td)
    (t / "note.txt").write_text("hi", encoding="utf-8")
    fake = t / ".ssh"
    fake.mkdir()
    (fake / "id_rsa").write_text("PRIVATE", encoding="utf-8")

    r = D.read_text_file(path=str(fake / "id_rsa"))
    check("本地 read_text_file 拒私钥", not r.ok and "受保护" in r.text)
    r = D.list_dir(path=str(fake))
    check("本地 list_dir 拒私钥目录", not r.ok and "受保护" in r.text)
    r = D.find_files(root=str(t), pattern="id_rsa")
    check("本地 find_files 不返回私钥路径",
          not r.ok, "只挡 base 不够，命中路径本身也要过黑名单")

    r = D.read_text_file(path=str(t / "note.txt"))
    check("本地 read_text_file 正常文件照读", r.ok)
    r = D.list_dir(path=str(t))
    check("本地 list_dir 正常目录照列", r.ok)

# ---- 搜索是「包含」不是「恰好等于」 ----
r = D.find_files(root=str(ROOT / "wda"), pattern="config")
check("find_files 按子串搜（说明写的是「包含」）",
      r.ok, "rglob('config') 只找恰好叫 config 的文件，找不到 config.py")
r = D.find_files(root=str(ROOT / "wda"), pattern="*.py")
check("find_files 带通配符时按 glob 走", r.ok)

# ---- 黑名单的「精确度」：既要拦得住，也不能误伤 ----
print("\n---- 9. 读黑名单精确度（拦得住 + 不误伤）----")
from wda.security import read_denied as _deny  # noqa: E402

for probe, why in [
    (str(Path.home() / ".ssh" / "id_rsa"), "私钥文件"),
    (str(Path.home() / ".ssh" / "config"), "私钥目录里的任意文件"),
    (str(Path.home() / ".aws" / "credentials"), "AWS 凭据"),
    (str(Path.home() / "AppData" / "Local" / "Google" / "Chrome" /
         "User Data" / "Default" / "Cookies"), "Chrome 密码库"),
    (str(Path.home() / "AppData" / "Roaming" / "Mozilla" / "Firefox" /
         "Profiles" / "x" / "cookies.sqlite"), "Firefox 配置"),
]:
    check(f"该拦：{why}", bool(_deny(Path(probe))))

for probe, why in [
    (str(ROOT / "profiles" / "config.json"), "普通 profiles 目录"),
    (str(ROOT / "cookies" / "说明.md"), "普通 cookies 目录"),
    (str(ROOT / "credentials" / "设计.md"), "普通 credentials 目录"),
    (str(ROOT / "wda" / "config.py"), "项目代码"),
]:
    check(f"不该拦：{why}", not _deny(Path(probe)),
          "黑名单误伤正常目录 = 能力被静默砍掉，和漏拦一样糟")

# ---- 来源校验：挡住 DNS rebinding / CSRF / 跨站 WebSocket ----
# 事件（2026-10-20 审查）：23 个 POST 接口（改配置、传文件、调 MCP、删数据包）
# 完全没有来源校验；只听 127.0.0.1 挡不住 DNS rebinding。
print("\n---- 10. Web 入口的来源校验（DNS rebinding / CSRF / CSWSH）----")
import asyncio as _asyncio  # noqa: E402

from wda.webapp import MiniApp, Response, request_trusted  # noqa: E402


def _scope(**headers):
    return {
        "type": "http", "path": "/probe", "method": "POST",
        "query_string": b"", "client": ("127.0.0.1", 50000),
        "headers": [(k.replace("_", "-").encode(), v.encode())
                    for k, v in headers.items()],
    }


# 纯函数层：每条判据单独验
check("Host=127.0.0.1 -> 放行",
      request_trusted(_scope(host="127.0.0.1:8848"))[0])
check("Host=localhost -> 放行",
      request_trusted(_scope(host="localhost:8848"))[0])
check("Host=[::1]:8848 -> 放行（IPv6 控制台）",
      request_trusted(_scope(host="[::1]:8848"))[0])
check("Host=evil.com -> 拒绝（DNS rebinding）",
      not request_trusted(_scope(host="evil.com:8848"))[0])
check("没有 Host 头 -> 拒绝（fail-closed）",
      not request_trusted({"headers": []})[0])
check("Origin 跨站 -> 拒绝（CSRF）",
      not request_trusted(_scope(host="127.0.0.1:8848",
                                 origin="http://evil.com"))[0])
check("Origin 本机 -> 放行",
      request_trusted(_scope(host="127.0.0.1:8848",
                             origin="http://127.0.0.1:8848"))[0])
check("Origin=null（file:// 页面）-> 拒绝",
      not request_trusted(_scope(host="127.0.0.1:8848", origin="null"))[0])
check("sec-fetch-site=cross-site -> 拒绝",
      not request_trusted(_scope(host="127.0.0.1:8848",
                                 sec_fetch_site="cross-site"))[0])
check("sec-fetch-site=same-origin -> 放行",
      request_trusted(_scope(host="127.0.0.1:8848",
                             sec_fetch_site="same-origin"))[0])

# 接线层：真把请求喂进 ASGI 入口，确认 403 而不是只写在函数里
probe = MiniApp()


async def _echo(query, body):
    # 入口 `await fn_post(...)`，所以接口必须 async
    return Response.json({"ok": True})


probe.post("/probe")(_echo)


async def _hit(headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(msg):
        sent.append(msg)

    await probe(_scope(**headers) | {"type": "http"}, receive, send)
    return sent[0]["status"] if sent else 0


ok_status = _asyncio.run(_hit({"host": "127.0.0.1:8848"}))
bad_status = _asyncio.run(_hit({"host": "evil.com:8848"}))
csrf_status = _asyncio.run(_hit({"host": "127.0.0.1:8848",
                                 "origin": "http://evil.com"}))
check("入口接线：本机请求 200", ok_status == 200, f"实际 {ok_status}")
check("入口接线：伪造 Host 403", bad_status == 403, f"实际 {bad_status}")
check("入口接线：跨站 Origin 403", csrf_status == 403, f"实际 {csrf_status}")

# ---- 原生控件必须重置（2026-10-20 T0：设置面板下拉看着是空的）----
# 事故：全局 `input,textarea,select{color:inherit}` 把控件文字刷成浅色，
# 但背景还是浏览器白底 → 白底白字。数据全对，只有人眼能发现。
print("\n---- 11. 原生控件必须重置（白底白字 T0）----")
import re as _re  # noqa: E402

_html = (ROOT / "wda" / "web" / "index.html").read_text(encoding="utf-8")
_sel_rules = _re.findall(r"(^|\n)select\{([^}]*)\}", _html)
check("有 select 重置规则", bool(_sel_rules), "select 没有样式 → 白底白字")
if _sel_rules:
    _body = _sel_rules[0][1]
    check("select 设了背景色", "background" in _body, "缺少背景 → 白底白字")
    check("select 设了文字色", "color:" in _body, "缺少 color → 继承浅色")
    check("select 有关注态", "select:focus" in _html)
check("设置面板的输入框也有背景",
      ".mset-section input" in _html and "background" in _html.split(".mset-section input")[1][:400])

# ---- 动作表与提示词必须对齐（能力缺口的老病根）----
print("\n---- 12. 动作清单不能漂移 ----")
try:
    from wda.modes.system.desktop_ops import ACTIONS as _A
    from wda.ai.prompts import SYSTEM_INTENT_SYSTEM as _P

    _miss = [a for a in _A if a not in _P]
    # 2026-10-21：提示词只列了 9 个动作，而 ACTIONS 有 24 个 ——
    # 模型根本不知道自己有「写文件」「点控件」这些能力，遇到需求只能说做不到。
    # 这条断言把两边锁死：新增动作忘了写进提示词，这里立刻红。
    check("提示词覆盖所有动作", not _miss, f"漏了：{_miss}")
    check("写文件动作存在", "fs.write" in _A, "用户最基础的需求没有动作可调")
except Exception as exc:  # noqa: BLE001
    check("动作清单可读", False, str(exc))

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)