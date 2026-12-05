"""聊天式讨论验收：开群 → 等开场发言 → 中途插话 → 确认有人接话。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8848"


def post(path: str, body: dict) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8", "replace"))


def get(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return json.load(r)


print("== create chat room ==")
created = post("/api/forum/discuss", {
    "uid": "me",
    "topic": "新用户第一天的体验里，最该先改哪一处？",
    "perspective": "产品经理",
    "count": 3,
})
print("ok:", created.get("ok"), "| room:", created.get("room_id"), "|", created.get("detail", ""))
rid = created.get("room_id") or ""
if not rid:
    raise SystemExit(1)

print("== wait for opening replies ==")
deadline = time.time() + 150
last_speakers = 0
while time.time() < deadline:
    time.sleep(6)
    d = get(f"/api/forum/detail?uid=me&room_id={rid}")["room"]
    lines = d.get("timeline") or []
    speakers = [m for m in lines if m.get("role") == "speaker"]
    print(f"  status={d.get('status')} speakers={len(speakers)}")
    if len(speakers) >= 3:
        break
    last_speakers = len(speakers)

d = get(f"/api/forum/detail?uid=me&room_id={rid}")["room"]
print("speakers after open:", len([m for m in d['timeline'] if m.get('role') == 'speaker']))

print("== interject ==")
say = post("/api/forum/say", {
    "uid": "me",
    "room_id": rid,
    "text": "先打住：如果只能改一处，你们说预算该花在哪？",
})
print("say ok:", say.get("ok"), say.get("detail", ""))

deadline = time.time() + 150
before = len([m for m in d['timeline'] if m.get('role') == 'speaker'])
while time.time() < deadline:
    time.sleep(6)
    d = get(f"/api/forum/detail?uid=me&room_id={rid}")["room"]
    speakers = [m for m in d['timeline'] if m.get('role') == 'speaker']
    print(f"  status={d.get('status')} speakers={len(speakers)}")
    if len(speakers) > before:
        # 再等一轮，看是否所有人都接话
        if d.get('status') == 'idle' or len(speakers) >= before + 3:
            break

d = get(f"/api/forum/detail?uid=me&room_id={rid}")["room"]
print("== final ==")
print("status:", d.get("status"))
for m in d['timeline'][-8:]:
    role = m.get('role')
    who = m.get('label') if role == 'speaker' else ('我' if role == 'human' else '主持人' if role == 'host' else '系统')
    print(f"  [{role}] {who}: {str(m.get('text'))[:60]}")
