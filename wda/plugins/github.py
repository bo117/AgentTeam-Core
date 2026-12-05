"""代码托管插件 —— 连上账号以后，模型真的能读你的仓库。

用户的话（2026-11-22）：
    「我想连接我的 GitHub 仓库，那种跳转到我给他们做授权的这些」

连接本身在 :mod:`wda.connectors`（设备码 / 私人令牌，凭据单独落盘）。
这个插件负责「连上之后能干什么」。第一版只做**只读**四件事：

    whoami   我是谁
    repos    我最近动过的仓库
    issues   分给我的待办
    file     读仓库里的一个文件（源码/文档）

**故意没有写操作**。建 issue、推代码、开 PR 都会改变别人能看到的东西，
每一样都该单独设计确认流程；先给「看」，比给一个「能推但没人审」的按钮安全。
未连接的账号，这四个工具**根本不会出现在清单里** —— 能力不告诉模型 = 不存在，
告诉模型一个点了必失败的能力 = 更糟。
"""

from __future__ import annotations

import asyncio
import base64
import urllib.parse
from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.vcs")

#: 一次最多列多少条。和邮箱那个 30 封同一个道理：别把上下文一次塞爆。
MAX_ITEMS = 30
#: 读文件的上限（字节）。超过就截断并说明，不要悄悄给半截。
MAX_FILE = 60_000


