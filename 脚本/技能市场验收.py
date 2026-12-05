"""技能市场安装链路验收：本地 zip → 预览 → 安装 → 列表 → 触发匹配。"""
import json
import urllib.request

BASE = "http://127.0.0.1:8848"


def post(path: str, body: dict) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=150) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8", "replace"))


def get(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return json.load(r)


ZIP = r"E:\新建文件夹 (3)\AgentTeam\outputs\tmp-skill-demo\demo-skill.zip"

print("== preview ==")
prev = post("/api/skills/preview", {"source": ZIP})
print("ok:", prev.get("ok"), "| msg:", prev.get("message"))
print("audit:", json.dumps(prev.get("audit", {}), ensure_ascii=False)[:400])
print("skills found:", [s.get("id") or s.get("name") for s in (prev.get("skills") or [])])

print("== install ==")
inst = post("/api/skills/install", {"source": ZIP, "confirm": True})
print("ok:", inst.get("ok"), "| msg:", inst.get("message"))

print("== market snapshot ==")
snap = get("/api/skills/market")
ids = [s.get("id") for s in snap.get("installed", []) or snap.get("skills", []) or []]
print("installed count:", len(ids), "| has demo:", "周报小助手" in ids)
