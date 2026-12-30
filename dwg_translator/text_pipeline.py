# -*- coding: utf-8 -*-
"""P0 文本流水线：预过滤（带原因）、专业缩略语强制一致、多行碎片聚合、
视口可见范围计算、原文→译文对照表 CSV。

设计原则：
- 纯函数为主，不调 API、不依赖 Streamlit，可离线单测；
- 缩略语/尺寸+缩略语走确定性译法，不送模型，杜绝同一缩写多种译法；
- 预过滤每条都给出原因，统计口径可对齐（总数 = 各分类之和）。
"""

from __future__ import annotations

import csv
import io
import re
from typing import Dict, List, Optional

from .core import Box, clean_dxf_text, strip_drawing_codes

# ----------------------------------------------------------------------
# 专业缩略语表（可扩展：新增专业只需加一个 dict 并在 _PROFESSION_KEYS 注册关键词）
# 值 = 固定中文译法。拿不准的保留缩写并在落图时写成「缩写（中文说明）」。
# ----------------------------------------------------------------------
_ABBR_GENERAL: Dict[str, str] = {
    "TYP": "典型", "NC": "常闭", "NO": "常开",
    "ADA": "无障碍", "BOH": "后勤区", "LV": "低压", "HV": "高压",
    "MCC": "电动机控制中心", "IDF": "弱电配线间", "MDF": "主配线间",
    "J.C": "清洁间", "JC": "清洁间", "WC": "卫生间",
    # 楼梯方向标记（真实图纸建筑平面实测：DN/UP 被当人名缩写跳过）
    "UP": "上行", "DN": "下行",
    "GENERAL NOTES": "总说明", "KEYPLAN": "索引图",
    "EXIT": "安全出口", "LEGEND": "图例", "NOTES": "说明",
    "MALE LOCKER": "男更衣室", "FEMALE LOCKER": "女更衣室",
    "JANITOR CLOSET": "清洁间",
    # FOH=前场；FEC 是项目专名，保留不展开（历史误译「家庭娱乐中心」）
    "FOH": "前场", "FEC FOH": "FEC 前场", "FOH ACCESS": "前场通道",
    "DO NOT SCALE THIS DRAWING": "不得按本图比例量取尺寸",
}

_ABBR_HVAC: Dict[str, str] = {
    # 风管（尺寸标注后出现时替换为中文，如 100x100 EAD → 100×100 排风管）
    "EAD": "排风管", "FAD": "新风管", "SED": "排烟管",
    "SAD": "送风管", "RAD": "回风管", "OAD": "室外新风管",
    # 风阀
    "VCD": "风量调节阀", "FD": "防火阀", "FSD": "防火排烟阀",
    "MSFD": "电动防烟防火阀", "MFSD": "电动防火阀",
    "NRD": "止回阀", "MD": "电动风阀", "SD": "送风口", "ED": "排风口",
    # 设备
    "AHU": "空调机组", "FAHU": "新风空调机组", "FCU": "风机盘管",
    "VAV": "变风量末端", "CAV": "定风量末端",
    "SEF": "排烟风机", "EAF": "排风机", "SAF": "送风机",
    "EAL": "排风百叶", "IAL": "进风百叶", "OAL": "室外百叶",
    "CHW": "冷冻水", "HW": "热水", "CDW": "冷却水",
}

_ABBR_PLUMBING: Dict[str, str] = {
    "SVP": "污水立管", "RWP": "雨水立管", "CW": "冷水", "HW": "热水",
    "DHW": "生活热水", "MH": "检查井", "IC": "检查口", "GT": "隔油池",
}

_ABBR_ELECTRICAL: Dict[str, str] = {
    "DB": "配电箱", "MDB": "主配电柜", "SMDB": "分配电柜",
    "UPS": "不间断电源", "ATS": "自动转换开关", "ELV": "弱电",
    "CCTV": "视频监控", "PA": "公共广播", "AVL": "音视频",
}

_ABBR_ARCHITECTURE: Dict[str, str] = {
    "FFL": "完成面标高", "SSL": "结构面标高", "CL": "中心线",
    "GL": "地面层", "GF": "首层", "RF": "屋面层",
    # CFL 与吊顶标注同区的标高标记（详图册 7 处）：Ceiling Finish Level
    "CFL": "吊顶完成面标高",
}

