"""加速器自测：Go 路径与 Python 路径必须同口径，且加速器坏掉时能回落。

分三块：
1. 等价性：同一个文件分别用两条路径算，字段、取整、上限必须一致。
2. 大文件：超过 5MB 的文件现在能算（原来直接拒绝），行数是全量而非抽样。
3. 可用性：二进制缺失/路径不存在时，工具要给明确失败而不是假装成功。
"""
from __future__ import annotations

import csv
import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CHECKS = 0
FAILS: list[str] = []
TMP = Path(tempfile.mkdtemp(prefix="accel-test-"))


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(f"{name}{('：' + detail) if detail else ''}")


def write_csv(path: Path, rows: int, *, negatives: int = 0, chinese: bool = False) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["order", "warehouse", "qty", "amount"] if not chinese
                        else ["编号", "仓库", "数量", "金额"])
        for i in range(rows):
            qty = random.randint(1, 100)
            amount = round(random.uniform(1, 500), 2)
            if i < negatives:
                qty = -qty
            writer.writerow([f"SO-{i:06d}", random.choice("ABC"), qty, amount])
    return path


def close(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def main() -> int:
    from wda import accel
    from wda.toolkit import _csv_report_python, _csv_summary

    binary = accel.binary_path()
    if binary is None:
        print("加速器二进制不存在，请先运行 脚本/构建加速器.py")
        return 2
    print(f"加速器 {binary}")

    # ---------------- 1. 等价性 ----------------
    for label, rows, neg, cn in (("英文表头 300 行含负数", 300, 40, False),
                                 ("中文表头 1200 行", 1200, 0, True)):
        path = write_csv(TMP / f"eq-{rows}.csv", rows, negatives=neg, chinese=cn)
        for group_by in ("", "warehouse" if not cn else "仓库"):
            py = _csv_report_python(path, group_by)
            go = accel.csv_summary(str(path), group_by)
            check(f"{label}｜分组={group_by or '无'}：列一致", py["columns"] == go["columns"],
                  f"{py['columns']} vs {go['columns']}")
            check(f"{label}｜分组={group_by or '无'}：行数一致", py["rows"] == go["rows"],
                  f"{py['rows']} vs {go['rows']}")
            check(f"{label}｜分组={group_by or '无'}：数值列一致",
                  sorted(py["numeric"]) == sorted(go["numeric"]),
                  f"{sorted(py['numeric'])} vs {sorted(go['numeric'])}")
            for column, stats in py["numeric"].items():
                other = go["numeric"].get(column, {})
                same = all(close(float(stats[key]), float(other.get(key, 0))) for key in ("sum", "min", "max", "mean"))
                check(f"{label}｜{column}：统计值一致", same, f"{stats} vs {other}")
            check(f"{label}｜分组={group_by or '无'}：负数行条数一致",
                  len(py["negative_rows"]) == len(go["negative_rows"]),
                  f"{len(py['negative_rows'])} vs {len(go['negative_rows'])}")
            if group_by:
                check(f"{label}｜分组键一致", sorted(py["groups"]) == sorted(go["groups"]),
                      f"{sorted(py['groups'])} vs {sorted(go['groups'])}")
                same_sums = all(
                    close(py["groups"][key].get(col, 0), go["groups"][key].get(col, 0))
                    for key in py["groups"] for col in py["groups"][key])
                check(f"{label}｜分组求和一致", same_sums)

    # ---------------- 2. 大文件走全量 ----------------
    big = write_csv(TMP / "big.csv", 400_000)
    size_mb = big.stat().st_size / 1024 / 1024
    check("大文件确实超过 5MB 阈值", size_mb > 5, f"{size_mb:.1f} MB")
    ok, text = _csv_summary({"path": str(big), "group_by": "warehouse"})
    check("超过 5MB 的文件现在可以汇总", ok, text[:200])
    if ok:
        report = json.loads(text)
        check("大文件是全量行数而不是 1 万行抽样", report["rows"] == 400_000, str(report.get("rows")))
        check("大文件不标截断", report["truncated"] is False, str(report.get("truncated")))
        check("大文件仍有分组结果", set(report.get("groups") or {}) == {"A", "B", "C"},
              str(sorted((report.get("groups") or {}).keys())))
        # 与纯 Python 在同样数据上的结果对齐（Python 抽样 1 万行，取同一前缀对照）
        prefix = TMP / "big-prefix.csv"
        with big.open(encoding="utf-8") as src, prefix.open("w", encoding="utf-8", newline="") as dst:
            for index, line in enumerate(src):
                if index > 10_000:
                    break
                dst.write(line)
        sample = _csv_report_python(prefix, "warehouse", limit_rows=10_000)
        check("大文件总量与抽样口径不矛盾（总量 ≥ 抽样）",
              report["rows"] >= sample["rows"], f"{report['rows']} vs {sample['rows']}")

    # ---------------- 3. 不可用时的行为 ----------------
    env_before = os.environ.get("AGENTTEAM_ACCEL")
    os.environ["AGENTTEAM_ACCEL"] = str(TMP / "nowhere.exe")
    accel.close()   # 进程是懒启动的：不先收掉，改环境变量不会生效
    try:
        check("找不到二进制时 available() 为假", accel.available() is False)
        ok2, text2 = _csv_summary({"path": str(big)})
        check("大文件缺少加速器时明确失败而不是假装成功", ok2 is False, text2[:120])
        check("失败说明里有补救动作", "构建加速器" in text2, text2[:160])
        small = write_csv(TMP / "small.csv", 50)
        ok3, _ = _csv_summary({"path": str(small)})
        check("小文件不依赖加速器照常工作", ok3 is True)
    finally:
        if env_before is None:
            os.environ.pop("AGENTTEAM_ACCEL", None)
        else:
            os.environ["AGENTTEAM_ACCEL"] = env_before

    # ---------------- 4. 非法输入 ----------------
    bad_group = TMP / "bad-group.csv"
    write_csv(bad_group, 10)
    ok4, text4 = _csv_summary({"path": str(bad_group), "group_by": "不存在的列"})
    check("group_by 不存在时拒绝并列出可选列", ok4 is False and "不在 CSV 列中" in text4, text4[:120])

    corrupt = TMP / "corrupt.csv"
    corrupt.write_bytes(b"\xff\xfe\x00\x00not a csv")
    ok5, text5 = _csv_summary({"path": str(corrupt)})
    check("编码无法识别时给出明确失败", ok5 is False and ("编码" in text5 or "表头" in text5), text5[:120])

    # ---------------- 5. 文件系统：与技能里的 Python 实现对账 ----------------
    import importlib.util

    def load_skill(name: str):
        path = ROOT / "技能" / name / "skill.py"
        spec = importlib.util.spec_from_file_location(f"skill_{name}", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module

    tree = TMP / "tree"
    (tree / "深" / "层").mkdir(parents=True)
    (tree / "node_modules" / "dep").mkdir(parents=True)
    (tree / "big.bin").write_bytes(b"x" * (3 * 1024 * 1024))
    (tree / "深" / "mid.bin").write_bytes(b"y" * (2 * 1024 * 1024))
    (tree / "深" / "层" / "dup-a.txt").write_bytes(b"z" * 4096)
    (tree / "dup-b.txt").write_bytes(b"z" * 4096)
    (tree / "same-size-diff.txt").write_bytes(b"w" * 4096)
    (tree / "tiny.txt").write_bytes(b"hi")
    (tree / "node_modules" / "dep" / "huge.bin").write_bytes(b"q" * (9 * 1024 * 1024))

    scan_skill = load_skill("大文件扫描")

    py_scan = scan_skill._scan(tree, 1.0, 30)
    go_scan = accel.fs_scan(str(tree), min_bytes=1024 * 1024, limit=30)
    go_pairs = [(Path(item["path"]), item["bytes"] / 1024 ** 2) for item in go_scan["items"]]
    check("大文件扫描：两条路径给出同一批文件",
          [str(p) for p, _ in py_scan] == [str(p) for p, _ in go_pairs],
          f"{[str(p) for p, _ in py_scan]} vs {[str(p) for p, _ in go_pairs]}")
    check("大文件扫描：跳过 node_modules",
          all("node_modules" not in str(p) for p, _ in go_pairs), str([str(p) for p, _ in go_pairs]))
    check("大文件扫描：体积一致",
          all(abs(a[1] - b[1]) < 1e-6 for a, b in zip(py_scan, go_pairs)),
          f"{[a[1] for a in py_scan]} vs {[b[1] for b in go_pairs]}")
    check("大文件扫描：limit 生效", len(go_pairs) <= 30, str(len(go_pairs)))

    # 按内容查重**没换**：这一项只验证技能仍走 Python 且结论正确，
    # 防止有人后来「顺便」把它也接到加速器上却没量过。
    dup_skill = load_skill("重复文件查找")
    py_dupes = dup_skill._find_duplicates(tree)
    check("重复文件仍由 Python 判定且识别出内容相同的一对",
          len(py_dupes) == 1 and len(py_dupes[0][1]) == 2, str(py_dupes))
    check("同尺寸不同内容不算重复",
          all("same-size-diff" not in str(p) for _w, group in py_dupes for p in group),
          str(py_dupes))

    accel.close()

    print(f"共 {CHECKS} 项检查，失败 {len(FAILS)} 项")
    for line in FAILS:
        print("× " + line)
    print("== 结论：" + ("通过" if not FAILS else "不通过") + " ==")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