class CodeHostPlugin(Plugin):
    """GitHub / GitLab / Gitee 的只读工具域。"""

    slot = "tool"
    name = "代码托管"
    version = "1.0.0"
    description = "读取已连接账号下的仓库、待办和文件（只读）"

    # ------------------------------------------------------------ 清单

    def _connected(self) -> list[str]:
        try:
            from .. import connectors
            from ..config import get_config

            if not get_config().connectors.enabled:
                return []
            return [k for k in connectors.PROVIDERS
                    if connectors.status(k).get("connected")]
        except Exception as exc:  # noqa: BLE001
            log.warning("连接状态探测失败，按未连接处理：%s", exc)
            return []

    def tools(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            from .. import connectors
        except Exception as exc:  # noqa: BLE001
            log.warning("连接器模块没加载：%s", exc)
            return out
        for key in self._connected():
            p = connectors.PROVIDERS[key]
            label = p.name
            out += [
                {"name": f"{key}.whoami", "label": f"看 {label} 身份",
                 "desc": f"确认现在连的是 {label} 的哪个账号、令牌有什么权限",
                 "props": {}, "required": []},
                {"name": f"{key}.repos", "label": f"列 {label} 仓库",
                 "desc": "列出你最近动过的仓库（名称、是否私有、最后更新时间）",
                 "props": {"limit": {"type": "integer",
                                     "description": f"列几个，默认 10，最多 {MAX_ITEMS}"}},
                 "required": []},
                {"name": f"{key}.issues", "label": f"看 {label} 待办",
                 "desc": "列出分配给你的未关闭 issue",
                 "props": {"limit": {"type": "integer",
                                     "description": f"列几个，默认 10，最多 {MAX_ITEMS}"}},
                 "required": []},
                {"name": f"{key}.file", "label": f"读 {label} 文件",
                 "desc": "读仓库里的一个文本文件（仓库名写成 owner/repo，"
                         "路径写相对路径，如 src/main.py）",
                 "props": {
                     "repo": {"type": "string", "description": "owner/repo 或项目路径"},
                     "path": {"type": "string", "description": "文件在仓库里的相对路径"},
                     "ref": {"type": "string",
                             "description": "分支或提交，留空用默认分支"},
                 },
                 "required": ["repo", "path"]},
            ]
        return out

    # ------------------------------------------------------------ 调用

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        key, _, op = name.partition(".")
        if key not in self._connected():
            return False, (f"还没连接 {key}。在侧栏「MCP 接入」那页的"
                           "「连接账号」里连一下，这四个工具才会出现。")
        fn = {"whoami": self._whoami, "repos": self._repos,
              "issues": self._issues, "file": self._file}.get(op)
        if not fn:
            return False, f"没有名为 {name} 的代码托管工具。"
        try:
            return await asyncio.to_thread(fn, key, args)
        except Exception as exc:  # noqa: BLE001
            # 网络模块的异常不能把整轮对话打断，但要留下类型名，
            # 否则下次还是「莫名失败」。
            log.warning("代码托管工具 %s 出错：%s", name, type(exc).__name__)
            return False, f"{name} 出错：{type(exc).__name__}。检查网络或重新授权。"

    # ------------------------------------------------------------ 各工具

    def _whoami(self, key: str, args: dict) -> tuple[bool, str]:
        from .. import connectors

        ok, data = connectors.check(key)
        if not ok:
            return False, str(data.get("detail") or "令牌验不过。")
        st = connectors.status(key)
        lines = [
            f"{connectors.PROVIDERS[key].name}：{st.get('display') or st.get('account')}",
            f"账号：{st.get('account')}",
        ]
        if st.get("email_masked"):
            lines.append(f"邮箱：{st.get('email_masked')}")
        if st.get("scope"):
            lines.append(f"令牌权限：{st.get('scope')}")
        if st.get("expires_at"):
            lines.append(f"令牌到期：{st.get('expires_at')}")
        lines.append("令牌本身不会显示，也不会写进对话。")
        return True, "\n".join(lines)

    def _repos(self, key: str, args: dict) -> tuple[bool, str]:
        from .. import connectors

        limit = _limit(args.get("limit"))
        ok, data = connectors.api_get(key, connectors.PROVIDERS[key].repos_path,
                                      {"per_page": limit})
        if not ok:
            return False, str(data.get("detail") or "仓库列表没读出来。")
        rows = data if isinstance(data, list) else []
        if not rows:
            return True, "一个仓库都没有（或者令牌没有仓库权限）。"
        lines = [f"最近 {min(len(rows), limit)} 个仓库："]
        for r in rows[:limit]:
            name = (r.get("full_name") or r.get("path_with_namespace")
                    or r.get("name") or "")
            private = r.get("private")
            vis = "私有" if private else ("公开" if private is not None
                                          else str(r.get("visibility") or ""))
            when = str(r.get("updated_at") or r.get("last_activity_at") or "")[:10]
            desc = str(r.get("description") or "")[:40]
            lines.append(f"- {name}｜{vis}｜{when}"
                         + (f"｜{desc}" if desc else ""))
        lines.append("要看某个仓库里的文件，说一声，我用 {}.file 读。".format(key))
        return True, "\n".join(lines)

    def _issues(self, key: str, args: dict) -> tuple[bool, str]:
        from .. import connectors

        limit = _limit(args.get("limit"))
        path = connectors.PROVIDERS[key].issues_path
        params: dict[str, Any] = {"per_page": limit}
        if key == "github":
            params.update({"filter": "assigned", "state": "open"})
        elif key == "gitee":
            params.update({"filter": "assigned", "state": "open"})
        else:
            params.update({"state": "opened"})
        ok, data = connectors.api_get(key, path, params)
        if not ok:
            return False, str(data.get("detail") or "待办没读出来。")
        rows = data if isinstance(data, list) else []
        if not rows:
            return True, "没有分配给你的未关闭 issue。"
        lines = [f"分配给你的未关闭 issue：{len(rows[:limit])} 条"]
        for it in rows[:limit]:
            num = it.get("number") or it.get("iid") or "?"
            title = str(it.get("title") or "")[:60]
            repo = ""
            if key == "github":
                repo = str((it.get("repository") or {}).get("full_name") or "")
            elif key == "gitlab":
                repo = str(it.get("references", {}).get("full") or "")
            lines.append(f"- #{num}｜{title}" + (f"｜{repo}" if repo else ""))
        return True, "\n".join(lines)

    def _file(self, key: str, args: dict) -> tuple[bool, str]:
        from .. import connectors

        repo = str(args.get("repo") or "").strip().strip("/")
        path = str(args.get("path") or "").strip().lstrip("/")
        ref = str(args.get("ref") or "").strip()
        if not repo or not path:
            return False, "要看哪个仓库的哪个文件？仓库写 owner/repo，路径写相对路径。"
        if key == "gitlab":
            project = urllib.parse.quote(repo, safe="")
            file_path = urllib.parse.quote(path, safe="")
            api = f"/projects/{project}/repository/files/{file_path}/raw"
            ok, data = connectors.api_get(key, api, {"ref": ref} if ref else None)
            if not ok:
                return False, str(data.get("detail") or "文件没读出来。")
            text = data.get("_text") if isinstance(data, dict) else str(data)
            return _file_reply(path, text or "")
        api = f"/repos/{repo}/contents/{path}"
        ok, data = connectors.api_get(key, api, {"ref": ref} if ref else None)
        if not ok:
            return False, str(data.get("detail") or "文件没读出来。")
        if isinstance(data, list):
            names = "、".join(str(x.get("name") or "") for x in data[:40])
            return True, f"{path} 是个目录，里面是：{names}"
        if not isinstance(data, dict):
            return False, "对方返回的东西看不懂。"
        if data.get("encoding") == "base64" and data.get("content"):
            try:
                raw = base64.b64decode(str(data["content"])).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return False, "这个文件像是二进制（图片/压缩包），这里只读文本。"
            return _file_reply(path, raw)
        return _file_reply(path, str(data.get("_text") or ""))


def _limit(value: Any) -> int:
    try:
        n = int(value or 10)
    except Exception:  # noqa: BLE001
        n = 10
    return max(1, min(MAX_ITEMS, n))


def _file_reply(path: str, text: str) -> tuple[bool, str]:
    if len(text) > MAX_FILE:
        return True, (f"{path}（已截断：全文 {len(text)} 字符，"
                      f"这里给前 {MAX_FILE}）\n\n{text[:MAX_FILE]}")
    return True, f"{path}\n\n{text}"


__all__ = ["CodeHostPlugin"]