_PROFESSION_TABLES = {
    "hvac": _ABBR_HVAC,
    "plumbing": _ABBR_PLUMBING,
    "electrical": _ABBR_ELECTRICAL,
    "architecture": _ABBR_ARCHITECTURE,
}
_PROFESSION_KEYS = {
    "hvac": ("暖通", "通风", "空调", "hvac", "采暖", "制冷"),
    "plumbing": ("给排水", "排水", "给水", "消防水", "plumbing"),
    "electrical": ("电气", "强电", "弱电", "electrical"),
    "architecture": ("建筑", "architecture"),
}

# 独立出现时保留缩写+中文说明的（设备类，图纸上通常保留编号习惯）
_KEEP_ABBR_PREFIX = {"AHU", "FAHU", "FCU", "VAV", "CAV", "MSFD", "MFSD",
                     "SEF", "EAF", "SAF", "MCC", "IDF", "MDF", "UPS", "ATS",
                     "MDB", "SMDB", "DB", "AVL"}


def abbreviations_for_profession(profession: str = "") -> Dict[str, str]:
    """按专业取缩略语表。暖通核心表（风管/风阀）始终并入：
    这类缩写在工程图纸里含义唯一，且是历史误译重灾区，必须强制一致。"""
    out: Dict[str, str] = {}
    out.update(_ABBR_GENERAL)
    out.update(_ABBR_HVAC)
    prof = (profession or "").lower()
    for name, keys in _PROFESSION_KEYS.items():
        if any(k.lower() in prof for k in keys):
            out.update(_PROFESSION_TABLES[name])
    return out


_DIM_ABBR_RE = re.compile(
    r"^(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)\s+([A-Z]{2,5})$")
_ABBR_QUAL_RE = re.compile(
    r"^([A-Z](?:\.[A-Z])?|[A-Z]{2,6})\s*(?:\(\s*(TYP\.?|NC|NO)\s*\))?"
    r"(?:\s*\(\s*WITH\s+NO\s+FUSIBLE\s+LINK\s*\))?$", re.IGNORECASE)


def deterministic_translation(text: str, profession: str = "") -> Optional[str]:
    """缩略语/固定短语的确定性译法；不命中返回 None（走模型翻译）。"""
    s = clean_dxf_text(text or "")
    if not s:
        return None
    abbr = abbreviations_for_profession(profession)
    up = s.upper().rstrip(":：").strip()

    # 参见图号：图号必须原样保留（真实图纸平面实测 REFER TO SHEET-XX-DWG-00000
    # 被剥成 REFER TO 后译成「参见」，图号在译文中丢失）
    m_ref = re.match(
        r"^(?:REFER\s+TO|SEE|REF\.?)\s+(?:SHEET|DWG|DRAWING|DETAIL)?[-\s]*"
        r"([A-Z0-9][A-Z0-9\-/]*\d[A-Z0-9\-/]*)$", up)
    if m_ref:
        return f"参见 {m_ref.group(1)}"

    if up in abbr and " " in up:  # 固定短语（GENERAL NOTES / MALE LOCKER…）
        return abbr[up]
    if up.rstrip(".") in abbr and "." in up:  # J.C. → J.C
        return abbr[up.rstrip(".")]

    m = _DIM_ABBR_RE.match(up)
    if m and m.group(3) in abbr:
        return f"{m.group(1)}×{m.group(2)} {abbr[m.group(3)]}"

    if up == "(WITH NO FUSIBLE LINK)":
        return "无易熔片"

    m = _ABBR_QUAL_RE.match(up)
    if m:
        key = m.group(1).upper()
        if key in abbr:
            qual = (m.group(2) or "").upper().rstrip(".")
            no_link = "FUSIBLE" in up
            if key in _KEEP_ABBR_PREFIX:
                parts = [abbr[key]]
                if qual:
                    parts.append(abbr.get(qual, qual))
                if no_link:
                    parts.append("无易熔片")
                return f"{key}（{'，'.join(parts)}）"
            zh = abbr[key]
            if qual:
                zh += f"（{abbr.get(qual, qual)}）"
            if no_link:
                zh += "（无易熔片）"
            return zh
    return None


