"""命令解释 —— 把「这条命令要干什么」说成人话。

用在审批卡上的「解释一下」按钮：用户看不懂命令行时，先问一句再决定
执行还是取消。

三条规矩：
- **说人话，不逐词翻译**：先讲目的，再讲它会动到什么，最后给建议。
- **没模型也要能答**：内置常见命令解释表兜底，不许出现「点了没反应」。
- **发出去之前先脱敏**：命令里常带路径、令牌，交给模型前过一遍 redact。
"""

from __future__ import annotations

from .logging_setup import get_logger

log = get_logger("explain")

#: 无模型时的兜底表。按关键字匹配（小写、从左到右取第一个命中）。
#: 顺序=危险到温和：宁可命中更严重的解释，也不要把删除说成查看。
_FALLBACK: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("format ", "format.com", "diskpart", "mkfs", "disk format"),
        "这条命令会格式化磁盘或分区，磁盘上的数据会被清空，而且基本找不回来。"
        "除非你非常确定自己在做什么，否则建议点取消。",
    ),
    (
        ("rm -rf", "rmtree", "del /s", "del /q", "rd /s", "remove-item -recurse"),
        "这会批量删除整个文件夹或一批文件，删除后不进回收站。"
        "先确认要删的路径确实是你不要的，再执行。",
    ),
    (
        ("rm ", "del ", "rmdir", "unlink"),
        "这一条会删除文件。删除不经过回收站，删错了没法恢复。确认是你要删的文件再执行。",
    ),
    (
        ("shutdown", "restart", "logoff", "reboot"),
        "这会让电脑关机、重启或注销。没保存的文档会丢失，正在跑的任务会被打断。",
    ),
    (
        ("reg add", "reg delete", "regedit", "hkey_", "注册表"),
        "这一条会修改 Windows 注册表。注册表是系统和软件的配置总账，改错某一项"
        "可能让某个软件甚至系统出问题。不熟悉的键值建议别动。",
    ),
    (
        ("schtasks", "计划任务", "task scheduler"),
        "这会创建或修改开机后自动运行的计划任务。装好后它会按设定的时间在后台自动跑，"
        "以后想停要专门去删。确认这个自动运行是你要的。",
    ),
    (
        ("winget install", "choco install", "pip install", "npm install", "msiexec", "setup.exe"),
        "这一条会在这台电脑上安装软件。会写文件、可能设开机自启，也占磁盘空间。"
        "装之前确认软件来源可信。",
    ),
    (
        ("net user", "net localgroup", "密码", "password", "runas"),
        "这会修改账号或密码设置。改错了可能导致你自己登不进电脑，执行前想清楚。",
    ),
    (
        ("taskkill", "kill ", "stop-process"),
        "这会强制结束一个正在运行的进程。程序里没保存的内容会丢，如果它是系统进程还可能引起异常。",
    ),
    (
        ("curl ", "wget ", "invoke-webrequest", "start-bitstransfer"),
        "这会从网络下载内容并保存到本机。只对可信的网址执行，下载的文件注意来源。",
    ),
    (
        ("copy ", "move ", "xcopy", "robocopy", "rename "),
        "这会复制、移动或重命名文件。一般可以撤销，但会覆盖同名文件的位置要留神。",
    ),
    (
        ("echo", "dir ", "ipconfig", "ping ", "whoami", "type ", "where ", "tasklist", "netstat"),
        "这是一条只读命令：只是查看信息，不会改动电脑上的东西，执行没有副作用。",
    ),
)


def _fallback(text: str) -> str:
    low = " " + str(text or "").lower() + " "
    for keys, answer in _FALLBACK:
        if any(k in low for k in keys):
            return answer
    return (
        "这条命令没能匹配到内置的解释，无法确定它具体会做什么。"
        "它不是常规的查看类命令，执行会改变电脑状态。"
        "如果不认识它，建议先点取消，把命令内容交给懂的人看一眼。"
    )


_PROMPT = """你在帮一个不懂电脑命令的用户判断一条即将执行的命令。
用简体中文说大白话，要求：
1. 第一句直接说这条命令是干什么的（讲目的，不要逐词翻译命令参数）；
2. 第二句说它会动电脑上的什么东西（文件、注册表、进程、网络、账号），影响范围多大；
3. 最后给一句建议：可以直接执行，还是建议先取消；
4. 总共不超过 90 个字，不用列表、不用 markdown、不用 emoji；
5. 如果它只是查看信息，明说「只是查看，不改东西」。
不要编造命令里没有的操作。"""


async def explain_command(text: str, note: str = "") -> str:
    """返回给用户看的白话解释。模型不可用时回落到内置解释表。"""

    from .collab import redact

    clean = redact(str(text or ""))[:500].strip()
    if not clean:
        return "没有拿到要解释的命令内容。"

    payload = clean
    note = redact(str(note or ""))[:300].strip()
    if note and note != clean:
        payload = f"{clean}\n（上下文说明：{note}）"

    try:
        from .ai import client as ai_client

        res = await ai_client.get_ai().chat_text(
            [
                {"role": "system", "content": _PROMPT},
                {"role": "user", "content": payload},
            ],
            max_tokens=200,
            temperature=0.2,
            # 离线兜底必须落到内置解释表，不许把「离线模式」那段提示
            # 当成命令解释返回给审批卡。
            allow_offline=False,
        )
        answer = str(res or "").strip()
        if answer:
            return answer
    except Exception as exc:  # noqa: BLE001 - 模型失败必须落到兜底
        log.info("命令解释改用内置表（模型不可用：%s）", exc)
    return _fallback(clean)


__all__ = ["explain_command"]
