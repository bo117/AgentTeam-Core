#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""板块协作自测：派活按板块寻址，交回来必须逐块审，审不过就带原因回来。

用户原话：**「他现在是一个玩具，他的主 Agent 无法完全自由掌控子 Agent，
你要确定主 Agent 能否根据子 Agent 提交的任务自己做审核。
哪个有问题就找对应的板块，而不是一口气全部激活所有的子 Agent。」**

## 这个文件钉住的四件事

1. **按板块寻址**：只派需要的那一块时，其他板块的 runner 一次都不许被调到。
   「一口气全激活」不只是慢，它是把钱花在用户没要的活上。
2. **审阅是服务端闸门，不是模型可跳过的一步**：``ok`` 只在**每个板块都过了审阅**
   时才为真。原来这里是 ``ok_n > 0`` —— 「三个里成了一个」也算调用成功，
   上层就敢拿一段「没成」的文字当交付报给用户。
3. **返工有上限**：默认 2 轮，用满就停下来把原因交出来。
   没有上限的返工会把一晚上烧完，而用户只看到「还在跑」。
4. **身份由登记表给出**：模型只能写板块名；板块 → 岗位 → 权限在
   ``device_skills.EMPLOYEE_DOMAINS`` 那一处。那条「不采信模型传来的
   employee_id」的守卫必须还在（第 6 节直接查源码）。

跑法： .venv/Scripts/python.exe 脚本/板块协作自测.py

