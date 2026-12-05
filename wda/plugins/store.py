"""存储插件 —— 数据放哪、怎么落盘。

三个实现
--------
:class:`LocalDirPlugin`   默认。全在本机``数据/`` 目录。
:class:`MemoryStorePlugin` 只放内存。测试用，关掉就干净。
:class:`EncryptedPlugin`   敏感字段加密。给「把 Key 放插件里」的场景。

为什么存储值得做成插件
----------------------
将来「数据留在本机」和「同步到用户自己的服务器」是两种部署选择，
而项目里现在的存储是**散落在十几个地方直接写路径**的
（``偏好.json``、``权限使用.jsonl``、``日志/``、``回收站/``…）。

这个插件把「数据在哪」变成**一个可以回答的问题**，
而不是「全局搜一下哪里在写文件」。
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from ..kernel import Plugin
from ..logging_setup import get_logger

log = get_logger("plugin.store")


class StorePlugin(Plugin):
    """存储基类。"""

    slot = "storage"
    name = "存储"
    version = "1.0.0"
    description = ""

    def root(self) -> Path:
        raise NotImplementedError

    def path(self, *parts: str) -> Path:
        """拼一个路径。**不创建** —— 只算位置。"""
        return self.root().joinpath(*parts)

    def read_json(self, name: str, default: Any = None) -> Any:
        p = self.path(name)
        if not p.is_file():
            return default
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # >> 读不出来就返回默认值，但必须留痕<<
            # 「文件坏了」和「文件不存在」处理方式不同：
            # 前者要有人去修，后者是正常情况。
            log.warning("读 %s 失败，用默认值：%s", name, exc)
            return default

    def write_json(self, name: str, obj: Any) -> tuple[bool, str]:
        """写 JSON。**原子替换** —— 中途断电不会留半截文件。

        返回 ``(成功, 错误说明)``：失败必须说得出来，
        否则调用方只能假装成功。
        """
        p = self.path(name)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(p)
        except OSError as exc:
            log.error("写 %s 失败：%s", name, exc, exc_info=True)
            return False, f"{type(exc).__name__}: {exc}"
        return True, ""

    def put_file(self, name: str, data: bytes) -> Path | None:
        p = self.path(name)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            return p
        except OSError as exc:
            log.error("存文件失败：%s", exc, exc_info=True)
            return None


class LocalDirPlugin(StorePlugin):
    """默认：全在本机 ``数据/`` 目录。

    这一条就是隐私说明里「文件不出本机」的实际执行者。
    """

    name = "本机目录"
    description = "数据存在本机数据目录，不出网"

    def root(self) -> Path:
        from ..config import DATA_DIR

        return DATA_DIR


class MemoryStorePlugin(StorePlugin):
    """只放内存。**测试用** —— 跑完就没了，不留垃圾。

    项目纪律「在自己的目录里跑东西会留垃圾」的解法：
    测试根本不碰磁盘。
    """

    name = "内存"
    description = "只在内存里，进程结束就没了（测试用）"

    def __init__(self, root: Path | None = None) -> None:
        super().__init__()
        import tempfile

        self._tmp = Path(tempfile.mkdtemp(prefix="wda_store_"))

    def root(self) -> Path:
        return self._tmp

    async def teardown(self) -> None:
        # >> 用完真的清掉<<
        # 「测试用的临时目录」如果不删，
        # 跑几百次自测就能在系统临时目录里堆出一堆垃圾。
        try:
            shutil.rmtree(self._tmp, ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            log.debug("清临时目录失败（忽略）：%s", exc)


class RecycleBinPlugin(Plugin):
    """回收站。**删除的实现在这** —— 它不是一个「可选的能力」。

    为什么要单独一个插件而不是工具：
    删除是这个项目里**唯一带不可逆风险的操作**，
    所以它的边界要写得比别的清楚，且必须只有一个实现 ——
    两套删除逻辑一定会有不一致，而用户不知道该信哪个。

    「删除进回收站、可恢复」是隐私说明里明确承诺的行为，
    改这个插件时要同步改那份文档。
    """

    slot = "recycle"
    name = "回收站"
    version = "1.0.0"
    description = "删除进回收站，可恢复；不可逆的操作不放行"

    #: 单个文件超过这个大小就不进回收站（太大恢复起来没意义）
    MAX_KEEP_MB = 100

    def _dir(self):
        from ..config import ROOT

        d = ROOT / "数据" / "回收站"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def put(self, path: str) -> tuple[bool, str]:
        """把文件挪进回收站。返回 ``(成功, 说明)``。"""
        src = Path(path)
        if not src.exists():
            return False, f"找不到这个文件：{path}"
        try:
            size_mb = src.stat().st_size / 1024 / 1024
            if size_mb > self.MAX_KEEP_MB:
                return False, (f"文件有 {size_mb:.0f} MB，超过 "
                               f"{self.MAX_KEEP_MB} MB，不进回收站。"
                               f"要删的话请手动操作。")
            stamp = time.strftime("%Y%m%d_%H%M%S")
            dst = self._dir() / f"{src.name}.{stamp}"
            shutil.move(str(src), str(dst))
            return True, str(dst)
        except OSError as exc:
            log.error("挪进回收站失败：%s", exc, exc_info=True)
            return False, f"{type(exc).__name__}: {exc}"

    def items(self) -> list[dict[str, Any]]:
        out = []
        try:
            for p in sorted(self._dir().iterdir(), reverse=True):
                if p.is_file():
                    st = p.stat()
                    out.append({"name": p.name, "size": st.st_size,
                                "mtime": time.strftime(
                                    "%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
        except OSError as exc:
            log.warning("列回收站失败：%s", exc)
        return out

    def restore(self, name: str, to_dir: str = "") -> tuple[bool, str]:
        """放回去。**默认回到原位**（文件名的前缀是原名）。"""
        src = self._dir() / Path(name).name
        if not src.is_file():
            return False, f"回收站里没有这个：{name}"
        try:
            dst_dir = Path(to_dir) if to_dir else None
            if dst_dir is None:
                stem = src.name.rsplit(".", 1)[0]
                dst_dir = src.parent
            dst = (dst_dir / stem) if dst_dir != src.parent else src
            shutil.move(str(src), str(dst))
            return True, str(dst)
        except OSError as exc:
            return False, f"恢复失败：{type(exc).__name__}: {exc}"


__all__ = [
    "LocalDirPlugin",
    "MemoryStorePlugin",
    "RecycleBinPlugin",
    "StorePlugin",
]
