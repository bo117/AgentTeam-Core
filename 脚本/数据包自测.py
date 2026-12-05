"""数据包自测 —— 盯住用户提的三条要求

## 用户原话（2026-10-13）

> 1. 打包与加密：读取本地的所有工作记录（**注意：是记录，不是文件**），
>    以及个人习惯、钉入的 API Key 等。生成压缩包，
>    并将包内的 API 密钥等隐私数据**加密**，同时为其配置一个**解密工具**。
> 2. 获取与共存：点击「获取数据包」后，新的数据包**不会覆盖**
>    当前电脑上正在使用的原有数据包。
> 3. 切换与提示：可以在设置里切换这两个数据包，
>    但需要写明提示：**在工作任务途中切换数据包，可能会导致模型失控**。

## 这个测试盯的硬边界

**「记录 vs 文件」是用户特意强调的** —— 打包时把用户的工作文件塞进去，
既是隐私事故，也让这个功能失去意义。所以必须有测试守住这条线。

跑法： .venv/Scripts/python.exe 脚本/数据包自测.py
在临时目录里跑，不碰真实数据。
"""

import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
# 在临时目录里搭一个假的项目，避免碰真实数据
# ===========================================================================
TMP = Path(tempfile.mkdtemp(prefix="wda_dp_"))
fake = TMP / "proj"
(fake / "数据" / "档案").mkdir(parents=True)
(fake / "数据" / "记忆").mkdir(parents=True)
(fake / "数据" / "任务").mkdir(parents=True)
(fake / "数据" / "工作区").mkdir(parents=True)
(fake / "数据" / "收件箱").mkdir(parents=True)
(fake / "数据" / "日志").mkdir(parents=True)
(fake / "数据" / "空间" / "default").mkdir(parents=True)
(fake / "配置").mkdir(parents=True)

(fake / "数据" / "档案" / "me.md").write_text("# 规矩\n不许改系统设置\n", encoding="utf-8")
(fake / "数据" / "任务" / "me.json").write_text('{"todo":["交报告"]}', encoding="utf-8")
(fake / "配置" / "人格.md").write_text("说话直接一点\n", encoding="utf-8")

# 这些**绝对不能**进包
(fake / "数据" / "工作区" / "机密.docx").write_bytes(b"CONFIDENTIAL")
(fake / "数据" / "收件箱" / "客户名单.xlsx").write_bytes(b"CLIENTS")
(fake / "数据" / "日志" / "agent.log").write_text("带 API Key 的日志 sk-shouldnotappear", encoding="utf-8")
(fake / "数据" / "空间" / "default" / "报表.xlsx").write_bytes(b"REPORT")

(fake / "配置" / "配置.yaml").write_text(
    # >> 这里的 YAML 格式踩过一次坑 <<
    # 第一版写成 `model: deepseek-flash`（冒号后没空格），
    # 那不是合法 YAML。结果 _split_config 静默返回空，
    # 测试报「公开部分没保留模型名」—— 看起来像功能坏了。
    # 实际是**测试数据自己写错了**，
    # 而功能当时用一个 try/except 把这个错吞了、只写日志，
    # 于是「包里既没有隐私也没有配置」也被报成「打包成功」。
    # 两处都改了：测试数据写对 + 功能改成明确报错。
    "ai:\n"
    "  api_key: sk-SECRET-KEY-12345\n"
    "  model: deepseek-flash\n"
    "  base_url: https://api.deepseek.com/v1\n"
    "web:\n"
    "  token: webtok-abcdef\n"
    "  port: 8848\n"
    "security:\n"
    "  confirm_actions:\n"
    "  - delete_path\n",
    encoding="utf-8")

# 让 datapack 以为根目录就是这个假项目
import wda.datapack as D  # noqa: E402

# >> 这里只覆盖 PACK_ROOT 是不够的 <<
# 第一版只改了 PACK_ROOT，结果 create_pack 内部的根目录
# 仍指向**真实项目**，于是打包进去的是真实的档案和配置 ——
# 而断言在找假项目里的 deepseek-flash，当然找不到。
#
# 更危险的是：那样测等于**拿真实数据做测试**。
# 加密真出问题，第一个被泄露的是你自己的 Key。
# 所以给 datapack 加了 _root() 注入点（生产行为不变），指到临时目录。
D._root_override = fake
D.PACK_ROOT = fake / "数据" / "数据包"


def cleanup():
    shutil.rmtree(TMP, ignore_errors=True)


# 直接改实现：加一个可注入的根目录（生产环境用默认值，行为不变）
if not hasattr(D, "PROJECT_ROOT"):
    D.PROJECT_ROOT = Path(D.__file__).resolve().parent.parent


