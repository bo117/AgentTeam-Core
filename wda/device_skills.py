"""设备资料发现、Skill 草稿与数字员工绑定。

这里故意不再创建第二个 Skill 仓库：
- 设备资料候选由本模块整理；
- 确认保存时写入现有「技能」目录；
- SkillStore.reload() 负责热加载；
- 数字员工绑定单独存储，最多 6 个，不把全局已安装 Skill 和员工配置混为一谈。

在线资料与真实设备连接是三件不同的事。候选资料可以来自官方资料索引，
但没有发现 SDK / MCP / 真实连接时，绝不能声称已经控制设备。
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows 使用 msvcrt
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX 使用 fcntl
    msvcrt = None
from urllib.parse import quote_plus

from . import jsoncache

from .config import DATA_DIR
from .logging_setup import get_logger
from .skills import get_skills

log = get_logger("device_skills")

MAX_EMPLOYEE_SKILLS = 6
MAX_EMPLOYEE_MCP_TOOLS = 80
MAX_EMPLOYEE_PLUGINS = 24
MAX_EMPLOYEE_PROMPT = 6000
MAX_EMPLOYEE_TAGS = 16
MAX_EMPLOYEE_WORKFLOW = 12
MAX_EMPLOYEE_QUALITY_CHECKS = 12
EMPLOYEE_FILE = DATA_DIR / "数字员工.json"
EMPLOYEE_SCHEMA_VERSION = 5
DEFAULT_TOOL_POLICIES = frozenset({"coding", "desktop", "office", "skills", "command"})
_CUSTOM_EMPLOYEE_ID = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff-]{1,64}$")
_MCP_TOOL_ID = re.compile(r"^mcp__[^\s]+__[^\s]+$")
_employee_process_lock = threading.RLock()

# 这些来源是产品里可以直接展示给用户的官方入口或开源生态入口。
# 资料冲突不在这里抹平，而是用 conflicts 原样保留。
DEVICE_CATALOG: dict[str, dict[str, Any]] = {
    "UR10e协作臂": {
        "vendor": "Universal Robots / 优傲",
        "model": "UR10e",
        "category": "六轴协作机器人",
        "aliases": ["UR10e", "UR 10e", "优傲UR10e", "Universal Robots UR10e", "UR10 e"],
        "description": "适合协作装配、搬运、力控和人机同场的六轴协作臂。",
        "parameters": [
            {"key": "负载", "value": 10, "unit": "kg", "display": "10 kg", "confidence": "official"},
            {"key": "臂展", "value": 1300, "unit": "mm", "display": "1300 mm", "confidence": "official"},
            {"key": "自由度", "value": 6, "unit": "DOF", "display": "6 DOF", "confidence": "official"},
            {"key": "重复定位", "value": 0.05, "unit": "mm", "display": "±0.05 mm", "confidence": "official"},
        ],
        "conflicts": [
            {
                "parameter": "TCP速度",
                "values": ["约 4 m/s（新版资料）", "约 1 m/s（旧版手册）"],
                "resolution": "按具体软件版本和控制器手册确认，节拍计算取较保守值。",
            }
        ],
        "sources": [
            {
                "kind": "官方规格",
                "title": "Universal Robots UR10e 官方技术规格",
                "url": "https://www.universal-robots.com/manuals/zh-CN/HTML/SW10_13/Content/prod-usr-man/complianceUR10e/H_g5_sections/appendix_g5/tech_spec_sheet.htm",
                "authority": "official",
            },
            {
                "kind": "官方生态",
                "title": "Universal Robots 官方开发者与软件资料",
                "url": "https://www.universal-robots.com/",
                "authority": "official",
            },
        ],
        "ecosystem": [
            {"kind": "SDK/API", "name": "PolyScope / URScript / RTDE", "url": "https://www.universal-robots.com/"},
            {"kind": "ROS", "name": "Universal Robots ROS driver", "url": "https://github.com/UniversalRobots/Universal_Robots_ROS2_Driver"},
            {"kind": "MCP", "name": "待现场确认 MCP Server；优先复用 ROS/RTDE", "url": "", "available": False},
        ],
        "skill_id": "UR10e协作臂",
    },
    "FrankaPanda": {
        "vendor": "Franka Robotics",
        "model": "Panda",
        "category": "七轴协作机器人",
        "aliases": ["Franka Panda", "Panda机械臂", "Franka", "Franka Emika Panda", "Panda"],
        "description": "带关节力矩感知的七轴协作机械臂，适合研究、柔顺装配和二次开发。",
        "parameters": [
            {"key": "负载", "value": 3, "unit": "kg", "display": "约 3 kg", "confidence": "official_or_archived"},
            {"key": "臂展", "value": 855, "unit": "mm", "display": "855 mm", "confidence": "official_or_archived"},
            {"key": "自由度", "value": 7, "unit": "DOF", "display": "7 DOF", "confidence": "official"},
            {"key": "力矩感知", "value": "关节级", "unit": "", "display": "关节力矩感知", "confidence": "official"},
        ],
        "conflicts": [
            {
                "parameter": "产品版本",
                "values": ["Panda 历史型号资料", "Franka Research 3 当前产品资料"],
                "resolution": "必须先确认现场铭牌和控制器版本，再采用对应参数；不要把历史 Panda 与当前 FR3 混用。",
            }
        ],
        "sources": [
            {"kind": "官方入口", "title": "Franka Robotics 官方入口", "url": "https://franka.de/", "authority": "official"},
            {"kind": "开源项目", "title": "Franka ROS 生态", "url": "https://github.com/frankaemika/franka_ros", "authority": "open_source"},
        ],
        "ecosystem": [
            {"kind": "SDK/API", "name": "libfranka", "url": "https://github.com/frankaemika/libfranka"},
            {"kind": "ROS", "name": "franka_ros / franka_ros2", "url": "https://github.com/frankaemika/franka_ros"},
            {"kind": "MCP", "name": "待现场确认；优先复用 libfranka/ROS", "url": "", "available": False},
        ],
        "skill_id": "FrankaPanda",
    },
    "Robotiq2F85": {
        "vendor": "Robotiq",
        "model": "2F-85",
        "category": "两指自适应夹爪",
        "aliases": ["Robotiq 2F-85", "2F-85", "Robotiq夹爪", "自适应夹爪"],
        "description": "用于协作臂末端抓取的两指自适应夹爪，需结合摩擦系数、加速度和安全系数判断实际抓取能力。",
        "parameters": [
            {"key": "行程", "value": 85, "unit": "mm", "display": "85 mm", "confidence": "official"},
            {"key": "抓取力", "value": "20–235", "unit": "N", "display": "20–235 N", "confidence": "official"},
            {"key": "质量", "value": 0.925, "unit": "kg", "display": "约 0.925 kg", "confidence": "official"},
        ],
        "conflicts": [
            {
                "parameter": "可抓负载",
                "values": ["受抓取力、摩擦系数和指尖形状共同决定", "不能直接等同于静态标称负载"],
                "resolution": "必须按摩擦系数、安全系数、机器人加速度和工件姿态计算；不以一个固定公斤数代替。",
            }
        ],
        "sources": [
            {"kind": "官方产品资料", "title": "Robotiq 2F 自适应夹爪资料", "url": "https://robotiq.com/de/produkte/adaptiven-greifer", "authority": "official"},
            {"kind": "官方手册", "title": "2F-85 / 2F-140 General PDF", "url": "https://assets.robotiq.com/website-assets/support_documents/document/2F-85_2F-140_General_PDF_20200211.pdf", "authority": "official"},
        ],
        "ecosystem": [
            {"kind": "SDK/API", "name": "Robotiq 通信协议 / 工具软件", "url": "https://robotiq.com/"},
            {"kind": "ROS", "name": "robotiq_85_gripper ROS packages", "url": "https://github.com/ros-industrial/robotiq"},
            {"kind": "MCP", "name": "待现场确认；优先复用官方协议或 ROS", "url": "", "available": False},
        ],
        "skill_id": "Robotiq2F85",
    },
    "IntelRealSenseD455": {
        "vendor": "Intel RealSense",
        "model": "D455",
        "category": "深度视觉相机",
        "aliases": ["RealSense D455", "Intel D455", "D455深度相机", "RealSense"],
        "description": "带 RGB、深度和 IMU 的深度视觉设备，适合三维感知、测距、定位和机器人视觉。",
        "parameters": [
            {"key": "典型深度范围", "value": "0.6–6", "unit": "m", "display": "约 0.6–6 m", "confidence": "official"},
            {"key": "深度输出", "value": "最高 1280×720 / 90", "unit": "fps", "display": "最高 1280×720，90 fps", "confidence": "official"},
            {"key": "RGB输出", "value": "1280×800", "unit": "px", "display": "1280×800", "confidence": "official"},
            {"key": "快门", "value": "全局快门", "unit": "", "display": "全局快门", "confidence": "official"},
        ],
        "conflicts": [],
        "sources": [
            {"kind": "官方数据表", "title": "Intel RealSense D400 Series Datasheet", "url": "https://www.realsenseai.com/wp-content/uploads/2022/11/Intel-RealSense-D400-Series-Datasheet-November-2022.pdf", "authority": "official"},
            {"kind": "官方资料", "title": "Intel RealSense D455 官方支持资料", "url": "https://www.realsenseai.com?p=26001/", "authority": "official"},
        ],
        "ecosystem": [
            {"kind": "SDK/API", "name": "librealsense 2.0", "url": "https://github.com/IntelRealSense/librealsense"},
            {"kind": "ROS", "name": "realsense-ros", "url": "https://github.com/IntelRealSense/realsense-ros"},
            {"kind": "MCP", "name": "待现场确认；优先复用 librealsense/ROS", "url": "", "available": False},
        ],
        "skill_id": "IntelRealSenseD455",
    },
    "BaslerAce2": {
        "vendor": "Basler",
        "model": "ace 2",
        "category": "工业相机",
        "aliases": ["Basler ace 2", "Basler Ace2", "Basler工业相机", "ace2相机"],
        "description": "Basler ace 2 工业相机系列；具体分辨率、快门、接口和帧率必须以完整型号为准。",
        "parameters": [
            {"key": "系列覆盖", "value": "多种型号", "unit": "", "display": "工业相机系列，不是单一规格", "confidence": "official"},
            {"key": "最高分辨率", "value": "约 25", "unit": "MP", "display": "部分型号最高约 25 MP", "confidence": "official"},
            {"key": "接口", "value": "按型号", "unit": "", "display": "GigE / USB 等按具体型号确认", "confidence": "official"},
        ],
        "conflicts": [
            {
                "parameter": "分辨率、帧率、快门、接口",
                "values": ["ace 2 是产品系列，不同型号差异很大", "不能把系列宣传页当成单型号规格"],
                "resolution": "必须补充完整型号或读取相机铭牌；确认前只展示系列级能力，不做节拍承诺。",
            }
        ],
        "sources": [
            {"kind": "官方产品页", "title": "Basler ace 2 官方产品入口", "url": "https://www.baslerweb.com/en-us/cameras/ace/icx618-replacement/", "authority": "official"},
            {"kind": "官方文档", "title": "Basler ace 2 官方型号文档示例", "url": "https://zh.docs.baslerweb.com/a2a5320-34g5mbas.html", "authority": "official"},
        ],
        "ecosystem": [
            {"kind": "SDK/API", "name": "Basler pylon", "url": "https://www.baslerweb.com/en-us/software/pylon/"},
            {"kind": "ROS", "name": "Basler pylon ROS packages", "url": "https://github.com/basler/pylon-ros-camera"},
            {"kind": "MCP", "name": "待现场确认；优先复用 pylon/ROS", "url": "", "available": False},
        ],
        "skill_id": "BaslerAce2",
    },
    "ClearpathJackal": {
        "vendor": "Clearpath Robotics",
        "model": "Jackal",
        "category": "移动机器人底盘",
        "aliases": ["Clearpath Jackal", "Jackal移动机器人", "Jackal UGV", "Clearpath"],
        "description": "面向研究和户外场景的移动机器人底盘，适合导航、感知、ROS 2 和自主移动实验。",
        "parameters": [
            {"key": "最大负载", "value": 20, "unit": "kg", "display": "约 20 kg", "confidence": "official"},
            {"key": "最高速度", "value": 2.0, "unit": "m/s", "display": "约 2.0 m/s", "confidence": "official"},
            {"key": "车体尺寸", "value": "508×430×250", "unit": "mm", "display": "约 508×430×250 mm", "confidence": "official"},
            {"key": "防护等级", "value": "IP62", "unit": "", "display": "IP62", "confidence": "official"},
        ],
        "conflicts": [],
        "sources": [
            {"kind": "官方产品页", "title": "Clearpath Jackal features", "url": "https://www.clearpathrobotics.com/jackal/features", "authority": "official"},
            {"kind": "官方产品入口", "title": "Clearpath Jackal UGV", "url": "https://clearpathrobotics.com/jackal-small-unmanned-ground-vehicle/", "authority": "official"},
        ],
        "ecosystem": [
            {"kind": "SDK/API", "name": "Clearpath Jackal API", "url": "https://clearpathrobotics.com/"},
            {"kind": "ROS", "name": "ROS 2 Jazzy / Clearpath robotics packages", "url": "https://github.com/clearpathrobotics"},
            {"kind": "MCP", "name": "待现场确认；优先复用 ROS 2", "url": "", "available": False},
        ],
        "skill_id": "ClearpathJackal",
    },
}

#: 6 个板块 —— 主 Agent 派活时**唯一能点名的东西**。
#:
#: >> 为什么模型只能选板块、不能选员工 <<
#: 早先派活是让模型自己写要做什么，员工身份由服务端调用上下文带着
#: （见 ``plugins/subagent.py`` 里「不采信模型传来的 employee_id」那条守卫）：
#: 一旦让模型挑岗位，它就是挑权限，桌面岗能把自己换成代码岗。
#: 现在模型说的是「这块活归数据板块」，**板块 → 岗位 → 权限**这张表
#: 只在这里写一遍，用户改这张表就是改协作方式，模型改不了。
#:
#: 一个板块一个负责人（1:1）：出问题时「找对应的板块」才有唯一答案。
EMPLOYEE_DOMAINS: list[dict[str, Any]] = [
    {"id": "info", "name": "信息搜集与核验",
     "duty": "查资料、核对出处，各路结论冲突时原样说出来",
     "employee_id": "skill_specialist", "employee_name": "信息核验专员",
     "role": "信息搜集与核验", "tool_policy": "skills"},
    {"id": "data", "name": "数据与表格",
     "duty": "读数、算账、汇总，产出表格与图表",
     "employee_id": "spreadsheet_specialist", "employee_name": "表格专员",
     "role": "Excel 处理", "tool_policy": "office"},
    {"id": "doc", "name": "文档与演示",
     "duty": "成文、排版、按模板出文档与演示",
     "employee_id": "document_specialist", "employee_name": "文稿专员",
     "role": "PPT 处理", "tool_policy": "office"},
    {"id": "code", "name": "代码与自动化",
     "duty": "读懂仓库、修改代码并自己跑验证",
     "employee_id": "code_engineer", "employee_name": "代码工程师",
     "role": "代码能力", "tool_policy": "coding"},
    {"id": "desktop", "name": "系统操作与桌面",
     "duty": "操作窗口、截屏、键鼠和程序",
     "employee_id": "desktop_operator", "employee_name": "桌面操作员",
     "role": "系统控制", "tool_policy": "desktop"},
    {"id": "dispatch", "name": "对外沟通与调度",
     "duty": "把结论转成待办、发送与定时跟进",
     "employee_id": "quick_commands", "employee_name": "快捷调度",
     "role": "指令与跟进", "tool_policy": "command"},
]

DOMAIN_IDS: frozenset[str] = frozenset(d["id"] for d in EMPLOYEE_DOMAINS)

DEFAULT_EMPLOYEES: list[dict[str, Any]] = [
    {"id": d["employee_id"], "name": d["employee_name"], "role": d["role"],
     "duty": d["duty"], "domain": d["id"], "skill_ids": [], "mcp_tools": [],
     "plugin_ids": [], "system_prompt": "", "tags": [], "preset_id": "",
     "workflow": [], "quality_checks": [], "deliverables": "",
     "category": "内置岗位", "scenario": "通用", "tool_policy": d["tool_policy"]}
    for d in EMPLOYEE_DOMAINS
]


def domain_rows() -> list[dict[str, Any]]:
    """板块清单（含当前负责人）。界面和主 Agent 的提示词都读这一处。"""
    return copy.deepcopy(EMPLOYEE_DOMAINS)


def employee_of_domain(domain: str) -> dict[str, Any] | None:
    """板块 → 可派活的负责人。

    返回 ``None`` 有两种意思，调用方要说清楚：**板块名不存在**，
    或者**该板块的负责人被禁用/配置无效**（后者不能当成「没有这个板块」，
    否则用户禁用了员工，主 Agent 只会得到一个莫名其妙的「不支持的板块」）。
    权限以生效的员工配置为准（用户改过 tool_policy 就用改后的）。
    """
    did = str(domain or "").strip()
    row = next((item for item in EMPLOYEE_DOMAINS if item["id"] == did), None)
    if row is None:
        return None
    employee = employee_context(row["employee_id"])
    if employee is None:
        return None
    return {
        "domain": did,
        "domain_name": str(row["name"]),
        "duty": str(row["duty"]),
        "employee_id": str(row["employee_id"]),
        "employee_name": str(employee.get("name") or row["employee_name"]),
        "tool_policy": str(employee.get("tool_policy") or row["tool_policy"]),
    }


def domain_disabled(domain: str) -> bool:
    """板块名合法、但负责人不可用 —— 用来把这两种情况分开报出去。"""
    did = str(domain or "").strip()
    return bool(any(item["id"] == did for item in EMPLOYEE_DOMAINS)) and (
        employee_of_domain(did) is None)


def _today() -> str:
    return date.today().isoformat()


def _slug(text: str, fallback: str = "设备Skill") -> str:
    text = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "", str(text or ""))
    return (text[:48] or fallback)[:48]


def _read_json(path: Path, default: Any) -> Any:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value
    except (OSError, UnicodeError, json.JSONDecodeError):
        return copy.deepcopy(default)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{next(tempfile._get_candidate_names())}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _source_copy(source: dict[str, Any]) -> dict[str, Any]:
    item = dict(source)
    item.setdefault("retrieved_at", _today())
    item.setdefault("status", "indexed")
    return item


def _catalog_candidate(key: str, item: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(item)
    result["catalog_key"] = key
    result["source_mode"] = "官方资料索引"
    result["sources"] = [_source_copy(x) for x in result.get("sources", [])]
    result["query"] = ""
    result["identified"] = True
    result["device_status"] = ["knowledge_only", "offline"]
    result["search_plan"] = _search_plan(result["vendor"], result["model"])
    return result


def _search_plan(vendor: str, model: str) -> list[dict[str, str]]:
    base = f"{vendor} {model}"
    return [
        {"kind": "官方规格", "query": f"{base} official datasheet specifications"},
        {"kind": "官方 SDK", "query": f"{base} official SDK API communication"},
        {"kind": "ROS", "query": f"{base} ROS1 ROS2 package"},
        {"kind": "MCP", "query": f"{base} MCP server"},
    ]


def _existing_device_candidates() -> list[dict[str, Any]]:
    """从当前已安装的设备 Skill 读取资料，避免前端再维护一份清单。"""
    skills_dir = get_skills().skills_dir
    out: list[dict[str, Any]] = []
    try:
        folders = sorted(p for p in skills_dir.iterdir() if p.is_dir())
    except OSError:
        return out
    for folder in folders:
        param_file = folder / "参数.json"
        manifest = folder / "SKILL.md"
        if not param_file.exists() or not manifest.exists():
            continue
        data = _read_json(param_file, {})
        if not isinstance(data, dict) or not isinstance(data.get("设备"), dict):
            continue
        device = data["设备"]
        model = str(device.get("型号") or folder.name).strip()
        vendor = str(device.get("厂商") or "未知厂商").strip()
        out.append({
            "catalog_key": folder.name,
            "skill_id": folder.name,
            "vendor": vendor,
            "model": model,
            "category": str(device.get("类别") or "设备").strip(),
            "aliases": [folder.name, model, vendor],
            "description": "已安装设备 Skill 的结构化参数资料。",
            "parameters_json": data,
            "parameters": _flatten_parameters(data),
            "conflicts": _extract_conflicts(data),
            "sources": [_source_copy(x) for x in data.get("文献来源", []) if isinstance(x, dict) and x.get("url")],
            "ecosystem": [],
            "source_mode": "已安装 Skill 参数文件",
            "identified": True,
            "device_status": ["knowledge_only", "offline"],
            "search_plan": _search_plan(vendor, model),
            "query": "",
        })
    return out


def _flatten_parameters(value: Any, prefix: str = "") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(child, (dict, list)):
                out.extend(_flatten_parameters(child, name))
            else:
                out.append({"key": name, "value": child, "display": str(child), "unit": "", "confidence": "indexed"})
    elif isinstance(value, list):
        if value and all(not isinstance(x, (dict, list)) for x in value):
            out.append({"key": prefix, "value": value, "display": "、".join(map(str, value)), "unit": "", "confidence": "indexed"})
        else:
            for index, child in enumerate(value):
                out.extend(_flatten_parameters(child, f"{prefix}[{index}]"))
    return out[:80]


def _extract_conflicts(value: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for key, child in value.items():
        if isinstance(child, dict):
            text = json.dumps(child, ensure_ascii=False)
            if "冲突" in text or "不一致" in text or "多个版本" in text:
                out.append({"parameter": str(key), "values": [text[:600]], "resolution": "保留原资料，现场向厂商确认。"})
            out.extend(_extract_conflicts(child))
    return out[:20]


def _match_candidate(query: str) -> dict[str, Any] | None:
    normalized = str(query or "").strip().lower()
    if not normalized:
        return None
    for key, item in DEVICE_CATALOG.items():
        terms = [key, item.get("model", ""), item.get("vendor", "")] + list(item.get("aliases", []))
        if any(str(term).lower() in normalized for term in terms if str(term).strip()):
            return _catalog_candidate(key, item)
    for item in _existing_device_candidates():
        terms = [item.get("skill_id", ""), item.get("model", ""), item.get("vendor", "")] + list(item.get("aliases", []))
        if any(str(term).lower() in normalized for term in terms if str(term).strip()):
            return item
    return None


def discover(query: str) -> dict[str, Any]:
    """识别自然语言里的设备；未知设备返回可继续补资料的候选，而不是编造参数。"""
    text = str(query or "").strip()[:400]
    candidate = _match_candidate(text)
    if candidate is not None:
        candidate["query"] = text
        return candidate

    # 未知设备只提取可见名称，不制造规格。
    model = text
    for prefix in ("现场新增", "新增一台", "添加设备", "接入设备", "我有一台", "一台"):
        model = model.replace(prefix, "")
    model = re.sub(r"[，,。；;].*$", "", model).strip()[:48]
    category = "待识别设备"
    for word, title in (("机械臂", "机械臂"), ("机器人", "机器人"), ("夹爪", "夹爪"), ("相机", "视觉设备"), ("底盘", "移动机器人"), ("雷达", "传感器")):
        if word in text:
            category = title
            break
    vendor = "待识别厂商"
    for word in ("发那科", "FANUC", "优傲", "Universal Robots", "Franka", "Robotiq", "Basler", "Clearpath", "Intel"):
        if word.lower() in text.lower():
            vendor = word
            break
    return {
        "catalog_key": "",
        "skill_id": _slug(model, "现场设备"),
        "vendor": vendor,
        "model": model or "未提供型号",
        "category": category,
        "aliases": [model] if model else [],
        "description": "未命中本地官方资料索引；确认前不提供未经验证的硬参数。",
        "parameters": [],
        "parameters_json": {},
        "conflicts": [],
        "sources": [],
        "ecosystem": [],
        "source_mode": "待联网检索",
        "identified": bool(model),
        "device_status": ["knowledge_only", "offline"],
        "search_plan": _search_plan(vendor, model or text),
        "query": text,
        "needs_model_confirmation": True,
    }


def _display_params(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    params = candidate.get("parameters") or []
    out: list[dict[str, Any]] = []
    for item in params[:40]:
        if not isinstance(item, dict):
            continue
        x = dict(item)
        x.setdefault("display", str(x.get("value", "")))
        x.setdefault("source", "资料索引")
        out.append(x)
    return out


def _render_skill_md(candidate: dict[str, Any], note: str = "") -> str:
    skill_id = _slug(candidate.get("skill_id") or candidate.get("model"), "现场设备")
    title = f"{candidate.get('vendor', '未知厂商')} {candidate.get('model', skill_id)} 设备 Skill"
    triggers = [candidate.get("vendor", ""), candidate.get("model", ""), skill_id]
    triggers = [str(x).strip() for x in triggers if str(x).strip()]
    lines = [
        "---",
        f"name: {skill_id}",
        f"title: {title}",
        f"description: {candidate.get('description', '')}",
        "version: 1.0.0",
        "author: device-discovery",
        "triggers:",
    ]
    lines.extend(f"  - {x}" for x in dict.fromkeys(triggers))
    lines.extend(["always: false", "needs_code: false", "builtin: false", "device: true", "---", "", "## 什么时候用它", "", f"提到 {candidate.get('model', skill_id)}、相关厂商或设备类别时使用。", "", "## 设备身份", "", f"- 厂商：{candidate.get('vendor', '未确认')}", f"- 型号：{candidate.get('model', '未确认')}", f"- 类别：{candidate.get('category', '未确认')}", "", "## 能力边界", "", "- 本 Skill 提供设备规格、选型计算、接口资料和风险提示。", "- 未检测到真实连接时，不得声称已经控制设备。", "- 需要执行动作时，优先使用已发现的厂商 SDK、ROS 或 MCP。", "- 参数存在官方冲突时，必须列出全部来源并要求确认。", "- 完整结构化参数、来源和冲突保存在同目录 `参数.json`。", ""])
    if note.strip():
        lines.extend(["## 用户备注", "", note.strip()[:1000], ""])
    lines.extend(["## 当前资料摘要", ""])
    for item in _display_params(candidate)[:12]:
        lines.append(f"- {item.get('key', '参数')}：{item.get('display', item.get('value', '未提供'))}")
    if not _display_params(candidate):
        lines.append("- 尚未取得可验证的硬参数；请先补充完整型号或完成联网资料确认。")
    lines.extend(["", "## 资料与生态", ""])
    for source in candidate.get("sources", [])[:8]:
        lines.append(f"- {source.get('kind', '来源')}：{source.get('title', source.get('url', ''))}（{source.get('url', '')}）")
    for eco in candidate.get("ecosystem", [])[:8]:
        lines.append(f"- {eco.get('kind', '生态')}：{eco.get('name', '')}{('（' + eco.get('url') + '）') if eco.get('url') else ''}")
    if candidate.get("conflicts"):
        lines.extend(["", "## 参数冲突（不得自行覆盖）", ""])
        for conflict in candidate["conflicts"][:12]:
            values = "；".join(map(str, conflict.get("values", [])))
            lines.append(f"- {conflict.get('parameter', '参数')}：{values}。处理：{conflict.get('resolution', '现场确认')} ")
    return "\n".join(lines).strip() + "\n"


def _render_parameters(candidate: dict[str, Any], note: str = "") -> dict[str, Any]:
    data = copy.deepcopy(candidate.get("parameters_json") or {})
    data.setdefault("设备", {
        "厂商": candidate.get("vendor", ""),
        "型号": candidate.get("model", ""),
        "类别": candidate.get("category", ""),
    })
    data["设备"]["Skill备注"] = note.strip()[:1000]
    data["标准化参数"] = _display_params(candidate)
    data["参数冲突"] = copy.deepcopy(candidate.get("conflicts") or [])
    data["文献来源"] = [_source_copy(x) for x in candidate.get("sources", []) if isinstance(x, dict)]
    data["开源生态"] = copy.deepcopy(candidate.get("ecosystem") or [])
    data["设备状态"] = {
        "knowledge_only": True,
        "sdk_available": any(str(x.get("kind")) == "SDK/API" for x in data["开源生态"]),
        "mcp_available": any(str(x.get("kind")) == "MCP" and x.get("available") for x in data["开源生态"]),
        "connected": False,
        "simulated": False,
        "offline": True,
    }
    data["取值日期"] = _today()
    data["资料模式"] = candidate.get("source_mode", "设备资料索引")
    data["检索计划"] = copy.deepcopy(candidate.get("search_plan") or [])
    return data


def preview(query: str, note: str = "", candidate: dict[str, Any] | None = None) -> dict[str, Any]:
    """生成确认前预览。

    ``candidate`` 是前端从 discover 返回后带回来的快照；如果传入就直接
    预览这份快照，避免把完整 JSON 当作自然语言重新识别而降级成未知设备。
    没有快照时才按 query 重新发现。
    """
    candidate = copy.deepcopy(candidate) if isinstance(candidate, dict) else discover(query)
    return {
        "ok": True,
        "candidate": candidate,
        "skill": {
            "id": _slug(candidate.get("skill_id") or candidate.get("model"), "现场设备"),
            "title": f"{candidate.get('vendor', '未知厂商')} {candidate.get('model', '现场设备')} 设备 Skill",
            "skill_md": _render_skill_md(candidate, note),
            "parameters": _render_parameters(candidate, note),
        },
        "employee_options": employee_snapshot().get("items", []),
        "limit": MAX_EMPLOYEE_SKILLS,
    }


class EmployeeConfigError(ValueError):
    """数字员工配置不可安全读取时抛出，调用方不得用默认值覆盖原文件。"""


@contextmanager
def _employee_file_lock() -> Iterator[None]:
    """锁住员工配置的旁车文件，覆盖跨线程和跨进程的读改写。"""
    lock_path = EMPLOYEE_FILE.with_name(f".{EMPLOYEE_FILE.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as stream:
        if os.name == "nt" and msvcrt is not None:
            stream.seek(0)
            stream.write(b"0")
            stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        else:  # pragma: no cover - 仅针对没有文件锁实现的平台
            yield


def _default_state() -> dict[str, Any]:
    items = copy.deepcopy(DEFAULT_EMPLOYEES)
    for item in items:
        item.update({"enabled": True, "builtin": True, "mcp_tools": []})
    return {"version": EMPLOYEE_SCHEMA_VERSION, "max_skills": MAX_EMPLOYEE_SKILLS, "items": items}


def _employee_items_from_json(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if not isinstance(value, dict):
        raise EmployeeConfigError("数字员工配置顶层必须是对象或员工数组")
    if "items" in value:
        items = value["items"]
    elif "employees" in value:
        items = value["employees"]
    elif not value:
        return []
    elif all(isinstance(item, dict) for item in value.values()):
        items = [{"id": str(employee_id), **item} for employee_id, item in value.items()]
    else:
        raise EmployeeConfigError("数字员工配置缺少 items 字段")
    if not isinstance(items, list):
        raise EmployeeConfigError("数字员工配置的 items 必须是数组")
    return items


def _unique_strings(value: Any, *, field: str) -> tuple[list[str], str]:
    if not isinstance(value, list):
        return [], f"{field} 必须是数组"
    result: list[str] = []
    invalid = False
    for item in value:
        if not isinstance(item, str) or not item.strip():
            invalid = True
            continue
        text = item.strip().lstrip("@") if field == "skill_ids" else item.strip()
        if text and text not in result:
            result.append(text)
    return result, f"{field} 含有无效项目" if invalid else ""


def _employee_validation_errors(item: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    eid = str(item.get("id") or "").strip()
    if not eid or not _CUSTOM_EMPLOYEE_ID.fullmatch(eid):
        errors.append("员工 id 无效")
    for field in ("name", "role", "duty"):
        if not isinstance(item.get(field), str) or not item[field].strip():
            errors.append(f"{field} 不能为空")
    policy = str(item.get("tool_policy") or "").strip().lower()
    if policy not in DEFAULT_TOOL_POLICIES:
        errors.append(f"工具策略必须是：{'、'.join(sorted(DEFAULT_TOOL_POLICIES))}")
    domain = str(item.get("domain") or "").strip()
    if domain and domain not in DOMAIN_IDS:
        errors.append(f"板块必须是：{'、'.join(sorted(DOMAIN_IDS))}（自定义员工可不填）")
    skills = item.get("skill_ids")
    if not isinstance(skills, list):
        errors.append("skill_ids 必须是数组")
    elif len(skills) > MAX_EMPLOYEE_SKILLS:
        errors.append(f"Skill 数量不能超过 {MAX_EMPLOYEE_SKILLS}")
    if not isinstance(item.get("enabled"), bool):
        errors.append("enabled 必须是布尔值")
    mcp_tools = item.get("mcp_tools")
    if not isinstance(mcp_tools, list):
        errors.append("mcp_tools 必须是数组")
    elif len(mcp_tools) > MAX_EMPLOYEE_MCP_TOOLS:
        errors.append(f"MCP 工具数量不能超过 {MAX_EMPLOYEE_MCP_TOOLS}")
    else:
        for tool in mcp_tools:
            if not isinstance(tool, str) or not _MCP_TOOL_ID.fullmatch(tool.strip()):
                errors.append(f"MCP 工具名无效：{tool}")
                break
    plugins = item.get("plugin_ids")
    if not isinstance(plugins, list):
        errors.append("plugin_ids 必须是数组")
    elif len(plugins) > MAX_EMPLOYEE_PLUGINS:
        errors.append(f"插件关联数量不能超过 {MAX_EMPLOYEE_PLUGINS}")
    elif any(not isinstance(plugin, str) or not plugin.strip() or len(plugin) > 160 for plugin in plugins):
        errors.append("plugin_ids 含有无效项目")
    prompt = item.get("system_prompt")
    if not isinstance(prompt, str):
        errors.append("system_prompt 必须是文本")
    elif len(prompt) > MAX_EMPLOYEE_PROMPT:
        errors.append(f"岗位提示词不能超过 {MAX_EMPLOYEE_PROMPT} 字")
    tags = item.get("tags")
    if not isinstance(tags, list):
        errors.append("tags 必须是数组")
    elif len(tags) > MAX_EMPLOYEE_TAGS:
        errors.append(f"标签数量不能超过 {MAX_EMPLOYEE_TAGS}")
    elif any(not isinstance(tag, str) or not tag.strip() or len(tag) > 80 for tag in tags):
        errors.append("tags 含有无效项目")
    for field, maximum in (("workflow", MAX_EMPLOYEE_WORKFLOW), ("quality_checks", MAX_EMPLOYEE_QUALITY_CHECKS)):
        values = item.get(field)
        if not isinstance(values, list):
            errors.append(f"{field} 必须是数组")
        elif len(values) > maximum:
            errors.append(f"{field} 数量不能超过 {maximum}")
        elif any(not isinstance(value, str) or not value.strip() or len(value) > 500 for value in values):
            errors.append(f"{field} 含有无效项目")
    deliverables = item.get("deliverables")
    if not isinstance(deliverables, str) or len(deliverables) > 1000:
        errors.append("deliverables 必须是文本")
    return errors


def _normalize_employee_state(value: Any) -> dict[str, Any]:
    """兼容旧版 items JSON，并保留自定义员工以便快照诊断。"""
    state = _default_state()
    items = _employee_items_from_json(value)
    by_id = {item["id"]: item for item in state["items"]}
    default_ids = set(by_id)
    seen_ids: set[str] = set()
    custom_ids: list[str] = []
    for raw in items:
        if not isinstance(raw, dict):
            raise EmployeeConfigError("员工配置 items 中含有非对象项目")
        eid = str(raw.get("id") or "").strip()
        if not eid or not _CUSTOM_EMPLOYEE_ID.fullmatch(eid):
            raise EmployeeConfigError("员工配置含有无效 id")
        if eid in seen_ids:
            raise EmployeeConfigError(f"员工 id 重复：{eid}")
        seen_ids.add(eid)
        base = copy.deepcopy(by_id.get(eid) or {
            "id": eid,
            "name": eid,
            "role": "自定义岗位",
            "duty": "自定义数字员工",
            "domain": "",
            "skill_ids": [],
            "tool_policy": "command",
            "mcp_tools": [],
            "plugin_ids": [],
            "system_prompt": "",
            "tags": [],
            "workflow": [],
            "quality_checks": [],
            "deliverables": "",
            "preset_id": "",
            "category": "",
            "scenario": "",
            "enabled": True,
            "builtin": False,
        })
        base.update({key: raw[key] for key in (
            "name", "role", "duty", "domain", "tool_policy", "skill_ids", "mcp_tools",
            "enabled", "builtin", "plugin_ids", "system_prompt", "tags", "preset_id",
            "workflow", "quality_checks", "deliverables", "category", "scenario",
        ) if key in raw})
        base["id"] = eid
        base["builtin"] = bool(base.get("builtin", eid in {x["id"] for x in DEFAULT_EMPLOYEES}))
        skills, skill_error = _unique_strings(base.get("skill_ids", []), field="skill_ids")
        mcp_tools, mcp_error = _unique_strings(base.get("mcp_tools", []), field="mcp_tools")
        plugins, plugin_error = _unique_strings(base.get("plugin_ids", []), field="plugin_ids")
        tags, tag_error = _unique_strings(base.get("tags", []), field="tags")
        workflow, workflow_error = _unique_strings(base.get("workflow", []), field="workflow")
        quality_checks, quality_error = _unique_strings(base.get("quality_checks", []), field="quality_checks")
        base["skill_ids"] = skills
        base["mcp_tools"] = mcp_tools
        base["plugin_ids"] = plugins
        base["tags"] = tags
        base["workflow"] = workflow
        base["quality_checks"] = quality_checks
        base["deliverables"] = str(base.get("deliverables") or "").strip()[:1000]
        base["system_prompt"] = str(base.get("system_prompt") or "").strip()
        for field in ("preset_id", "category", "scenario"):
            base[field] = str(base.get(field) or "").strip()[:120]
        base["tool_policy"] = str(base.get("tool_policy") or "").strip().lower()
        base["domain"] = str(base.get("domain") or "").strip()
        base["_validation_error"] = "; ".join(
            [*([skill_error] if skill_error else []), *([mcp_error] if mcp_error else []),
             *([plugin_error] if plugin_error else []), *([tag_error] if tag_error else []),
             *([workflow_error] if workflow_error else []), *([quality_error] if quality_error else []),
             *_employee_validation_errors(base)]
        )
        by_id[eid] = base
        if eid not in default_ids:
            custom_ids.append(eid)
    state["items"] = [by_id[x["id"]] for x in state["items"]] + [by_id[eid] for eid in custom_ids]
    state["version"] = EMPLOYEE_SCHEMA_VERSION
    state["max_skills"] = MAX_EMPLOYEE_SKILLS
    return state


def _load_employee_state_unlocked() -> dict[str, Any]:
    if not EMPLOYEE_FILE.exists():
        return _default_state()
    raw = jsoncache.load(EMPLOYEE_FILE, None, copy_value=True)
    if raw is None:
        raise EmployeeConfigError("数字员工配置损坏，未加载且不会覆盖原文件")
    return _normalize_employee_state(raw)


def _employee_state() -> dict[str, Any]:
    with _employee_process_lock, _employee_file_lock():
        return _load_employee_state_unlocked()


def _snapshot_from_state(state: dict[str, Any]) -> dict[str, Any]:
    installed = get_skills()
    items: list[dict[str, Any]] = []
    for item in state["items"]:
        row = {key: copy.deepcopy(value) for key, value in item.items() if key != "_validation_error"}
        row["valid"] = not bool(item.get("_validation_error"))
        if item.get("_validation_error"):
            row["validation_error"] = item["_validation_error"]
        row["status"] = "active" if row.get("enabled") and row["valid"] else "disabled" if not row.get("enabled") else "invalid"
        row["skill_count"] = len(row.get("skill_ids") or [])
        row["remaining"] = max(0, MAX_EMPLOYEE_SKILLS - row["skill_count"])
        row["skills"] = []
        for sid in row.get("skill_ids") or []:
            skill = installed.get(sid)
            row["skills"].append({"id": sid, "title": skill.title if skill else sid, "installed": bool(skill)})
        row["plugins"] = []
        for pid in row.get("plugin_ids") or []:
            if pid.startswith("skill."):
                sid = pid[6:]
                skill = installed.get(sid)
                title = skill.title if skill else sid
            else:
                title = {"builtin.coding": "代码", "builtin.chat": "聊天", "builtin.office": "办公"}.get(pid, pid)
            row["plugins"].append({"id": pid, "name": title})
        items.append(row)
    return {"ok": True, "max_skills": MAX_EMPLOYEE_SKILLS, "items": items, "path": str(EMPLOYEE_FILE)}


def employee_snapshot() -> dict[str, Any]:
    try:
        with _employee_process_lock, _employee_file_lock():
            return _snapshot_from_state(_load_employee_state_unlocked())
    except EmployeeConfigError as exc:
        return {
            "ok": False,
            "code": "corrupt",
            "detail": str(exc),
            "max_skills": MAX_EMPLOYEE_SKILLS,
            "items": [],
            "path": str(EMPLOYEE_FILE),
        }


def employee_context(employee_id: str) -> dict[str, Any] | None:
    eid = str(employee_id or "").strip()
    if not eid:
        return None
    try:
        state = _employee_state()
    except EmployeeConfigError:
        return None
    for item in state["items"]:
        if item["id"] == eid:
            if not item.get("enabled", False) or item.get("_validation_error"):
                return None
            return {key: copy.deepcopy(value) for key, value in item.items() if key != "_validation_error"}
    return None


def employee_skill_ids(employee_id: str) -> list[str]:
    item = employee_context(employee_id)
    return list(item.get("skill_ids") or []) if item else []


def _corrupt_snapshot(detail: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": "corrupt",
        "detail": detail,
        "max_skills": MAX_EMPLOYEE_SKILLS,
        "items": [],
        "path": str(EMPLOYEE_FILE),
    }


def _mutation_error(code: str, detail: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
    snapshot = _snapshot_from_state(state) if state is not None else employee_snapshot()
    return {"ok": False, "code": code, "detail": detail, "employees": snapshot}


def _save_employee_state(state: dict[str, Any]) -> None:
    state = copy.deepcopy(state)
    state["version"] = EMPLOYEE_SCHEMA_VERSION
    state["max_skills"] = MAX_EMPLOYEE_SKILLS
    _write_json(EMPLOYEE_FILE, state)


def _validate_employee_payload(payload: dict[str, Any], *, employee_id: str = "", partial: bool = False) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(payload, dict):
        return None, "员工配置必须是对象"
    item = copy.deepcopy(payload)
    if employee_id:
        item["id"] = employee_id
    elif not str(item.get("id") or "").strip():
        item["id"] = _slug(str(item.get("name") or ""), "custom_employee")
    if partial:
        current = employee_context(str(item["id"]))
        if current is None:
            return None, "没有这个数字员工或员工已禁用"
        merged = current
        merged.update(item)
        item = merged
    item.setdefault("enabled", True)
    item.setdefault("builtin", False)
    item.setdefault("skill_ids", [])
    item.setdefault("mcp_tools", [])
    item.setdefault("tool_policy", "command")
    item.setdefault("domain", "")
    item.setdefault("plugin_ids", [])
    item.setdefault("system_prompt", "")
    item.setdefault("tags", [])
    item.setdefault("workflow", [])
    item.setdefault("quality_checks", [])
    item.setdefault("deliverables", "")
    item.setdefault("preset_id", "")
    item.setdefault("category", "")
    item.setdefault("scenario", "")
    for field in ("name", "role", "duty"):
        item.setdefault(field, "")
    skills, skill_error = _unique_strings(item.get("skill_ids"), field="skill_ids")
    mcp_tools, mcp_error = _unique_strings(item.get("mcp_tools"), field="mcp_tools")
    plugins, plugin_error = _unique_strings(item.get("plugin_ids"), field="plugin_ids")
    tags, tag_error = _unique_strings(item.get("tags"), field="tags")
    workflow, workflow_error = _unique_strings(item.get("workflow"), field="workflow")
    quality_checks, quality_error = _unique_strings(item.get("quality_checks"), field="quality_checks")
    item["skill_ids"] = skills
    item["mcp_tools"] = mcp_tools
    item["plugin_ids"] = plugins
    item["tags"] = tags
    item["workflow"] = workflow
    item["quality_checks"] = quality_checks
    item["deliverables"] = str(item.get("deliverables") or "").strip()[:1000]
    item["system_prompt"] = str(item.get("system_prompt") or "").strip()
    for field in ("preset_id", "category", "scenario"):
        item[field] = str(item.get(field) or "").strip()[:120]
    item["tool_policy"] = str(item.get("tool_policy") or "").strip().lower()
    errors = [error for error in (skill_error, mcp_error, plugin_error, tag_error, workflow_error, quality_error) if error]
    errors.extend(_employee_validation_errors(item))
    if errors:
        return None, "；".join(dict.fromkeys(errors))
    return item, ""


def _find_employee_state_item(state: dict[str, Any], employee_id: str) -> dict[str, Any] | None:
    eid = str(employee_id or "").strip()
    return next((item for item in state["items"] if item["id"] == eid), None)


def create_employee(payload: dict[str, Any]) -> dict[str, Any]:
    """创建自定义数字员工，并原子持久化。"""
    item, error = _validate_employee_payload(payload)
    if error or item is None:
        return _mutation_error("invalid", error)
    if item.get("builtin"):
        item["builtin"] = False
    with _employee_process_lock, _employee_file_lock():
        try:
            state = _load_employee_state_unlocked()
        except EmployeeConfigError as exc:
            return _corrupt_snapshot(str(exc))
        if _find_employee_state_item(state, item["id"]):
            return _mutation_error("exists", f"员工 id 已存在：{item['id']}", state)
        state["items"].append(item)
        _save_employee_state(state)
        return {"ok": True, "employee": copy.deepcopy(item), "employees": _snapshot_from_state(state)}


def import_employee_preset(preset_id: str) -> dict[str, Any]:
    from .employee_catalog import get_preset

    preset = get_preset(preset_id)
    if preset is None:
        return _mutation_error("not_found", "没有这个内置员工身份")
    payload = {
        "id": preset["id"],
        "name": preset["name"],
        "role": preset["role"],
        "duty": preset["duty"],
        "domain": preset["domain"],
        "tool_policy": preset["tool_policy"],
        "skill_ids": preset["skill_ids"],
        "plugin_ids": preset["plugin_ids"],
        "system_prompt": preset["system_prompt"],
        "workflow": preset["workflow"],
        "quality_checks": preset["quality_checks"],
        "deliverables": preset["deliverables"],
        "tags": preset["tags"],
        "preset_id": preset["id"],
        "category": preset["category"],
        "scenario": preset["scenario"],
        "mcp_tools": [],
        "enabled": True,
    }
    return create_employee(payload)


def copy_employee(employee_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """复制默认岗位或自定义岗位为一个新的自定义员工。"""
    with _employee_process_lock, _employee_file_lock():
        try:
            state = _load_employee_state_unlocked()
        except EmployeeConfigError as exc:
            return _corrupt_snapshot(str(exc))
        source = _find_employee_state_item(state, employee_id)
        if source is None:
            return _mutation_error("not_found", "没有这个数字员工", state)
        item = copy.deepcopy(source)
        item["builtin"] = False
        item["enabled"] = True
        item["id"] = ""
        item["name"] = f"{source.get('name', '数字员工')}副本"
        requested_id = str((payload or {}).get("id") or "").strip() if isinstance(payload, dict) else ""
        if isinstance(payload, dict):
            item.update(copy.deepcopy(payload))
        if not requested_id:
            base_id = _slug(f"{source.get('id', 'employee')}_copy", "custom_employee")
            candidate_id = base_id
            suffix = 2
            while _find_employee_state_item(state, candidate_id):
                candidate_id = f"{base_id}_{suffix}"
                suffix += 1
            item["id"] = candidate_id
        item, error = _validate_employee_payload(item)
        if error or item is None:
            return _mutation_error("invalid", error, state)
        if _find_employee_state_item(state, item["id"]):
            return _mutation_error("exists", f"员工 id 已存在：{item['id']}", state)
        state["items"].append(item)
        _save_employee_state(state)
        return {"ok": True, "employee": copy.deepcopy(item), "employees": _snapshot_from_state(state)}


def update_employee(employee_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """编辑员工配置；默认岗位只能编辑配置字段，不能改身份和 id。"""
    with _employee_process_lock, _employee_file_lock():
        try:
            state = _load_employee_state_unlocked()
        except EmployeeConfigError as exc:
            return _corrupt_snapshot(str(exc))
        current = _find_employee_state_item(state, employee_id)
        if current is None:
            return _mutation_error("not_found", "没有这个数字员工", state)
        if not isinstance(payload, dict):
            return _mutation_error("invalid", "员工更新内容必须是对象", state)
        forbidden = {"id", "builtin"} & set(payload)
        if forbidden:
            return _mutation_error("invalid", "不能修改员工 id 或 builtin", state)
        candidate = copy.deepcopy(current)
        candidate.update(copy.deepcopy(payload))
        candidate, error = _validate_employee_payload(candidate, employee_id=employee_id)
        if error or candidate is None:
            return _mutation_error("invalid", error, state)
        current.clear()
        current.update(candidate)
        _save_employee_state(state)
        return {"ok": True, "employee": copy.deepcopy(candidate), "employees": _snapshot_from_state(state)}


def delete_employee(employee_id: str) -> dict[str, Any]:
    """删除自建员工。内置岗位只能停用。"""
    eid = str(employee_id or "").strip()
    with _employee_process_lock, _employee_file_lock():
        try:
            state = _load_employee_state_unlocked()
        except EmployeeConfigError as exc:
            return _corrupt_snapshot(str(exc))
        current = _find_employee_state_item(state, eid)
        if current is None:
            return _mutation_error("not_found", "没有这个数字员工", state)
        if current.get("builtin"):
            return _mutation_error("refused", "内置员工只能停用，不能删除", state)
        state["items"] = [item for item in state["items"] if item.get("id") != eid]
        _save_employee_state(state)
        return {"ok": True, "employees": _snapshot_from_state(state)}


def set_employee_enabled(employee_id: str, enabled: bool) -> dict[str, Any]:
    """启用或停用员工；停用后 employee_context 永不返回可用上下文。"""
    if not isinstance(enabled, bool):
        return _mutation_error("invalid", "enabled 必须是布尔值")
    with _employee_process_lock, _employee_file_lock():
        try:
            state = _load_employee_state_unlocked()
        except EmployeeConfigError as exc:
            return _corrupt_snapshot(str(exc))
        current = _find_employee_state_item(state, employee_id)
        if current is None:
            return _mutation_error("not_found", "没有这个数字员工", state)
        current["enabled"] = enabled
        _save_employee_state(state)
        return {"ok": True, "employee": copy.deepcopy(current), "employees": _snapshot_from_state(state)}


def bind_employee(employee_id: str, skill_ids: list[str], *, replace_skill_id: str = "") -> tuple[bool, str, dict[str, Any]]:
    eid = str(employee_id or "").strip()
    requested = list(dict.fromkeys(str(x).strip().lstrip("@") for x in (skill_ids or []) if str(x).strip()))
    with _employee_process_lock, _employee_file_lock():
        try:
            state = _load_employee_state_unlocked()
        except EmployeeConfigError as exc:
            return False, str(exc), _corrupt_snapshot(str(exc))
        employee = next((x for x in state["items"] if x["id"] == eid), None)
        if employee is None or employee.get("_validation_error"):
            return False, "没有这个数字员工或员工配置无效", _snapshot_from_state(state)
        current = list(employee.get("skill_ids") or [])
        merged = [x for x in current if x not in requested] + requested
        replacement = str(replace_skill_id or "").strip().lstrip("@")
        if replacement:
            if replacement not in current or len(requested) != 1:
                return False, "要替换的技能已变更，请刷新后重试", _snapshot_from_state(state)
            new_skill = requested[0]
            merged = list(dict.fromkeys(new_skill if skill == replacement else skill for skill in current))
        if len(merged) > MAX_EMPLOYEE_SKILLS:
            return False, f"该数字员工最多绑定 {MAX_EMPLOYEE_SKILLS} 个 Skill", {
                "employee_id": eid,
                "current": current,
                "max_skills": MAX_EMPLOYEE_SKILLS,
                "can_replace": current,
            }
        installed = get_skills()
        missing = [sid for sid in requested if sid not in current and installed.get(sid) is None]
        if missing:
            return False, (
                "不能绑定未安装的 Skill：" + "、".join(missing[:8])
                + "。请先完成 Skill 封装或安装。"
            ), _snapshot_from_state(state)
        employee["skill_ids"] = merged[:MAX_EMPLOYEE_SKILLS]
        _save_employee_state(state)
        return True, "员工 Skill 配置已保存", _snapshot_from_state(state)


def _validate_candidate(candidate: dict[str, Any]) -> tuple[bool, str]:
    required = ("model", "skill_id", "vendor", "category")
    for key in required:
        if not str(candidate.get(key) or "").strip():
            return False, f"缺少设备字段：{key}"
    sid = _slug(candidate["skill_id"], "现场设备")
    if sid != str(candidate["skill_id"]):
        return False, "Skill 名称含有不支持的字符"
    return True, ""


def confirm(payload: dict[str, Any]) -> dict[str, Any]:
    """确认后一次性保存 Skill，再热加载并按请求绑定员工。"""
    if not isinstance(payload, dict):
        return {"ok": False, "detail": "请求体必须是对象"}
    candidate = payload.get("candidate")
    if not isinstance(candidate, dict):
        candidate = discover(str(payload.get("query") or ""))
    candidate = copy.deepcopy(candidate)
    note = str(payload.get("note") or "").strip()[:1000]
    ok, detail = _validate_candidate(candidate)
    if not ok:
        return {"ok": False, "detail": detail}

    sid = _slug(candidate.get("skill_id") or candidate.get("model"), "现场设备")
    skills_dir = get_skills().skills_dir
    target = skills_dir / sid
    if target.exists() and not bool(payload.get("replace", False)):
        return {"ok": False, "code": "exists", "detail": f"已经存在同名 Skill：{sid}", "skill_id": sid}

    employee_id = str(payload.get("employee_id") or "").strip()
    bind = bool(employee_id) and bool(payload.get("bind", True))
    replace_skill_id = str(payload.get("replace_skill_id") or "").strip()
    if bind:
        current = employee_context(employee_id)
        if current is None:
            return {"ok": False, "detail": "没有这个数字员工"}
        current_ids = list(current.get("skill_ids") or [])
        if sid not in current_ids and len(current_ids) >= MAX_EMPLOYEE_SKILLS and replace_skill_id not in current_ids:
            return {
                "ok": False,
                "code": "skill_limit",
                "detail": f"该数字员工最多绑定 {MAX_EMPLOYEE_SKILLS} 个 Skill",
                "employee_id": employee_id,
                "current": current_ids,
                "max_skills": MAX_EMPLOYEE_SKILLS,
            }

    skill_md = _render_skill_md(candidate, note)
    params = _render_parameters(candidate, note)
    skills_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=f"device-skill-{sid}-", dir=str(skills_dir)))
    try:
        (temp_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
        (temp_dir / "参数.json").write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")
        if target.exists():
            # 仅允许用户在 payload 中明确 replace；这里不递归删用户目录，先挪到临时备份目录再替换。
            backup = Path(tempfile.mkdtemp(prefix="device-skill-old-", dir=str(skills_dir))) / sid
            target.replace(backup)
            try:
                temp_dir.replace(target)
            except Exception:
                if backup.exists():
                    backup.replace(target)
                raise
            # 替换成功后，旧目录属于本次可逆临时文件；不在个人目录上做清理。
        else:
            temp_dir.replace(target)
    except Exception as exc:  # noqa: BLE001
        if temp_dir.exists():
            try:
                temp_dir.rmdir()
            except OSError:
                pass
        return {"ok": False, "detail": f"Skill 文件保存失败：{type(exc).__name__}: {exc}"}

    store = get_skills(reload=True)
    loaded = store.get(sid)
    if loaded is None:
        return {"ok": False, "detail": "文件已保存，但 SkillStore 热加载失败，请检查 SKILL.md"}

    binding_note = "未绑定员工"
    if bind:
        bound_ok, binding_note, snapshot = bind_employee(employee_id, [sid], replace_skill_id=replace_skill_id)
        if not bound_ok:
            return {"ok": False, "detail": binding_note, "skill_id": sid, "installed": True, "employees": snapshot}
    return {
        "ok": True,
        "skill_id": sid,
        "title": loaded.title,
        "path": str(target),
        "bound": employee_id if bind else "",
        "binding_note": binding_note,
        "skills_count": store.count(),
        "employees": employee_snapshot(),
        "device_status": params.get("设备状态", {}),
    }


def installed_device_skills() -> list[dict[str, Any]]:
    """列出已生成的设备 Skill；以参数文件存在为最低事实标准。"""
    items = []
    for item in _existing_device_candidates():
        items.append({
            "id": item["skill_id"],
            "title": f"{item['vendor']} {item['model']}",
            "vendor": item["vendor"],
            "model": item["model"],
            "category": item["category"],
            "source_mode": item.get("source_mode", ""),
            "status": item.get("device_status", ["knowledge_only", "offline"]),
            "conflicts": item.get("conflicts", [])[:8],
            "sources": item.get("sources", [])[:8],
        })
    return items


def device_state() -> dict[str, Any]:
    return {
        "ok": True,
        "catalog_count": len(DEVICE_CATALOG),
        "catalog": [
            {"id": key, "vendor": value["vendor"], "model": value["model"], "category": value["category"], "aliases": value.get("aliases", [])[:8]}
            for key, value in DEVICE_CATALOG.items()
        ],
        "installed": installed_device_skills(),
        "max_employee_skills": MAX_EMPLOYEE_SKILLS,
    }


__all__ = [
    "DEVICE_CATALOG",
    "EMPLOYEE_DOMAINS",
    "DOMAIN_IDS",
    "MAX_EMPLOYEE_SKILLS",
    "MAX_EMPLOYEE_MCP_TOOLS",
    "EmployeeConfigError",
    "bind_employee",
    "copy_employee",
    "create_employee",
    "confirm",
    "device_state",
    "discover",
    "domain_disabled",
    "domain_rows",
    "employee_context",
    "employee_of_domain",
    "employee_skill_ids",
    "employee_snapshot",
    "installed_device_skills",
    "preview",
    "set_employee_enabled",
    "update_employee",
]
