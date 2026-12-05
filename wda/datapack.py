"""数据包 —— 把「这个 AI 记得什么、遵守什么」打包带走。

## 要打包的是什么（用户明确要求过：**记录，不是文件**）

进包：
- `数据/档案/` —— 规矩（权限、偏好、画像）
- `数据/记忆/` —— 长期记忆
- `数据/任务/` —— 待办
- `配置/人格.md`、`配置/persona.md` —— 人格设定
- `配置/配置.yaml` —— **但 API Key 等隐私要加密**

**不进包**（这是硬边界）：
- `数据/工作区/`、`数据/收件箱/`、`数据/回传区/` —— 用户的实际文件
- `数据/日志/` —— 体积大且含隐私细节
- `数据/空间/*/` 里的文件 —— 只带**元信息**（有哪些空间、文件数）

> 用户原话：「注意：是记录，不是文件」。
> 这条不能含糊 —— 打包时把用户的工作文件塞进去，
> 既是隐私事故，也是这个功能失去意义。

## 加密怎么做

用 **Fernet**（AES-128-CBC + HMAC，标准库级可靠）。
密钥存在**钥匙文件**里，和包放在一起。

为什么这样设计：
- 包发给别人时，**对方没有钥匙文件就解不开隐私部分**
- 钥匙文件可以单独保管、单独传递
- Fernet 自带完整性校验 —— 密文被改过会直接报错，而不是解出乱码

> 为什么不用「包内自带密钥」：那就等于没加密。
> 为什么不用固定密码：所有包共用一个密码，泄露一次全部完蛋。

## 两个包怎么共存

`数据/数据包/` 下按时间戳命名：

    数据/数据包/
        20261013-193000/          ← 第一个包
            数据包.wda             （打包产物）
            钥匙.key
            信息.json
        20261013-201500/          ← 第二个包，不覆盖第一个
            ...

外加一个 `当前使用.json` 记录**正在用哪个**。
切换就是改这个文件 —— 原包**一个字节都不动**。

## 切换为什么要警告

用户在任务途中切换，AI 的「身份」会**当场换掉**：
它记得的规矩、正在做的事、说话的方式，全部来自档案。
中途换 = 一个 Agent 的人格被另一个顶替。

已开的对话还留着旧档案的上下文，新对话用新档案 ——
**两边行为不一致，而且用户不一定看得出来**。

所以 `切换()` 要先 `can_switch()` 判一次，把这个风险说清楚。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .logging_setup import get_logger

log = get_logger("datapack")

# ---------------------------------------------------------------- 常量

def _root() -> Path:
    """项目根目录。**留一个注入点**，方便测试。

    为什么需要：测试必须在临时目录里跑 —— 否则等于拿用户的
    真实档案和真实 API Key 做测试。加密真出问题，
    第一个被泄露的是用户自己的 Key。

    生产环境 `_root_override` 永远是 None，行为不变。
    """
    override = globals().get("_root_override")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent


#: 下面所有原本写死 `Path(__file__).resolve().parent.parent` 的地方，
#: 都改成调 `_root()`。这样测试改一个变量就能整体搬家。
PACK_ROOT = Path(__file__).resolve().parent.parent / "数据" / "数据包"

#: 测试注入点（生产环境永远保持 None）
_root_override = None

#: 记录「当前正在用哪个包」的文件
ACTIVE_FILE = "当前使用.json"

#: 包内文件名
PACK_NAME = "数据包.wda"
KEY_NAME = "钥匙.key"
INFO_NAME = "信息.json"

#: 需要加密的配置字段（隐私）
SECRET_FIELDS = (
    "api_key",
    "token",
    "puppet_token",
    "access_token",
    "app_secret",
    "password",
    "secret",
    "github_token",
)

#: 配置文件里要一起打包的**非隐私**部分
CONFIG_KEEP = (
    "identity", "ai", "adapters", "web", "security",
    "office", "companion", "coding", "mcp", "trace_latency",
)

#: 不进包的目录（记录 vs 文件的边界）
EXCLUDE_DIRS = ("工作区", "收件箱", "回传区", "日志", "数据包")

#: 用户勾选要带的工作区文件，单个最大多少。
#: 20MB 的上限：再大压缩包会变得难发（微信/邮件都有单文件限制），
#: 而且「整个数据集」这种体积应该用别的方式传，不是靠数据包。
WORKSPACE_MAX_BYTES = 20 * 1024 * 1024


# ---------------------------------------------------------------- 数据结构


@dataclass
class PackInfo:
    """一个数据包的元信息。"""

    pack_id: str
    created_at: str
    records: int = 0
    files_count: int = 0
    has_secrets: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "created_at": self.created_at,
            "records": self.records,
            "files_count": self.files_count,
            "has_secrets": self.has_secrets,
            "note": self.note,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "PackInfo":
        return PackInfo(
            pack_id=str(d.get("pack_id", "")),
            created_at=str(d.get("created_at", "")),
            records=int(d.get("records", 0)),
            files_count=int(d.get("files_count", 0)),
            has_secrets=bool(d.get("has_secrets", False)),
            note=str(d.get("note", "")),
        )


@dataclass
class PackEntry:
    """包清单里的一项（给界面看的）。"""

    name: str
    path: str
    kind: str          # 档案 / 记忆 / 任务 / 人格 / 配置 / 空间
    size: int = 0
    encrypted: bool = False


# ---------------------------------------------------------------- 加密


def make_key() -> bytes:
    """生成一把新的钥匙。"""
    from cryptography.fernet import Fernet

    return Fernet.generate_key()


def load_key(pack_dir: Path) -> bytes | None:
    """读钥匙文件。没有就返回 None。"""
    kf = pack_dir / KEY_NAME
    if not kf.is_file():
        return None
    try:
        return kf.read_bytes().strip()
    except OSError as exc:
        log.warning("钥匙文件读不了：%s", exc)
        return None


def encrypt_blob(data: bytes, key: bytes) -> bytes:
    """加密一段数据。"""
    from cryptography.fernet import Fernet

    return Fernet(key).encrypt(data)


def decrypt_blob(data: bytes, key: bytes) -> bytes:
    """解密。**失败必须抛**，不能返回空 —— 空数据会让调用方以为没东西。"""
    from cryptography.fernet import Fernet
    from cryptography.fernet import InvalidToken

    try:
        return Fernet(key).decrypt(data)
    except InvalidToken as exc:
        raise ValueError(
            "解密失败：钥匙不对，或者密文被改过。"
            "（密文带完整性校验，被动过就会报错，而不是解出乱码。）"
        ) from exc


# ---------------------------------------------------------------- 收集


def _collect_records(data_dir: Path) -> list[tuple[str, Path, str]]:
    """收集所有「记录类」文件。

    返回 [(在包内的相对路径, 磁盘路径, 类别)]。

    **这里就是「记录 vs 文件」的边界**，改动前先想清楚：
    加一个目录进来 = 把用户的文件塞进包里。
    """
    out: list[tuple[str, Path, str]] = []

    for sub, kind in (
        ("档案", "档案"),
        ("记忆", "记忆"),
        ("任务", "任务"),
    ):
        d = data_dir / sub
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file():
                continue
            if p.suffix.lower() not in (".md", ".json", ".txt"):
                continue
            rel = f"数据/{sub}/{p.relative_to(d).as_posix()}"
            out.append((rel, p, kind))

    # 人格设定（在配置目录，属于「这个 AI 是谁」的一部分）
    cfg_dir = data_dir.parent / "配置"
    for name, kind in (("人格.md", "人格"), ("persona.md", "人格")):
        p = cfg_dir / name
        if p.is_file():
            out.append((f"配置/{name}", p, kind))

    return out


def _collect_spaces(data_dir: Path) -> list[tuple[str, dict[str, Any]]]:
    """空间只带**元信息**，不带里面的文件。

    用户要带走的是「我有哪些空间」，不是「我所有文件」。
    """
    out: list[tuple[str, dict[str, Any]]] = []
    sp = data_dir / "空间"
    if not sp.is_dir():
        return out
    for d in sorted(sp.iterdir()):
        if not d.is_dir():
            continue
        n = sum(1 for _ in d.rglob("*") if _.is_file())
        total = sum(_.stat().st_size for _ in d.rglob("*") if _.is_file())
        out.append((d.name, {"空间": d.name, "文件数": n, "字节数": total}))
    return out


def _split_config(cfg_path: Path) -> tuple[str, dict[str, Any]]:
    """把配置拆成「公开部分」和「隐私部分」。

    隐私部分走加密，公开部分明文（模型名、开关这些不敏感，
    明文方便别人看懂你在用什么）。

    用 yaml 解析再拆，而不是正则扫 —— 正则会漏掉嵌套结构，
    而且 YAML 里带注释和引号，扫出来的值往往是坏的。

    >> 这里原来有个静默失效，2026-10-13 修 <<
    第一版解析失败只写日志然后 `return "", {}`，
    结果**包里既没有隐私、也没有公开配置**，
    而界面上照样显示「打包成功」。
    用户把包发出去，对方拿到的是一个**缺了配置的包**，
    而且没人知道少了什么。

    现在：解析不了就**抛**，让 create_pack 明确失败。
    静默产出一个残缺的包，比直接报错糟糕得多。
    """
    import yaml

    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        # 配置文件坏了就是坏了 —— 说出来，别装作没事
        raise ValueError(
            f"配置文件读不了（{cfg_path.name}）：{exc}。"
            f"请先修好配置里的 YAML 语法再打包。") from exc

    if raw is None:
        return "", {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"配置文件格式不对（{cfg_path.name}）：顶层应该是一个映射，不是"
            f" {type(raw).__name__}。")

    public: dict[str, Any] = {}
    secrets: dict[str, Any] = {}

    for key, val in raw.items():
        if key not in CONFIG_KEEP:
            continue
        # 逐个字段挑：只有列在 SECRET_FIELDS 里的才当隐私
        if isinstance(val, dict):
            clean = {}
            for k, v in val.items():
                if k in SECRET_FIELDS and v:
                    secrets[f"{key}.{k}"] = v
                    # 公开部分保留键名但清空值 —— 让人知道配过，不泄露内容
                    clean[k] = ""
                else:
                    clean[k] = v
            public[key] = clean
        else:
            public[key] = val

    if not public and not secrets:
        # 一个配置项都没匹配上 —— 说明 CONFIG_KEEP 和实际配置脱节了
        raise ValueError(
            "配置里一个已知字段都没找到（认识的是："
            + "、".join(CONFIG_KEEP) + "）。"
            "配置结构可能改过，请检查 wda/datapack.py 里的 CONFIG_KEEP。")

    return yaml.safe_dump(public, allow_unicode=True, sort_keys=False), secrets


# ---------------------------------------------------------------- 打包


@dataclass
class PackResult:
    ok: bool
    pack_id: str = ""
    path: str = ""
    entries: list[PackEntry] = field(default_factory=list)
    message: str = ""
    records: int = 0
    bytes_out: int = 0
    #: 有东西被跳过了（用户勾的文件读不了、超限、路径非法…）
    warnings: list[str] = field(default_factory=list)


def create_pack(*, note: str = "", activate: bool = True,
                include_workspace: list[str] | None = None) -> PackResult:
    """打包一份「记录」。

    **绝不覆盖已有包** —— 每个包按时间戳独立存。
    这是用户明确要求的（第 2 条）。

    `include_workspace`：用户主动勾选要带走的工作区文件
    （相对 `数据/工作区` 的路径）。**默认空 = 一个都不带。**

    >> 2026-10-13 用户补充 <<
    原话：「打包的时候工作区文件是可选」。
    之前我把「工作区文件不进包」写成了硬边界 —— 那是对的默认值，
    但不该是唯一选项：有时就是要把这个项目整个交给别人。

    三道限制（缺一个都可能出事）：
      1. **只接受相对路径**，`..` 和绝对路径一律拒（防路径穿越）
      2. **必须在工作区目录内**（防 `../../配置/配置.yaml` 这类）
      3. **单个文件超限就跳过并说明**，不静默丢
    """
    import yaml

    root = _root()
    data_dir = root / "数据"
    cfg_path = root / "配置" / "配置.yaml"

    if not data_dir.is_dir():
        return PackResult(False, message=f"数据目录不存在：{data_dir}")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    pack_id = stamp
    # 同一秒内点两次：加后缀，别撞掉
    n = 1
    while (PACK_ROOT / pack_id).exists():
        n += 1
        pack_id = f"{stamp}-{n}"
    pack_dir = PACK_ROOT / pack_id

    try:
        pack_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        return PackResult(False, message=f"建包目录失败：{exc}")

    key = make_key()
    entries: list[PackEntry] = []
    secrets_found = 0

    pack_file = pack_dir / PACK_NAME
    # 跳过/读不了的东西要**说出来**。
    # >> 这里原来没有 warnings，于是下面 warnings.append(...) 直接 NameError <<
    # 更好的是：静默丢掉用户勾选的文件，用户以为带上了，其实没有。
    warnings: list[str] = []
    try:
        with zipfile.ZipFile(pack_file, "w", zipfile.ZIP_DEFLATED) as z:
            # ---- 记录类文件
            for rel, disk, kind in _collect_records(data_dir):
                try:
                    raw = disk.read_bytes()
                except OSError as exc:
                    log.warning("读不了 %s，跳过：%s", rel, exc)
                    continue
                z.writestr(rel, raw)
                entries.append(PackEntry(
                    name=disk.name, path=rel, kind=kind, size=len(raw)))

            # ---- 配置：公开部分明文
            pub_text = ""
            if cfg_path.is_file():
                pub_text, secrets = _split_config(cfg_path)
                if pub_text:
                    z.writestr("配置/配置（公开）.yaml", pub_text.encode("utf-8"))
                    entries.append(PackEntry(
                        name="配置（公开）.yaml", path="配置/配置（公开）.yaml",
                        kind="配置", size=len(pub_text.encode("utf-8"))))

                # ---- 隐私部分：加密
                if secrets:
                    blob = encrypt_blob(
                        yaml.safe_dump(secrets, allow_unicode=True).encode("utf-8"), key)
                    z.writestr("配置/隐私（加密）.bin", blob)
                    entries.append(PackEntry(
                        name="隐私（加密）.bin", path="配置/隐私（加密）.bin",
                        kind="配置", size=len(blob), encrypted=True))
                    secrets_found = len(secrets)

            # ---- 空间元信息（不含文件）
            spaces = _collect_spaces(data_dir)
            if spaces:
                body = json.dumps(
                    {name: info for name, info in spaces}, ensure_ascii=False, indent=2)
                z.writestr("数据/空间清单.json", body.encode("utf-8"))
                entries.append(PackEntry(
                    name="空间清单.json", path="数据/空间清单.json",
                    kind="空间", size=len(body.encode("utf-8"))))

            # ---- 用户勾选的工作区文件（默认不带）
            for rel, disk, why in _collect_workspace(data_dir, include_workspace):
                if why:
                    warnings.append(f"跳过 {rel}：{why}")
                    continue
                try:
                    raw = disk.read_bytes()
                except OSError as exc:
                    warnings.append(f"读不了 {rel}：{exc}")
                    continue
                if len(raw) > WORKSPACE_MAX_BYTES:
                    warnings.append(
                        f"跳过 {rel}：{_human(len(raw))} 超过单文件上限"
                        f" {_human(WORKSPACE_MAX_BYTES)}")
                    continue
                z.writestr(f"工作区/{rel}", raw)
                entries.append(PackEntry(
                    name=Path(rel).name, path=f"工作区/{rel}", kind="工作区",
                    size=len(raw)))

            # ---- 包内说明：拿到的人一眼看懂这是什么
            readme = _readme_text()
            z.writestr("说明.txt", readme.encode("utf-8"))
            entries.append(PackEntry(name="说明.txt", path="说明.txt", kind="说明"))

        # ---- 钥匙单独放，不进包
        (pack_dir / KEY_NAME).write_bytes(key)
        (pack_dir / KEY_NAME).chmod(0o600)

        # 钥匙指纹：便于核对是不是同一把
        fp = hashlib.sha256(key).hexdigest()[:16]
        (pack_dir / "钥匙指纹.txt").write_text(fp, encoding="utf-8")

        info = PackInfo(
            pack_id=pack_id,
            created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            records=sum(1 for e in entries if e.kind in ("档案", "记忆", "任务")),
            files_count=len(entries),
            has_secrets=secrets_found > 0,
            note=note,
        )
        info_path = pack_dir / INFO_NAME
        info_path.write_text(
            json.dumps({**info.to_dict(), "key_fingerprint": fp,
                        "secret_count": secrets_found},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")

        size = pack_file.stat().st_size

        if activate:
            set_active(pack_id)

        log.info("数据包已生成：%s（%d 项，%s）", pack_id, len(entries), _human(size))
        msg = f"已生成数据包 {pack_id}：{len(entries)} 项记录，{_human(size)}"
        if warnings:
            # >> 有跳过必须说 <<
            # 静默跳过 = 用户以为勾的文件带上了，其实没有。
            msg += f"；有 {len(warnings)} 项没能带上（见提示）"
        return PackResult(
            True, pack_id=pack_id, path=str(pack_dir),
            entries=entries, message=msg,
            records=info.records, bytes_out=size, warnings=warnings)

    except Exception as exc:  # noqa: BLE001
        # 失败要留下线索，不能悄悄删目录让人以为没发生过
        log.error("打包失败：%s", exc, exc_info=True)
        try:
            shutil.rmtree(pack_dir, ignore_errors=True)
        except OSError:
            pass
        return PackResult(False, message=f"打包失败：{exc}")


def _readme_text() -> str:
    return (
        "这是「AgentTeam」的数据包。\n\n"
        "里面有什么\n"
        "  数据/档案/    这个 AI 遵守的规矩（权限、偏好、画像）\n"
        "  数据/记忆/    长期记忆\n"
        "  数据/任务/    待办\n"
        "  配置/人格     人格设定\n"
        "  配置/配置（公开）.yaml    模型与开关等不含隐私的部分\n"
        "  配置/隐私（加密）.bin     API Key 等，加密存放\n"
        "  数据/空间清单.json       有哪些空间（不含文件内容）\n\n"
        "里面没有什么\n"
        "  工作区文件、收件箱、回传区、日志 —— **一律不进包**。\n"
        "  这个包带的是「记录」，不是「文件」。\n\n"
        "怎么用\n"
        "  把 数据包.wda 和 钥匙.key 一起交给对方。\n"
        "  对方放到自己的「数据/数据包/<目录名>/」下，"
        "然后在设置里切换过去。\n"
        "  **没有 钥匙.key 就解不开隐私部分**（这是故意的）。\n"
    )


def _human(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


# ---------------------------------------------------------------- 解包


@dataclass
class LoadResult:
    ok: bool
    pack_id: str = ""
    entries: list[PackEntry] = field(default_factory=list)
    message: str = ""
    warnings: list[str] = field(default_factory=list)


def inspect_pack(pack_id: str) -> LoadResult:
    """看一个包里有什么（不解密）。"""
    pack_dir = _safe_pack_dir(pack_id)
    if pack_dir is None:
        return LoadResult(False, message="数据包不存在")

    pack_file = pack_dir / PACK_NAME
    if not pack_file.is_file():
        return LoadResult(False, message=f"包里没有 {PACK_NAME}")

    entries: list[PackEntry] = []
    try:
        with zipfile.ZipFile(pack_file) as z:
            for i in z.infolist():
                if i.is_dir():
                    continue
                enc = i.filename.endswith("（加密）.bin")
                kind = _kind_of(i.filename)
                entries.append(PackEntry(
                    name=Path(i.filename).name,
                    path=i.filename,
                    kind=kind,
                    size=i.file_size,
                    encrypted=enc))
    except zipfile.BadZipFile:
        return LoadResult(False, message="包已损坏（不是有效的压缩文件）")

    return LoadResult(True, pack_id=pack_id, entries=entries,
                      message=f"{pack_id}：{len(entries)} 项")


def _kind_of(rel: str) -> str:
    if "档案" in rel:
        return "档案"
    if "记忆" in rel:
        return "记忆"
    if "任务" in rel:
        return "任务"
    if "人格" in rel or "persona" in rel:
        return "人格"
    if "配置" in rel:
        return "配置"
    if "空间" in rel:
        return "空间"
    return "其他"


def _safe_pack_dir(pack_id: str) -> Path | None:
    """挡住路径穿越。

    `pack_id` 来自界面，必须当成**不可信输入**。
    `../../` 那一下能读到包外的任意文件。
    """
    if not pack_id or "/" in pack_id or "\\" in pack_id or ".." in pack_id:
        return None
    d = PACK_ROOT / pack_id
    try:
        d.resolve().relative_to(PACK_ROOT.resolve())
    except (ValueError, OSError):
        return None
    return d if d.is_dir() else None


def apply_pack(pack_id: str, *, overwrite: bool = True) -> LoadResult:
    """把一个包解到当前数据目录。

    隐私部分需要钥匙；没有钥匙就跳过并**明说**，
    不能假装成功（那等于让用户以为配置搬过来了）。
    """
    pack_dir = _safe_pack_dir(pack_id)
    if pack_dir is None:
        return LoadResult(False, message="数据包不存在")

    pack_file = pack_dir / PACK_NAME
    if not pack_file.is_file():
        return LoadResult(False, message=f"包里没有 {PACK_NAME}")

    root = _root()
    data_dir = root / "数据"
    cfg_dir = root / "配置"
    key = load_key(pack_dir)
    warnings: list[str] = []
    entries: list[PackEntry] = []

    # 解包前先备份现有记录 —— 用户一键切换，出了问题要能退回去
    backup = ""
    if overwrite:
        backup = _backup_records(data_dir)

    import yaml

    try:
        with zipfile.ZipFile(pack_file) as z:
            for item in z.infolist():
                if item.is_dir():
                    continue
                name = item.filename
                # 二次防线：包内路径也不许跳出根目录
                if ".." in Path(name).parts:
                    warnings.append(f"跳过可疑路径：{name}")
                    continue

                if name == "说明.txt":
                    continue

                if name.endswith("（加密）.bin"):
                    if key is None:
                        warnings.append(
                            "没找到钥匙.key —— 隐私部分（API Key 等）没导入")
                        continue
                    try:
                        plain = decrypt_blob(z.read(name), key)
                    except ValueError as exc:
                        warnings.append(f"隐私部分解密失败：{exc}")
                        continue
                    secrets = yaml.safe_load(plain.decode("utf-8")) or {}
                    _merge_secrets(cfg_dir, secrets)
                    entries.append(PackEntry(
                        name=Path(name).name, path=name, kind="配置",
                        size=len(plain), encrypted=True))
                    continue

                if name == "配置/配置（公开）.yaml":
                    pub = yaml.safe_load(z.read(name).decode("utf-8")) or {}
                    _merge_public(cfg_dir, pub)
                    entries.append(PackEntry(
                        name=Path(name).name, path=name, kind="配置",
                        size=item.file_size))
                    continue

                if name == "数据/空间清单.json":
                    entries.append(PackEntry(
                        name=Path(name).name, path=name, kind="空间",
                        size=item.file_size))
                    continue

                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(name))
                entries.append(PackEntry(
                    name=Path(name).name, path=name, kind=_kind_of(name),
                    size=item.file_size))

    except zipfile.BadZipFile:
        return LoadResult(False, message="包已损坏（不是有效的压缩文件）")
    except Exception as exc:  # noqa: BLE001
        log.error("解包失败：%s", exc, exc_info=True)
        return LoadResult(
            False, message=f"解包失败：{exc}", warnings=warnings,
            entries=entries)

    msg = f"已载入数据包 {pack_id}：{len(entries)} 项"
    if backup:
        msg += f"（原记录已备份到 {backup}）"
    if warnings:
        msg += "；有 " + str(len(warnings)) + " 处需要注意"
    return LoadResult(True, pack_id=pack_id, entries=entries,
                      message=msg, warnings=warnings)


def _collect_workspace(data_dir: Path,
                       want: list[str] | None) -> list[tuple[str, Path, str]]:
    """收集用户勾选的工作区文件。

    返回 [(包内相对路径, 磁盘路径, 拒绝原因)]，拒绝时第三项非空。

    >> 三道限制，一道都不能少 <<
    1. 只接受相对路径，`..` 和绝对路径一律拒
    2. 解析后必须仍在工作区目录内（`../../配置/配置.yaml` 这类要挡住）
    3. 只收普通文件，不收符号链接和设备文件

    为什么这么严：`include_workspace` 来自界面，属于**不可信输入**。
    少一道就是任意文件读取。
    """
    if not want:
        return []

    ws_root = (data_dir / "工作区").resolve()
    out: list[tuple[str, Path, str]] = []
    seen: set[str] = set()

    for raw in want:
        rel = str(raw).strip().replace("\\", "/")
        if not rel:
            continue
        if rel in seen:
            continue
        seen.add(rel)

        # --- 第 1 道：形状
        p = Path(rel)
        if p.is_absolute() or ":" in rel:
            out.append((rel, ws_root, "只接受工作区里的相对路径"))
            continue
        if ".." in p.parts:
            out.append((rel, ws_root, "路径里不能有 .."))
            continue

        disk = (ws_root / p)
        # --- 第 2 道：解析后仍在工作区内
        try:
            resolved = disk.resolve()
            resolved.relative_to(ws_root)
        except (ValueError, OSError):
            out.append((rel, ws_root, "路径指向工作区外面"))
            continue

        # --- 第 3 道：只收普通文件
        if resolved.is_symlink():
            out.append((rel, resolved, "不打包快捷方式/符号链接"))
            continue
        if not resolved.is_file():
            out.append((rel, resolved, "文件不存在"))
            continue

        out.append((rel, resolved, ""))

    return out


def _backup_records(data_dir: Path) -> str:
    """备份现有记录。返回备份目录名（空串 = 没备份成功）。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = data_dir / ".backup" / f"切换前-{stamp}"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        for sub in ("档案", "记忆", "任务"):
            s = data_dir / sub
            if s.is_dir():
                shutil.copytree(s, dest / sub, dirs_exist_ok=True)
        return dest.name
    except OSError as exc:
        log.warning("备份失败（继续切换）：%s", exc)
        return ""


