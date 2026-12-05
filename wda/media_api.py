"""方舟媒体任务在提交前占用请求号，避免重试产生第二笔生成费用。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from .config import DATA_DIR, get_config
from .media_gen import VolcengineRenderer
from .webapp import Response

_ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
_URL_TTL = 24 * 3600
_FINAL = ("succeeded", "failed", "cancelled", "expired")


def _renderer():
    return VolcengineRenderer.from_config(get_config().volcengine)


def _error(code, detail, status="", **fields):
    return code, {"ok": False, "detail": detail, **({"status": status} if status else {}), **fields}


def _url_ok(url):
    try:
        parts = urlsplit(url)
        return (isinstance(url, str) and url.isascii() and not any(c.isspace() for c in url)
                and parts.scheme == "https" and bool(parts.hostname) and not parts.username
                and not parts.password and not any(ord(c) < 32 or ord(c) == 127 for c in url))
    except (TypeError, ValueError):
        return False


def _payload(row):
    fields = {"task_id": row["task_id"]} if row["task_id"] else {}
    status = row["status"]
    if status == "succeeded":
        if not row["url"] or row["expires"] <= time.time():
            return _error(410, "生成链接已过期", "expired", **fields)
        return 200, {"ok": True, "status": status, "url": row["url"], **fields}
    if status in ("queued", "running"):
        return 200, {"ok": True, "status": status, **fields}
    if status == "unknown":
        return _error(409, row["detail"] or "提交处理中或结果尚未确认，请保留请求号。", status, **fields)
    return _error(410 if status == "expired" else 422, row["detail"] or "生成任务未完成", status, **fields)


class MediaService:
    def __init__(self, directory=None):
        self.directory = Path(directory or DATA_DIR) / "媒体任务"

    def _connect(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(self.directory / "jobs.sqlite3")
        db.row_factory = sqlite3.Row
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                owner TEXT NOT NULL, request_id TEXT NOT NULL, kind TEXT NOT NULL, digest TEXT NOT NULL,
                status TEXT NOT NULL, task_id TEXT, detail TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '', expires REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(owner, request_id), UNIQUE(owner, task_id))""")
            db.execute("CREATE INDEX IF NOT EXISTS job_expiry ON jobs(expires) WHERE url != ''")
            db.execute("UPDATE jobs SET url='' WHERE expires > 0 AND expires <= ? AND url != ''", (time.time(),))
            db.commit()
        except Exception:
            db.close()
            raise
        return db

    @staticmethod
    def _request(db, owner, request_id):
        return db.execute("SELECT * FROM jobs WHERE owner=? AND request_id=?", (owner, request_id)).fetchone()

    def _submit(self, kind, owner, request_id, prompt):
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        with closing(self._connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = self._request(db, owner, request_id)
                if row is not None:
                    if row["digest"] != digest or row["kind"] != kind:
                        return _error(409, "这个请求号已经用于其他内容。")
                    return _payload(row)
                try:
                    renderer = _renderer()
                except (ValueError, OSError):
                    return _error(503, "无法读取媒体配置。")
                if not renderer.ready(kind):
                    return _error(503, "方舟密钥或对应的模型接入点尚未就绪。")
                db.execute("INSERT INTO jobs(owner, request_id, kind, digest, status) VALUES(?,?,?,?, 'unknown')",
                           (owner, request_id, kind, digest))
            # Commit before contacting Ark. A crash here leaves an explicit unresolved
            # request, which can never automatically start another paid generation.
            result = renderer.generate_image(prompt) if kind == "image" else renderer.create_video(prompt)
            status, url, task, detail = result.status, "", None, ""
            if not result.ok:
                status = "unknown" if result.submission_unknown else "failed"
                detail = result.error
            elif kind == "image" and _url_ok(result.url):
                status, url = "succeeded", result.url
            elif kind == "video" and _ID.fullmatch(result.task_id or ""):
                status, task = "queued", result.task_id
            else:
                status, detail = "unknown", "上游已响应，未取得可用的生成结果。"
            with db:
                db.execute("""UPDATE jobs SET status=?, url=?, expires=?, task_id=?, detail=?
                              WHERE owner=? AND request_id=?""",
                           (status, url, time.time() + _URL_TTL if url else 0, task, detail, owner, request_id))
            return _payload(self._request(db, owner, request_id))

    async def submit(self, kind, uid, request_id, prompt):
        if not uid:
            return _error(428, "请刷新工作台以建立浏览器身份。")
        if kind not in ("image", "video") or not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            return _error(400, "生成类型或请求号无效。")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
            return _error(400, "请输入 1 到 8000 字的生成提示。")
        try:
            return await asyncio.to_thread(self._submit, kind, uid, request_id, prompt.strip())
        except (OSError, sqlite3.Error):
            return _error(503, "媒体任务记录暂不可用，请保留原请求号。")
        except Exception:
            return _error(502, "无法确认提交结果，请使用原请求号查询。", "unknown")

    def _video_task(self, owner, task_id):
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM jobs WHERE owner=? AND task_id=?", (owner, task_id)).fetchone()
            if row is None:
                return _error(404, "找不到此视频任务。")
            if row["status"] in _FINAL:
                return _payload(row)
            # Ark needs the account key and the original task ID for polling,
            # even if the configured model for new submissions has changed.
            result = _renderer().get_video(task_id)
            status, url, detail = result.status, "", result.error
            if not result.ok and status not in ("failed", "cancelled", "expired"):
                return _error(502, detail or "上游查询暂不可用，请稍后查询原任务。", task_id=task_id)
            if status == "succeeded":
                if not _url_ok(result.url):
                    return _error(502, "上游未返回可用的视频链接。", task_id=task_id)
                url = result.url
            elif status not in ("queued", "running", "failed", "cancelled", "expired"):
                return _error(502, "上游返回了未知的视频状态。", task_id=task_id)
            with db:
                db.execute("""UPDATE jobs SET status=?, url=?, expires=?, detail=?
                              WHERE owner=? AND task_id=? AND
                                (status='queued' OR (status='running' AND ? != 'queued'))""",
                           (status, url, time.time() + _URL_TTL if url else 0, detail,
                            owner, task_id, status))
            return _payload(self._request(db, owner, row["request_id"]))

    async def video_task(self, uid, task_id):
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
            return _error(400, "视频任务号无效。")
        try:
            return await asyncio.to_thread(self._video_task, uid, task_id)
        except (OSError, sqlite3.Error):
            return _error(503, "媒体任务记录暂不可用。")
        except Exception:
            return _error(502, "上游查询暂不可用，请稍后查询原任务。", task_id=task_id)

    def _image_result(self, owner, request_id):
        with closing(self._connect()) as db:
            row = self._request(db, owner, request_id)
            if row is None or row["kind"] != "image":
                return _error(404, "找不到此图片。")
            return _payload(row)


def register_media_routes(app):
    service = MediaService()

    def param(query, key):
        values = query.get(key) or [""]
        return values[0] if isinstance(values, list) else values

    def response(result):
        code, data = result
        return Response.json(data, status=code)

    def owner_of(query) -> str:
        """谁在提交这次生成。

        >> 为什么不用浏览器身份 cookie <<
        这条分支原本靠 cookie 发一个稳定的 owner，那是另一套身份链路。
        这一版没有那套东西，硬引入等于再养一份身份系统。
        本机控制台只有一个使用者，用 webapp 注入的 ``__peer__``（客户端地址）做归属足够；
        同一台机器重启后 key 不变，请求号的幂等语义不会因为重启而失效。
        """
        peer = param(query, "__peer__")
        return f"local:{peer}" if peer else ""

    @app.get("/api/media/status")
    async def media_status(query):
        try:
            renderer = _renderer()
            return Response.json({"ok": True, "image_ready": renderer.ready("image"),
                                  "video_ready": renderer.ready("video"), "image_endpoint": renderer.image_endpoint,
                                  "video_endpoint": renderer.video_endpoint, "api_key_env": renderer.api_key_env})
        except (ValueError, OSError):
            return Response.error(503, "无法读取媒体配置。")

    async def submit(kind, query, body):
        return response(await service.submit(kind, owner_of(query),
                                             body.get("request_id"), body.get("prompt")))

    @app.post("/api/media/image")
    async def image(query, body):
        return await submit("image", query, body)

    @app.post("/api/media/video")
    async def video(query, body):
        return await submit("video", query, body)

    @app.get("/api/media/video/task")
    async def video_task(query):
        return response(await service.video_task(owner_of(query), param(query, "id")))

    @app.get("/api/media/result")
    async def result(query):
        owner = owner_of(query)
        if param(query, "task_id"):
            code, data = await service.video_task(owner, param(query, "task_id"))
        else:
            try:
                code, data = await asyncio.to_thread(service._image_result, owner, param(query, "request_id"))
            except (OSError, sqlite3.Error):
                return Response.error(503, "媒体任务记录暂不可用。")
        if not data.get("ok"):
            return response((code, data))
        if not data.get("url"):
            return response(_error(409, "任务仍在生成中。", data["status"]))
        if param(query, "format") == "json":
            return Response.json({"ok": True, "url": data["url"]})
        return Response(status=302, headers=[("location", data["url"]), ("referrer-policy", "no-referrer")])
