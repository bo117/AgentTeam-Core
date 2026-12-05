"""思考过程与工作区可选 —— 自测（2026-10-13）

## 用户提的两件事

**1. 思考过程要能看到「改了哪些文件、改了多少行」**

用户原话（连着说了三遍）：
> 我要的是什么样的思考过程：能在思考过程中看到改了哪些文件、改了多少行。

参照样例（WorkBuddy 的输出）：
```
编辑 依赖.txt +6 -0
创建 13-数据包.md +188 -0
```

原来的实现只有 `edit → ok` —— 光有工具名和成败，
**用户没法判断这个 Agent 是不是在乱改**：
改 2 行和重写整个项目，界面上长得一模一样。

**2. 打包时工作区文件是可选**

用户原话：
> 打包的时候工作区文件是可选

之前我把「工作区文件不进包」写成了硬边界。那是对的默认值，
但不该是唯一选项 —— 有时就是要把整个项目交给别人。

跑法：
- Python 部分： .venv/Scripts/python.exe 脚本/思考过程自测.py
- JS 部分：     node 脚本/思考过程自测.js
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"\n     {detail}" if detail and not ok else ""))


# ===========================================================================
print("---- 1. 工具名翻译成人话 ----")
from wda.coding.engine import _describe_call, _tool_label  # noqa: E402

for raw, want in [
    ("edit", "编辑"),
    ("write", "新建"),
    ("grep", "搜索"),
    ("exec.run", "运行"),
    ("fs.read", "读取"),
]:
    got = _tool_label(raw)
    check(f"{raw} → {want}", got == want, f"实际 {got!r}")

check("认不出来的工具名原样返回（不编词）",
      _tool_label("some_brand_new_tool") == "some_brand_new_tool")

# 这两条一开始被我放进 JS 测试里了，找不到 —— 因为它们在 Python 侧。
# 教训：**放错文件的断言会永远红**，而永远红的测试等于没有测试。
import inspect  # noqa: E402

_src = inspect.getsource(_describe_call)
check("只有改动类工具才报行数（MUTATING 过滤）",
      "MUTATING" in _src and "mutating" in _src,
      "搜索/读取也显示行数 = 误导：用户会以为搜索顺带改了文件")
from wda.coding.engine import _TOOL_LABEL  # noqa: E402

check("工具名翻译表是模块级的（能被单独测）",
      "edit" in _TOOL_LABEL and "write" in _TOOL_LABEL)

# ===========================================================================
print("\n---- 2. 行数统计（真实改文件）----")
import shutil  # noqa: E402
import tempfile  # noqa: E402

from wda.coding.tools import ToolBox  # noqa: E402
from wda.coding.workspace import Workspace  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="wda_think_"))
(tmp / "a.txt").write_text("\n".join(f"l{i}" for i in range(1, 11)) + "\n", encoding="utf-8")

ws = Workspace(tmp)
ws.scan()
box = ToolBox(ws)


class Call:
    def __init__(self, tool, args):
        self.tool, self.args = tool, args


class Res:
    ok = True


class ResFail:
    ok = False


# 改 2 行 + 加 1 行
before = (tmp / "a.txt").read_text(encoding="utf-8")
box._remember("a.txt", before)
(tmp / "a.txt").write_text(
    "\n".join(["l1", "l2 改了", "NEW"] + [f"l{i}" for i in range(4, 11)]) + "\n",
    encoding="utf-8")

a, d = box.change_stats("a.txt")
# >> 这里第一版期望 +2 -1，是我自己算错了 <<
# 实际：l2 被改（删一行 + 加一行）、l3 没了（删一行）、新增 NEW（加一行）
# 所以是 +2 -2。功能一直是对的，错的是期望值。
# 这已经是今天第三次「测试自己错了、工具是对的」。
check("算出增加行数（改1行+新增1行）", a == 2, f"实际 +{a}")
check("算出删除行数（改1行+删1行）", d == 2, f"实际 -{d}")

txt = _describe_call(Call("edit", {"path": "a.txt"}), Res, box)
check("输出格式是「编辑 文件 +增 -删」",
      txt.startswith("编辑 a.txt +") and " -" in txt, f"实际：{txt}")

# 新建文件：只加不删
(tmp / "new.py").write_text("", encoding="utf-8")
box._remember("new.py", None)
(tmp / "new.py").write_text("x=1\ny=2\n", encoding="utf-8")
txt2 = _describe_call(Call("write", {"path": "new.py"}), Res, box)
check("新建显示 +2 -0", "+2 -0" in txt2, f"实际：{txt2}")

# 失败要标出来
txt3 = _describe_call(Call("edit", {"path": "a.txt"}), ResFail, box)
check("失败会标出来", "失败" in txt3, f"实际：{txt3}")

# >> 这里原来给所有工具都加行数，grep 也显示「+7 -7」<<
# 搜索没改任何文件，显示行数是误导 ——
# 用户会以为「搜索顺带改了 7 行」。
txt4 = _describe_call(Call("grep", {"pattern": "l"}), Res, box)
check("搜索不显示行数（它没改文件）",
      "+" not in txt4 and "-" not in txt4.replace("grep", ""),
      f"实际：{txt4!r}")

txt5 = _describe_call(Call("exec", {"command": "pytest"}), Res, box)
check("运行不显示行数", "+" not in txt5, f"实际：{txt5!r}")

shutil.rmtree(tmp, ignore_errors=True)

# ===========================================================================
print("\n---- 3. 工作区文件可选 ----")
import wda.datapack as D  # noqa: E402

wsroot = Path(tempfile.mkdtemp(prefix="wda_ws_"))
(wsroot / "数据" / "工作区" / "项目").mkdir(parents=True)
(wsroot / "数据" / "档案").mkdir(parents=True)
(wsroot / "数据" / "档案" / "me.md").write_text("档案", encoding="utf-8")
(wsroot / "配置").mkdir()
(wsroot / "配置" / "配置.yaml").write_text("ai:\n  api_key: sk-T\n  model: m\n",
                                          encoding="utf-8")
(wsroot / "数据" / "工作区" / "项目" / "main.py").write_text("print(1)\n", encoding="utf-8")
(wsroot / "数据" / "工作区" / "说明.txt").write_text("说明", encoding="utf-8")
# 放在工作区外面，用来验证防穿越
(wsroot / "配置" / "配置.yaml").write_text("ai:\n  api_key: sk-T\n  model: m\n",
                                          encoding="utf-8")

D._root_override = wsroot
D.PACK_ROOT = wsroot / "数据" / "数据包"

# 默认不带
r0 = D.create_pack(activate=False)
check("默认不打包工作区文件", r0.ok)
import zipfile  # noqa: E402

with zipfile.ZipFile(D.PACK_ROOT / r0.pack_id / D.PACK_NAME) as z:
    names0 = z.namelist()
check("默认包里有档案", any("档案" in n for n in names0), str(names0))
check("默认包里没有 main.py", not any(n.endswith("main.py") for n in names0),
      str(names0))

# 勾了才带
r1 = D.create_pack(activate=False, include_workspace=["项目/main.py"])
check("勾选后打包成功", r1.ok, r1.message)
with zipfile.ZipFile(D.PACK_ROOT / r1.pack_id / D.PACK_NAME) as z:
    names1 = z.namelist()
check("勾了的文件进包了", "工作区/项目/main.py" in names1, str(names1))
# >> 这里断言写错了，工具是对的 <<
# 说明.txt 是**包内自带的说明文档**（让拿到包的人看懂这是什么），
# 不是工作区里的那个。同名的两个东西，断言没区分开。
check("没勾的工作区文件不在包内工作区段里",
      not any(n.startswith("工作区/") and n.endswith("说明.txt") for n in names1),
      str(names1))
check("包内说明文档仍在（本来就该有）",
      "说明.txt" in names1 and not names1[-1].startswith("工作区/"),
      str(names1))

# ===========================================================================
print("\n---- 4. 路径穿越必须挡住 ----")
for bad in ["../配置/配置.yaml", "../../etc/passwd", "项目/../../配置/配置.yaml"]:
    got = D._collect_workspace(wsroot / "数据", [bad])
    check(f"拒绝：{bad}", bool(got) and bool(got[0][2]),
          f"没拒绝！返回 {got}")

# 不存在的文件要说清楚，不能静默
missing = D._collect_workspace(wsroot / "数据", ["不存在的文件.py"])
check("文件不存在时说明原因",
      bool(missing) and bool(missing[0][2]), f"实际 {missing}")

# 超限要说明
D.WORKSPACE_MAX_BYTES_ORIG = D.WORKSPACE_MAX_BYTES
D.WORKSPACE_MAX_BYTES = 1          # 故意调到 1 字节
r2 = D.create_pack(activate=False, include_workspace=["项目/main.py"])
check("超限的文件被跳过并说明",
      r2.ok and any("超过" in w or "上限" in w for w in r2.warnings),
      f"ok={r2.ok} warnings={r2.warnings}")
D.WORKSPACE_MAX_BYTES = D.WORKSPACE_MAX_BYTES_ORIG

# ===========================================================================
print("\n---- 5. 实时思考不能把同一句刷成一片 ----")
# on_reasoning 推的是**累计全文**，而进度栏是追加渲染的。
# 不去重的话一句话被拼 N 遍（实测一句 reasoning 重复 24 次，
# 1399 段 / 23 万字，进度栏全是废话）。这里真起引擎验去重。
try:
    import asyncio as _aio
    from wda.coding.engine import CodingEngine as _CE

    _seg = []

    async def _cb(ev):
        if ev.get("kind") == "thinking":
            _seg.append(str(ev.get("text") or ""))

    class _FakeAI:
        async def chat(self, messages, **kw):
            hook = kw.get("on_reasoning")
            acc = ""
            for piece in ["The user", " is asking", " me to proceed"]:
                acc += piece
                hook(acc)
            return type("R", (), {"reasoning": acc})()

    _eng = _CE(Path.cwd(), ai=None, on_progress=_cb)
    _wrapped = _eng._wrap_ai(_FakeAI())
    _aio.run(_wrapped.chat([]))
    # 三次累计全文 = 三段增量；收尾再推一次同样内容应**不产生新段**
    # （收尾原来推整段全文，而前端是追加渲染，于是最后那段显示两遍）
    _before = len(_seg)
    _wrapped._live("The user is asking me to proceed")
    _before2 = len(_seg)
    check("实时思考推的是增量（不是累计全文刷屏）",
          _before == 3 and _before2 == _before,
          f"3 次累计全文应得到 3 段增量，实得 {_before} 段；"
          f"重推同样的全文应无新增，实得 {_before2-_before} 段新增")
    check("增量段拼起来等于原文（没丢也没重）",
          "".join(_seg) == "The user is asking me to proceed",
          f"三段拼成 {''.join(_seg)!r}")
except Exception as _exc:  # noqa: BLE001
    check("实时思考去重逻辑可跑", False, str(_exc))

# ===========================================================================
print("\n---- 6. 配置坏了不能静默 ----")
(wsroot / "配置" / "配置.yaml").write_text("ai:\n  x: [1,2\n", encoding="utf-8")
try:
    D._split_config(wsroot / "配置" / "配置.yaml")
    raised = False
except ValueError:
    raised = True
check("YAML 写错时明确报错", raised,
      "静默返回空 → 包里既没隐私也没配置，界面却显示成功")

shutil.rmtree(wsroot, ignore_errors=True)

# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)