# ----------------------------------------------------------------------
# 预过滤：返回跳过原因；None = 送翻译
# ----------------------------------------------------------------------
_PATH_RE = re.compile(
    r"(://|www\.|[\w.+-]+@[\w-]+\.[\w.]+|[A-Za-z]:\\|\\\\|"
    r"\.(?:rvt|dwg|dxf|pdf|docx?|xlsx?|png|jpe?g)\b|"
    r"^(?:autodesk\s+docs|reference\s+file)\b)", re.IGNORECASE)
_DATE_RE = re.compile(
    r"^(\d{1,2}[-/ ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-/ ]\d{2,4}"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})$", re.IGNORECASE)
_EQUIP_CODE_RE = re.compile(r"^[A-Z]{1,6}(?:[-_][A-Z0-9]+)+$", re.IGNORECASE)
_DIMENSION_RE = re.compile(
    r"^[\d\s.,×xXΦφØø°º%/\\\-—+()\[\]{}:;]+$"
    r"|^\d+(?:\.\d+)?\s*(?:l/s|m3/h|m³/h|nos\.?|mm|cm|m|kw|w|pa|kpa|db|rpm|hz|v|kv|a)$",
    re.IGNORECASE)
_TITLE_FIELD_RE = re.compile(
    r"^(?:project|project\s+(?:company|name|title)|drawing\s+(?:title|no\.?|number)|"
    r"status|scale|date|rev\.?|title|size|phase|district|type|description|"
    r"zone\s*/\s*level|client|consultant|designed\s+by|drawn\s+by|checked\s+by|"
    r"approved\s+by|seal\s+date|model\s+file\s+ref|drawing\s+no)\s*:?$", re.IGNORECASE)
_COPYRIGHT_RE = re.compile(
    r"^(?:copyright\b|©|all\s+rights\s+reserved\b|do\s+not\s+scale\b)", re.IGNORECASE)
_INITIALS_RE = re.compile(r"^(?:[A-Z]\.?){1,3}$")


def classify_skip(text: str, direction: str = "en2zh",
                  profession: str = "") -> Optional[str]:
    """英译中预过滤：返回跳过原因（中文），None 表示送翻译。
    中译英沿用 core.should_translate，只给通用原因。"""
    s = clean_dxf_text(text or "")
    if not s:
        return "空文本"
    if direction == "zh2en":
        from .core import should_translate
        return None if should_translate(s, direction) else "中译英过滤（无汉字/代号/图签字段）"
    if deterministic_translation(s, profession) is not None:
        return None
    if _PATH_RE.search(s):
        return "文件路径/URL/邮箱"
    if _DATE_RE.match(s):
        return "日期"
    if _DIMENSION_RE.match(s):
        return "尺寸/数值标注"
    # 设备编号/图纸代码：含连字符且含数字（AHU-RF-01、FCU-FF-01、ED-01、图号）
    if _EQUIP_CODE_RE.match(s) and re.search(r"\d", s):
        return "设备编号/图纸代码"
    if re.fullmatch(r"[A-Z0-9][A-Z0-9.\-#/]*", s.upper()) and re.search(r"\d", s) \
            and not re.search(r"[a-z]", s):
        return "设备编号/图纸代码"
    t = strip_drawing_codes(s)
    if not t:
        return "设备编号/图纸代码"
    if _TITLE_FIELD_RE.match(t):
        return "图签固定字段"
    if _COPYRIGHT_RE.match(t) and len(t) <= 120:
        return "版权/固定声明"
    if _INITIALS_RE.match(t.upper().replace(" ", "")):
        return "缩写/人名缩写（未收录）"
    if not re.search(r"[A-Za-z]", t):
        return "无英文内容"
    toks = re.findall(r"[A-Za-z][A-Za-z.\-#/]*", t)
    meaningful = [w for w in toks if len(w.strip(".-#/")) >= 2]
    if not meaningful:
        return "代码/数值"
    return None