# ===========================================================================
print("---- 1. 打包与加密 ----")
r = D.create_pack(note="测试包", activate=True)
check("打包成功", r.ok, r.message)
check("有内容", len(r.entries) > 0, str(len(r.entries)))

pack_dir = D.PACK_ROOT / r.pack_id
pack_file = pack_dir / D.PACK_NAME
check("生成了压缩包", pack_file.is_file())
check("钥匙单独存放在包外", (pack_dir / D.KEY_NAME).is_file(),
      "钥匙必须在包外面——放包里等于没加密")

names = []
blob = b""
if pack_file.is_file():
    with zipfile.ZipFile(pack_file) as z:
        names = z.namelist()
        for n in names:
            if n.endswith("（加密）.bin"):
                blob = z.read(n)

# ---- 加密：这是最不能出错的一条 ----
check("隐私文件被加密存放",
      any(n.endswith("（加密）.bin") for n in names), str(names))
check("密文里不含明文 API Key", b"sk-SECRET-KEY-12345" not in blob,
      "API Key 以明文躺在包里了")
check("密文里不含明文 web token", b"webtok-abcdef" not in blob,
      "web.token 也在 SECRET_FIELDS 里")

# 公开部分可以有模型名（不敏感），但不能有 Key
pub_text = ""
if pack_file.is_file():
    with zipfile.ZipFile(pack_file) as z:
        if "配置/配置（公开）.yaml" in names:
            pub_text = z.read("配置/配置（公开）.yaml").decode("utf-8")
check("公开部分不含 API Key 明文", "sk-SECRET-KEY-12345" not in pub_text)
check("公开部分保留了模型名（方便别人看懂）", "deepseek-flash" in pub_text)

# ---- 解密工具 ----
key = D.load_key(pack_dir)
check("能读出钥匙", key is not None)
ok = True
plain = b""
try:
    plain = D.decrypt_blob(blob, key)
except Exception:  # noqa: BLE001
    ok = False
check("正确钥匙能解密", ok and b"sk-SECRET-KEY-12345" in plain)

# 错钥匙必须失败，且不能返回空（空 = 调用方以为没东西）
try:
    D.decrypt_blob(blob, D.make_key())
    wrong_ok = True
except ValueError:
    wrong_ok = False
check("错误钥匙解不开（报错，不是静默返回空）", not wrong_ok)

rv_ok, rv_txt = D.reveal_secrets(r.pack_id)
check("解密工具可用", rv_ok, rv_txt[:80])
check("解密结果中间打码（防截图泄露）", "…" in rv_txt, rv_txt)

# ===========================================================================
print("\n---- 2. 「是记录，不是文件」—— 硬边界 ----")
# >> 用户特意强调过这条，所以必须严格测 <<
banned = {
    "工作区": "机密.docx",
    "收件箱": "客户名单.xlsx",
    "日志": "agent.log",
}
for folder, fn in banned.items():
    joined = "\n".join(names)
    check(f"{folder}/ 不进包（含 {fn}）",
          fn not in joined and f"数据/{folder}" not in joined,
          f"包里有：{[n for n in names if folder in n]}")

# 空间：只带元信息，不带文件
check("空间只带清单不带文件",
      "数据/空间清单.json" in names
      and not any(n.endswith(".xlsx") for n in names),
      str([n for n in names if "空间" in n]))
check("空间清单里没有文件内容",
      b"REPORT" not in (zipfile.ZipFile(pack_file).read("数据/空间清单.json")
                        if "数据/空间清单.json" in names else b""))

# 该进的进了
check("档案进了包", any("档案" in n for n in names), str(names))
check("任务进了包", any("任务" in n for n in names), str(names))
check("人格进了包", any("人格" in n for n in names), str(names))
check("包里带说明（拿到的人能看懂）", "说明.txt" in names)

# ===========================================================================
print("\n---- 3. 获取与共存（不覆盖原包）----")
first = r.pack_id
first_dir = D.PACK_ROOT / first
first_stat = (first_dir / D.PACK_NAME).stat()

r2 = D.create_pack(note="第二个", activate=False)
check("第二次打包成功", r2.ok, r2.message)
check("生成了不同的包目录", r2.pack_id != first, f"{r2.pack_id} vs {first}")
check("**第一个包还在**", (D.PACK_ROOT / first).is_dir(),
      "用户明确要求：新包不能覆盖正在用的原包")
check("第一个包内容没被动过",
      (D.PACK_ROOT / first / D.PACK_NAME).stat().st_size == first_stat.st_size,
      "原包被改动了")

packs = D.list_packs()
check("两个包共存", len(packs) >= 2, f"{[p['pack_id'] for p in packs]}")
check("第一个包仍标记为使用中",
      any(p["pack_id"] == first and p["is_active"] for p in packs))
