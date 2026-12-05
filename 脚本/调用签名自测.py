"""静态校验「调用处传的参数」和「函数签名」对不对得上。

为什么单独一个：`_post_stream() takes 2 positional arguments but 3 were given`
—— 调用处传了 `on_reasoning`，函数体里也用了它，唯独签名没接这个参数。
后果是**每一次走流式的模型调用都 TypeError**，而流式是默认路径，
所以「它听不到人说话 / 说什么都答不上」。

为什么既有测试没抓到：200 项代码自测用假模型跑引擎，
假模型不经过 AIClient；端到端自检走「拿得到 Key 才会跑」的分支，
本机当时没配 DeepSeek Key，这条路一直没被走到。
**测试全绿不等于这条路被走过。**

做法：ast 建 parent 表（**别用 ast.walk 找归属**，身份比较不可靠，
会让检查全成空转——写第一版时正是这样，一次「0 问题」骗了自己），
再找「self.method(位置参数个数)」超出签名的调用。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TARGETS = [
    ROOT / "wda" / "ai" / "client.py",
    ROOT / "wda" / "coding" / "engine.py",
    ROOT / "wda" / "mcp.py",
    ROOT / "wda" / "app.py",
    ROOT / "wda" / "security.py",
]


def collect(tree: ast.AST) -> dict[str, dict[str, tuple[int, bool, bool]]]:
    """{类名: {方法名: (位置参数个数, 有无 *args/**kwargs, 是否 staticmethod)}}"""
    out: dict[str, dict[str, tuple[int, bool, bool]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        methods: dict[str, tuple[int, bool, bool]] = {}
        for i, item in enumerate(node.body):
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            a = item.args
            n_pos = len(a.posonlyargs) + len(a.args)
            # staticmethod 没有 self，调用点 self.foo(x) 里的 x 就是要收的参数；
            # 实例方法的 self 由绑定注入、不出现在实参里，所以容量要减 1。
            # 混为一谈会让所有 @staticmethod 全报假红（第一版就这毛病）。
            deco = {ast.unparse(d) for d in item.decorator_list}
            is_static = "staticmethod" in deco
            methods[item.name] = (n_pos, a.vararg is not None or a.kwarg is not None, is_static)
        if methods:
            out[node.name] = methods
    return out


def _parents(tree: ast.AST) -> dict[int, ast.AST]:
    table: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            table[id(child)] = node
    return table


def _enclosing_class(table: dict[int, ast.AST], target: ast.AST) -> str | None:
    cur = table.get(id(target))
    while cur is not None:
        if isinstance(cur, ast.ClassDef):
            return cur.name
        cur = table.get(id(cur))
    return None


def check_calls(tree: ast.AST, sigs: dict) -> list[tuple[str, int, str]]:
    problems: list[tuple[str, int, str]] = []
    table = _parents(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "self"):
            continue
        cls = _enclosing_class(table, node)
        if cls is None or cls not in sigs:
            continue
        name = func.attr
        if name not in sigs[cls]:
            continue
        n_pos, has_var, is_static = sigs[cls][name]
        if has_var:
            continue
        # 实例方法的签名第一个参数是 self，调用点 self.method(x) 里的 x 才是实参；
        # staticmethod 没有 self，参数一一对应。混淆这两者会全盘假红。
        capacity = n_pos if is_static else n_pos - 1
        given = len(node.args)
        if given > capacity:
            kind = "staticmethod" if is_static else "实例方法"
            problems.append((cls, node.lineno,
                             f"{cls}.{name}()（{kind}）传了 {given} 个位置参数，"
                             f"签名只收 {capacity} 个"))
    return problems


def count_checkable(tree: ast.AST, sigs: dict) -> int:
    """实际参与检查的调用数 —— 0 意味着这轮扫描是空转，必须视为失败。"""
    table = _parents(tree)
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
            cls = _enclosing_class(table, node)
            if cls in sigs and node.func.attr in sigs[cls]:
                n += 1
    return n


def main() -> int:
    bad = 0
    total_calls = 0
    for f in TARGETS:
        if not f.is_file():
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        sigs = collect(tree)
        problems = check_calls(tree, sigs)
        n = count_checkable(tree, sigs)
        total_calls += n
        print(f"{'OK' if not problems else 'FAIL':<5} {f.relative_to(ROOT)}"
              f"  （{len(sigs)} 个类 / {n} 处调用可比对）")
        for cls, line, msg in problems:
            print(f"       第 {line} 行：{msg}")
            bad += 1
    print()
    if total_calls == 0:
        # 空转比不检查更坏：它会一直报「通过」，把真 bug 盖住
        print("结果：一处调用都没比对上 —— 扫描空转了，不能当通过")
        return 1
    if bad:
        print(f"结果：{bad} 处调用与签名对不上（运行时会直接 TypeError）")
        return 1
    print(f"结果：0 处（共比对 {total_calls} 处调用）")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())