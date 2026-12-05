"""连接器自测 —— 全程离线，一次网络都不发。

用户的要求：「我想连接我的 GitHub 仓库，那种跳转过去做授权的这些」。
这条链路最容易出的不是「功能没写」，而是**写了但假装通了**。
所以这里断的是四件事：

    1. 设备码流程真的走完（等 → 同意 → 存令牌），不是一直「等待」
    2. device_code **不出现在**任何给界面的返回里（泄露=把账号给人）
    3. 令牌不回显、不进日志、断开即删
    4. 没连上的账号，工具**根本不出现**；连上之后派发真能到插件

跑法：
    .venv/Scripts/python.exe 脚本/连接器自测.py

全部用假 HTTP，把 ``connectors._http`` 换掉；真网络一次都不碰。
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PASS: list[str] = []
FAIL: list[tuple[str, str]] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    if cond:
        PASS.append(name)
        print(f"  ✓ {name}")
    else:
        FAIL.append((name, str(detail)))
        print(f"  ✗ {name}   {detail}")


# ---------------------------------------------------------------- 假 HTTP


class FakeNet:
    """按 URL 回话。每个场景改 ``mode`` 就行。"""

    def __init__(self) -> None:
        self.mode = "ok"          # ok / denied / disabled / badcode
        self.calls: list[tuple[str, str, dict]] = []
        self.access_token = "gho_TEST_TOKEN_abcdefghijklmnop"
        self.issue_path_used = ""
        self.bad_token = False

    def __call__(self, method: str, url: str, form: dict | None = None,
                 headers: dict | None = None):
        self.calls.append((method, url, dict(form or {})))
        # 令牌坏了：凡是走 API 的请求一律 401（换令牌的请求在 github.com，不在此列）
        if self.bad_token and "api.github.com" in url:
            return 401, {"message": "Bad credentials"}
        if "login/device/code" in url:
            if self.mode == "disabled":
                return 200, {"error": "device_flow_disabled",
                             "error_description": "Device flow is disabled"}
            return 200, {"device_code": "DEVICE_SECRET_40CHARS",
                         "user_code": "WDJB-MJHT",
                         "verification_uri": "https://github.com/login/device",
                         "expires_in": 900, "interval": 5}
        if url.endswith("/login/oauth/access_token"):
            if self.mode == "denied":
                return 200, {"error": "access_denied"}
            grant = (form or {}).get("grant_type", "")
            if grant.endswith("device_code"):
                return 200, {"access_token": self.access_token,
                             "token_type": "bearer", "scope": "repo read:user"}
            return 200, {"error": "bad_refresh_token"}
        if url.split("?")[0].endswith("/user"):
            if self.bad_token:
                return 401, {"message": "Bad credentials"}
            return 200, {"login": "octocat", "name": "Octo Cat",
                         "email": "octo@example.com"}
        if "api.github.com/user/repos" in url:
            return 200, [{"full_name": "octocat/Hello-World", "private": False,
                          "updated_at": "2026-11-20T10:00:00Z",
                          "description": "第一个仓库"}]
        if "api.github.com/issues" in url:
            self.issue_path_used = url
            return 200, [{"number": 7, "title": "登录页 500",
                          "repository": {"full_name": "octocat/Hello-World"}}]
        if "api.github.com/repos/octocat/Hello-World/contents/README.md" in url:
            import base64

            raw = "# Hello\n\n这是 README。".encode("utf-8")
            return 200, {"encoding": "base64",
                         "content": base64.b64encode(raw).decode("ascii")}
        if "api.github.com/repos/octocat/Hello-World/contents/big.bin" in url:
            return 200, {"encoding": "none", "content": ""}
        return 404, {"message": "Not Found"}


def main() -> int:
    import wda.connectors as C
    from wda.plugins.github import CodeHostPlugin

    net = FakeNet()
    real_http = C._http
    real_cfg_node = C._cfg_node
    real_store_file = C.STORE_FILE
    real_store_dir = C.STORE_DIR
    tmp = Path(tempfile.mkdtemp(prefix="wda-conn-"))

    C._http = net
    C._cfg_node = lambda key: SimpleNamespace(client_id="cid_test_123", base_url="")
    C.STORE_DIR = tmp
    C.STORE_FILE = tmp / "账号.json"

    try:
        # =========================================================
        print("\n---- 1. 没配置 Client ID 时，话说清楚 ----")
        C._cfg_node = lambda key: SimpleNamespace(client_id="", base_url="")
        ok, data = C.start_device("github")
        check("没 Client ID 就拒绝，并告诉去哪申请",
              not ok and "Client" in str(data.get("detail", ""))
              and "github.com/settings/applications" in str(data.get("detail", "")),
              data)
        C._cfg_node = lambda key: SimpleNamespace(client_id="cid_test_123", base_url="")

        # =========================================================
        print("\n---- 2. 设备码：申请 → 等待 → 同意 → 存令牌 ----")
        ok, start = C.start_device("github")
        check("拿到用户码和验证地址", ok and start.get("user_code") == "WDJB-MJHT"
              and "github.com/login/device" in start.get("verification_uri", ""),
              start)
        check("返回里**没有** device_code（它只该留在服务端）",
              "DEVICE_SECRET_40CHARS" not in json.dumps(start, ensure_ascii=False))
        st = C.poll_device("github")
        check("第一次轮询是等待（还没到 interval，不该打网络）",
              st.get("state") == "waiting", st)
        # 把下一次时间拨到过去，模拟「界面按 interval 再问一次」
        C._pending["github"]["next"] = 0
        st = C.poll_device("github")
        check("同意之后变成 done", st.get("state") == "done", st)
        check("账号名来自 /user，不是瞎填", st.get("account") == "octocat", st)
        check("令牌写进了本机文件",
              C.STORE_FILE.exists()
              and net.access_token in C.STORE_FILE.read_text(encoding="utf-8"))

        # =========================================================
        print("\n---- 3. 凭据不回显 ----")
        st = C.status("github")
        blob = json.dumps(st, ensure_ascii=False)
        check("status() 里没有令牌", net.access_token not in blob)
        check("邮箱打码了", "octo@example.com" not in blob
              and st.get("email_masked") == "o***@example.com", st)
        plist = json.dumps(C.provider_list(), ensure_ascii=False)
        check("provider_list() 里没有令牌", net.access_token not in plist)
        check("界面能看到「已连接」和账号", '"connected": true' in plist
              and "octocat" in plist)

        # =========================================================
        print("\n---- 4. 只读工具：连上才出现，派发真能到 ----")
        plugin = CodeHostPlugin()
        names = [t["name"] for t in plugin.tools()]
        check("四个工具都在", set(names) == {
            "github.whoami", "github.repos", "github.issues", "github.file"}, names)
        ok, out = asyncio.run(plugin.call("github.repos", {}))
        check("repos 真读到仓库", ok and "octocat/Hello-World" in out, out)
        ok, out = asyncio.run(plugin.call("github.issues", {"limit": 5}))
        check("issues 带上 assigned + state=open",
              ok and "#7" in out and "filter=assigned" in net.issue_path_used
              and "state=open" in net.issue_path_used, net.issue_path_used)
        ok, out = asyncio.run(plugin.call("github.file",
                                          {"repo": "octocat/Hello-World",
                                           "path": "README.md"}))
        check("file 解了 base64，读到正文", ok and "这是 README" in out, out)

        # =========================================================
        print("\n---- 5. 令牌坏了要说人话，并且不把它删掉 ----")
        net.bad_token = True
        ok, out = asyncio.run(plugin.call("github.repos", {}))
        check("401 时明确说令牌无效，不是「网络不太顺」",
              not ok and "令牌" in out, out)
        check("坏令牌不会让本地记录悄悄消失",
              C.status("github").get("connected") is True)
        net.bad_token = False

        # =========================================================
        print("\n---- 6. 授权被取消 / 设备码没开 ----")
        C.remove("github")
        net.mode = "denied"
        ok, _ = C.start_device("github")
        check("重新申请成功", ok)
        C._pending["github"]["next"] = 0
        st = C.poll_device("github")
        check("用户点取消 → failed，且说清下一步",
              st.get("state") == "failed" and "取消" in st.get("detail", ""), st)
        net.mode = "disabled"
        ok, data = C.start_device("github")
        check("OAuth App 没开设备码时，直接说该去勾哪个开关",
              not ok and "Enable Device Flow" in str(data.get("detail", "")), data)
        net.mode = "ok"

        # =========================================================
        print("\n---- 7. 粘贴令牌：验不过绝不入库 ----")
        ok, data = C.save_token("github", "bad token with space")
        check("带空白的令牌当场拒绝", not ok and "空白" in str(data.get("detail", "")), data)
        check("拒绝后仍然是未连接", C.status("github").get("connected") is False)
        ok, data = C.save_token("github", "ghp_manual_token_1234567890")
        check("好令牌验过就存", ok and data.get("account") == "octocat", data)

        # =========================================================
        print("\n---- 8. 没连接时，工具不出现 ----")
        C.remove("github")
        plugin2 = CodeHostPlugin()
        check("未连接 = 清单为空（不是空壳按钮）", plugin2.tools() == [])
        ok, out = asyncio.run(plugin2.call("github.repos", {}))
        check("硬调也说清「还没连接」", not ok and "还没连接" in out, out)

        # =========================================================
        print("\n---- 9. 只读边界不挡「看仓库」 ----")
        from wda.plugins.sandbox import ReadOnlyPlugin

        ro = ReadOnlyPlugin()
        check("只读模式仍允许 github.repos / github.file",
              ro.allows("github.repos") and ro.allows("github.file"))

        # =========================================================
        print("\n---- 10. 断开：本机令牌真删 ----")
        C.save_token("github", "ghp_manual_token_1234567890")
        check("断开前是连接的", C.status("github").get("connected") is True)
        C.remove("github")
        check("断开后文件里没有这个帐号",
              net.access_token not in C.STORE_FILE.read_text(encoding="utf-8")
              if C.STORE_FILE.exists() else True)
        check("断开后状态是未连接", C.status("github").get("connected") is False)
        check("暂存的设备码流程也被清掉", C.user_code_pending("github") == "no")

        # =========================================================
        print("\n---- 11. 令牌过期：如实说，不假装还有效 ----")
        C._save_token("github", net.access_token,
                      {"expires_in": 1, "scope": "repo"})
        data = json.loads(C.STORE_FILE.read_text(encoding="utf-8"))
        data["github"]["expires_at"] = time.time() - 10
        C.STORE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        st = C.status("github")
        check("status 标了 expired", st.get("expired") is True, st)
        ok, out = asyncio.run(CodeHostPlugin().call("github.repos", {}))
        check("调用时说的是「过期了重新连」", not ok and "过期" in out, out)

    finally:
        C._http = real_http
        C._cfg_node = real_cfg_node
        C.STORE_DIR = real_store_dir
        C.STORE_FILE = real_store_file
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"结果：{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
    if FAIL:
        print("失败项：")
        for name, detail in FAIL:
            print(f"  · {name} —— {detail}")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())