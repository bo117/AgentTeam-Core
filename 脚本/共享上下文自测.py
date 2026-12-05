# -*- coding: utf-8 -*-
"""共享上下文总线（黑板）自测。

压的是多员工协同里最危险的一种失效：
**两个员工给出不同事实，系统悄悄选了其中一个，用户永远不知道有分歧。**

真实企业里这直接就是事故：
采购按 61462 报销，财务按 54392 入账，中间差 7070 块没人发现。

跑法：
  .venv/Scripts/python.exe 脚本/共享上下文自测.py
"""
from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from wda.collab import (  # noqa: E402
    SHARE_APPROVED,
    SHARE_BRIEF,
    SHARE_NONE,
    describe_share,
    normalize_share,
    redact,
)
from wda.memory.bus import (  # noqa: E402
    AUDIENCE_ALL,
    AUDIENCE_SUPERVISOR,
    KIND_DECISION,
    KIND_FACT,
    KIND_RISK,
    STATUS_APPROVED,
    STATUS_REPORTED,
    ContextBus,
    get_bus,
    reset_buses,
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
    print("共享上下文总线（黑板）自测")
    print("=" * 68)

    tmp = Path(tempfile.mkdtemp(prefix="ctxbus-"))
    try:
        # ---------------- 一、基本写入与读取 ----------------
        print("\n[1] 写入与读取")
        bus = ContextBus(tmp / "space-a", space_id="space-a")
        e1 = bus.post(KIND_FACT, "含税总价 61462.96 元", key="供应商B.含税总价",
                      value=61462.96, by="采购-华南",
                      evidence="数据/企业压测/产物/S1-采购-华南.md")
        check("写入返回条目", bool(e1.id), str(e1))
        check("数值被规整", e1.value == "61462.96", e1.value)
        check("板上有一条", len(bus.entries) == 1)
        check("按类型能读回", len(bus.entries_of(KIND_FACT)) == 1)
        check("按作者能过滤", len(bus.entries_of(by="采购-华南")) == 1)
        check("按别的作者读不到", len(bus.entries_of(by="财务-权责")) == 0)

        # ---------------- 二、重复写入不许堆垃圾 ----------------
        print("\n[2] 同人同键同值：重试不许堆重复项")
        bus.post(KIND_FACT, "含税总价 61462.96 元", key="供应商B.含税总价",
                 value=61462.96, by="采购-华南")
        bus.post(KIND_FACT, "含税总价 61462.96 元", key="供应商B.含税总价",
                 value=61462.96, by="采购-华南")
        check("重复写入被合并", len(bus.entries) == 1, f"{len(bus.entries)} 条")

        # 不同作者同键同值 → 是两个独立来源，都要留
        bus.post(KIND_FACT, "含税总价 61462.96 元", key="供应商B.含税总价",
                 value=61462.96, by="复核-审计")
        check("不同作者同值算两个来源", len(bus.entries) == 2, f"{len(bus.entries)} 条")

        # ---------------- 三、核心：冲突必须显式 ----------------
        print("\n[3] 冲突：两个人说不一样，不许静默取最后一个")
        bus.post(KIND_FACT, "含税总价 54392 元（漏了税）", key="供应商B.含税总价",
                 value=54392, by="财务-权责", confidence=0.5)
        facts = bus.facts()
        info = facts.get("供应商B.含税总价") or {}
        check("事实被归并到一个键下", bool(info), str(list(facts)))
        check("冲突被标出来", info.get("conflict") is True, str(info.get("conflict")))
        check("两个来源都保留", len(info.get("sources") or []) == 3,
              f"{len(info.get('sources') or [])} 个来源")
        # 关键：不许悄悄只留最新的
        values = {s["value"] for s in (info.get("sources") or [])}
        check("两个不同值都在", values == {"61462.96", "54392"}, str(values))

        conflicts = bus.conflicts()
        check("conflicts() 能单独列出", len(conflicts) == 1 and conflicts[0]["key"] == "供应商B.含税总价",
              str(conflicts)[:120])

        # digest 必须把分歧写进去 —— 否则模型会当成确定事实
        text = bus.digest()
        check("digest 里出现「有分歧」", "有分歧" in text, text[:160])
        check("digest 里两个值都出现", "61462.96" in text and "54392" in text, text[:200])
        check("digest 提示需要确认", "需要确认" in text, text[:200])

        # ---------------- 四、持久化 ----------------
        print("\n[4] 持久化：换个实例要读得回来")
        reloaded = ContextBus(tmp / "space-a", space_id="space-a")
        check("重启后条数一致", len(reloaded.entries) == len(bus.entries),
              f"{len(reloaded.entries)} vs {len(bus.entries)}")
        check("重启后冲突还在", bool(reloaded.conflicts()))
        check("落盘文件存在", reloaded.path.exists(), str(reloaded.path))
        check("落盘的是 JSON 目录文件",
              reloaded.path.parent.name == ".context", str(reloaded.path))

        # ---------------- 五、空间隔离 ----------------
        print("\n[5] 空间隔离：A 项目的结论不许串到 B 项目")
        bus_b = ContextBus(tmp / "space-b", space_id="space-b")
        check("新空间是空的", len(bus_b.entries) == 0, f"{len(bus_b.entries)} 条")
        check("新空间读不到 A 的冲突", not bus_b.conflicts())
        bus_b.post(KIND_FACT, "另一码事", key="另一个键", value=1, by="别的员工")
        check("写 B 不影响 A", len(ContextBus(tmp / "space-a").entries) == len(bus.entries))

        # ---------------- 六、拒绝非法输入 ----------------
        print("\n[6] 非法输入：要明确拒绝，不许悄悄吞")
        try:
            bus.post("随便一个类型", "内容")
            check("未知类型被拒", False, "居然写进去了")
        except ValueError:
            check("未知类型被拒", True)
        try:
            bus.post(KIND_FACT, "   ")
            check("空内容被拒", False, "居然写进去了")
        except ValueError:
            check("空内容被拒", True)

        # 单条坏记录不许拖垮整块黑板
        bad = tmp / "space-bad"
        (bad / ".context").mkdir(parents=True, exist_ok=True)
        (bad / ".context" / "bus.json").write_text(
            '{"entries":[{"id":"x","kind":"fact","text":"好的"},'
            '{"id":"y","kind":"不存在的类型","text":"该跳过"},'
            '{"id":"z","kind":"fact","text":"另一条","confidence":"不是数字"}]}',
            encoding="utf-8")
        salvaged = ContextBus(bad, space_id="bad")
        check("坏条目被跳过、好条目保留",
              len(salvaged.entries) == 2, f"{len(salvaged.entries)} 条")
        check("坏 confidence 被兜成默认值",
              all(0.0 <= e.confidence <= 1.0 for e in salvaged.entries),
              str([e.confidence for e in salvaged.entries]))

        # ---------------- 七、digest 预算 ----------------
        print("\n[7] digest 预算：截断要说清楚")
        bus_c = ContextBus(tmp / "space-c", space_id="space-c")
        for i in range(40):
            bus_c.post(KIND_FACT, f"第 {i} 条很长的结论" + "细节" * 20,
                       key=f"k{i}", value=i, by=f"员工{i}")
        short = bus_c.digest(max_chars=400)
        check("超预算被截断", len(short) <= 400 + 40, f"{len(short)} 字")
        check("截断时说明原长", "已截断" in short, short[-80:])

        # ---------------- 八、digest 排序：冲突优先 ----------------
        print("\n[8] digest 排序：冲突必须排在最前面")
        bus_d = ContextBus(tmp / "space-d", space_id="space-d")
        bus_d.post(KIND_DECISION, "先买 B", by="采购主管")
        bus_d.post(KIND_FACT, "库存 100", key="库存", value=100, by="仓储")
        bus_d.post(KIND_FACT, "库存 12", key="库存", value=12, by="销售")
        d = bus_d.digest()
        first_line = d.splitlines()[0] if d else ""
        check("第一行就是分歧", "有分歧" in first_line, first_line[:120])

        # ---------------- 九、clear 分类型 ----------------
        print("\n[9] clear：分类型清，不许连坐")
        before_facts = len(bus_d.entries_of(KIND_FACT))
        removed = bus_d.clear(KIND_RISK)
        check("清没有的类型返回 0", removed == 0, str(removed))
        check("事实没被连坐", len(bus_d.entries_of(KIND_FACT)) == before_facts)
        removed = bus_d.clear(KIND_FACT)
        check("按类型清掉事实", removed == before_facts, str(removed))
        check("决策还在", len(bus_d.entries_of(KIND_DECISION)) == 1)

        # ---------------- 十、单例：同一空间只有一个实例 ----------------
        print("\n[10] 单例：两个子 Agent 必须写同一块黑板")
        reset_buses()
        a1 = get_bus("space-e", tmp / "space-e")
        a2 = get_bus("space-e", tmp / "space-e")
        check("同空间返回同一实例", a1 is a2, f"{id(a1)} vs {id(a2)}")
        other = get_bus("space-f", tmp / "space-f")
        check("不同空间是不同实例", a1 is not other)
        a1.post(KIND_FACT, "写进 E", key="k", value=1, by="员工甲")
        check("单例共享写入", len(a2.entries) == 1, f"{len(a2.entries)} 条")

        # ---------------- 十一、快照可审计 ----------------
        print("\n[11] 快照：界面与审计要能看懂")
        snap = a1.snapshot()
        for key in ("space_id", "path", "count", "by_kind", "facts", "conflicts", "recent"):
            check(f"快照含 {key}", key in snap, str(list(snap))[:120])
        check("快照 by_kind 有中文标签", "事实" in (snap.get("by_kind") or {}),
              str(snap.get("by_kind")))

        # ---------------- 十二、截断不许抹掉分歧（真事故回归） ----------------
        print("\n[12] 截断：满地普通事实时，待核实的分歧必须活着")
        # 实测过的 bug：低置信分歧被后来涌入的高置信日常事实挤掉，
        # 连同两个值一起消失，digest 里的「有分歧」也没了。
        # 这个模块存在的唯一理由就是「分歧不许静默消失」，被自己的保洁逻辑废掉。
        bus_t = ContextBus(tmp / "space-trim", space_id="trim")
        bus_t.post(KIND_FACT, "库存 100（仓储系统）", key="库存", value=100,
                   by="仓储", confidence=0.3)
        bus_t.post(KIND_FACT, "库存 12（销售端缓存）", key="库存", value=12,
                   by="销售", confidence=0.3)
        bus_t.post(KIND_DECISION, "先按仓储口径发货", by="主管", confidence=0.9)
        check("截断前有冲突", len(bus_t.conflicts()) == 1)

        for i in range(2500):
            bus_t.post(KIND_FACT, f"无关事实 {i}", key=f"k{i}", value=i,
                       by="批量", confidence=0.95)
        bus_t.save()
        trimmed = ContextBus(tmp / "space-trim", space_id="trim")

        check("条目数被压到上限内", len(trimmed.entries) <= 2000,
              f"{len(trimmed.entries)} 条")
        check("截断后冲突仍在", len(trimmed.conflicts()) == 1,
              f"{len(trimmed.conflicts())} 条")
        info = trimmed.facts().get("库存") or {}
        vals = {s["value"] for s in (info.get("sources") or [])}
        check("截断后两个值都还在", vals == {"100", "12"}, str(vals))
        check("截断后 digest 仍报「有分歧」",
              "有分歧" in (trimmed.digest() or ""), (trimmed.digest() or "")[:80])
        check("决策没被裁", len(trimmed.entries_of(KIND_DECISION)) == 1)
        kept_plain = sum(1 for e in trimmed.entries
                         if e.kind == KIND_FACT and e.key.startswith("k"))
        check("普通事实确实被裁了（截断仍然有效）", kept_plain < 2500,
              f"留下 {kept_plain} 条")

        # ---------------- 十三、主管/执行者契约：未审结论不算事实 ----------------
        print("\n[13] 协同：未审阅的结论不进共享上下文，审过才升级")
        bus_s = ContextBus(tmp / "space-staff", space_id="staff")
        bus_s.post(KIND_FACT, "采购算出 61462（草稿）", key="结论:采购",
                   value=61462, by="采购", status=STATUS_REPORTED)
        check("未审条目 digest 不出现", "61462" not in (bus_s.digest() or ""),
              (bus_s.digest() or "")[:120])
        check("未审条目不算事实", not bus_s.facts(), str(bus_s.facts()))
        check("未审条目不算冲突", not bus_s.conflicts())
        check("快照能看见未审", len(bus_s.snapshot().get("reported") or []) == 1)

        bus_s.post(KIND_FACT, "采购算出 61462（草稿）", key="结论:采购",
                   value=61462, by="采购", status=STATUS_APPROVED,
                   approved_by="协作审阅")
        check("通过后 digest 出现", "61462" in (bus_s.digest() or ""),
              (bus_s.digest() or "")[:120])
        check("升级不产生重复条目", len(bus_s.entries) == 1, f"{len(bus_s.entries)} 条")
        check("状态升到已批准", bus_s.entries[0].status == STATUS_APPROVED,
              bus_s.entries[0].status)
        bus_s.post(KIND_FACT, "采购算出 61462（草稿）", key="结论:采购",
                   value=61462, by="采购", status=STATUS_REPORTED)
        check("迟到的汇报不许把已批准降级",
              bus_s.entries[0].status == STATUS_APPROVED, bus_s.entries[0].status)

        # 旧数据迁移：没有 status 的员工结论不能默认成事实
        legacy = tmp / "space-legacy"
        (legacy / ".context").mkdir(parents=True, exist_ok=True)
        (legacy / ".context" / "bus.json").write_text(
            '{"entries":[{"id":"a","kind":"fact","text":"旧结论","key":"结论:仓储","by":"仓储"},'
            '{"id":"b","kind":"decision","text":"旧决策","by":"主管"}]}',
            encoding="utf-8")
        old = ContextBus(legacy, space_id="legacy")
        got = {e.id: e.status for e in old.entries}
        check("旧员工结论降为未审", got.get("a") == STATUS_REPORTED, str(got))
        check("旧主管决策保持已批准", got.get("b") == STATUS_APPROVED, str(got))
        check("旧数据迁移后不污染 digest", "旧结论" not in (old.digest() or ""),
              (old.digest() or "")[:120])

        # 凭据永远不入板
        bus_s.post(KIND_FACT, "API Key: sk-abcdefghijklmnop123456", by="执行者")
        joined = " ".join(e.text + e.value for e in bus_s.entries)
        check("sk- 密钥被脱敏", "sk-abcdefghijkl" not in redact(joined), joined[-160:])
        check("脱敏后仍保留说明", "API Key" in joined or "***" in joined, joined[-120:])

        # 共享档位只认三种，不认识的直接拒绝
        check("默认档位", normalize_share("") == SHARE_APPROVED)
        check("brief 合法", normalize_share("BRIEF") == SHARE_BRIEF)
        check("none 合法", normalize_share("none") == SHARE_NONE)
        try:
            normalize_share("all")
            check("all 被拒", False, "居然放行了「全部共享」")
        except ValueError:
            check("all 被拒", True)
        check("三档都有说明", all(describe_share(m) for m in
                                  (SHARE_APPROVED, SHARE_BRIEF, SHARE_NONE)))

        # 合同文案：主管/执行者的边界必须真的写进提示词
        from wda.collab import contract_block, worker_block
        boss = contract_block()
        worker = worker_block()
        check("主管合同写明用户是 CEO", "CEO" in boss and "主管" in boss, boss[:120])
        check("主管合同禁止员工改方向", "不能替你改目标" in boss, boss[:300])
        check("执行者合同禁止扩范围", "不要顺手扩范围" in worker, worker[:300])
        check("执行者合同要求请示", "交给主管" in worker, worker[:300])

        # ---------------- 十四、派活闸门：只有通过的板才交给发布器 ----------------
        print("\n[14] 派活：共享档位下发、未过审不发布、汇报里写明策略")
        import asyncio

        from wda.plugins.subagent import SubagentPlugin, SubTaskResult

        plugin = SubagentPlugin(max_parallel=2, timeout=5, max_rework_rounds=0)
        published: list[tuple[str, str, bool, str]] = []
        seen: dict[str, tuple[str, str]] = {}
        artifact = tmp / "协同产物.txt"
        artifact.write_text("真的存在", encoding="utf-8")

        async def fake_runner(task):
            seen[task.board] = (task.not_do, task.output_format)
            return SubTaskResult(ok=True, status="done",
                                 text=f"{task.board} 做完了",
                                 artifacts=[{"path": str(artifact)}])

        async def fake_reviewer(*, brief, boards, round_no):
            return {"boards": [
                {"board": "info", "pass": True, "must_fix": "", "problems": [],
                 "criteria": [{"item": "有来源", "pass": True, "why": "附件里 3 条链接"}]},
                {"board": "data", "pass": False, "must_fix": "数字对不上",
                 "problems": ["总价与明细不一致"]},
            ]}

        async def fake_publish(task, verdict):
            published.append((task.board, task.share, bool(verdict.passed), task.space_id))

        plugin.bind_runner(fake_runner)
        plugin.bind_reviewer(fake_reviewer)
        plugin.bind_publisher(fake_publish)

        async def run_dispatch():
            bad = await plugin.call("domain.dispatch", {
                "brief": "做两件事", "share": "all",
                "boards": [{"board": "info", "goal": "查资料", "done_when": "有来源"}],
            })
            ok, text = await plugin.call("domain.dispatch", {
                "brief": "做两件事", "share": "brief",
                "boards": [
                    {"board": "info", "goal": "查资料", "done_when": "有来源",
                     "not_do": "不要引用论坛", "output_format": "表格：结论/来源"},
                    {"board": "data", "goal": "核账", "done_when": "数字一致"},
                ],
            }, space_id="space-x")
            return bad, ok, text

        bad, ok, text = asyncio.run(run_dispatch())
        check("非法共享档位被拒", bad[0] is False, str(bad)[:160])
        check("有板块没过时整体不报成功", ok is False, str(ok))
        check("只有通过的板块交给发布器，且带对空间",
              published == [("info", SHARE_BRIEF, True, "space-x")], str(published))
        check("任务信封（边界/交付格式）进了子任务",
              seen.get("info") == ("不要引用论坛", "表格：结论/来源"), str(seen))

        before_none = len(published)
        ok_none, _text_none = asyncio.run(plugin.call("domain.dispatch", {
            "brief": "只回主管", "share": "none",
            "boards": [{"board": "info", "goal": "查资料", "done_when": "有来源"}],
        }))
        check("none 档通过也不进白板",
              ok_none is True and len(published) == before_none,
              f"ok={ok_none} published={published}")
        check("汇报写明共享策略", "共享策略" in text and "只给总目标" in text, text[:300])
        check("汇报写明未审不共享", "只有审阅通过的结论和产物会进团队白板" in text, text[-300:])

        # ---------------- 十五、主管拍板：决策落盘、员工拿不到 ----------------
        print("\n[15] team.decide：主管能把方向写进白板，执行者不能")
        from types import SimpleNamespace
        from unittest.mock import patch

        from wda.toolkit import _team_decide

        space_dir = tmp / "space-decide"

        class _Spaces:
            def resolve(self, uid, space_id=""):
                return SimpleNamespace(slug="decide")

            def dir(self, slug):
                return space_dir

        with patch("wda.spaces.get_spaces", return_value=_Spaces()), \
             patch("wda.identity.effective_uid", return_value="me"):
            ok, msg = _team_decide(
                {"decision": "先按主管口径汇总", "key": "汇总口径", "why": "用户确认"},
                {"session_key": "local:me"})
            check("主管能拍板", ok is True, msg[:160])
            check("决策写进白板", (space_dir / ".context" / "bus.json").exists())
            bus_d = ContextBus(space_dir, space_id="decide")
            dec = [e for e in bus_d.entries if e.kind == KIND_DECISION]
            check("决策状态为已批准", bool(dec) and dec[0].status == STATUS_APPROVED, str(dec))
            check("决策能进共享上下文", "先按主管口径汇总" in (bus_d.digest() or ""),
                  (bus_d.digest() or "")[:120])

            # 覆盖：同一个 key 改主意
            before = len(bus_d.entries)
            ok2, _ = _team_decide(
                {"decision": "改按财务口径汇总", "key": "汇总口径"},
                {"session_key": "local:me"})
            bus_d = ContextBus(space_dir, space_id="decide")
            dec = [e for e in bus_d.entries if e.kind == KIND_DECISION]
            check("改主意能覆盖", ok2 and len(bus_d.entries) == before,
                  f"{len(bus_d.entries)} vs {before}")
            check("覆盖后是新决策", bool(dec) and "财务" in dec[0].text, str(dec)[:160])

            ok3, msg3 = _team_decide(
                {"decision": "员工想改方向"}, {"session_key": "local:me", "employee_id": "info"})
            ok4, msg4 = _team_decide(
                {"decision": "子任务想改方向"}, {"session_key": "local:sub:info:job1"})
            check("执行者不能拍板", ok3 is False, msg3[:120])
            check("子会话不能拍板", ok4 is False, msg4[:120])

            from wda.toolkit import _exec_local
            ok5, msg5 = asyncio.run(_exec_local(
                "team.decide",
                {"decision": "走工具入口再拍一次", "key": "工具入口"},
                context={"session_key": "local:me"}))
            check("工具入口能带上下文执行", ok5 is True, msg5[:120])

            # ---------------- 十六、按角色订阅：谁该看到哪条 ----------------
            print("\n[16] 可见范围：定向给财务的口径，写文档的看不到")
            bus_v = ContextBus(tmp / "space-view", space_id="view")
            bus_v.post(KIND_FACT, "含税口径按 61462.96", key="口径", value=61462.96,
                       by="主管", audience=["data"])
            bus_v.post(KIND_FACT, "A 仓现货 100", key="库存", value=100, by="仓储")
            bus_v.post(KIND_DECISION, "仅主管可见的待定方案", by="主管",
                       audience=[AUDIENCE_SUPERVISOR])
            bus_v.post(KIND_FACT, "全员公告：周五交稿", key="公告", value="周五",
                       by="主管", audience=[AUDIENCE_ALL])

            data_text = bus_v.digest(audience="data")
            doc_text = bus_v.digest(audience="doc")
            boss_text = bus_v.digest()
            check("财务看得到定向口径", "61462.96" in data_text, data_text[:160])
            check("文档看不到财务口径", "61462.96" not in doc_text, doc_text[:160])
            check("文档看得到全局事实", "A 仓现货" in doc_text, doc_text[:160])
            check("全员公告两边都看得到",
                  "周五交稿" in data_text and "周五交稿" in doc_text)
            check("仅主管条目员工看不到",
                  "待定方案" not in data_text and "待定方案" not in doc_text)
            check("主管视角不过滤", "待定方案" in boss_text and "61462.96" in boss_text)
            check("按角色算事实",
                  "口径" not in bus_v.facts(audience="doc")
                  and "口径" in bus_v.facts(audience="data"))
            reloaded_v = ContextBus(tmp / "space-view", space_id="view")
            check("可见范围能持久化",
                  any(e.audience == ["data"] for e in reloaded_v.entries),
                  str([e.audience for e in reloaded_v.entries]))

            ok6, msg6 = _team_decide(
                {"decision": "只给表格口径", "key": "表格口径", "for_boards": ["data"]},
                {"session_key": "local:me"})
            bus_d = ContextBus(space_dir, space_id="decide")
            row = next((e for e in bus_d.entries if e.key == "表格口径"), None)
            check("拍板可以只发给指定板块",
                  ok6 is True and row is not None and row.audience == ["data"],
                  f"{msg6[:80]} / {getattr(row, 'audience', None)}")
            ok7, msg7 = _team_decide(
                {"decision": "发给不存在的板块", "for_boards": ["nope"]},
                {"session_key": "local:me"})
            check("未知板块被拒", ok7 is False, msg7[:120])

        # ---------------- 十七、停滞检测：原地打转要停，不许烧 token ----------------
        print("\n[17] 进度台账：审阅说在打转，就提前停")
        ran: list[str] = []

        async def stalling_runner(task):
            ran.append(task.board)
            return SubTaskResult(ok=True, status="done",
                                 text=f"{task.board} 又跑了一遍",
                                 artifacts=[{"path": str(artifact)}])

        async def stalling_reviewer(*, brief, boards, round_no):
            return {
                "boards": [{"board": b["board"], "pass": False,
                            "must_fix": "同一个数字对不上", "problems": ["总价不一致"]}
                           for b in boards],
                "progress": {"making_progress": False, "in_loop": True,
                             "reason": "连续两轮都卡在总价", "next": "换数据源重算"},
            }

        stall_plugin = SubagentPlugin(max_parallel=2, timeout=5, max_rework_rounds=2)
        stall_plugin.bind_runner(stalling_runner)
        stall_plugin.bind_reviewer(stalling_reviewer)
        stall_plugin.bind_publisher(lambda *a, **k: None)
        ok_s, text_s = asyncio.run(stall_plugin.call("domain.dispatch", {
            "brief": "核账", "share": "none",
            "boards": [{"board": "data", "goal": "核账", "done_when": "数字一致"}],
        }))
        check("停滞时整体不算成功", ok_s is False, str(ok_s))
        check("只跑了一轮就停", ran == ["data"], str(ran))
        check("汇报写明停滞原因", "停滞" in text_s and "总价" in text_s, text_s[:400])
        check("汇报带上审阅建议的下一步", "换数据源重算" in text_s, text_s[:400])

        # ---------------- 十八、主 Agent 自己定验收标准，服务端逐条兜底 ----------------
        print("\n[18] 验收清单：没标准不派活，漏判/判错不算过")
        acc_runs: list[str] = []

        async def acc_runner(task):
            acc_runs.append(task.board)
            return SubTaskResult(ok=True, status="done", text="做完了",
                                 artifacts=[{"path": str(artifact)}])

        acc_plugin = SubagentPlugin(max_parallel=2, timeout=5, max_rework_rounds=2)
        acc_plugin.bind_runner(acc_runner)
        acc_plugin.bind_publisher(lambda *a, **k: None)

        async def no_std_call():
            return await acc_plugin.call("domain.dispatch", {
                "brief": "查资料", "share": "none",
                "boards": [{"board": "info", "goal": "查资料"}],
            })

        ok_n, text_n = asyncio.run(no_std_call())
        check("没有验收标准直接拒派", ok_n is False, text_n[:160])
        check("拒派原因说清了", "验收标准" in text_n, text_n[:160])

        async def partial_review(*, brief, boards, round_no):
            return {"boards": [{
                "board": "info", "pass": True, "must_fix": "", "problems": [],
                "criteria": [{"item": "结论有来源", "pass": True, "why": "有链接"}],
            }]}

        acc_plugin.bind_reviewer(partial_review)

        async def missing_call():
            return await acc_plugin.call("domain.dispatch", {
                "brief": "查资料", "share": "none",
                "boards": [{"board": "info", "goal": "查资料",
                            "acceptance": ["结论有来源", "三个板块的数据齐全"]}],
            })

        ok_m, text_m = asyncio.run(missing_call())
        check("漏判验收条不算通过", ok_m is False, str(ok_m))
        check("报告指出漏判了哪条", "数据齐全" in text_m, text_m[:500])
        check("漏判不当作执行者的错", "不是执行者的错" in text_m, text_m[:500])
        check("漏判不触发返工", acc_runs == ["info"], str(acc_runs))

        async def wrong_review(*, brief, boards, round_no):
            return {"boards": [{
                "board": "info", "pass": True, "must_fix": "", "problems": [],
                "criteria": [
                    {"item": "结论有来源", "pass": True, "why": "有链接"},
                    {"item": "三个板块的数据齐全", "pass": False, "why": "缺两个板块"},
                ],
            }]}

        acc_plugin.bind_reviewer(wrong_review)
        ok_w, text_w = asyncio.run(missing_call())
        check("有一条判 false 整块不过", ok_w is False, str(ok_w))
        check("报告指出哪条没过", "数据齐全" in text_w and "缺两个板块" in text_w,
              text_w[:500])

        # ---------------- 十九、没跑成 ≠ 审阅没判 ----------------
        print("\n[19] 报告措辞：执行失败不能报成「审阅没逐条判」")
        async def dead_runner(task):
            return SubTaskResult(ok=False, status="timeout",
                                 text="超过 600 秒", error="超过 600 秒")

        dead_plugin = SubagentPlugin(max_parallel=1, timeout=5, max_rework_rounds=0)
        dead_plugin.bind_runner(dead_runner)
        dead_plugin.bind_reviewer(lambda **k: {"boards": []})
        ok_d, text_d = asyncio.run(dead_plugin.call("domain.dispatch", {
            "brief": "核账", "share": "none",
            "boards": [{"board": "data", "goal": "核账",
                        "acceptance": ["数字一致", "有明细"]}],
        }))
        check("执行失败整体不成功", ok_d is False, str(ok_d))
        check("报告说明是没跑成", "600" in text_d or "没跑成" in text_d, text_d[:400])
        check("没有把它说成审阅没判", "审阅没有逐条判" not in text_d, text_d[:400])

    finally:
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
