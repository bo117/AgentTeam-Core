"""{TITLE} —— 技能的实际执行部分。

查哪个程序占了端口、能连上吗、常见端口有没有被占，一眼看清
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path


def _pad(s: str, w: int) -> str:
    n = sum(2 if ord(c) > 0x2E80 else 1 for c in s)
    return s + " " * max(0, w - n)


_PORT_NAME = {80: "HTTP", 443: "HTTPS", 3000: "前端开发", 5173: "Vite",
              8080: "常见 Web", 8848: "AgentTeam", 18789: "消息通道",
              3306: "MySQL", 5432: "PostgreSQL", 6379: "Redis",
              27017: "MongoDB", 5672: "RabbitMQ", 9229: "Chrome 调试"}


def _listeners() -> list[dict]:
    try:
        import psutil
    except ImportError:
        return []
    out = []
    for c in psutil.net_connections(kind="inet"):
        if c.status != psutil.CONN_LISTEN or not c.laddr:
            continue
        pid = c.pid
        name = "?"
        if pid:
            try:
                name = psutil.Process(pid).name()
            except Exception:  # noqa: BLE001
                name = f"PID {pid}"
        out.append({"port": c.laddr.port, "pid": pid, "proc": name})
    return out


async def run(args: dict) -> str:
    from wda.textfmt import section

    query = (args.get("query") or args.get("text") or "").strip()
    ports = [int(p) for p in re.findall(r"\b(\d{2,5})\b", query)]

    listeners = _listeners()
    if not listeners:
        return section("端口排查") + "\n\n  读不到端口信息（权限不足？）。"

    if ports:
        lines = [section("端口排查"), ""]
        for p in ports[:5]:
            hit = next((x for x in listeners if x["port"] == p), None)
            if hit:
                tag = _PORT_NAME.get(p, "")
                lines.append(f"  {p:<6} 被占用  {_pad(hit['proc'], 24)}PID {hit['pid']}"
                             + (f"   {tag}" if tag else ""))
            else:
                can = _probe(p)
                lines.append(f"  {p:<6} 空闲    {can}"
                             + (f"   {_PORT_NAME[p]}" if p in _PORT_NAME else ""))
        lines += ["", "  要结束占用它的进程吗？告诉我端口号，我会先确认。"]
        return "\n".join(lines)

    lines = [section("端口排查"), "",
             f"  当前监听 {len(listeners)} 个端口：", ""]
    known = [x for x in listeners if x["port"] in _PORT_NAME]
    other = sorted([x for x in listeners if x["port"] not in _PORT_NAME],
                   key=lambda x: x["port"])
    if known:
        lines.append("  【常见服务】")
        for x in sorted(known, key=lambda k: k["port"]):
            lines.append(f"    {_pad(str(x['port']), 8)}{_pad(x['proc'], 24)}"
                         f"{_PORT_NAME[x['port']]}")
        lines.append("")
    if other:
        lines.append("  【其他】")
        for x in other[:20]:
            lines.append(f"    {_pad(str(x['port']), 8)}{x['proc']}")
    return "\n".join(lines)


def _probe(port: int) -> str:
    import socket
    s = socket.socket()
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", port))
        return "（能连上，可能是别的服务）"
    except OSError:
        return ""
    finally:
        s.close()
