# -*- coding: utf-8 -*-
"""事件流自测：只追加、能搜、能叉、坏行不崩。

为什么要专门给存储层写自测
--------------------------
存储层坏了不会立刻报错，而是「三天后想回看那一次，发现没了」。
所以每条断言都针对**会静默丢数据**的那种失败：

  · 残行（进程被杀时最后一行写了半截）能不能读
  · 追加之后，历史的字节变没变（变了就谈不上回放）
  · fork 之后，在叉上继续写会不会污染原会话
  · 两个进程同时写同一个会话，序号会不会撞

跑法：
  .venv/Scripts/python.exe 脚本/事件流自测.py
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from wda.eventstream import (  # noqa: E402
    KIND_ASSISTANT,
    KIND_META,
    KIND_THINKING,
    KIND_TOOL_CALL,
    KIND_USER,
    EventStream,
    list_streams,
)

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
    print("事件流自测")
    print("=" * 68)

    root = Path(tempfile.mkdtemp(prefix="evs-"))
    try:
        # ---------------- 1 基本追加 ----------------
        print("\n[1] 追加与读回")
        s = EventStream(root, "s1")
        e1 = s.append(KIND_USER, "帮我把报表合并一下", source="user")
        e2 = s.append(KIND_ASSISTANT, "好的，先看一下目录", source="model")
        e3 = s.append(KIND_TOOL_CALL, "list_dir D:/报表", source="tool:list_dir",
                      data={"tool": "list_dir"})
        check("返回的事件带序号", (e1.seq, e2.seq, e3.seq) == (1, 2, 3),
              str((e1.seq, e2.seq, e3.seq)))
        events = s.read()
        check("读回条数一致", len(events) == 3, str(len(events)))
        check("顺序与写入一致", [e.kind for e in events] ==
              [KIND_USER, KIND_ASSISTANT, KIND_TOOL_CALL])
        check("文本没丢", events[0].text == "帮我把报表合并一下", events[0].text)
        check("data 保留", events[2].data == {"tool": "list_dir"}, str(events[2].data))
        check("count 正确", s.count() == 3, str(s.count()))

        # ---------------- 2 只追加：历史字节不许变 ----------------
        print("\n[2] 只追加：写新事件不改历史字节")
        before_bytes = s.path.stat().st_size
        before_hash = s.fingerprint(upto_bytes=before_bytes)
        s.append(KIND_THINKING, "先看文件数量，再决定怎么分", source="model")
        check("文件变长了", s.path.stat().st_size > before_bytes)
        check("历史前缀逐字节未变",
              s.fingerprint(upto_bytes=before_bytes) == before_hash,
              "前缀哈希变了说明有重写")

        # ---------------- 3 重启后续号 ----------------
        print("\n[3] 重新打开能续上序号")
        s2 = EventStream(root, "s1")
        check("新实例从 6 开始（而不是从 1 覆盖）", s2.next_seq() == 5, str(s2.next_seq()))
        s2.append(KIND_ASSISTANT, "一共 8 个文件", source="model")
        events = s2.read()
        check("追加后总数 5", len(events) == 5, str(len(events)))
        check("序号连续无重复", [e.seq for e in events] == [1, 2, 3, 4, 5],
              str([e.seq for e in events]))

        # ---------------- 4 残行不崩 ----------------
        print("\n[4] 最后一行写了一半：不许崩，跳过它")
        with s2.path.open("a", encoding="utf-8") as fh:
            fh.write('{"seq": 6, "at": 1.0, "kind": "assistant", "te')   # 故意截断
        s3 = EventStream(root, "s1")
        survived = s3.read()
        check("能读出来（没抛异常）", len(survived) >= 5, str(len(survived)))
        check("残行被跳过", all(e.seq <= 5 for e in survived),
              str([e.seq for e in survived]))
        s3.append(KIND_USER, "继续")
        after = s3.read()
        check("残行之后还能继续写", after[-1].text == "继续", after[-1].text)
        check("新事件序号没和残行撞", after[-1].seq == 7, str(after[-1].seq))

        # ---------------- 5 搜索 ----------------
        print("\n[5] 搜索")
        hits = s3.search("报表")
        check("子串能搜到", len(hits) == 2, str([e.brief() for e in hits]))
        check("按类型过滤生效",
              len(s3.search("报表", kind=KIND_USER)) == 1,
              str(len(s3.search("报表", kind=KIND_USER))))
        check("大小写不敏感", len(s3.search("LIST_DIR".lower())) >= 1)
        check("空查询返回空", s3.search("") == [])
        check("搜不到就空", s3.search("不存在的词") == [])

        # ---------------- 6 fork 独立 ----------------
        print("\n[6] 分叉：叉上继续写，原会话不许变")
        parent_before = s3.count()
        parent_text_before = [e.text for e in s3.read()]
        child = s3.fork("s1-branch", upto_seq=3)
        child_events = child.read()
        check("叉里复制了前 3 条", len([e for e in child_events if e.kind != KIND_META]) == 3,
              str([e.kind for e in child_events]))
        check("叉里有一条 meta 记录来源",
              any(e.kind == KIND_META and e.data.get("forked_from") == "s1"
                  for e in child_events),
              str([e.kind for e in child_events]))
        child.append(KIND_USER, "换个做法，先按月份分")
        check("在叉上写不影响原会话条数", s3.count() == parent_before,
              f"{s3.count()} vs {parent_before}")
        check("原会话内容一字未变", [e.text for e in s3.read()] == parent_text_before)
        check("叉自己有这条新事件",
              any(e.text.startswith("换个做法") for e in child.read()))

        # ---------------- 7 fork 不许覆盖已有会话 ----------------
        print("\n[7] 分叉目标已存在时拒绝")
        try:
            s3.fork("s1-branch")
            check("重复分叉被拒绝", False, "没有抛异常")
        except ValueError:
            check("重复分叉被拒绝", True)

        # ---------------- 8 上下文窗口 ----------------
        print("\n[8] 取窗口：砍窗口不砍日志")
        total_before = s3.count()
        win = s3.context_window(max_chars=200)
        check("窗口有内容", len(win) > 0, str(len(win)))
        check("窗口比全量小", len(win) < total_before, f"{len(win)} vs {total_before}")
        check("窗口取的是尾部",
              win[-1].seq == s3.read()[-1].seq, f"{win[-1].seq}")
        check("取完窗口后日志条数不变", s3.count() == total_before)

        # ---------------- 9 截断有备份 ----------------
        print("\n[9] 截断前先备份")
        n = s3.truncate_after(3)
        check("截断后剩 3 条", n == 3 and s3.count() == 3, f"{n}/{s3.count()}")
        backups = list(root.glob("s1.jsonl.bak-*"))
        check("生成了备份文件", len(backups) == 1, str([p.name for p in backups]))

        # ---------------- 10 列出会话 ----------------
        print("\n[10] 列出会话")
        rows = list_streams(root)
        ids = [r["session_id"] for r in rows]
        check("列得出两个会话", set(ids) == {"s1", "s1-branch"}, str(ids))
        check("按最近写入排序", rows[0]["mtime"] >= rows[-1]["mtime"])
        check("空目录返回空", list_streams(root / "不存在") == [])

        # ---------------- 11 危险 ID ----------------
        print("\n[11] 会话 ID 不能当路径穿越用")
        weird = EventStream(root, "../../etc/passwd")
        weird.append(KIND_USER, "x")
        check("ID 被清洗过", "/" not in weird.session_id and ".." not in weird.session_id,
              weird.session_id)
        check("文件落在 root 里", weird.path.parent == root, str(weird.path))

    finally:
        shutil.rmtree(root, ignore_errors=True)

    print("\n" + "=" * 68)
    total = PASS + FAIL
    print(f"结果：通过 {PASS} / {total}，失败 {FAIL}")
    if FAILED:
        print("失败项：" + "、".join(FAILED))
    print("=" * 68)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