def sanitize_glossary(glossary: Optional[Dict], profession: str = "") -> Dict[str, str]:
    """清洗用户/共享术语表并强制并入专业缩略语：
    - 删除「尺寸+缩略语」「纯缩略语」类条目（自动学习的历史误译，如
      900X600 EAD=排风风阀、MSFD=MSFD），这类走确定性译法；
    - 缩略语表以最高优先级并入提示词术语，模型不得自创译法。"""
    out: Dict[str, str] = {}
    abbr = abbreviations_for_profession(profession)
    for k, v in (glossary or {}).items():
        ks, vs = str(k).strip(), str(v).strip()
        if not ks or not vs:
            continue
        up = ks.upper()
        if _DIM_ABBR_RE.match(up) or up in abbr:
            continue
        if _PATH_RE.search(ks) or _EQUIP_CODE_RE.match(up):
            continue
        if re.search(r"\bFEC\b", up):
            continue  # FEC 项目专名不展开，共享词库历史误译（家庭娱乐中心）拦截
        out[ks] = vs
    for k, v in abbr.items():
        if " " not in k:  # 单缩写进提示词；固定短语走确定性译法
            out[k] = v
    return out


def is_schedule_layer(layer: str) -> bool:
    """表格/明细表图层。注意 SCHED（Z-000-P_SCHED）不含 SCHD 子串，
    真实图纸饰面图实测 ISSUED FOR CONSTRUCTION 在 SCHED 图层被右侧图框误跳。"""
    up = (layer or "").upper()
    return any(k in up for k in ("SCHD", "SCHED", "SCHEDULE", "TABLE"))


def is_right_zone_content(text: str, layer: str) -> bool:
    """右侧 30% 区域里属于图纸内容、不得按图签跳过的文字：
    表格图层、说明/图例图层、说明标题、成句的说明行。
    真实图纸电气图实测：整块总说明（64 行）排在 Layout1 右侧被整块误跳，
    只翻了图例 23 处。图签图层（TTLB/TITLE）上的长版权句不豁免。"""
    up_layer = (layer or "").upper()
    if is_schedule_layer(up_layer):
        return True
    if any(k in up_layer for k in ("TTLB", "TITLE")):
        return False
    if any(k in up_layer for k in ("NOTE", "LEGEND")):
        return True
    s = clean_dxf_text(text or "").strip()
    if re.match(r"^(?:GENERAL\s+)?NOTES?\s*:?$", s, re.IGNORECASE):
        return True
    if re.match(r"^LEGENDS?\s*:?$", s, re.IGNORECASE):
        return True
    # 成句说明行：够长且词数多（图签里的公司名/地址/字段标签都短）
    if len(s) >= 38 and len(s.split()) >= 5:
        return True
    return False


# ----------------------------------------------------------------------
# 多行碎片聚合：相邻对齐的上下行合并为完整短语/段落
# ----------------------------------------------------------------------
def _box_of(it: dict) -> Box:
    return it["box"]


_NUMBERING_RE = re.compile(r"^\d{1,3}\s*[.)]?$")


def is_numbering_text(text: str) -> bool:
    """纯编号实体（「2.」「10)」「3」），说明条目的编号常是独立实体。"""
    return bool(_NUMBERING_RE.match(clean_dxf_text(text or "")))


def find_numbering_markers(items: List[dict]) -> List[dict]:
    """找出说明编号实体：纯编号且同行右侧紧邻有英文正文行。
    这类编号被预过滤不送翻译、原位保留，但必须作为聚合断段信号，
    否则相邻条目会被合成整段、编号与译文错位（建筑详图册实测）。"""
    markers: List[dict] = []
    for cand in items:
        if not is_numbering_text(cand.get("text", "")):
            continue
        h = float(cand.get("height") or 0)
        if h <= 0:
            continue
        cb = _box_of(cand)
        for other in items:
            if other is cand or other.get("layout_name") != cand.get("layout_name"):
                continue
            if not re.search(r"[A-Za-z]", str(other.get("text", ""))):
                continue
            oh = float(other.get("height") or 0)
            if oh <= 0 or max(h, oh) / min(h, oh) > 1.3:
                continue
            if abs(float(other["y"]) - float(cand["y"])) > 0.6 * h:
                continue
            gap = _box_of(other).x0 - cb.x1
            if -0.5 * h <= gap <= 8.0 * h:
                markers.append(cand)
                break
    return markers


