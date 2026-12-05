"""确定性计算加速器（Go 常驻进程）的 Python 客户端。

为什么要有这东西
----------------
Agent 的一轮里有两种时间：**等模型** 和 **算数据**。等模型是秒到几十秒，
换语言不会有任何改善；算数据是纯 CPU/IO 的确定性活，Python 逐行建对象
的开销在那里，换实现有真实收益（大 CSV 十行里能省九行的时间）。

所以不重写整个后端 —— 那会把 4.7 万行 Python 的生态（Windows 桌面操控、
Office、MCP、技能包）全部推倒，换来的只是「模型等待时间不变、启动快一点」。
只把这一小块搬到 Go，用进程边界隔开：

    Python 内核  ── stdio JSON ──▶  atcore（Go，常驻，无模型无网络）

三条硬规矩
----------
1. **不可用就等于没装**：找不到二进制、启动失败、超时、崩溃，一律抛
   :class:`AccelUnavailable`，调用方回落到纯 Python 路径。绝不让加速器
   成为单点故障。
2. **协议只有一行一 JSON**：没有长度前缀、没有握手状态机，
   出问题时能用手直接敲一行验证。
3. **不做隐式重试放大**：同一请求最多再试一次（进程可能刚退出），
   第二次失败就把异常交给调用方，避免慢查询被重试拖成几十秒。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("wda.accel")

#: 单次请求上限。CSV 汇总在 500MB 量级也只要几秒，30 秒足够暴露「卡死」。
CALL_TIMEOUT = 30.0

_BIN_NAME = "atcore.exe" if os.name == "nt" else "atcore"


class AccelUnavailable(RuntimeError):
    """加速器不可用或这一次调用失败 —— 调用方应当回落。"""


class AccelError(RuntimeError):
    """加速器正常应答，但业务上拒绝了这次请求（例如列名不存在）。"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def binary_path() -> Path | None:
    """按「环境变量 → 仓库内构建产物 → PATH」顺序找二进制。"""
    env = os.environ.get("AGENTTEAM_ACCEL", "").strip()
    if env:
        candidate = Path(env).expanduser()
        return candidate if candidate.is_file() else None
    built = _repo_root() / "core" / "bin" / _BIN_NAME
    if built.is_file():
        return built
    found = shutil.which("atcore")
    return Path(found) if found else None


class Accel:
    """一个进程、一把锁、一行一 JSON。线程安全（工具层跑在线程池里）。"""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._seq = 0

    # ------------------------------------------------------------ 生命周期
    def _spawn(self) -> subprocess.Popen[bytes]:
        binary = binary_path()
        if binary is None:
            raise AccelUnavailable("没有找到 atcore 二进制（可运行 脚本/构建加速器.py）")
        try:
            proc = subprocess.Popen(
                [str(binary)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=str(_repo_root()),
            )
        except OSError as exc:
            raise AccelUnavailable(f"启动加速器失败：{exc}") from exc
        self._proc = proc
        log.info("加速器已启动：%s", binary)
        return proc

    def close(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            proc.kill()

    # ------------------------------------------------------------ 调用
    def _express(self, proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> dict[str, Any]:
        assert proc.stdin and proc.stdout
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(line)
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw:
            raise AccelUnavailable("加速器没有返回内容（进程可能已退出）")
        return json.loads(raw.decode("utf-8"))

    def call(self, op: str, *, timeout: float = CALL_TIMEOUT, **args: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            payload = {"id": str(self._seq), "op": op, **args}
            for attempt in (1, 2):
                proc = self._proc
                if proc is None or proc.poll() is not None:
                    proc = self._spawn()
                try:
                    result = self._roundtrip(proc, payload, timeout)
                except (AccelUnavailable, OSError, ValueError) as exc:
                    self._kill(proc)
                    if attempt == 1:
                        log.info("加速器调用失败，重启后重试一次：%s", exc)
                        continue
                    raise AccelUnavailable(str(exc)) from exc
                if not result.get("ok"):
                    raise AccelError(str(result.get("error") or "加速器拒绝了这次请求"))
                return result
            raise AccelUnavailable("加速器连续两次不可用")

    def _roundtrip(self, proc: subprocess.Popen[bytes], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        # 用线程收结果，是为了在 stdin 已经写出去之后还能对「卡住」设上限：
        # 直接 readline() 会把工具线程一起钉死，和 MCP 那次踩过的坑同源。
        box: dict[str, Any] = {}

        def worker() -> None:
            try:
                box["value"] = self._express(proc, payload)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc

        thread = threading.Thread(target=worker, name="accel-call", daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            self._kill(proc)
            raise AccelUnavailable(f"加速器 {int(timeout)} 秒没返回，已终止这次调用")
        if "error" in box:
            raise box["error"]
        return box["value"]

    def _kill(self, proc: subprocess.Popen[bytes]) -> None:
        if self._proc is proc:
            self._proc = None
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


_ACCEL = Accel()


def available() -> bool:
    return binary_path() is not None


def csv_summary(path: str, group_by: str = "") -> dict[str, Any]:
    """返回与 Python 路径同字段的 report。不可用或失败时抛异常，由调用方回落。"""
    result = _ACCEL.call("csv.summary", path=path, group_by=group_by)
    report = result.get("report")
    if not isinstance(report, dict):
        raise AccelUnavailable("加速器返回里没有 report")
    return report


def fs_scan(root: str, min_bytes: int = 0, limit: int = 30) -> dict[str, Any]:
    """返回 {"files","dirs","bytes","items":[{path,bytes}...]}，按体积倒序。"""
    result = _ACCEL.call("fs.scan", root=root, min_bytes=int(min_bytes), limit=int(limit))
    scan = result.get("scan")
    if not isinstance(scan, dict):
        raise AccelUnavailable("加速器返回里没有 scan")
    return scan


def close() -> None:
    _ACCEL.close()
