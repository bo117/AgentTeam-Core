"""连接账号 —— 真的跳到对方页面去授权，不是假装连上了。

用户在 2026-11-22 说的原话：
    「我想连接我的 GitHub 仓库，那种跳转到我给他们做授权的这些，
      你一口气都做完了吗？」

**没有。到这一版之前一个字都没写。** 之前补的邮箱只是「先填授权码再连」，
和「点一下跳到 GitHub、输个 8 位码、回来就通了」是两件事。
这个模块补的就是后者。

三种流程，全部只用标准库（不装任何包）：

    设备码   GitHub / GitLab：界面显示 8 位码 + 打开验证页，用户输码，后台轮询
    令牌     Gitee 等：粘贴个人令牌，当场验证，长期有效

>> 为什么 GitHub 不走向导里的「授权码回调」<<
授权码流程要求本机起一个回调服务器，并把 ``client_secret`` 存在本机。
设备码流程两样都不需要 —— GitHub 官方文档写得很清楚：
「The client_secret is not needed for the device flow」。
少一份长期凭据，就少一个泄露面。

>> 凭据纪律（和邮箱同一条）<<
· 令牌只进 ``数据/连接/账号.json``，权限收到当前用户；
· 任何 HTTP 返回都不带令牌，只带「连的是谁、什么时候过期」；
· 设备码 ``device_code`` 只留在服务端内存里，界面只看得到 ``user_code``；
· 日志里不出现令牌，也不出现带令牌的 URL。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .config import DATA_DIR, get_config
from .logging_setup import get_logger

log = get_logger("connectors")

#: 网络单次超时。连不上就是连不上，不在这里耗着 ——
#: 界面那边还有一层 20 秒的整体超时，两层都留着。
TIMEOUT = 20.0

#: 应答体上限。GitHub 的文件接口可能返回很大的 JSON，
#: 但我们要的东西都在前几百 KB 里；再大就不该往上下文里塞。
MAX_BODY = 2_000_000

STORE_DIR = DATA_DIR / "连接"
STORE_FILE = STORE_DIR / "账号.json"

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


# ---------------------------------------------------------------- 供应商表


@dataclass(frozen=True)
class Provider:
    """一个可以「连」的服务。

    只写**差异**：地址、接口路径、要哪些权限。
    三个服务长得像但不一样（Gitee 的令牌只能走查询参数，
    GitLab 的私钥放在 PRIVATE-TOKEN 头），这些差异都在下面写死，
    别指望「一套代码自动适配」——那是空壳的另一种来源。
    """

    key: str
    name: str
    kind: str                      # device / token
    site: str
    api_base: str
    scopes: str = ""
    device_url: str = ""
    token_url: str = ""
    user_path: str = "/user"
    repos_path: str = "/user/repos"
    issues_path: str = "/issues"
    help: str = ""
    client_id_doc: str = ""
    #: 令牌放在哪个头里。Gitee 只认 ``access_token`` 查询参数；
    #: GitLab 两种都认（OAuth 令牌用 Bearer，私人令牌用 PRIVATE-TOKEN），
    #: 所以两个头一起发 —— 用户在「设备码」和「粘贴私人令牌」之间选哪个都行。
    auth_style: str = "bearer"     # bearer / both / query


PROVIDERS: dict[str, Provider] = {
    "github": Provider(
        key="github", name="GitHub", kind="device",
        site="https://github.com",
        api_base="https://api.github.com",
        scopes="repo read:user",
        device_url="https://github.com/login/device/code",
        token_url="https://github.com/login/oauth/access_token",
        repos_path="/user/repos",
        issues_path="/issues",
        client_id_doc="https://github.com/settings/applications/new",
        help=("去 client_id 那页建一个 OAuth App：名字随便填，"
              "Homepage URL 填 https://github.com，"
              "**勾上 Enable Device Flow**，回调地址可以留空。"
              "建完把 Client ID 粘到下面（不需要 Client Secret）。"),
    ),
    "gitlab": Provider(
        key="gitlab", name="GitLab", kind="device",
        site="https://gitlab.com",
        api_base="https://gitlab.com/api/v4",
        scopes="read_api read_user",
        device_url="https://gitlab.com/oauth/authorize_device",
        token_url="https://gitlab.com/oauth/token",
        repos_path="/projects?membership=true",
        issues_path="/issues?scope=assigned_to_me",
        auth_style="both",
        client_id_doc="https://gitlab.com/-/user_settings/applications",
        help=("GitLab 的 OAuth 应用要勾上 Device Authorization Grant；"
              "自建 GitLab 把下面的地址改成你的域名。"
              "注意：GitLab 的设备码令牌两小时过期，想长期免打扰就改用私人令牌粘贴。"),
    ),
    "gitee": Provider(
        key="gitee", name="Gitee", kind="token",
        site="https://gitee.com",
        api_base="https://gitee.com/api/v5",
        auth_style="query",
        repos_path="/user/repos",
        issues_path="/issues",
        client_id_doc="https://gitee.com/profile/personal_access_tokens",
        help=("Gitee 的网页授权要求你自建应用并配回调地址，"
              "对个人使用这一步不值当。直接去「设置 → 私人令牌」生成一个，"
              "勾上 projects / issues 读权限，粘进来就行。"),
    ),
}


def provider_list() -> list[dict[str, Any]]:
    """给界面看的供应商清单。**不带任何令牌**。"""
    cfg = get_config().connectors
    out = []
    for p in PROVIDERS.values():
        node = getattr(cfg, p.key, None)
        client_id = str(getattr(node, "client_id", "") or "")
        st = status(p.key)
        out.append({
            "key": p.key, "name": p.name, "kind": p.kind, "site": p.site,
            "scopes": p.scopes, "help": p.help,
            "client_id_doc": p.client_id_doc,
            "client_id": client_id,
            "has_client_id": bool(client_id),
            "base_url": str(getattr(node, "base_url", "") or ""),
            "ask_client_id": p.kind == "device" and not client_id,
            **st,
        })
    return out


# ---------------------------------------------------------------- 凭据存储


def _store_path():
    return STORE_FILE


def _load_store() -> dict[str, dict]:
    try:
        raw = json.loads(STORE_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        # 坏文件不能当成「没连过」之外再做什么 —— 也不能删。
        # 用户可能在别处有备份；删了就等于替他做了决定。
        log.warning("连接凭据文件读不出来（%s）：%s", STORE_FILE, type(exc).__name__)
        return {}


def _save_store(data: dict[str, dict]) -> None:
    STORE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STORE_FILE.with_suffix(".json.tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, STORE_FILE)
    # Windows 上 chmod 只能去掉只读位，不是真正的 ACL；这里做的是姿态，
    # 真正的保护是「不把它放进同步目录」这条文档约定。
    try:
        os.chmod(STORE_FILE, 0o600)
    except Exception:  # noqa: BLE001
        pass


def _mask_mail(mail: str) -> str:
    mail = str(mail or "").strip()
    if "@" not in mail:
        return mail[:2] + "…" if mail else ""
    name, _, domain = mail.partition("@")
    head = name[:1] if name else ""
    return f"{head}***@{domain}"


def status(key: str) -> dict[str, Any]:
    """一个供应商的连接状态。**永远不含令牌**。"""
    ent = _load_store().get(key) or {}
    token = str(ent.get("access_token") or "")
    expires_at = float(ent.get("expires_at") or 0)
    expired = bool(expires_at and expires_at <= time.time())
    return {
        "connected": bool(token),
        "account": str(ent.get("account") or ""),
        "display": str(ent.get("display") or ""),
        "email_masked": _mask_mail(str(ent.get("email") or "")),
        "scope": str(ent.get("scope") or ""),
        "saved_at": str(ent.get("saved_at") or ""),
        "expires_at": (datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat()
                       if expires_at else ""),
        "expired": expired,
        "note": (ent.get("note") or ""),
    }


def get_token(key: str) -> str:
    """取一个可用的令牌。过期且能刷新就先刷新，刷新不了返回空串。"""
    ent = _load_store().get(key) or {}
    token = str(ent.get("access_token") or "")
    if not token:
        return ""
    expires_at = float(ent.get("expires_at") or 0)
    if expires_at and expires_at <= time.time() + 60:
        if ent.get("refresh_token"):
            ok, _ = _refresh(key, ent)
            if ok:
                return str((_load_store().get(key) or {}).get("access_token") or "")
        return ""
    return token


def remove(key: str) -> bool:
    data = _load_store()
    if key not in data:
        return False
    data.pop(key, None)
    _save_store(data)
    with _pending_lock:
        _pending.pop(key, None)
    return True


# ---------------------------------------------------------------- HTTP


def _http(method: str, url: str, form: dict | None = None,
          headers: dict | None = None) -> tuple[int, Any]:
    """一次 HTTP。返回 ``(状态码, 解析后的 JSON)``；网络错误返回 ``(0, {...})``。

    >> 为什么不抛异常 <<
    调用方全是「连一下，把话说给用户听」的场合。抛异常会变成
    「点一下就报错」；返回状态码才能把「授权码输了但还没点同意」
    这类中间状态讲清楚。
    """
    body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read(MAX_BODY)
            text = raw.decode("utf-8", "replace")
            try:
                return resp.status, json.loads(text)
            except Exception:  # noqa: BLE001
                return resp.status, {"_text": text}
    except urllib.error.HTTPError as exc:
        raw = exc.read(MAX_BODY)
        text = raw.decode("utf-8", "replace")
        try:
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            payload = {"_text": text[:400]}
        if not isinstance(payload, dict):
            payload = {"_text": text[:400]}
        return exc.code, payload
    except urllib.error.URLError as exc:
        return 0, {"error": "network", "detail": f"连不上：{exc.reason}"}
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": "network", "detail": f"{type(exc).__name__}"}


def _headers(p: Provider, token: str) -> dict:
    if p.auth_style == "both":
        return {"Authorization": f"Bearer {token}", "PRIVATE-TOKEN": token}
    if p.auth_style == "query":
        return {}
    return {"Authorization": f"Bearer {token}"}


def _with_token(p: Provider, url: str, token: str) -> str:
    if p.auth_style != "query":
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}access_token={urllib.parse.quote(token, safe='')}"


def _get_user(p: Provider, token: str) -> tuple[bool, dict]:
    if not token:
        return False, {"detail": "没有令牌"}
    url = _with_token(p, p.api_base + p.user_path, token)
    code, data = _http("GET", url, headers=_headers(p, token))
    if code == 200 and isinstance(data, dict):
        return True, data
    detail = data.get("message") or data.get("error") or f"HTTP {code}"
    return False, {"detail": f"{p.name} 说：{str(detail)[:200]}"}


# ---------------------------------------------------------------- 设备码


_pending: dict[str, dict] = {}
_pending_lock = threading.Lock()


def _cfg_node(key: str):
    return getattr(get_config().connectors, key, None)


def start_device(key: str) -> tuple[bool, dict]:
    """第一步：要一对设备码。返回给界面的只有 user_code 和验证地址。"""
    p = PROVIDERS.get(key)
    if not p or p.kind != "device":
        return False, {"detail": f"{key} 不是设备码流程。"}
    node = _cfg_node(key)
    client_id = str(getattr(node, "client_id", "") or "").strip()
    if not client_id:
        return False, {"detail": (f"还没填 {p.name} 的 Client ID。"
                                  f"去 {p.client_id_doc} 建一个 OAuth App，"
                                  "勾上设备码（Device Flow），把 Client ID 粘到下面。")}
    device_url = p.device_url
    base_url = str(getattr(node, "base_url", "") or "").strip().rstrip("/")
    if base_url and key == "gitlab":
        device_url = base_url + "/oauth/authorize_device"
    code, data = _http("POST", device_url,
                       {"client_id": client_id, "scope": p.scopes})
    if code != 200 or not isinstance(data, dict) or not data.get("device_code"):
        detail = (data.get("error_description") or data.get("error")
                  or data.get("detail") or f"HTTP {code}")
        if str(data.get("error") or "") == "device_flow_disabled":
            detail = "这个 OAuth App 没开设备码。去应用设置里勾上 Enable Device Flow。"
        return False, {"detail": f"{p.name} 拒绝了这次请求：{str(detail)[:300]}"}

    interval = max(5, int(data.get("interval") or 5))
    with _pending_lock:
        _pending[key] = {
            "device_code": str(data["device_code"]),
            "client_id": client_id,
            "token_url": (base_url + "/oauth/token" if base_url and key == "gitlab"
                          else p.token_url),
            "interval": interval,
            "next": time.time() + interval,
            "expires_at": time.time() + float(data.get("expires_in") or 900),
        }
    return True, {
        "provider": p.name,
        "user_code": str(data.get("user_code") or ""),
        "verification_uri": str(data.get("verification_uri")
                                or data.get("verification_url") or ""),
        "expires_in": int(data.get("expires_in") or 900),
        "interval": interval,
        "note": (f"打开 {data.get('verification_uri') or ''}，"
                 f"输入 {data.get('user_code') or ''}，点同意。"
                 "这个页面是对方的，密码不经过AgentTeam。"),
    }


def poll_device(key: str) -> dict:
    """第二步：问一次「用户点同意了吗」。

    界面每 ``interval`` 秒调一次；两次调用间隔不够时这里**不发网络请求**，
    直接回 waiting —— GitHub 对轮询频率有限制，超了会拿到 slow_down。
    """
    p = PROVIDERS.get(key)
    with _pending_lock:
        st = _pending.get(key)
        if not st:
            return {"state": "none", "detail": "还没有开始授权。点「开始授权」。"}
        now = time.time()
        if now > st["expires_at"]:
            _pending.pop(key, None)
            return {"state": "expired", "detail": "这个码过期了，重新点「开始授权」。"}
        if now < st["next"]:
            return {"state": "waiting", "retry_in": round(st["next"] - now, 1)}
        # 先占住下一次窗口，避免两个请求同时打进来。
        st["next"] = now + st["interval"]
        device_code = st["device_code"]
        client_id = st["client_id"]
        token_url = st["token_url"]
        wait = st["interval"]
    code, data = _http("POST", token_url, {
        "client_id": client_id,
        "device_code": device_code,
        "grant_type": DEVICE_GRANT,
    })
    if not isinstance(data, dict):
        data = {}
    token = str(data.get("access_token") or "")
    if code == 200 and token:
        ok, who = _save_token(key, token, dict(data))
        with _pending_lock:
            _pending.pop(key, None)
        if not ok:
            return {"state": "failed", "detail": who.get("detail", "令牌存不下来")}
        return {"state": "done", "provider": p.name if p else key,
                "account": who.get("account", ""), "detail": "已连上。"}
    err = str(data.get("error") or "")
    if err == "authorization_pending":
        return {"state": "waiting", "retry_in": wait}
    if err == "slow_down":
        with _pending_lock:
            if key in _pending:
                _pending[key]["interval"] = wait + 5
        return {"state": "waiting", "retry_in": wait + 5,
                "detail": "对方要求放慢轮询，已自动降速。"}
    with _pending_lock:
        _pending.pop(key, None)
    friendly = {
        "access_denied": "你在授权页点了取消。要连就重新点一次「开始授权」。",
        "expired_token": "码过期了，重新点「开始授权」。",
        "device_flow_disabled": "这个 OAuth App 没开设备码，去应用设置里勾上。",
        "incorrect_client_credentials": "Client ID 不对，检查一下有没有粘全。",
    }.get(err, f"对方回了：{err or data.get('error_description') or f'HTTP {code}'}")
    return {"state": "failed", "detail": friendly}


def user_code_pending(key: str) -> str:
    """只给自测用：有没有还没走完的设备码流程。不返回任何码。"""
    with _pending_lock:
        return "yes" if key in _pending else "no"


# ---------------------------------------------------------------- 粘贴令牌


def save_token(key: str, token: str) -> tuple[bool, dict]:
    """粘贴个人令牌：先真调一次“我是谁”，验过了才存。"""
    p = PROVIDERS.get(key)
    if not p:
        return False, {"detail": f"不认识 {key}。"}
    token = str(token or "").strip()
    if not token:
        return False, {"detail": "没填令牌。"}
    if len(token) < 8 or len(token) > 400 or any(c.isspace() for c in token):
        return False, {"detail": "这不像一个令牌（有空白或长度不对）。重新复制一次。"}
    return _save_token(key, token, {})


def _save_token(key: str, token: str, extra: dict) -> tuple[bool, dict]:
    """验身份 → 存盘。验不过**绝不存** —— 否则状态会显示「已连接」然后每次调用 401。"""
    p = PROVIDERS[key]
    ok, who = _get_user(p, token)
    if not ok:
        return False, {"detail": who.get("detail", "令牌验不过。")}
    expires_at = 0.0
    if extra.get("expires_in"):
        expires_at = time.time() + float(extra["expires_in"])
    ent = {
        "access_token": token,
        "token_type": str(extra.get("token_type") or "bearer"),
        "scope": str(extra.get("scope") or p.scopes),
        "refresh_token": str(extra.get("refresh_token") or ""),
        "expires_at": expires_at,
        "account": str(who.get("login") or who.get("username") or who.get("name") or ""),
        "display": str(who.get("name") or who.get("login") or who.get("username") or ""),
        "email": str(who.get("email") or ""),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "note": str(getattr(_cfg_node(key), "base_url", "") or ""),
    }
    data = _load_store()
    data[key] = ent
    try:
        _save_store(data)
    except Exception as exc:  # noqa: BLE001
        log.warning("连接凭据写不进去：%s", type(exc).__name__)
        return False, {"detail": "令牌验过了，但写不进 数据/连接/账号.json（磁盘权限？）。"}
    log.info("已连接 %s：%s", key, ent["account"] or "（没读到账号名）")
    return True, {"account": ent["account"], "display": ent["display"],
                  "email_masked": _mask_mail(ent["email"]),
                  "scope": ent["scope"],
                  "expires_at": (datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat()
                                 if expires_at else ""),
                  "detail": f"已连上 {p.name}：{ent['display'] or ent['account']}"}


def _refresh(key: str, ent: dict) -> tuple[bool, str]:
    """刷新快过期的令牌。GitHub 只有开了「过期令牌」才有 refresh_token，
    普通 OAuth App 的令牌长期有效 —— 所以这里多数时候根本走不到。"""
    p = PROVIDERS[key]
    node = _cfg_node(key)
    client_id = str(getattr(node, "client_id", "") or "")
    base_url = str(getattr(node, "base_url", "") or "").rstrip("/")
    token_url = (base_url + "/oauth/token" if base_url and key == "gitlab"
                 else p.token_url)
    form = {"grant_type": "refresh_token",
            "refresh_token": ent.get("refresh_token"),
            "client_id": client_id}
    code, data = _http("POST", token_url, form)
    if code != 200 or not isinstance(data, dict) or not data.get("access_token"):
        return False, "刷新失败"
    return _save_token(key, str(data["access_token"]), dict(data))


def check(key: str) -> tuple[bool, dict]:
    """拿现有令牌重新验一次身份。界面上的「重新验证」按钮走这里。"""
    p = PROVIDERS.get(key)
    if not p:
        return False, {"detail": f"不认识 {key}。"}
    token = get_token(key)
    if not token:
        return False, {"detail": "没连过，或者令牌已经过期。重新授权一次。"}
    ok, who = _get_user(p, token)
    if not ok:
        return False, {"detail": who.get("detail", "令牌失效了。")}
    data = _load_store()
    if key in data:
        data[key]["account"] = str(who.get("login") or who.get("username") or "")
        data[key]["display"] = str(who.get("name") or data[key]["account"])
        _save_store(data)
    return True, {"account": data.get(key, {}).get("account", ""),
                  "detail": "令牌还有效。"}


# ---------------------------------------------------------------- 给工具用


def api_get(key: str, path: str, params: dict | None = None) -> tuple[bool, Any]:
    """带令牌调一次 GET。401 时刷新一次再试 —— 只重试一次，避免打转。"""
    p = PROVIDERS.get(key)
    if not p:
        return False, {"detail": f"不认识 {key}。"}
    token = get_token(key)
    if not token:
        st = status(key)
        if st.get("connected") and st.get("expired"):
            return False, {"detail": (f"{p.name} 的令牌过期了，重新连一次。"
                                      "（GitLab 设备码令牌两小时有效，"
                                      "长期用建议改粘私人令牌。）")}
        return False, {"detail": (f"还没连接 {p.name}。"
                                  "去侧栏「MCP 接入」那页的「连接账号」里连一下。")}
    url = p.api_base + path
    if params:
        sep = "&" if "?" in url else "?"
        url += sep + urllib.parse.urlencode(params)
    url = _with_token(p, url, token)
    code, data = _http("GET", url, headers=_headers(p, token))
    if code == 401:
        ent = _load_store().get(key) or {}
        if ent.get("refresh_token"):
            ok, _ = _refresh(key, ent)
            if ok:
                return api_get(key, path, params)
        return False, {"detail": f"{p.name} 说令牌无效。重新授权一次。"}
    if code == 403:
        return False, {"detail": f"{p.name} 说没有权限（403）。检查令牌勾选的权限范围。"}
    if code != 200:
        detail = data.get("message") if isinstance(data, dict) else ""
        return False, {"detail": f"{p.name} 回了 HTTP {code}"
                                + (f"：{str(detail)[:200]}" if detail else "")}
    return True, data


def user_brief(key: str) -> str:
    st = status(key)
    return f"{PROVIDERS[key].name}：{st.get('display') or st.get('account') or '未连接'}"


__all__ = [
    "PROVIDERS", "STORE_FILE", "api_get", "check", "get_token", "poll_device",
    "provider_list", "remove", "save_token", "start_device", "status",
    "user_brief", "user_code_pending",
]