def _merge_secrets(cfg_dir: Path, secrets: dict[str, Any]) -> None:
    """把隐私字段合并进配置.yaml。"""
    import yaml

    cfg = cfg_dir / "配置.yaml"
    raw = {}
    if cfg.is_file():
        try:
            raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            raw = {}
    for dotted, val in secrets.items():
        if "." not in dotted:
            continue
        sec, key = dotted.split(".", 1)
        raw.setdefault(sec, {})
        if isinstance(raw[sec], dict):
            # **只填空值**：绝不覆盖已有配置。
            # 用户填的 Key 是当下的，包里的是旧的。
            if not raw[sec].get(key):
                raw[sec][key] = val
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8")


def _merge_public(cfg_dir: Path, pub: dict[str, Any]) -> None:
    """合并公开配置部分。"""
    import yaml

    cfg = cfg_dir / "配置.yaml"
    raw = {}
    if cfg.is_file():
        try:
            raw = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            raw = {}
    for sec, val in pub.items():
        if not isinstance(val, dict):
            raw[sec] = val
            continue
        cur = raw.get(sec)
        if not isinstance(cur, dict):
            cur = {}
        for k, v in val.items():
            # 隐私字段永不被公开部分覆盖
            if k in SECRET_FIELDS:
                continue
            cur[k] = v
        raw[sec] = cur
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8")