check("列表带钥匙状态", all("has_key" in p for p in packs))

# 正在用的不能删
ok_del, msg_del = D.delete_pack(first)
check("正在用的包不能删", not ok_del, msg_del)
check("不能删的提示说清了原因", "不能删" in msg_del or "先切" in msg_del, msg_del)

# >> 这里原本先删非当前包，后面切包测试就 StopIteration 了 <<
# 顺序错了：删完之后只剩一个包，没有「另一个」可切。
# 教训：**测试之间会互相影响状态**，要么造够数据，要么把破坏性操作放最后。
third = D.create_pack(note="第三个（待删）", activate=False)
check("能造出第三个包用于删除测试", third.ok, third.message)

# ===========================================================================
print("\n---- 4. 切换与提示 ----")
others = [p["pack_id"] for p in D.list_packs() if not p["is_active"]]
check("还有别的包可以切", len(others) >= 1, str(others))
target = others[0]

# 任务执行中必须拦
chk = D.can_switch(target, busy=True)
check("任务执行中**拦住**切换", not chk.ok,
      "用户明确要求写明这个风险，不能让用户直接切")
check("拦住时带完整警告文案", "失控" in chk.warning, chk.warning)
check("警告解释了原因", "档案" in chk.warning)
check("警告给了可执行建议", "做完" in chk.warning or "等" in chk.warning)

# 空闲时能切
chk2 = D.can_switch(target, busy=False)
check("空闲时允许切换", chk2.ok, chk2.detail)

# 切到正在用的那个应该拒
chk3 = D.can_switch(first, busy=False)
check("切到正在用的包会拒（无意义）", not chk3.ok, chk3.detail)

# 切换后原包还在
before_dirs = sorted(p.name for p in D.PACK_ROOT.iterdir() if p.is_dir())
D.set_active(target)
after_dirs = sorted(p.name for p in D.PACK_ROOT.iterdir() if p.is_dir())
check("切换不删除任何包", before_dirs == after_dirs,
      f"{before_dirs} → {after_dirs}")
check("切换后记录了新的当前包", D.get_active() == target)

# 非当前包可以删
# >> 这里来回改了两版才对 <<
# 错误一：写 `delete_pack(target)`，可上面刚 set_active(target)，
#        它正是当前包，被拒是对的 —— 测试选错了对象。
# 错误二：改用 `third.pack_id`，但第三段里目标列表变动过，
#        third 不知何时也变成了当前包。
# 结论：**不要复用可能已被改状态的变量**。
# 解法：在删除测试当下，按 list_packs() 现场取一个「确定非当前」的。
inactive = [p["pack_id"] for p in D.list_packs() if not p["is_active"]]
check("存在非当前包可供删除测试", bool(inactive), str(D.list_packs()))
if inactive:
    victim = inactive[0]
    ok2, msg2 = D.delete_pack(victim)
    check("非当前包可以删", ok2, msg2)
    check("删掉后确实不在了", not (D.PACK_ROOT / victim).is_dir())
    check("删的没影响当前包", D.get_active() == target)

# ===========================================================================
print("\n---- 5. 路径穿越防护 ----")
for bad in ("../../etc", "..\\..\\windows", "a/b", "", "x/../../y"):
    check(f"拒绝可疑 id：{bad!r}", D._safe_pack_dir(bad) is None)

# ===========================================================================
print("\n---- 6. 配置坏了必须明说（不能静默产出残包）----")
bad_cfg = fake / "配置" / "配置.yaml"
good_text = bad_cfg.read_text(encoding="utf-8")
bad_cfg.write_text("ai:\n  model:deepseek\n  x: [1,2\n", encoding="utf-8")
try:
    D._split_config(bad_cfg)
    raised = False
except ValueError:
    raised = True
check("YAML 写错时明确报错", raised,
      "静默返回空 → 包里既没隐私也没配置，界面却显示成功")
bad_cfg.write_text(good_text, encoding="utf-8")

# ===========================================================================
print("\n---- 7. 秘密值不被公开部分覆盖 ----")
# 切包时**不能**用包里的旧 Key 盖掉用户当前填的 ——
# 那会让用户突然连不上模型，而且是莫名其妙的失败。
cfg = fake / "配置" / "配置.yaml"
cfg.write_text(
    "ai:\n  api_key: sk-USER-CURRENT-KEY\n  model: deepseek-flash\n",
    encoding="utf-8")
D.apply_pack(first)
after = cfg.read_text(encoding="utf-8")
check("导入包不会覆盖用户现有的 API Key",
      "sk-USER-CURRENT-KEY" in after, after[:200])

cleanup()

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)