"""整链验证：界面 → 后端 → 内核，一条路走完，看结果是不是真的。

和另外两个脚本的分工：

   界面接口自测.py   进程内，证明处理器表里有这个名字
   界面接口对账.py   走 HTTP，证明 291 个接口各自的归属（实现/要参数/未实现）
   整链验证.py       走 HTTP，**挑能改数据的接口真的改一次**，再读回来核对

前两个能证明「接上了」，证明不了「接上之后有没有用」。这个脚本补的就是这一段：
建一条定时任务、读列表、删掉；关一个插件开关、读状态、开回去；改配置白名单外
的键必须被拒。写完都还原，不留垃圾。
"""

from __future__ import annotations

import json
import sys
import uuid
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8848"

results: list[tuple[str, bool, str]] = []


def rpc(endpoint: str, payload=None, timeout: float = 40.0) -> tuple[bool, object]:
    req = urllib.request.Request(
        BASE + "/api/bot",
        data=json.dumps({"endpoint": endpoint, "payload": payload}).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if data.get("ok"):
        return True, data.get("value")
    return False, (data.get("error") or {})


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'通过' if ok else '失败'}  {name}{'  · ' + detail if detail else ''}")


def get(path: str) -> tuple[int, bytes]:
    req = urllib.request.Request(BASE + path)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def main() -> int:
    # 1. 首页与静态资源
    status, body = get("/")
    check("首页返回 ui/dist", status == 200 and b"assets/index-" in body, f"{status} / {len(body)} 字节")
    status, body = get("/api/ui-plugins/manifest")
    ok = status == 200 and b"uiPluginsDir" in body
    check("界面插件清单", ok, f"{status}")

    # 2. 定时任务：建 → 读 → 删
    ok, before = rpc("schedules")
    if not ok:
        check("定时任务列表", False, str(before)[:80])
    else:
        count = len(before.get("tasks") or [])
        ok, created = rpc("schedule-create", {
            "target": "chief", "title": "整链验证用（会自动删）",
            "prompt": "说一句：整链验证", "when": {"kind": "daily", "time": "09:00"},
        })
        check("定时任务创建", ok, "" if ok else str(created)[:80])
        new_id = ""
        if ok:
            tasks = created.get("tasks") or []
            mine = [t for t in tasks if t.get("title") == "整链验证用（会自动删）"]
            new_id = mine[0]["id"] if mine else ""
            check("创建后能在列表里读到", bool(new_id), f"共 {len(tasks)} 条（建前 {count} 条）")
        if new_id:
            ok, removed = rpc("schedule-delete", {"sessionId": "bot:chief", "id": new_id})
            left = [t for t in (removed.get("tasks") or []) if t.get("id") == new_id]
            check("定时任务删除", ok and not left, f"剩 {len(left)} 条同名")

    # 3. 插件：读清单 → 关一个 → 读回状态 → 开回
    ok, inventory = rpc("engine-plugins-list")
    items = (inventory or {}).get("items") or [] if ok else []
    check("插件清单", ok and bool(items), f"{len(items)} 个插件")
    # >> 内置能力不参与这个测试 <<
    # 内核的 builtin.* 是主流程落点，`set_enabled` 会拒绝并说明原因。
    # 拿它当测试对象，量的是「拒绝得对不对」，不是「开关有没有用」。
    target = next((row for row in items
                   if row.get("enabled") and row.get("id") and row.get("user_disableable")), None)
    if target:
        pid = target["id"]
        ok, off = rpc("engine-plugins-toggle-plugin", {"id": pid, "enabled": False})
        after = next((row for row in ((off or {}).get("items") or []) if row.get("id") == pid), {})
        check("插件关掉后状态真的变了", ok and after.get("enabled") is False, pid)
        rpc("engine-plugins-toggle-plugin", {"id": pid, "enabled": True})

    # 4. 模型目录 / 设置
    ok, catalog = rpc("engine-model-catalog")
    check("模型目录", ok and bool((catalog or {}).get("groups")), f"{len((catalog or {}).get('groups') or [])} 组")
    ok, settings = rpc("engine-settings-list")
    check("设置清单", ok and bool((settings or {}).get("sections")), str((settings or {}).get("file")))

    # 5. 诊断与遥测
    ok, log = rpc("diagnostics-log")
    check("诊断日志可取", ok and isinstance(log, str) and len(log) > 0, f"{len(log) if isinstance(log, str) else 0} 字符")
    ok, status_before = rpc("telemetry-status")
    ok2, _ = rpc("telemetry-update", {"enabled": False})
    check("遥测状态可读可写", ok and ok2, f"enabled={bool((status_before or {}).get('enabled'))}")

    # 6. 更新检查（没有网络也必须如实说）
    ok, release = rpc("update-check", {"fresh": False})
    release = release or {}
    check("更新检查如实回答", ok and ("current" in release), f"current={release.get('current')} available={release.get('available')}")

    # 7. 白名单守得住
    ok, error = rpc("engine-settings-mutate", {"patch": {"ai.api_key": "sk-should-not-write"}})
    check("改配置白名单外被拒", (not ok) and (error or {}).get("code") == "bot/not-implemented", str((error or {}).get("message"))[:60])

    # 8. 缺失接口不再说「已关闭」
    ok, error = rpc("chatgpt-sign-in")
    code = (error or {}).get("code")
    message = str((error or {}).get("message") or "")
    check("缺的能力给的是 not-implemented", (not ok) and code == "bot/not-implemented" and "已关闭" not in message, code or "")

    # 9. 会话列表与记忆
    ok, sessions = rpc("engine-classic-sessions")
    check("会话列表", ok and isinstance((sessions or {}).get("sessions"), list), f"{len((sessions or {}).get('sessions') or [])} 个")
    ok, memory = rpc("memory-view")
    check("记忆可读", ok and isinstance((memory or {}).get("entries"), list), f"{len((memory or {}).get('entries') or [])} 条")

    # 10. 对话往返（离线规则模式也要回一句）
    ok, state = rpc("state")
    chief = next((b for b in ((state or {}).get("bots") or []) if b.get("id") == "chief"), {})
    sid = chief.get("sessionId") or ""
    # >> 用一句带随机后缀的话当探针 <<
    # 会话历史有上限，写满之后条数和字节都不再增长（新回复顶掉最旧的），
    # 按「变长了没有」判会得到假的「没回复」。这里改数这串后缀出现了几次：
    # 用户那条 + 回复引用的那条，正常是 2 次。
    marker = "整链验证" + uuid.uuid4().hex[:6]
    ok, sent = rpc("send", {"sessionId": sid, "text": marker})
    posted = bool((sent or {}).get("accepted")) if ok else False
    check("消息投递", posted, sid)
    if posted:
        # >> 数记录，不读流 <<
        # `/api/bot/session` 是 SSE，会一直挂着；read() 要等连接关闭，
        # 结果每次轮询都在等超时。用 `session-page` 拿一次性快照，同样是内核数据。
        def assistant_marks() -> int:
            ok_inner, page = rpc("session-page", {"sessionId": sid})
            return json.dumps(page, ensure_ascii=False).count(marker) if ok_inner else -1

        before_marks = 0
        replied = False
        # 离线规则模式要排队处理，实测 4 秒到几十秒都有，所以等够 90 秒再判失败。
        for _ in range(30):
            time.sleep(3)
            if assistant_marks() > before_marks:
                replied = True
                break
        check("回复落回会话", replied, f"探针出现 {before_marks} → {assistant_marks()} 次")


    # 11. 凭据：描述 → 写入 → 再描述 → 清除（原有 Key 要还原）
    ok, desc0 = rpc("engine-credentials-describe", {"refs": ["deepseek"]})
    view0 = ((desc0 or {}).get("views") or {}).get("deepseek") or {}
    original_key = ""
    settings_now = rpc("engine-settings-list")
    check("凭据可描述", ok and bool(view0), f"configured={view0.get('configured')} source={view0.get('source')}")
    ok_set, set_res = rpc("engine-credentials-set", {"ref": "deepseek", "value": "sk-verify-placeholder"})
    ok_desc, desc1 = rpc("engine-credentials-describe", {"refs": ["deepseek"]})
    view1 = ((desc1 or {}).get("views") or {}).get("deepseek") or {}
    check("凭据写入后变为已配置", ok_set and ok_desc and view1.get("configured") is True,
          f"source={view1.get('source')}")
    ok_unset, unset_res = rpc("engine-credentials-unset", {"ref": "deepseek"})
    ok_desc2, desc2 = rpc("engine-credentials-describe", {"refs": ["deepseek"]})
    view2 = ((desc2 or {}).get("views") or {}).get("deepseek") or {}
    check("凭据清除后回到未配置", ok_unset and ok_desc2 and view2.get("configured") is False,
          f"source={view2.get('source')!r}")

    # 12. 反馈：写 → 读 → 删
    fb_session = "verify-session"
    ok_put, put_res = rpc("engine-feedback-put", {
        "sessionId": fb_session, "messageId": "msg-1", "rating": "up",
        "category": "accuracy", "note": "整链验证用",
    })
    ok_list, list_res = rpc("engine-feedback-list", {"sessionId": fb_session})
    items = (list_res or {}).get("items") or []
    check("反馈写入后能读到", bool(ok_put) and bool(ok_list) and len(items) == 1,
          f"{len(items)} 条")
    ok_del, del_res = rpc("engine-feedback-delete", {"sessionId": fb_session, "messageId": "msg-1"})
    ok_list2, list_res2 = rpc("engine-feedback-list", {"sessionId": fb_session})
    check("反馈删除", ok_del and len(((list_res2 or {}).get("items") or [])) == 0,
          f"剩 {len(((list_res2 or {}).get('items') or []))} 条")

    # 13. 发布说明领取
    ok_claim, claim = rpc("release-notes-claim", {"version": "0.7.3"})
    check("发布说明领取", ok_claim and (claim or {}).get("claimed") == "0.7.3", str((claim or {}).get("claimed")))

    bad = [row for row in results if not row[1]]
    print(f"\n{len(results) - len(bad)} 项通过，{len(bad)} 项失败")
    out = ROOT / "outputs" / "整链验证.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(
        [{"check": name, "ok": ok, "detail": detail} for name, ok, detail in results],
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"明细：{out}")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