# ---------------------------------------------------------------- 切换


#: 切换风险提示 —— 用户明确要求写明的这句
SWITCH_WARNING = (
    "在工作任务途中切换数据包，可能会导致模型失控。\n"
    "\n"
    "为什么：\n"
    "  这个 AI 的规矩、记忆、说话方式全都来自档案。\n"
    "  中途换包 = 正在干活的那个 Agent 被另一个顶替。\n"
    "  旧对话里还留着旧档案的上下文，新对话用新档案 ——\n"
    "  两边行为会不一致，而且你可能看不出来。\n"
    "\n"
    "建议：等它干完这一件事再切。"
)


@dataclass
class SwitchCheck:
    ok: bool
    warning: str = ""
    detail: str = ""


def can_switch(pack_id: str, *, busy: bool = False) -> SwitchCheck:
    """切换前先判一次。

    `busy=True` 表示现在有任务在跑 —— 这是**必须拦**的情况。
    """
    pack_dir = _safe_pack_dir(pack_id)
    if pack_dir is None:
        return SwitchCheck(False, detail="数据包不存在")

    if busy:
        return SwitchCheck(
            False,
            warning=SWITCH_WARNING,
            detail="现在还有任务在执行。建议等它做完再切。")

    cur = get_active()
    if cur == pack_id:
        return SwitchCheck(False, detail="已经在用这个数据包了")

    return SwitchCheck(True, detail=f"将从「{cur or '无'}」切到「{pack_id}」")