def has_numbering_marker(lower: dict, markers: Optional[List[dict]]) -> bool:
    """lower 行首左侧是否有编号实体（说明新条目的首行）。"""
    if not markers:
        return False
    h = float(lower["height"])
    lb = _box_of(lower)
    for m in markers:
        if m.get("layout_name") != lower.get("layout_name"):
            continue
        if abs(float(m["y"]) - float(lower["y"])) > 0.6 * h:
            continue
        gap = lb.x0 - _box_of(m).x1
        if -0.5 * h <= gap <= 8.0 * h:
            return True
    return False


def _can_stack(upper: dict, lower: dict,
               markers: Optional[List[dict]] = None) -> bool:
    """lower 是否是 upper 的下一行（同布局/图层/字高/旋转，行距合理，水平对齐）。"""
    if upper.get("layout_name") != lower.get("layout_name"):
        return False
    if (upper.get("layer") or "") != (lower.get("layer") or ""):
        return False
    hu, hl = float(upper["height"]), float(lower["height"])
    if hu <= 0 or hl <= 0 or max(hu, hl) / min(hu, hl) > 1.3:
        return False
    if abs((upper.get("rotation") or 0) - (lower.get("rotation") or 0)) > 1.0:
        return False
    dy = float(upper["y"]) - float(lower["y"])
    h = max(hu, hl)
    bu, bl = _box_of(upper), _box_of(lower)
    left_aligned = abs(bu.x0 - bl.x0) <= 0.8 * h
    # 说明标题→项目符号清单行距可达约 3.2 倍字高（详图册 Base Build），
    # 左对齐且下行是项目符号/上行以冒号引出清单时放宽
    ut0 = str(upper.get("tr_text") or upper.get("text", "")).strip()
    lt0 = str(lower.get("tr_text") or lower.get("text", "")).strip()
    max_dy = 3.6 * h if (left_aligned and (lt0.startswith("*")
                                           or ut0.endswith((":", "：")))) else 2.3 * h
    if not (1.05 * h <= dy <= max_dy):
        return False
    cu, cl = (bu.x0 + bu.x1) / 2.0, (bl.x0 + bl.x1) / 2.0
    center_aligned = abs(cu - cl) <= 0.8 * h
    overlap = min(bu.x1, bl.x1) - max(bu.x0, bl.x0)
    overlap_ok = overlap > 0.5 * min(bu.x1 - bu.x0, bl.x1 - bl.x0)
    if not (left_aligned or center_aligned or overlap_ok):
        return False
    # 图签字段标签（全大写短标签以冒号结尾）不与下一行取值聚合；
    # 说明句以冒号引出下文（Base Build…: / …to be followed:）则应聚合
    if re.match(r"^[A-Z][A-Z /&]{2,30}[:：]$", ut0):
        return False
    # 下一行是编号新条目 → 断开。两种形态：
    # a) 编号在行首文本内（通风图「2. ALL PLANT…」）；
    # b) 编号是行首左侧的独立实体（建筑详图册「2.」+ 正文行），
    #    编号实体被预过滤后聚合看不到，必须用 markers 断段。
    lt = str(lower.get("tr_text") or lower.get("text", "")).strip()
    if re.match(r"^\d+[.)]\s", lt):
        return False
    if has_numbering_marker(lower, markers):
        return False
    # 表格/面积表（SCHD/SCHED 图层）：逐格翻译，禁止跨行聚合（真实图纸平面实测：
    # 面积表整列被聚合成「BOH 后勤区×14」「层00…总计」巨型译文）
    if is_schedule_layer(upper.get("layer") or ""):
        return False
    # 相邻两行完全相同 = 表格重复行，不是同一短语的上下行
    if ut0 and ut0.upper() == lt.upper():
        return False
    # 楼层编号行（00 GROUND LEVEL / 01 FIRST LEVEL）是表格行，逐行断开
    if re.match(r"^\d{1,3}[A-Z]?\s+[A-Z]", ut0) and \
            re.match(r"^\d{1,3}[A-Z]?\s+[A-Z]", lt):
        return False
    # 上行已是完整设备规格（名称+W×D×H 尺寸），下行是下一台设备名称：
    # 断开，避免设备清单整列聚合成一段（真实图纸 GFL 游乐设备标注实测）
    if re.search(r"W\d+\s*[xX×]\s*D\d+", ut0) and \
            not lt.startswith("(") and len(lt.split()) >= 2:
        return False
    return True