>> 为什么全用假注册表和假审阅 <<
两个原因。一是**不能连模型**：审阅闸门「过 / 不过」这件事用真模型测就是测运气 ——
它今天给你全过，你照样看不出闸门到底有没有生效；而配置里没填 key 时
真的 ``chat_json`` 会退避重试，测试先卡在这儿。
二是板块清单在真配置里可能被用户改过（禁用员工、自定义岗位），
那样失败会指向配置文件而不是编排逻辑。这里把外部世界全换成假的，
只留下被测的那条链路。
"""
from __future__ import annotations

import asyncio
import io
import os
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 不标记的话 import 链会去拉 MCP 子进程，测派活先把自己卡在那儿
os.environ.setdefault("WDA_SELFTEST", "1")

import wda.device_skills as DS  # noqa: E402
import wda.preamble as P  # noqa: E402
import wda.toolkit as T  # noqa: E402
from wda.plugins.subagent import (  # noqa: E402
    _artifact_evidence, _parse_verdicts, _server_submission_checks,
    DeepResearchPlugin, SubTask, SubTaskResult,
    SubagentPlugin, current_subagent_depth,
)

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}"
          + (f"\n     {detail}" if detail and not ok else ""))


def section(title):
    print(f"\n---- {title} ----")


# ===========================================================================
section("1. 板块登记表：一板块一负责人，权限照配置")

_rows = DS.domain_rows()                     # 真表
_ids = [str(r["id"]) for r in _rows]
_owners = [str(r["employee_id"]) for r in _rows]
check("板块登记表存在且不为空", len(_rows) >= 1, str(len(_rows)))
check("板块 id 不重复", len(set(_ids)) == len(_ids), str(_ids))
check("一个板块只有一个负责人（出问题时「找对应板块」才有唯一答案）",
      len(set(_owners)) == len(_owners), f"板块={_ids} 负责人={_owners}")
check("每个板块的权限策略都在合法取值里",
      all(str(r["tool_policy"]) in DS.DEFAULT_TOOL_POLICIES for r in _rows),
      str([(r["id"], r["tool_policy"]) for r in _rows]))
check("每个板块都写了负责人显示名与职责（报错和界面要用人话）",
      all(str(r.get("employee_name") or "").strip() and str(r.get("duty") or "").strip()
          for r in _rows))
check("DEFAULT_EMPLOYEES 由登记表派生（两处不会再各写一份然后对不上）",
      [e["id"] for e in DS.DEFAULT_EMPLOYEES] == _owners
      and [e["domain"] for e in DS.DEFAULT_EMPLOYEES] == _ids,
      str([(e["id"], e.get("domain")) for e in DS.DEFAULT_EMPLOYEES]))
_bad_item = {"id": "x1", "name": "n", "role": "r", "duty": "d",
             "domain": "不存在的板块", "tool_policy": "command",
             "skill_ids": [], "mcp_tools": [], "enabled": True}
check("员工配了个不存在的板块时，校验会拦住（不是加载了才发现派不出去）",
      any("板块" in e for e in DS._employee_validation_errors(_bad_item)),
      str(DS._employee_validation_errors(_bad_item)))

_old = {"items": [{"id": _owners[0], "name": "老名字", "role": "老角色", "duty": "老职责",
                   "skill_ids": [], "tool_policy": _rows[0]["tool_policy"],
                   "enabled": True, "builtin": True},
                  {"id": "我的岗位", "name": "自定义", "role": "自", "duty": "自",
                   "skill_ids": [], "tool_policy": "command", "enabled": True}]}
_by = {i["id"]: i for i in DS._normalize_employee_state(_old)["items"]}
check("旧版（没有 domain 字段）员工配置能加载，板块按登记表补齐",
      _by[_owners[0]]["domain"] == _ids[0], str(_by[_owners[0]].get("domain")))
check("旧版里用户对负责人名字的改动照样保留（升级不许覆盖用户改的东西）",
      _by[_owners[0]]["name"] == "老名字", str(_by[_owners[0]].get("name")))
check("旧版里的自定义员工不会被新默认表挤掉",
      "我的岗位" in _by and _by["我的岗位"]["domain"] == "")
check("schema 版本随 domain 字段升过 2", DS.EMPLOYEE_SCHEMA_VERSION >= 3,
      str(DS.EMPLOYEE_SCHEMA_VERSION))


# ===========================================================================
section("2. 假世界：登记表、runner、审阅都可替换")

FAKE_ROWS = [
    {"id": "data", "name": "数据与表格", "duty": "算账出表",
     "employee_id": "emp_data", "employee_name": "表格专员", "tool_policy": "office"},
    {"id": "doc", "name": "文档与演示", "duty": "成文排版",
     "employee_id": "emp_doc", "employee_name": "文稿专员", "tool_policy": "office"},
    {"id": "code", "name": "代码与自动化", "duty": "改代码跑验证",
     "employee_id": "emp_code", "employee_name": "代码工程师", "tool_policy": "coding"},
]
#: 负责人被禁用的那一路：employee_of_domain 给 None，domain_disabled 给 True
DISABLED = {"info"}
_real_rows, _real_owner, _real_disabled = (
    DS.domain_rows, DS.employee_of_domain, DS.domain_disabled)


def _fake_owner(domain):
    row = next((r for r in FAKE_ROWS if r["id"] == domain), None)
    if row is None:
        return None
    return {"domain": row["id"], "domain_name": row["name"], "duty": row["duty"],
            "employee_id": row["employee_id"], "employee_name": row["employee_name"],
            "tool_policy": row["tool_policy"]}


DS.domain_rows = lambda: [dict(r) for r in FAKE_ROWS]
DS.employee_of_domain = _fake_owner
DS.domain_disabled = lambda d: d in DISABLED


class Recorder:
    """假 runner：记下每一次派活收到的东西。"""

    def __init__(self, results=None):
        self.calls: list[dict] = []
        self.results = results or {}

    async def __call__(self, t: SubTask):
        self.calls.append({"board": t.board, "batch": t.batch, "attempt": t.attempt,
                           "employee_id": t.employee_id, "identity": t.identity_source,
                           "session_key": t.session_key, "goal": t.goal,
                           "done_when": t.done_when, "depth": current_subagent_depth()})
        spec = self.results.get(t.board, {})
        if spec.get("boom"):
            raise RuntimeError(spec["boom"])
        if spec.get("sleep"):
            await asyncio.sleep(spec["sleep"])
        default_text = "import csv\nassert True\n" if t.board == "code" else f"{t.board} 做完了"
        return SubTaskResult(
            ok=bool(spec.get("ok", True)),
            status=str(spec.get("status") or ("done" if spec.get("ok", True) else "failed")),
            text=str(spec.get("text") or default_text),
            error=str(spec.get("error") or ""),
            artifacts=[{"path": p} for p in (spec.get("artifacts") or [])],
        )


def reviewer_fn(verdicts):
    """假审阅。verdicts 可以是 dict（board→(pass,must_fix)）、可调用，或一个异常。

    返回里带 ``box``：调了几次、每次审了哪些板块、递进去的材料长什么样。
    闸门这类逻辑必须能被问到「你到底审没审」，否则测试绿了也不知道为什么。
    """
    box = {"n": 0, "seen": []}

    async def _rev(*, brief, boards, round_no):
        box["n"] += 1
        box["seen"].append({"brief": brief, "boards": [b["board"] for b in boards],
                            "round": round_no, "payload": boards})
        if isinstance(verdicts, BaseException):
            raise verdicts
        out = []
        for b in boards:
            got = verdicts(b, round_no) if callable(verdicts) else verdicts.get(b["board"])
            if got is None:
                continue          # 故意漏一个板块：验「没结论不算通过」
            passed, must_fix = got
            out.append({
                "board": b["board"], "pass": bool(passed), "must_fix": must_fix,
                "criteria": [
                    {"item": item, "pass": bool(passed), "why": "" if passed else must_fix}
                    for item in (b.get("acceptance") or [])
                ],
            })
        return {"boards": out, "summary": "假审阅"}

    _rev.box = box
    return _rev


def make_plugin(**kw):
    """默认带「全过」假审阅的插件：只关心寻址的用这个，别去连模型。"""
    timeout = kw.pop("timeout", 5.0)
    plugin = SubagentPlugin(timeout=timeout, **kw)
    plugin.bind_reviewer(reviewer_fn(lambda b, r: (True, "")))
    return plugin


def dispatch(plugin, boards, brief="这一轮要的东西", session_key="local:me", **extra):
    prepared = []
    for item in boards:
        if isinstance(item, dict) and item.get("goal") and not item.get("done_when") and not item.get("acceptance"):
            item = {**item, "done_when": "完成：" + str(item["goal"])}
        prepared.append(item)
    return asyncio.run(plugin.call(
        "domain.dispatch", {"brief": brief, "boards": prepared, **extra},
        session_key=session_key))


# ===========================================================================
section("3. 按板块寻址：只派需要的那一块")

_p = make_plugin()
_rec = Recorder()
_p.bind_runner(_rec)
_ok, _txt = dispatch(_p, [{"board": "data", "goal": "汇总上季度销售额", "done_when": "给出合计值"}])
check("只派一个板块时，其他板块一次都没被激活（这就是「别一口气全激活」）",
      len(_rec.calls) == 1 and [c["board"] for c in _rec.calls] == ["data"],
      str(_rec.calls))
check("单板块全过 → 整体 ok 为真", _ok is True, _txt)
_pCap = make_plugin()
_recCap = Recorder()
_pCap.bind_runner(_recCap)
for _i in range(3):
    dispatch(_pCap, [{"board": "data", "goal": f"第{_i + 1}次独立任务"}])
_okCap, _txtCap = dispatch(_pCap, [{"board": "data", "goal": "第四次重复派活"}])
check("同一主管任务的板块跨批次最多新派3次", _okCap is False and "新批次派出 3 次" in _txtCap,
      _txtCap)
check("重复派活被拒时不再启动员工", len(_recCap.calls) == 3, str(_recCap.calls))
_pDep = make_plugin()
_recDep = Recorder()
_pDep.bind_runner(_recDep)
dispatch(_pDep, [{"board": "data", "goal": "先算数"}])
_okDepEarly, _txtDepEarly = dispatch(_pDep, [{"board": "doc", "goal": "写报告", "depends_on": ["data"]}])
# data 已通过，doc 可以依赖它；code 尚未通过时不能提前派。
_okDepMissing, _txtDepMissing = dispatch(_pDep, [{"board": "doc", "goal": "写报告", "depends_on": ["code"]}])
check("显式依赖禁止未审阅板块提前派活", _okDepMissing is False and "尚未通过审阅" in _txtDepMissing,
      _txtDepMissing)
dispatch(_pDep, [{"board": "code", "goal": "写脚本"}])
_okDepReady, _txtDepReady = dispatch(_pDep, [{"board": "doc", "goal": "写报告", "depends_on": ["data", "code"]}])
check("依赖全部通过后才允许派后续板块", _okDepReady is True, _txtDepReady)
_doc_call = next(call for call in _recDep.calls if call["board"] == "doc")
check("已审阅依赖结果自动注入下游任务",
      "已审阅依赖结果" in _doc_call["goal"] and "data 做完了" in _doc_call["goal"],
      _doc_call["goal"][-300:])
check("身份由登记表给出：是板块负责人，不是调用方",
      _rec.calls[0]["employee_id"] == "emp_data" and _rec.calls[0]["identity"] == "domain",
      str(_rec.calls[0]))
check("会话键按板块可寻址（<通道>:sub:<板块>:<批次>）",
      _rec.calls[0]["session_key"] == f"local:sub:data:{_rec.calls[0]['batch']}",
      _rec.calls[0]["session_key"])
check("结果文字里带批次号（返工时要照它寻址）",
      "批次" in _txt and _rec.calls[0]["batch"] in _txt, _txt)
check("结果里带这条会话键（用户想单独跟这块说话找得到门）",
      _rec.calls[0]["session_key"] in _txt, _txt)
check("委派时深度加一（嵌套守卫对新工具同样生效）",
      _rec.calls[0]["depth"] == 1, str(_rec.calls[0]["depth"]))

_p3 = make_plugin()
_rec3 = Recorder()
_p3.bind_runner(_rec3)
_ok3, _txt3 = dispatch(_p3, [{"board": "data", "goal": "表"}, {"board": "doc", "goal": "文"},
                             {"board": "code", "goal": "脚本"}])
check("派三块就真起三路（并发上限是上限，不是默认派发量）",
      len(_rec3.calls) == 3 and _ok3 is True, f"{_ok3} / {len(_rec3.calls)}")
check("三块都过了才说「每个板块都过了审阅」", "每个板块都过了审阅" in _txt3, _txt3)
check("逐块列结论，不是给一句「都完成了」",
      "[data]" in _txt3 and "[doc]" in _txt3 and "[code]" in _txt3, _txt3)

# 比上限多一块：排队跑完，而不是报错或丢活
_p7 = make_plugin(max_parallel=2)
_rec7 = Recorder()
_p7.bind_runner(_rec7)
_ok7, _ = dispatch(_p7, [{"board": "data", "goal": "1"}, {"board": "doc", "goal": "2"},
                         {"board": "code", "goal": "3"}])
check("板块数超过并发上限时排队跑完（不丢活、也不报「太多」）",
      _ok7 is True and len(_rec7.calls) == 3, f"{_ok7} / {len(_rec7.calls)}")

_bad = dispatch(make_plugin(), [{"board": "不存在的板块", "goal": "y"}])
check("板块名写错时拒绝，并把可用板块报回去（不让它再猜一轮）",
      _bad[0] is False and "不存在的板块" in _bad[1] and "data（数据与表格）" in _bad[1],
      _bad[1])
_dup = dispatch(make_plugin(), [{"board": "doc", "goal": "a"}, {"board": "doc", "goal": "b"}])
check("同一板块一次派两件事会被拒（同一条会话同时干两件会互相踩）",
      _dup[0] is False and "两次" in _dup[1], _dup[1])
_dis = dispatch(make_plugin(), [{"board": "info", "goal": "查资料"}])
check("负责人被禁用时说「禁用」，不说「没有这个板块」",
      _dis[0] is False and "禁用" in _dis[1] and "没有「info」" not in _dis[1], _dis[1])
_nob = dispatch(make_plugin(), [])
check("没给 boards 时说清格式（不回一句空失败）",
      _nob[0] is False and "boards" in _nob[1], _nob[1])
_nog = dispatch(make_plugin(), [{"board": "data"}], brief="")
check("板块和目标都没有时拒绝，并说清缺哪一个",
      _nog[0] is False and ("没给目标" in _nog[1] or "没写板块" in _nog[1]), _nog[1])

_p_see = make_plugin()
_rec_see = Recorder()
_p_see.bind_runner(_rec_see)
_ok_see, _ = dispatch(_p_see, [{"board": "data", "goal": "y", "employee_id": "emp_doc"}])
check("模型在板块条目里塞 employee_id 也没用：身份仍按登记表给",
      _ok_see is True and _rec_see.calls[0]["employee_id"] == "emp_data",
      str(_rec_see.calls[:1]))

_p_nest = make_plugin()


class _NestedRunner:
    def __init__(self):
        self.inner = None

    async def __call__(self, t: SubTask):
        self.inner = await _p_nest.call(
            "domain.dispatch",
            {"brief": "inside", "boards": [{"board": "doc", "goal": "z"}]},
            session_key="local:sub:data:jobX")
        return "子任务本身完成"


_nest = _NestedRunner()
_p_nest.bind_runner(_nest)
dispatch(_p_nest, [{"board": "data", "goal": "y"}])
check("子 Agent 里再开板块派发仍然被拒（递归烧 token 那条守卫对新工具生效）",
      _nest.inner is not None and _nest.inner[0] is False and "嵌套" in _nest.inner[1],
      str(_nest.inner))

_ok_list, _list_txt = asyncio.run(make_plugin().call("domain.list", {}))
check("domain.list 能列出板块和负责人（派活前不用猜板块名）",
      _ok_list is True and "[data] 数据与表格" in _list_txt and "emp_data" not in _list_txt,
      _list_txt[:200])
check("domain.list 说清返工上限（让人知道它不会无限重试）",
      "2 轮" in _list_txt, _list_txt[-200:])

section("3b. 事后复审：整批逐块再审，不重新跑员工")
_pAudit = make_plugin()
_recAudit = Recorder()
_revAudit = reviewer_fn(lambda b, r: (True, ""))
_pAudit.bind_runner(_recAudit)
_pAudit.bind_reviewer(_revAudit)
_okAuditDispatch, _txtAuditDispatch = dispatch(
    _pAudit, [{"board": "data", "goal": "算"}, {"board": "doc", "goal": "写"}])
_batchAudit = _recAudit.calls[0]["batch"]
check("已提交批次进入待事后复审队列", _pAudit.pending_audit_batches() == [_batchAudit],
      str(_pAudit.pending_audit_batches()))
_callsBeforeAudit = len(_recAudit.calls)
_reviewsBeforeAudit = _revAudit.box["n"]
_okAudit, _txtAudit = asyncio.run(_pAudit.call(
    "domain.audit", {"batch": _batchAudit}, session_key="local:me"))
check("整批事后复审通过且列出每个板块",
      _okAudit is True and "[data]" in _txtAudit and "[doc]" in _txtAudit, _txtAudit)
check("事后复审后批次移出待审队列", _pAudit.pending_audit_batches() == [],
      str(_pAudit.pending_audit_batches()))
check("事后复审不重新执行员工",
      len(_recAudit.calls) == _callsBeforeAudit, str(_recAudit.calls))
check("事后复审确实再次调用独立审阅",
      _revAudit.box["n"] == _reviewsBeforeAudit + 1, str(_revAudit.box["n"]))
_okSubset, _txtSubset = asyncio.run(_pAudit.call(
    "domain.audit", {"batch": _batchAudit, "boards": ["doc"]}, session_key="local:me"))
check("事后复审可只审指定板块",
      _okSubset is True and "[doc]" in _txtSubset and "[data]" not in _txtSubset, _txtSubset)
_okUnknown, _txtUnknown = asyncio.run(_pAudit.call(
    "domain.audit", {"batch": "不存在"}, session_key="local:me"))
check("不存在的批次明确拒绝", _okUnknown is False and "没有批次" in _txtUnknown, _txtUnknown)

_okOtherAudit, _txtOtherAudit = asyncio.run(_pAudit.call(
    "domain.audit", {"batch": _batchAudit}, session_key="local:other"))
check("事后复审不能引用或枚举另一个会话的批次",
      _okOtherAudit is False and "还没有已完成批次" in _txtOtherAudit, _txtOtherAudit)
_okCollision, _collisionText = dispatch(_pAudit, [{"board": "code", "goal": "另一会话的代码任务"}],
                                        session_key="local:other", batch=_batchAudit)
_okAuditAfter, _txtAuditAfter = asyncio.run(_pAudit.call(
    "domain.audit", {"batch": _batchAudit}, session_key="local:me", operation_id="later-turn"))
check("两个会话复用同一批次名时仍能复审自己的历史批次",
      _okCollision and _okAuditAfter and "[doc]" in _txtAuditAfter
      and "[code]" not in _txtAuditAfter, _collisionText if not _okCollision else _txtAuditAfter)

_pAuditFail = make_plugin()
_recAuditFail = Recorder()
_pAuditFail.bind_runner(_recAuditFail)
_pAuditFail.bind_reviewer(reviewer_fn(
    lambda b, r: (True, "") if r == 0 else (False, "事后复审发现数字缺失")))
dispatch(_pAuditFail, [{"board": "data", "goal": "算"}])
_batchFail = _recAuditFail.calls[0]["batch"]
_okAuditFail, _txtAuditFail = asyncio.run(_pAuditFail.call(
    "domain.audit", {"batch": _batchFail}, session_key="local:me"))
check("事后复审不通过时返回 must_fix",
      _okAuditFail is False and "事后复审发现数字缺失" in _txtAuditFail, _txtAuditFail)
check("事后复审不通过也不会自动返工", len(_recAuditFail.calls) == 1, str(_recAuditFail.calls))


# ===========================================================================
section("4. 审阅闸门：没过就不能报成做完")

# 4a 注入失败：runner 明说没做成 —— 上层绝不能拿到 ok=True
_pF = make_plugin()
_recF = Recorder({"data": {"ok": False, "error": "源表里没有这列", "text": "没做成"}})
_pF.bind_runner(_recF)
_pF.bind_reviewer(reviewer_fn({}))          # 一份结论都不给
_okF, _txtF = dispatch(_pF, [{"board": "data", "goal": "汇总"}, {"board": "doc", "goal": "成文"}])
# >> 这条是本文件最重要的一行 <<
# 早先这里返回 ``ok_n > 0``：doc 成了、data 没成，工具调用就报「成功」，
# 主 Agent 拿到一段「有一个没成」的文字，却按成功汇报给用户。
check("有板块执行失败时，工具结果不能是成功（ok_n>0 那个坑）",
      _okF is False, f"{_okF} / {_txtF}")
check("失败板块的原因原样带回去", "源表里没有这列" in _txtF, _txtF)
check("执行失败的板块不会被拖去返工（再等 600s 不如直接说清楚）",
      len([c for c in _recF.calls if c["board"] == "data"]) == 1, str(_recF.calls))

# 4b 审阅拒绝 → 自动返工 → 第二轮过了
_pR = make_plugin()
_recR = Recorder()
_pR.bind_runner(_recR)


def _first_reject(b, round_no):
    return (False, "合计值与明细对不上，重算并写出对账过程") if round_no == 0 else (True, "")


_revR = reviewer_fn(_first_reject)
_pR.bind_reviewer(_revR)
_okR, _txtR = dispatch(_pR, [{"board": "data", "goal": "算合计"}])
check("审阅拒绝后自动返工，最终过审才算过", _okR is True, _txtR)
check("打回去时带上审阅意见（不是把上一轮原样重做一遍）",
      len(_recR.calls) == 2 and "合计值与明细对不上" in _recR.calls[1]["done_when"],
      str([c["done_when"][:40] for c in _recR.calls]))
check("返工沿用同一条板块会话（接得上上一轮做了什么）",
      _recR.calls[0]["session_key"] == _recR.calls[1]["session_key"],
      str([c["session_key"] for c in _recR.calls]))
check("返工轮次标出来了（attempt 递增，看板上分得清第几轮）",
      _recR.calls[0]["attempt"] == 0 and _recR.calls[1]["attempt"] == 1,
      str([c["attempt"] for c in _recR.calls]))
check("复审只看被拒的那一块（已过的板块不再重跑）",
      _revR.box["seen"][1]["boards"] == ["data"], str(_revR.box["seen"]))

# 4c 永远不过 → 上限 2 轮后带原因回来
_pB = make_plugin()
_recB = Recorder()
_pB.bind_runner(_recB)
_pB.bind_reviewer(reviewer_fn(lambda b, r: (False, f"第 {r + 1} 轮仍不对")))
_okB, _txtB = dispatch(_pB, [{"board": "doc", "goal": "写文档"}])
check("一直不过时整体不是成功", _okB is False, _txtB)
check("返工轮数有上限（默认 2 轮：首派 1 次 + 返工 2 次）",
      len(_recB.calls) == 3, f"跑了 {len(_recB.calls)} 次")
check("用满后文案说要来找用户，而不是继续耗",
      "用满" in _txtB and "2 轮" in _txtB and "用户" in _txtB, _txtB)
check("每一轮返工都带着审阅意见下去（返工不是空转）",
      all("仍不对" in c["done_when"] for c in _recB.calls[1:]),
      str([c["done_when"][:30] for c in _recB.calls]))

# 4d 审阅调用本身挂了 → 等于没审，不能放行
_pE = make_plugin()
_recE = Recorder()
_pE.bind_runner(_recE)
_pE.bind_reviewer(reviewer_fn(RuntimeError("审阅模型连不上")))
_okE, _txtE = dispatch(_pE, [{"board": "data", "goal": "y"}])
check("审阅调用失败时绝不放行（静默当通过就等于这一轮没审）",
      _okE is False and "审阅没跑成" in _txtE, _txtE)
check("审阅挂了不会被当成「没过所以返工」（那是另一种烧钱）",
      len(_recE.calls) == 1, str(_recE.calls))
check("文案区分「审过了但没过」和「没审成」", "等于没审" in _txtE, _txtE)

# 4e 审阅返回格式漂了：漏一个板块 → 漏的那个不通过
_pM = make_plugin()
_recM = Recorder()
_pM.bind_runner(_recM)
_pM.bind_reviewer(reviewer_fn({"data": (True, "")}))   # doc 的结论直接不给
_okM, _txtM = dispatch(_pM, [{"board": "data", "goal": "y"}, {"board": "doc", "goal": "z"}])
check("审阅漏给某个板块的结论时，那块判为未通过而不是默认通过",
      _okM is False and "没有给出这个板块的结论" in _txtM, _txtM)
check("给了结论的那块照常通过（一条坏结论不牵连全部）", "[data] 通过" in _txtM, _txtM)

# 4f 声称的产物不存在 → 服务端直接拦，不问模型
_pA = make_plugin()
_recA = Recorder({"data": {"ok": True, "text": "已生成表格",
                          "artifacts": ["Z:/肯定没有这个盘/输出.xlsx"]}})
_pA.bind_runner(_recA)
_revA = reviewer_fn({"data": (True, "")})   # 假审阅会放行 —— 正是要证明闸门在服务端
_pA.bind_reviewer(_revA)
_okA, _txtA = dispatch(_pA, [{"board": "data", "goal": "出表"}])
check("声称的产物不在磁盘上时判未通过（「说了没做」不靠模型自觉）",
      _okA is False and "找不到" in _txtA, _txtA)
check("这种情况根本不调用审阅：服务端拦下就够了",
      _revA.box["n"] == 0, f"审阅被调了 {_revA.box['n']} 次")

# 4g 产物真的在 → 该送去审
_here = str(Path(__file__).resolve())
_pG = make_plugin()
_recG = Recorder({"data": {"ok": True, "text": "已生成", "artifacts": [_here]}})
_pG.bind_runner(_recG)
_revG = reviewer_fn({"data": (True, "")})
_pG.bind_reviewer(_revG)
_okG, _txtG = dispatch(_pG, [{"board": "data", "goal": "出表"}])
check("产物确实在时照常送审并通过", _okG is True and _revG.box["n"] == 1,
      f"{_okG} 审阅 {_revG.box['n']} 次")
check("递给审阅的材料里有磁盘证据，不只是模型自述",
      bool(_revG.box["seen"][0]["payload"][0].get("present_artifacts")),
      str(_revG.box["seen"][0]["payload"][0])[:200])
check("产物路径会回给主 Agent（否则「做完了」只是一句话）", _here in _txtG, _txtG)

# 4h 等确认的板块：不是失败，也不能算完成
_pW = make_plugin()
_recW = Recorder({"data": {"ok": False, "status": "awaiting_confirmation",
                           "text": "要不要覆盖原表？", "error": "confirmation-required"}})
_pW.bind_runner(_recW)
_revW = reviewer_fn({"data": (True, "")})
_pW.bind_reviewer(_revW)
_okW, _txtW = dispatch(_pW, [{"board": "data", "goal": "改表"}])
check("在等人确认的板块不算通过（它还没做完）", _okW is False, _txtW)
check("等确认不当失败去返工，文案会说清是等答复",
      "等人确认" in _txtW and len(_recW.calls) == 1, f"{len(_recW.calls)} 次 / {_txtW[:200]}")
check("等确认的板块不送去审阅（没有可审的产出）", _revW.box["n"] == 0,
      f"审阅被调了 {_revW.box['n']} 次")

# 4i 板块跑超时
_pT = make_plugin(timeout=0.5)
_recT = Recorder({"data": {"sleep": 3.0}})
_pT.bind_runner(_recT)
_okT, _txtT = dispatch(_pT, [{"board": "data", "goal": "慢活"}])
check("板块卡住到点被撤，整体不是成功（父 Agent 不陪它卡死）",
      _okT is False and "超过" in _txtT, _txtT)

# 4j 纯函数：审阅返回的严格校验
_v = _parse_verdicts({"boards": [{"board": "data", "pass": "yes", "must_fix": "重写"}]},
                     ["data"])
check("审阅把 pass 写成字符串时判未通过（只认真布尔值）",
      _v["data"].passed is False, str(_v["data"]))
_v2 = _parse_verdicts({"boards": [{"board": "别的板块", "pass": True}]}, ["data"])
check("审阅给的不是派出去的板块时，不拿它当结论",
      _v2["data"].passed is False and "没有给出" in _v2["data"].must_fix, str(_v2["data"]))
_v3 = _parse_verdicts(None, ["data"])
check("审阅返回根本不是 dict 时不通过", _v3["data"].passed is False, str(_v3["data"]))
_present, _missing = _artifact_evidence([_here, "Z:/没有/x.xlsx", "", "相对/路径.xlsx"])
check("产物证据判定：存在/不存在分开，空路径丢掉",
      _here in _present and "Z:/没有/x.xlsx" in _missing and "" not in _present,
      f"{_present} / {_missing}")
check("相对路径不下硬判断（基准目录在这儿说不清，误判会把做好的活打回去）",
      "相对/路径.xlsx" in _present, str(_present))


# ===========================================================================
section("5. domain.rework：哪块有问题就只找那块")

_pD2 = make_plugin()
_recD2 = Recorder()
_pD2.bind_runner(_recD2)
dispatch(_pD2, [{"board": "data", "goal": "表"}, {"board": "doc", "goal": "文"}])
_batch = _recD2.calls[0]["batch"]

_pRw = make_plugin()
_recRw = Recorder()
_pRw.bind_runner(_recRw)
_pRw.bind_reviewer(reviewer_fn({"data": (True, "")}))
_okRw, _txtRw = asyncio.run(_pRw.call("domain.rework", {
    "board": "data", "must_fix": "合计少了一行", "batch": _batch}, session_key="local:me"))
check("单板块返工只惊动那一个板块（其他板块一次没被调）",
      _okRw is True and len(_recRw.calls) == 1 and _recRw.calls[0]["board"] == "data",
      str(_recRw.calls))
check("返工带着审阅意见下去", "合计少了一行" in _recRw.calls[0]["done_when"],
      _recRw.calls[0]["done_when"])
check("返工复用同一条板块会话（同 batch 同 session_key）",
      _recRw.calls[0]["session_key"] == f"local:sub:data:{_batch}",
      _recRw.calls[0]["session_key"])
check("返工结果里说的是那一块（不是「N 个板块」）",
      "返工" in _txtRw and "批次" in _txtRw, _txtRw)
_no1 = asyncio.run(make_plugin().call("domain.rework", {"board": "data", "batch": "j1"},
                                      session_key="local:me"))
check("返工不给 must_fix 会被拒（否则只会把上一轮重做一遍）",
      _no1[0] is False and "must_fix" in _no1[1], _no1[1])
_no2 = asyncio.run(make_plugin().call("domain.rework", {"board": "data", "must_fix": "改对"},
                                      session_key="local:me"))
check("返工不给 batch 会被拒并说明怎么拿（不悄悄新起一单）",
      _no2[0] is False and "batch" in _no2[1], _no2[1])
_no3 = asyncio.run(make_plugin().call("domain.rework", {
    "board": "info", "must_fix": "改对", "batch": "j1"}, session_key="local:me"))
check("返工也认板块登记（禁用的负责人照样派不出去）",
      _no3[0] is False and "禁用" in _no3[1], _no3[1])


# ===========================================================================
section("6. 接线：清单、权限、界面文案和守卫都在")

check("四个板块工具都有 JSON schema（清单和运行时不能脱节）",
      all(k in T._DELEGATION_TOOL_SCHEMAS for k in
          ("domain.dispatch", "domain.rework", "domain.audit", "domain.list")))
check("事后复审必须带批次号",
      T._DELEGATION_TOOL_SCHEMAS["domain.audit"]["function"]["parameters"]["required"]
      == ["batch"])
_code_bad = SubTask(goal="复核", board="code", acceptance=["至少6条assert", "总净营收6712", "退货-40"],
                    report="import csv\nassert True\n")
_code_checks = _server_submission_checks(_code_bad)
check("服务端质量闸门抓住缺关键数值的代码", _code_checks.get("关键数值断言") is False,
      str(_code_checks))
check("代码岗交付 JSON 不强制附 Python 断言", not _server_submission_checks(
    SubTask(goal="写分流 JSON", board="code", acceptance=["JSON 包含负责人"], report='{"owner":"ops"}')))
check("只读桌面查询与工单登记不强制附固定步数", all(not _server_submission_checks(
    SubTask(goal="获取结果", board=board, acceptance=["报告终端状态"], report="离线"))
    for board in ("desktop", "dispatch")))
check("显式两步骤不接受只写第二步", _server_submission_checks(SubTask(
    goal="列流程", board="dispatch", acceptance=["列出至少2个操作步骤"], report="2. 执行"))["步骤数量"] is False)
_rework_seed = SubTask(goal="整理已审结果", board="doc", depends_on=["data"], dependency_evidence={"data": "缺口 75"})
from wda.plugins.subagent import BoardVerdict
_rework = SubagentPlugin()._rework_of(_rework_seed, BoardVerdict("doc", False))
check("自动返工保留已审批依赖和独立证据", _rework.depends_on == ["data"]
      and _rework.dependency_evidence == {"data": "缺口 75"} and _rework.dependency_evidence is not _rework_seed.dependency_evidence)
_doc_bad = SubTask(goal="报告", board="doc", acceptance=["报告1200-1800字", "六板块索引"], report="太短")
_doc_checks = _server_submission_checks(_doc_bad)
check("服务端质量闸门抓住字数不足与索引缺失", _doc_checks.get("中文字数") is False
      and _doc_checks.get("六板块索引") is False, str(_doc_checks))
_doc_ungrounded = SubTask(goal="报告", board="doc", acceptance=["总净营收6712"],
                         report="总净营收6712，产品甲贡献1520，产品乙贡献730。")
_doc_grounded = SubTask(goal="报告", board="doc", acceptance=["总净营收6712"],
                       report="总净营收6712，已审数据没有提供产品拆分。")
check("文稿数字必须能回到已审证据", _server_submission_checks(_doc_ungrounded, "总净营收6712").get("数字证据一致") is False
      and _server_submission_checks(_doc_grounded, "总净营收6712").get("数字证据一致") is True)
_params = T._DELEGATION_TOOL_SCHEMAS["domain.dispatch"]["function"]["parameters"]
check("派活必须写 brief 和 boards（不给「空派活也能调」的入口）",
      set(_params["required"]) == {"brief", "boards"}, str(_params.get("required")))
check("板块条目必须写 board 和 goal",
      _params["properties"]["boards"]["items"]["required"] == ["board", "goal"])
check("板块条目支持显式依赖",
      "depends_on" in _params["properties"]["boards"]["items"]["properties"])
check("rework 必须写 board/must_fix/batch 三件",
      set(T._DELEGATION_TOOL_SCHEMAS["domain.rework"]["function"]["parameters"]["required"])
      == {"board", "must_fix", "batch"})
check("subagent.run 的描述不再写「最多 3 个」（并发上限随登记表走）",
      "最多 3 个" not in T._DELEGATION_TOOL_SCHEMAS["subagent.run"]["function"]["description"],
      T._DELEGATION_TOOL_SCHEMAS["subagent.run"]["function"]["description"][:80])
check("subagent.run 明说它没有审阅闸门（免得拿它当派板块用）",
      "审阅" in T._DELEGATION_TOOL_SCHEMAS["subagent.run"]["function"]["description"])

check("界面那一行说清派给了哪几块（不是把 JSON 甩给用户看）",
      T._tool_label("domain.dispatch", {"boards": [{"board": "data"}, {"board": "doc"}]})
      == "派活给板块 data、doc",
      T._tool_label("domain.dispatch", {"boards": [{"board": "data"}, {"board": "doc"}]}))
check("没写板块时界面也说得出来（不报 KeyError）",
      "没写板块" in T._tool_label("domain.dispatch", {"boards": []}),
      T._tool_label("domain.dispatch", {"boards": []}))
check("返工在界面上显示成「让板块返工 data」",
      T._tool_label("domain.rework", {"board": "data"}) == "让板块返工 data",
      T._tool_label("domain.rework", {"board": "data"}))

check("插件报出的委派工具全在 schema 表里（少一个就是 local_schemas 当场 KeyError）",
      {t["name"] for t in SubagentPlugin().tools()} | {"research.multi"}
      <= set(T._DELEGATION_TOOL_SCHEMAS),
      str(sorted(({t["name"] for t in SubagentPlugin().tools()} | {"research.multi"})
                 - set(T._DELEGATION_TOOL_SCHEMAS))))

# 权限分组要看的是 toolkit 那张表，所以把两个外部输入换成假的：
# 内核在本脚本里没装配（真 `_delegation_tools()` 读不到挂载清单），
# 而真 `employee_context` 会去读用户磁盘上的员工配置 ——
# 那样失败会指向配置，不会指向「新工具漏进了哪张表」。
_real_delegation, _real_context = T._delegation_tools, DS.employee_context
_mounted = {t["name"] for t in SubagentPlugin().tools()} | {"research.multi"}
_policy_by_eid = {r["employee_id"]: r["tool_policy"] for r in _rows}
_coder = next(eid for eid, p in _policy_by_eid.items() if p == "coding")
_desk = next(eid for eid, p in _policy_by_eid.items() if p == "desktop")
T._delegation_tools = lambda: set(_mounted)
DS.employee_context = lambda eid: (
    {"id": eid, "tool_policy": _policy_by_eid[eid], "mcp_tools": []}
    if eid in _policy_by_eid else None)
try:
    _label, _local, _mcp = T._employee_tool_policy(_coder)
    check("会拆活的岗位拿得到板块工具（否则清单里有、调用时报没挂载）",
          {"domain.dispatch", "domain.rework", "domain.list"} <= (_local or set()),
          str(sorted(_local or set())))
    check("拿到的还是研究/散装子任务那两把（换板块寻址没把旧能力顶掉）",
          {"subagent.run", "research.multi"} <= (_local or set()),
          str(sorted(_local or set())))
    _d_label, _d_local, _ = T._employee_tool_policy(_desk)
    check("桌面岗仍然拿不到委派工具（开子 Agent 不是绕权限的路）",
          not (_d_local or set()) & _mounted, str(sorted(_d_local or set())))
    check("给了清单就同时给出 MCP 清单，不留 None 让人以为放开全部",
          isinstance(_mcp, set) and isinstance(_d_local, set))
    check("工具清单里带得上板块工具（模型那一侧看得见才能调）",
          {"domain.dispatch", "domain.rework", "domain.list"}
          <= {s["function"]["name"] for s in T.local_schemas()})
    check("普通对话（没绑岗位）不给缩小清单，板块工具可用",
          T._employee_tool_policy("")[0] == "普通对话"
          and T._employee_tool_policy("")[1] is None)

    # 提示词这一环最容易漏：工具挂了但没人告诉模型该用它，
    # 模型就照旧用熟悉的 subagent.run —— 那条**没有审阅闸门**。
    _collab = P.collab_block(_coder)
    check("会派活的岗位，提示词里教它按板块派活而不是散装子任务",
          "domain.dispatch" in _collab and "只派需要" in _collab
          and "domain.rework" in _collab, _collab[:160])
    check("说明里直接给出板块清单（不用先猜板块名，也不用先调一次 domain.list）",
          "data=数据与表格（表格专员）" in _collab, _collab[:240])
    check("说明里写死「审完才算做完」，让模型知道 ok 的含义",
          "服务端" in _collab and "都做完了" in _collab, _collab)
    check("桌面岗拿不到委派工具时这段不出现（讲了也只会撞在权限闸门上）",
          P.collab_block(_desk) == "", P.collab_block(_desk)[:120])
    _keep = T._delegation_tools
    T._delegation_tools = lambda: set()
    try:
        check("板块工具没挂载时这段不出现（不给模型写它调不到的话）",
              P.collab_block(_coder) == "", P.collab_block(_coder)[:120])
    finally:
        T._delegation_tools = _keep
    check("只把一句话分类成动作的调用可以关掉这段（每句少 300 token）",
          "板块协作" not in P.with_preamble("SYS", "me", "", employee_id=_coder,
                                            with_domains=False, with_ask=False))
    _normal_preamble = P.with_preamble("SYS", "me", "", employee_id=_coder, with_ask=False)
    check("正常对话路径带上这段",
          "domain.dispatch" in _normal_preamble, _normal_preamble[:240])
finally:
    T._delegation_tools, DS.employee_context = _real_delegation, _real_context
check("假挂载清单和假员工已还原（不给后面的用例留状态）",
      T._delegation_tools is _real_delegation and DS.employee_context is _real_context)

_app_src = (ROOT / "wda" / "app.py").read_text(encoding="utf-8")
check("正常主管回复不阻塞于重复复审，显式复审仍保留", 
      "plugin.pending_audit_batches()" not in _app_src and '"domain.audit"' in _app_src, 
      "正常结束路径不应自动重审全部批次")
_subagent_src = (ROOT / "wda" / "plugins" / "subagent.py").read_text(encoding="utf-8")
check("审阅开始与逐块结论都进入轨迹",
      'trace_record("review_start"' in _subagent_src
      and 'trace_record("review_verdict"' in _subagent_src,
      "未找到 review_start/review_verdict")
check("那条「不采信模型传来的员工身份」的守卫还在（没被顺手删掉）",
      "子任务员工身份不能切换父会话岗位" in _app_src)
check("app 分得清「板块指派」和「模型换岗」（只放行登记表给的那种）",
      "domain_minted" in _app_src and "identity_source" in _app_src)
check("放行条件同时要求 identity_source 和 board 都由服务端写过",
      'str(getattr(task, "identity_source", "") or "") == "domain"' in _app_src
      and 'getattr(task, "board"' in _app_src)
check("子会话里能看出是哪个板块在说话（轨迹不再是一堆「子 Agent」）",
      'f"子 Agent·{board}"' in _app_src)

_dr = DeepResearchPlugin()
_dr.bind_reviewer(reviewer_fn({"data": (True, "")}))
_recDr = Recorder()
_dr.bind_runner(_recDr)
check("挂了调研插件时板块工具照样在清单里（同一个槽不能互相抹掉能力）",
      {t["name"] for t in _dr.tools()} >= {"domain.dispatch", "domain.rework",
                                           "domain.list", "research.multi"},
      str([t["name"] for t in _dr.tools()]))
_okDr, _ = asyncio.run(_dr.call("domain.dispatch", {
    "brief": "调研也能动板块", "boards": [{"board": "data", "goal": "查", "done_when": "给出调研结果"}]},
    session_key="local:me"))
check("调研插件能把板块调用转给父类实现（报了就要能接）",
      _okDr is True and len(_recDr.calls) == 1, f"{_okDr} / {str(_recDr.calls)[:120]}")
check("调研插件自己的并发上限还是 4（父类默认改成板块数没把它带跑）",
      _dr.max_parallel == 4, str(_dr.max_parallel))

DS.domain_rows = lambda: [dict(r) for r in FAKE_ROWS[:2]]
check("并发上限默认跟着板块数（写死会在加板块那天变成静默排队）",
      SubagentPlugin().max_parallel == 2, str(SubagentPlugin().max_parallel))
check("显式传上限时照传的用（压测和自测要能自己控）",
      SubagentPlugin(max_parallel=1).max_parallel == 1)

DS.domain_rows, DS.employee_of_domain, DS.domain_disabled = _real_rows, _real_owner, _real_disabled
check("假登记表能干净换回真表",
      [r["id"] for r in DS.domain_rows()] == _ids and DS.employee_of_domain is _real_owner)


# ===========================================================================
print("\n" + "=" * 62)
print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
if FAIL:
    print("失败项：")
    for f in FAIL:
        print(f"  - {f}")
print("=" * 62)
sys.exit(1 if FAIL else 0)