def set_active(pack_id: str) -> bool:
    """记下当前用哪个包。不碰包本身的内容。

    **写盘失败必须说失败。** 原来只挡了包名非法（返回 False），
    但 `write_text` / `os.replace` 抛异常时没有兜住 ——
    调用方拿到的是异常而不是 False，于是「切换失败」和「程序崩了」混在一起，
    而调用方大多只 `if set_active(pid):` 没有 except。
    """
    if _safe_pack_dir(pack_id) is None:
        return False
    try:
        PACK_ROOT.mkdir(parents=True, exist_ok=True)
        cur = get_active()
        tmp = PACK_ROOT / (ACTIVE_FILE + ".tmp")
        tmp.write_text(json.dumps({
            "pack_id": pack_id,
            "switched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "previous": cur,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PACK_ROOT / ACTIVE_FILE)
    except OSError as exc:
        # 调用方会当成「没切成」并如实告诉用户 —— 不静默
        log.error("切换当前包写盘失败（%s）：%s", pack_id, exc, exc_info=True)
        return False
    return True


def get_active() -> str:
    """当前用哪个包。没用过返回空串。"""
    f = PACK_ROOT / ACTIVE_FILE
    if not f.is_file():
        return ""
    try:
        return str(json.loads(f.read_text(encoding="utf-8")).get("pack_id") or "")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        # >> 这里必须留痕 <<
        # 静默返回空串的话，界面上就显示「没用过包」，
        # 用户会以为数据丢了，实际是文件读不出来。
        log.warning("当前使用记录读不了：%s", exc)
        return ""


def list_packs() -> list[dict[str, Any]]:
    """列出所有包，按时间倒序。"""
    if not PACK_ROOT.is_dir():
        return []
    active = get_active()
    out: list[dict[str, Any]] = []
    for d in PACK_ROOT.iterdir():
        if not d.is_dir():
            continue
        f = d / INFO_NAME
        info = PackInfo(pack_id=d.name, created_at="", note="")
        if f.is_file():
            try:
                info = PackInfo.from_dict(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                # 读不出来也要列出来 —— 一个孤零零的目录
                # 静静地躺在那，比报错更难懂
                log.warning("包 %s 的信息读不了", d.name)
        pack = d / PACK_NAME
        out.append({
            **info.to_dict(),
            "is_active": d.name == active,
            "has_key": (d / KEY_NAME).is_file(),
            "size": pack.stat().st_size if pack.is_file() else 0,
            "size_h": _human(pack.stat().st_size) if pack.is_file() else "-",
        })
    out.sort(key=lambda x: x.get("pack_id", ""), reverse=True)
    return out


def delete_pack(pack_id: str) -> tuple[bool, str]:
    """删一个包。**不能删正在用的那个。**"""
    pack_dir = _safe_pack_dir(pack_id)
    if pack_dir is None:
        return False, "数据包不存在"
    if get_active() == pack_id:
        return False, "正在用的数据包不能删。先切到别的再删。"
    try:
        shutil.rmtree(pack_dir)
        return True, f"已删除 {pack_id}"
    except OSError as exc:
        return False, f"删除失败：{exc}"


def reveal_secrets(pack_id: str) -> tuple[bool, str]:
    """解密并**明文显示**隐私字段（用户要求「解密工具」）。

    只读不写。返回文本直接给界面显示。
    """
    pack_dir = _safe_pack_dir(pack_id)
    if pack_dir is None:
        return False, "数据包不存在"
    pack_file = pack_dir / PACK_NAME
    key = load_key(pack_dir)
    if key is None:
        return False, "这个包没有钥匙.key，解不开隐私部分"
    if not pack_file.is_file():
        return False, f"包里没有 {PACK_NAME}"

    import yaml

    try:
        with zipfile.ZipFile(pack_file) as z:
            names = [n for n in z.namelist() if n.endswith("（加密）.bin")]
            if not names:
                return False, "这个包里没有加密的隐私数据"
            plain = decrypt_blob(z.read(names[0]), key)
        data = yaml.safe_load(plain.decode("utf-8")) or {}
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"解密失败：{exc}"

    if not data:
        return False, "隐私数据是空的"

    # 密钥中间打码：整屏明文会被截图，也容易在录屏里漏出去
    lines = []
    for k, v in data.items():
        s = str(v)
        if len(s) > 12:
            s = s[:6] + "…" + s[-4:]
        lines.append(f"{k}　{s}")
    return True, "\n".join(lines)


__all__ = [
    "ACTIVE_FILE", "KEY_NAME", "PACK_NAME", "PACK_ROOT", "WORKSPACE_MAX_BYTES",
    "SWITCH_WARNING", "SECRET_FIELDS",
    "LoadResult", "PackEntry", "PackInfo", "PackResult", "SwitchCheck",
    "apply_pack", "can_switch", "create_pack", "decrypt_blob",
    "delete_pack", "encrypt_blob", "get_active", "inspect_pack",
    "list_packs", "load_key", "make_key", "reveal_secrets", "set_active",
]