def aggregate_items(items: List[dict],
                    markers: Optional[List[dict]] = None) -> List[dict]:
    """把候选条目聚合成翻译单元。每个单元是首行条目的浅拷贝，另带：
    items（成员条目列表）、text/tr_text（合并文本）、box（并集包围盒）、
    agg_n（成员数）。单行条目原样返回（agg_n=1）。
    markers 为说明编号实体（find_numbering_markers），作断段信号。"""
    ordered = sorted(items, key=lambda it: (it.get("layout_name", ""),
                                            -(float(it["y"])), float(it["x"])))
    groups: List[List[dict]] = []
    used = set()
    for it in ordered:
        if id(it) in used:
            continue
        group = [it]
        used.add(id(it))
        # 向下链式找下一行
        while True:
            last = group[-1]
            nxt = None
            for cand in ordered:
                if id(cand) in used:
                    continue
                if _can_stack(last, cand, markers):
                    nxt = cand
                    break
            if nxt is None:
                break
            combined = " ".join(str(x.get("tr_text") or x["text"]) for x in group + [nxt])
            if len(combined) > 700:
                break
            group.append(nxt)
            used.add(id(nxt))
        groups.append(group)

    units: List[dict] = []
    for group in groups:
        first = dict(group[0])
        texts = [str(x.get("tr_text") or x["text"]).strip() for x in group]
        joined = texts[0]
        for t in texts[1:]:
            if joined.endswith("-") and not joined.endswith(" -"):
                joined = joined[:-1] + t
            else:
                joined = joined + " " + t
        first["items"] = group
        first["agg_n"] = len(group)
        first["text"] = joined
        first["tr_text"] = joined
        if len(group) > 1:
            boxes = [_box_of(x) for x in group]
            first["box"] = Box(min(b.x0 for b in boxes), min(b.y_bottom for b in boxes),
                               max(b.x1 for b in boxes), max(b.y_top for b in boxes))
            first["kind"] = "AGG"
        units.append(first)
    return units


# ----------------------------------------------------------------------
# 视口可见范围：模型空间文字经图纸空间视口打印，译文不得溢出视口模型范围
# ----------------------------------------------------------------------
def viewport_model_rects(doc) -> List[dict]:
    """返回各图纸空间视口对应的模型空间矩形 [{layout, x0,y0,x1,y1}]。"""
    rects: List[dict] = []
    try:
        layouts = list(doc.layouts)
    except Exception:  # noqa: BLE001
        return rects
    for layout in layouts:
        if getattr(layout, "name", "") == "Model":
            continue
        try:
            vps = list(layout.query("VIEWPORT"))
        except Exception:  # noqa: BLE001
            continue
        for vp in vps:
            try:
                if int(vp.dxf.get("id", 0) or 0) <= 1:
                    continue  # id=1 是图纸空间主视口，不是模型视口
                pw, ph = float(vp.dxf.width), float(vp.dxf.height)
                vh = float(vp.dxf.view_height)
                if pw <= 0 or ph <= 0 or vh <= 0:
                    continue
                scale = ph / vh
                vc = vp.dxf.view_center_point
                mw, mh = pw / scale, vh
                rects.append({
                    "layout": layout.name,
                    "x0": float(vc.x) - mw / 2.0, "y0": float(vc.y) - mh / 2.0,
                    "x1": float(vc.x) + mw / 2.0, "y1": float(vc.y) + mh / 2.0,
                })
            except Exception:  # noqa: BLE001
                continue
    return rects


def containing_viewport(rects: List[dict], x: float, y: float) -> Optional[dict]:
    """点所在的最小视口模型矩形（多个重叠时取面积最小者）。"""
    hits = [r for r in rects if r["x0"] <= x <= r["x1"] and r["y0"] <= y <= r["y1"]]
    if not hits:
        return None
    return min(hits, key=lambda r: (r["x1"] - r["x0"]) * (r["y1"] - r["y0"]))


# ----------------------------------------------------------------------
# 对照表 CSV
# ----------------------------------------------------------------------
TABLE_COLUMNS = ["原文", "译文", "状态", "原因", "布局", "图层", "聚合行数"]


def rows_to_csv(rows: List[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=TABLE_COLUMNS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in TABLE_COLUMNS})
    return buf.getvalue()
