# -*- coding: utf-8 -*-
"""批量交付质检报告（第一期）：纯函数，不调用模型、不修改图纸。

输入是每张图纸的原文→译文对照表 rows（原文/译文/状态/原因/布局/图层/
聚合行数），可选传入批量成本报告或其 summary 做对账。输出批次摘要与
问题清单；确定性问题与疑似问题分开统计，疑似问题带置信度与证据。

第一期规则：QC-001 未译、QC-002 重复不一致、QC-003 数字令牌不一致、
QC-004 图号引用丢失、QC-007 缩写译法不一致（疑似）、QC-012 跳过可疑
（疑似）、QC-015 聚合覆盖不完整、QC-017 日期语义不一致（斜杠日期
两侧都歧义且无格式约定时降级为疑似 P1，不定罪确定性 P0）。
没有坐标/区域/词库确认状态的判定诚实降级为疑似或不报，不假装确定。
"""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import re
import unicodedata
from collections import Counter, defaultdict, deque
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

RULE_VERSION = "1"
AGG_MARKER = "同上（聚合）"

ISSUE_COLUMNS = [
    "问题ID", "规则", "规则版本", "严重程度", "确定性", "置信度",
    "文件名", "原文", "译文", "证据", "期望", "建议动作",
    "发生次数", "位置", "状态",
]

_PLACED = "已落图"
_TRANSLATED_STATUSES = {_PLACED, "无空位", "落图失败"}
_FAILED_STATUSES = {"翻译失败（保留原文）", "待处理", "跳过（空译文）"}
_SKIP_PREFIX = "跳过"
# 合法跳过原因（与预过滤分类口径一致）；空译文不算合法跳过。
_LEGIT_SKIP_REASONS = {
    "空文本", "文件路径/URL/邮箱", "日期", "尺寸/数值标注",
    "设备编号/图纸代码", "图签固定字段", "版权/固定声明",
    "缩写/人名缩写（未收录）", "无英文内容", "代码/数值",
    "说明编号（原位保留，与译文逐条对应）", "右侧图框/标题栏不翻译",
}
_CRITICAL_RE = re.compile(
    r"\b(shall|must|required|do not|not permitted|prohibited|fire|"
    r"emergency|smoke|alarm|escape|structural|safety)\b|"
    r"严禁|不得|必须|消防|疏散|安全|结构", re.IGNORECASE)
_LEGAL_RE = re.compile(
    r"copyright|all rights reserved|may not|reproduced|transmitted|"
    r"distributed|liability|responsibility for any loss|confidential|"
    r"proprietary|photocopy|recording or otherwise|prior written|"
    r"expressly agreed|consequential|reliance on|permission of|"
    r"without the prior|版权|保留所有权利", re.IGNORECASE)
_TITLE_FIELD_RE = re.compile(
    r"^(project|client|consultant|contractor|drawing|sheet|scale|date|"
    r"revision|rev\.?|status|drawn|checked|approved|designed|title|"
    r"company|address|tel\.?|phone|email|项目|客户|图号|图纸|比例|日期|"
    r"版本|状态|设计|校对|审核|公司|地址)\b", re.IGNORECASE)
_SENTENCE_VERB_RE = re.compile(
    r"\b(shall|must|should|will|refer|see|note|provide|install|ensure|"
    r"verify|confirm|maintain|test|do not|required|located|connected|"
    r"shown|indicated|specified)\b|必须|不得|参见|详见|注意|确保|安装|测试",
    re.IGNORECASE)


# ----------------------------------------------------------------------
# 规范化与基础判定
# ----------------------------------------------------------------------

def _s(v) -> str:
    return "" if v is None else str(v)


def _norm(text: str) -> str:
    """查重规范化：NFKC、全半角统一、空白折叠、大小写折叠。"""
    t = unicodedata.normalize("NFKC", _s(text))
    t = t.replace("\\P", " ").replace("\\p", " ")
    t = re.sub(r"%%[a-zA-Z]", " ", t)          # CAD 特殊符号码
    t = re.sub(r"\s+", " ", t).strip()
    return t.casefold()


def _display_norm(text: str) -> str:
    t = unicodedata.normalize("NFKC", _s(text))
    return re.sub(r"\s+", " ", t).strip()


def _agg_n(row: dict) -> int:
    try:
        return max(1, int(row.get("聚合行数") or 1))
    except (TypeError, ValueError):
        return 1


def _is_skip(row: dict) -> bool:
    return _s(row.get("状态")).startswith(_SKIP_PREFIX) \
        and _s(row.get("状态")) not in _FAILED_STATUSES


def _is_failed(row: dict) -> bool:
    return _s(row.get("状态")) in _FAILED_STATUSES


def _has_translatable(text: str) -> bool:
    return bool(re.search(r"[A-Za-z\u4e00-\u9fff]", text or ""))


def _is_code_or_dimension(text: str) -> bool:
    """纯编号/尺寸/标准号/设备型号：保留原文合法，不报未译。"""
    t = _display_norm(text)
    if not t or not _has_translatable(t):
        return True
    # 尺寸/数值+单位，如 1000 mm、200x200、DN100、1:50、±0.00
    if re.fullmatch(r"[±+\-]?\s*[\d.,/x×*:\-\s]+"
                    r"(mm|cm|m|km|kg|kw|w|pa|kpa|mpa|℃|°c|%|dn|ø|φ)?",
                    t, re.IGNORECASE):
        return True
    if re.fullmatch(r"(dn|ø|φ)\s*[\d.,]+", t, re.IGNORECASE):
        return True
    # 标准编号，如 GB 50016-2014、ISO 9001
    if re.fullmatch(r"[A-Z]{1,6}(?:/[A-Z]{1,4})?\s*\d[\d.\-]*",
                    t, re.IGNORECASE):
        return True
    # 设备/图纸代码：无空格、含数字的字母数字串，如 AHU-RF-01、A-101
    if " " not in t and re.search(r"\d", t) \
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/\-]*", t):
        return True
    # 纯缩写保留原文（如 PVC、CAD）不在未译规则里定罪
    if re.fullmatch(r"[A-Z][A-Z0-9./\-]{1,9}", t):
        return True
    return False


def _is_abbreviation(text: str) -> bool:
    t = _display_norm(text)
    return bool(re.fullmatch(r"[A-Z][A-Z0-9./\-]{1,9}", t)) \
        and len(re.findall(r"[A-Z]", t)) >= 2 \
        and not re.search(r"\d", t)


def _severity_for_text(source: str, default: str = "P1") -> str:
    return "P0" if _CRITICAL_RE.search(source or "") else default


def _location(file_name: str, idx: int, row: dict) -> str:
    where = "/".join(x for x in [_s(row.get("布局")), _s(row.get("图层"))] if x)
    return f"第{idx + 2}行" + (f"({where})" if where else "")


# ----------------------------------------------------------------------
# 聚合组推断（对照表没有聚合组 ID，按标记行/旧格式推断成员）
# ----------------------------------------------------------------------

class _Unit:
    """一个质检单元：单行，或一个聚合组（首行译文 + 全部成员行）。"""

    def __init__(self, file_name: str, members: List[Tuple[int, dict]],
                 inferred: bool = True):
        self.file_name = file_name
        self.members = members            # [(行下标, row), ...]，首个为首行
        self.inferred = inferred          # 组归属是否推断完整
        self.first_idx, self.first = members[0]

    @property
    def is_group(self) -> bool:
        return len(self.members) > 1 or _agg_n(self.first) > 1

    @property
    def source(self) -> str:
        if len(self.members) == 1:
            return _s(self.first.get("原文"))
        return " ".join(_display_norm(r.get("原文"))
                        for _, r in self.members).strip()

    @property
    def target(self) -> str:
        t = _s(self.first.get("译文"))
        return "" if t == AGG_MARKER else t

    @property
    def status(self) -> str:
        return _s(self.first.get("状态"))

    def locations(self) -> str:
        return "；".join(_location(self.file_name, i, r)
                         for i, r in self.members)


def _infer_units(file_name: str, rows: List[dict]) -> Tuple[List[_Unit], List[dict]]:
    """把 rows 切成质检单元；返回 (units, 聚合数据完整性问题素材)。

    当前格式：聚合组首行填整组译文，其余成员行译文为「同上（聚合）」，
    成员行可能被非成员行隔开，按先来先得配给同聚合行数的待配组。
    旧格式（无标记行）：聚合成员连续排列、每行同译文同聚合行数。
    """
    problems: List[dict] = []
    has_marker = any(_s(r.get("译文")) == AGG_MARKER for r in rows)
    units: List[_Unit] = []
    if not has_marker:
        i = 0
        while i < len(rows):
            n = _agg_n(rows[i])
            if n > 1:
                seg = rows[i:i + n]
                if len(seg) == n and all(_agg_n(r) == n for r in seg) \
                        and len({_norm(r.get("译文")) for r in seg}) == 1:
                    units.append(_Unit(file_name,
                                       [(i + k, seg[k]) for k in range(n)]))
                    i += n
                    continue
                problems.append({"kind": "incomplete", "idx": i, "row": rows[i],
                                 "expected": n, "got": 1})
            units.append(_Unit(file_name, [(i, rows[i])]))
            i += 1
        return units, problems

    pending: Dict[int, deque] = defaultdict(deque)   # 聚合行数 -> 待配组队列
    open_groups: List[_Unit] = []
    for idx, row in enumerate(rows):
        n = _agg_n(row)
        if _s(row.get("译文")) == AGG_MARKER:
            queue = pending.get(n)
            if queue:
                unit = queue[0]
                unit.members.append((idx, row))
                if len(unit.members) >= n:
                    queue.popleft()
            else:
                problems.append({"kind": "orphan", "idx": idx, "row": row,
                                 "expected": n, "got": 0})
                units.append(_Unit(file_name, [(idx, row)], inferred=False))
            continue
        unit = _Unit(file_name, [(idx, row)])
        units.append(unit)
        if n > 1 and not _is_skip(row):
            pending[n].append(unit)
            open_groups.append(unit)
    for unit in open_groups:
        n = _agg_n(unit.first)
        if len(unit.members) < n:
            unit.inferred = False
            problems.append({"kind": "incomplete", "idx": unit.first_idx,
                             "row": unit.first, "expected": n,
                             "got": len(unit.members), "unit": unit})
    return units, problems


def _effective_target(row: dict, unit_of: Dict[int, _Unit]) -> str:
    """行级有效译文：聚合标记行继承组首行译文。"""
    t = _s(row.get("译文"))
    if t != AGG_MARKER:
        return t
    unit = unit_of.get(id(row))
    return unit.target if unit else ""


# ----------------------------------------------------------------------
# 令牌提取
# ----------------------------------------------------------------------

_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_EN_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "first": 1,
    "second": 2, "third": 3,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}
# 数字可紧贴字母/中文（300x250、W1800、标高154.50、楼梯1），不能靠词边界
_NUMBER_RE = re.compile(r"\d+\.\d+|\.\d+|\d+")
_FRACTION_RE = re.compile(r"(?<![\d/])(\d{1,3})\s*/\s*(\d{1,3})(?![\d/])")
_THOUSANDS_RE = re.compile(r"(?<![\d,])(\d{1,2}(?:,\d{3})+(?:\.\d+)?)(?![\d,])")
_DATE_CN_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
_DATE_SLASH_RE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{2,4})(?![\d/])")
_DATE_ISO_RE = re.compile(r"(?<![\d\-])(\d{4})-(\d{1,2})-(\d{1,2})(?![\d\-])")

_MONTH_NAMES = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7,
    "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12,
    "december": 12,
}
_MON = r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|" \
       r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|" \
       r"Nov(?:ember)?|Dec(?:ember)?)\.?"
# 日期片段识别：编号/比例/尺寸不识别（图号 A-2026-03 靠前置字符排除，
# 1:30、30 days 无年份结构天然不命中）。顺序即优先级，先长后短。
_DATE_PATTERNS = [
    ("cn_full", re.compile(r"(?<!\d)(\d{4})年(\d{1,2})月(\d{1,2})日")),
    ("cn_month", re.compile(r"(?<!\d)(\d{4})年(\d{1,2})月(?!\d)")),
    ("cn_month_rev", re.compile(r"(?<!\d)(\d{1,2})月(\d{4})(?!\d)")),
    ("cn_md", re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})日")),
    ("iso", re.compile(r"(?<![A-Za-z0-9\-/])(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?![\d\-/])")),
    ("mon_dmy", re.compile(rf"(?<!\d)(\d{{1,2}})[\s\-]{_MON}[\s\-]+(\d{{2,4}})(?!\d)",
                           re.IGNORECASE)),
    ("mon_mdy", re.compile(rf"\b{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)",
                           re.IGNORECASE)),
    ("mon_my", re.compile(rf"\b{_MON}\s+(\d{{4}})(?!\d)", re.IGNORECASE)),
    ("mon_md", re.compile(rf"\b{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?![\d,])",
                          re.IGNORECASE)),
    ("num_dmy", re.compile(r"(?<![A-Za-z0-9\-/])(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})(?![\d\-/])")),
    ("ym", re.compile(r"(?<![A-Za-z0-9\-/])(\d{4})-(\d{1,2})(?![\d\-])")),
]


def _full_year(y: int) -> int:
    return y + 2000 if y < 100 else y


def _valid_ymd(y: int, m: int, d: int) -> bool:
    return 1 <= m <= 12 and 1 <= d <= calendar.monthrange(y, m)[1] \
        if 1 <= m <= 12 else False


def _extract_dates(text: str, date_format: Optional[str] = None) -> List[dict]:
    """识别日期片段并解析语义。返回 [{raw, precision, values, ambiguous,
    invalid, fmt}]；values 是可能的 (年,月,日) 元组集合（缺项为 None），
    歧义斜杠日期有两个候选。date_format 如 MM/DD/YYYY、DD/MM/YYYY，
    给定时按约定消歧，不再算歧义。"""
    t = unicodedata.normalize("NFKC", _s(text))
    claimed: List[Tuple[int, int]] = []
    found: List[Tuple[int, dict]] = []

    def _free(start: int, end: int) -> bool:
        return all(end <= a or start >= b for a, b in claimed)

    for kind, pattern in _DATE_PATTERNS:
        for m in pattern.finditer(t):
            if not _free(m.start(), m.end()):
                continue
            g = m.groups()
            values, precision, ambiguous, fmt = set(), "day", False, kind
            if kind == "cn_full":
                y, mo, d = int(g[0]), int(g[1]), int(g[2])
                values = {(y, mo, d)}
            elif kind == "cn_month":
                precision = "month"
                values = {(int(g[0]), int(g[1]), None)}
            elif kind == "cn_month_rev":
                precision = "month"
                values = {(int(g[1]), int(g[0]), None)}
            elif kind == "cn_md":
                precision = "monthday"
                values = {(None, int(g[0]), int(g[1]))}
            elif kind == "iso":
                y, mo, d = int(g[0]), int(g[1]), int(g[2])
                values = {(y, mo, d)}
                fmt = "YYYY-MM-DD"
            elif kind == "mon_dmy":
                y = _full_year(int(g[2]))
                values = {(y, _MONTH_NAMES[g[1].casefold()], int(g[0]))}
                fmt = "DD-Mon-YYYY"
            elif kind == "mon_mdy":
                values = {(int(g[2]), _MONTH_NAMES[g[0].casefold()], int(g[1]))}
                fmt = "Mon DD, YYYY"
            elif kind == "mon_my":
                precision = "month"
                values = {(int(g[1]), _MONTH_NAMES[g[0].casefold()], None)}
                fmt = "Mon YYYY"
            elif kind == "mon_md":
                precision = "monthday"
                values = {(None, _MONTH_NAMES[g[0].casefold()], int(g[1]))}
                fmt = "Mon DD"
            elif kind == "num_dmy":
                a, b, y = int(g[0]), int(g[1]), _full_year(int(g[2]))
                if a > 12 and b <= 12:
                    values, fmt = {(y, b, a)}, "DD/MM/YYYY"
                elif b > 12 and a <= 12:
                    values, fmt = {(y, a, b)}, "MM/DD/YYYY"
                elif a <= 12 and b <= 12:
                    if date_format and date_format.upper().startswith("MM"):
                        values, fmt = {(y, a, b)}, "MM/DD/YYYY（约定）"
                    elif date_format and date_format.upper().startswith("DD"):
                        values, fmt = {(y, b, a)}, "DD/MM/YYYY（约定）"
                    elif a == b:
                        values, fmt = {(y, a, b)}, "DD/MM 或 MM/DD（同值）"
                    else:
                        values = {(y, a, b), (y, b, a)}
                        ambiguous, fmt = True, "DD/MM 或 MM/DD（歧义）"
                else:
                    values = {(y, b, a)}   # 两侧都 >12，非法日期
                    fmt = "DD/MM/YYYY"
            elif kind == "ym":
                y, mo = int(g[0]), int(g[1])
                if not 1 <= mo <= 12:
                    continue               # 2026-13 更像编号，不识别
                precision = "month"
                values = {(y, mo, None)}
                fmt = "YYYY-MM"
            invalid = any(
                (mo is not None and not 1 <= mo <= 12)
                or (d is not None and y is not None
                    and not _valid_ymd(y, mo, d))
                or (d is not None and y is None
                    and not _valid_ymd(2024, mo, d))
                for (y, mo, d) in values)
            claimed.append((m.start(), m.end()))
            found.append((m.start(), {
                "raw": m.group(0), "precision": precision, "values": values,
                "ambiguous": ambiguous, "invalid": invalid, "fmt": fmt,
            }))
    return [d for _, d in sorted(found)]


def _strip_dates(text: str) -> str:
    """把日期片段替换为空格，供 QC-003 数字令牌使用，避免与 QC-017 重复报。"""
    t = unicodedata.normalize("NFKC", _s(text))
    for d in _extract_dates(t):
        t = t.replace(d["raw"], " ", 1)
    return t


def _date_iso(value: Tuple) -> str:
    y, mo, d = value
    if y is not None and mo is not None and d is not None:
        return f"{y}-{mo:02d}-{d:02d}"
    if y is not None and mo is not None:
        return f"{y}-{mo:02d}"
    if mo is not None and d is not None:
        return f"{mo:02d}-{d:02d}"
    return str(value)


def _date_token(year: int, month: int, day: int) -> Tuple[str, int, int, int]:
    if year < 100:
        year += 2000
    return ("date", year, month, day)


def _number_tokens(text: str) -> Counter:
    """数字令牌多重集，等值规范化：.90=0.90、1,000=1000、1/2=0.5。

    日期片段先剔除，由 QC-017 单独核对语义，避免同一问题重复报；
    编号列表 133,134 按两个数字处理，不当千分位。
    """
    out: Counter = Counter()
    t = _strip_dates(text)

    def _take(pattern, make):
        nonlocal t

        def repl(m):
            token = make(m)
            if token is not None:
                out[token] += 1
                return " "
            return m.group(0)
        t = pattern.sub(repl, t)

    def _thousands(m):
        try:
            return Decimal(m.group(1).replace(",", "")).normalize()
        except InvalidOperation:
            return None
    _take(_THOUSANDS_RE, _thousands)

    def _fraction(m):
        a, b = Decimal(m.group(1)), Decimal(m.group(2))
        return (a / b).normalize() if b else None
    _take(_FRACTION_RE, _fraction)

    for m in _NUMBER_RE.finditer(t):
        raw = m.group(0)
        if raw.startswith(".") and m.start() > 0 and t[m.start() - 1].isalpha():
            raw = raw[1:]      # Rev.5 / No.5 是编号，不是小数 .5
        # 负号只认独立出现的（标高 -0.90），编号连字符 A-101 不算负数
        start = m.start()
        if start >= 1 and t[start - 1] in "-−" and (
                start == 1 or t[start - 2] in " \t(:=："):
            raw = "-" + raw
        try:
            out[Decimal(raw).normalize()] += 1
        except InvalidOperation:
            continue
    return out


def _token_label(token) -> str:
    if isinstance(token, tuple) and token and token[0] == "date":
        return f"{token[1]}-{token[2]:02d}-{token[3]:02d}"
    return f"{token.normalize():f}"


def _word_number_tokens(text: str) -> Counter:
    """英文/中文数字词，仅用于防误报（译文把 two 写成 2 不算多出数字）。"""
    out: Counter = Counter()
    t = _s(text).casefold()
    for w, v in _EN_NUM_WORDS.items():
        out[Decimal(v)] += len(re.findall(rf"\b{w}\b", t))
    for ch, v in _CN_NUM.items():
        # 中文数字只认独立量词搭配，避免「一般」「统一」误触发
        out[Decimal(v)] += len(re.findall(
            rf"{ch}(?=[个层台套组处张条根支扇间级档路回次])", _s(text)))
    return +out


_REF_RE = re.compile(
    r"\b(?:refer\s+to|see|ref\.?|reference)\s+"
    r"(?:sheet|drawing|detail|dwg\.?|plan)?\s*(?:no\.?|number|#)?\s*[:\-]?\s*"
    r"([A-Za-z]{0,6}[- ]?\d[A-Za-z0-9._/\-]*)",
    re.IGNORECASE)
_REF_CN_RE = re.compile(r"(?:参见|详见|参考)\s*(?:图纸|图号|图)?\s*[:：]?\s*"
                        r"([A-Za-z]{0,6}[- ]?\d[A-Za-z0-9._/\-]*)")


def _reference_codes(text: str) -> List[str]:
    codes = [m.group(1) for m in _REF_RE.finditer(_s(text))]
    codes += [m.group(1) for m in _REF_CN_RE.finditer(_s(text))]
    return [c.strip(" .,-") for c in codes if c.strip(" .,-")]


def _code_norm(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", code or "").casefold()


# ----------------------------------------------------------------------
# 问题构造
# ----------------------------------------------------------------------

def _issue(rule: str, severity: str, certainty: str, confidence: float,
           file_name: str, source: str, target: str, evidence: str,
           expected: str, action: str, locations: str,
           occurrence_count: int = 1) -> dict:
    seed = "|".join([rule, file_name, _norm(source), _norm(target),
                     evidence, locations])
    return {
        "问题ID": "QC-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10],
        "规则": rule,
        "规则版本": RULE_VERSION,
        "严重程度": severity,
        "确定性": certainty,
        "置信度": round(confidence, 2),
        "文件名": file_name,
        "原文": _display_norm(source),
        "译文": _display_norm(target),
        "证据": evidence,
        "期望": expected,
        "建议动作": action,
        "发生次数": occurrence_count,
        "位置": locations,
        "状态": "open",
    }


# ----------------------------------------------------------------------
# 各规则
# ----------------------------------------------------------------------

def _qc001(file_name: str, rows: List[dict],
           unit_of: Dict[int, _Unit]) -> List[dict]:
    issues = []
    grouped: Dict[Tuple[str, str], List[Tuple[int, dict]]] = defaultdict(list)
    for idx, row in enumerate(rows):
        if _is_skip(row):
            continue
        src = _s(row.get("原文"))
        if not _has_translatable(src) or _is_code_or_dimension(src):
            continue
        target = _effective_target(row, unit_of)
        reason = ""
        if _is_failed(row):
            reason = f"状态为「{_s(row.get('状态'))}」"
        elif not target.strip():
            reason = f"状态为「{_s(row.get('状态'))}」但译文为空"
        elif _norm(target) == _norm(src) and _agg_n(row) == 1:
            reason = "译文与原文完全相同"
        if reason:
            grouped[(_norm(src), reason)].append((idx, row))
    for (src_norm, reason), hits in grouped.items():
        idx, row = hits[0]
        src = _s(row.get("原文"))
        issues.append(_issue(
            "QC-001", _severity_for_text(src), "确定性", 1.0, file_name,
            src, _effective_target(row, unit_of), reason,
            "应译文本有译文并落图", "补译后重新落图",
            "；".join(_location(file_name, i, r) for i, r in hits),
            occurrence_count=len(hits)))
    return issues


def _qc002_qc007(file_name: str, rows: List[dict],
                 unit_of: Dict[int, _Unit]) -> List[dict]:
    """同一原文重复：缩写走 QC-007（疑似），其余走 QC-002（确定性）。

    聚合碎片行原文是整句的一部分，跨组比较会误报，故只看聚合行数=1 的行。
    """
    issues = []
    groups: Dict[str, List[Tuple[int, dict]]] = defaultdict(list)
    for idx, row in enumerate(rows):
        if _is_skip(row) or _agg_n(row) > 1:
            continue
        src = _s(row.get("原文"))
        if _has_translatable(src) and not _is_code_or_dimension(src) \
                or _is_abbreviation(src):
            groups[_norm(src)].append((idx, row))
    for src_norm, hits in groups.items():
        if len(hits) < 2:
            continue
        src = _s(hits[0][1].get("原文"))
        targets = {_norm(_effective_target(r, unit_of))
                   for _, r in hits if _effective_target(r, unit_of).strip()}
        missing = [(i, r) for i, r in hits
                   if not _effective_target(r, unit_of).strip()
                   or _s(r.get("状态")) != _PLACED]
        placed = [(i, r) for i, r in hits if _s(r.get("状态")) == _PLACED]
        locations = "；".join(_location(file_name, i, r) for i, r in hits)
        if _is_abbreviation(src):
            if len(targets) > 1:
                shown = "；".join(sorted(
                    {_display_norm(_effective_target(r, unit_of))
                     for _, r in hits if _effective_target(r, unit_of).strip()}))
                issues.append(_issue(
                    "QC-007", "P1", "疑似", 0.7, file_name, src, shown,
                    f"同一缩写出现 {len(targets)} 种译法（无词库确认状态，"
                    "跨专业多义需人工确认）",
                    "同一文件同一专业内译法统一",
                    "人工确认缩写含义，确认后写入词库",
                    locations, occurrence_count=len(hits)))
            continue
        if len(targets) > 1:
            shown = "；".join(sorted(
                {_display_norm(_effective_target(r, unit_of))
                 for _, r in hits if _effective_target(r, unit_of).strip()}))
            issues.append(_issue(
                "QC-002", "P1", "确定性", 1.0, file_name, src, shown,
                f"同一原文出现 {len(hits)} 处，有 {len(targets)} 种译法",
                "同一原文译法一致（上下文例外需有标记）",
                "统一译法后逐处复查", locations,
                occurrence_count=len(hits)))
        elif placed and missing and len(missing) < len(hits):
            miss_loc = "；".join(_location(file_name, i, r) for i, r in missing)
            issues.append(_issue(
                "QC-002", _severity_for_text(src), "确定性", 1.0, file_name,
                src, _effective_target(placed[0][1], unit_of),
                f"同一原文出现 {len(hits)} 处，仅 {len(placed)} 处已落图，"
                f"{len(missing)} 处未译/未落图（{miss_loc}）",
                "每处出现都译出并落图", "补齐未落图处的译文",
                locations, occurrence_count=len(hits)))
    return issues


def _qc017(file_name: str, unit: _Unit, src: str, target: str,
           source_date_format: Optional[str] = None,
           target_date_format: Optional[str] = None,
           inference_notes: Optional[Tuple[str, str]] = None) -> List[dict]:
    """QC-017 日期语义不一致：先识别片段、解析、规范化 ISO 比语义。

    两侧都歧义且无格式约定（如 03/04/2026 → 04/03/2026）只报疑似
    P1 提示确认格式，不定罪确定性 P0；任一侧可消歧且语义不同报 P0。
    """
    src_dates = _extract_dates(src, source_date_format)
    tgt_dates = _extract_dates(target, target_date_format)
    if not src_dates and not tgt_dates:
        return []
    issues: List[dict] = []

    def add(severity, certainty, confidence, evidence, expected, action):
        issues.append(_issue(
            "QC-017", severity, certainty, confidence, file_name, src,
            target, evidence, expected, action, unit.locations()))

    if len(src_dates) != len(tgt_dates):
        # 精度丢失/虚增：个数相同才谈得上，这里是日期片段增减
        if src_dates and not tgt_dates:
            add("P0", "确定性", 1.0,
                "原文日期 " + "、".join(
                    f"{d['raw']}（{_date_iso(next(iter(d['values'])))}）"
                    for d in src_dates) + "，译文中缺失",
                "译文保留全部日期", "恢复日期后复查")
        elif tgt_dates and not src_dates:
            add("P1", "确定性", 1.0,
                "译文多出日期 " + "、".join(d["raw"] for d in tgt_dates)
                + "，原文无日期",
                "译文不虚构日期", "删除多出日期或人工确认来源")
        else:
            add("P1", "确定性", 1.0,
                f"日期片段个数不一致：原文 {len(src_dates)} 个"
                f"（{'、'.join(d['raw'] for d in src_dates)}），"
                f"译文 {len(tgt_dates)} 个"
                f"（{'、'.join(d['raw'] for d in tgt_dates)}）",
                "日期片段一一对应", "逐个核对日期")
        return issues

    # 范围端点交换：多重集相同但顺序不同
    def _key(d):
        return frozenset(d["values"])
    if len(src_dates) >= 2 \
            and Counter(map(_key, src_dates)) == Counter(map(_key, tgt_dates)) \
            and [_key(d) for d in src_dates] != [_key(d) for d in tgt_dates]:
        add("P1", "确定性", 1.0,
            "日期范围端点顺序交换：原文 "
            + " 至 ".join(d["raw"] for d in src_dates)
            + "，译文 " + " 至 ".join(d["raw"] for d in tgt_dates),
            "起止端点顺序不变", "恢复端点顺序")
        return issues

    for sd, td in zip(src_dates, tgt_dates):
        s_iso = "/".join(sorted(_date_iso(v) for v in sd["values"]))
        t_iso = "/".join(sorted(_date_iso(v) for v in td["values"]))
        base = (f"原文日期 {sd['raw']}（{sd['fmt']} → {s_iso}），"
                f"译文日期 {td['raw']}（{td['fmt']} → {t_iso}）")
        if inference_notes and any(n for n in inference_notes):
            base += "；日期格式推断范围：" + "；".join(
                n for n in inference_notes if n)
        if td["invalid"] and not sd["invalid"]:
            add("P0", "确定性", 1.0, base + "，译文日期不合法",
                f"译文日期合法且等于 {s_iso}", "恢复原日期")
            continue
        if sd["precision"] != td["precision"]:
            # 精度不同：粗精度与细精度前缀一致 = 精度丢失/虚增
            def _prefix(values, precision):
                out = set()
                for (y, mo, d) in values:
                    if precision == "month":
                        out.add((y, mo))
                    elif precision == "monthday":
                        out.add((mo, d))
                    else:
                        out.add((y, mo, d))
                return out
            coarse = "month" if "month" in (sd["precision"], td["precision"]) \
                else "monthday"
            if _prefix(sd["values"], coarse) & _prefix(td["values"], coarse):
                if sd["precision"] == "day":
                    add("P1", "确定性", 1.0,
                        base + "，译文精度丢失（全日期只剩"
                        + ("年月" if coarse == "month" else "月日") + "）",
                        f"译文保留全日期 {s_iso}", "补回具体日期")
                else:
                    add("P1", "确定性", 1.0,
                        base + "，译文精度虚增（原文无具体日期）",
                        f"译文只保留原文精度 {s_iso}",
                        "删除虚构的具体日期")
            else:
                add("P0", "确定性", 1.0, base + "，日期语义不一致",
                    f"译文日期等于 {s_iso}", "恢复原日期")
            continue
        common = sd["values"] & td["values"]
        if common:
            if (sd["ambiguous"] or td["ambiguous"]) \
                    and _norm(sd["raw"]) != _norm(td["raw"]):
                add("P1", "疑似", 0.6,
                    base + "，歧义格式未经足够证据消歧"
                    "（无格式约定，或文件级推断样本不足/有矛盾），"
                    "无法确定是格式转换还是日月互换",
                    "确认来源/目标日期格式约定后判定",
                    "人工确认格式约定，确认后写入项目约定")
            continue
        add("P0", "确定性", 1.0, base + "，日期语义不一致",
            f"译文日期等于 {s_iso}", "恢复原日期")
    return issues


def _qc003_qc004_qc017(file_name: str, units: List[_Unit],
                       source_date_format: Optional[str] = None,
                       target_date_format: Optional[str] = None,
                       inference_notes: Optional[Tuple[str, str]] = None
                       ) -> List[dict]:
    issues = []
    for unit in units:
        if _is_skip(unit.first) or _is_failed(unit.first):
            continue
        src, target = unit.source, unit.target
        if not target.strip() or not src.strip():
            continue
        # QC-017 日期语义（日期片段已从 QC-003 数字令牌中剔除，不重复报）
        issues += _qc017(file_name, unit, src, target,
                         source_date_format, target_date_format,
                         inference_notes)
        # QC-004 图号引用丢失（先查，证据更具体）
        lost_refs = [c for c in _reference_codes(src)
                     if _code_norm(c) not in _code_norm(target)]
        for code in lost_refs:
            issues.append(_issue(
                "QC-004", "P0", "确定性", 1.0, file_name, src, target,
                f"原文引用图号 {code}，译文中缺失",
                f"译文保留引用目标 {code}", "恢复图号后复查",
                unit.locations()))
        # QC-003 数字令牌（数字词互转不算差异）
        src_nums = _number_tokens(src)
        tgt_nums = _number_tokens(target)
        missing = src_nums - tgt_nums - _word_number_tokens(target)
        extra = tgt_nums - src_nums - _word_number_tokens(src)
        if missing or extra:
            parts = []
            if missing:
                parts.append("缺失/改变 " + "、".join(
                    _token_label(k) + (f"×{v}" if v > 1 else "")
                    for k, v in sorted(missing.items(),
                                       key=lambda kv: _token_label(kv[0]))))
            if extra:
                parts.append("多出 " + "、".join(
                    _token_label(k) + (f"×{v}" if v > 1 else "")
                    for k, v in sorted(extra.items(),
                                       key=lambda kv: _token_label(kv[0]))))
            issues.append(_issue(
                "QC-003", "P0", "确定性", 1.0, file_name, src, target,
                "数字令牌不一致：" + "；".join(parts),
                "译文数字与原文等值（.90 可写 0.90，1,000 可写 1000）",
                "核对数字/小数点后修正", unit.locations()))
    return issues


def _looks_like_sentence(text: str) -> bool:
    t = _display_norm(text)
    words = re.findall(r"[A-Za-z]+", t)
    if len(words) >= 4 and _SENTENCE_VERB_RE.search(t):
        return True
    if len(words) >= 7:
        return True
    if len(re.findall(r"[\u4e00-\u9fff]", t)) >= 12:
        return True
    return False


def _qc012(file_name: str, rows: List[dict]) -> List[dict]:
    issues = []
    for idx, row in enumerate(rows):
        if not _is_skip(row):
            continue
        status, reason = _s(row.get("状态")), _s(row.get("原因"))
        if status == "跳过（手动框选）":
            continue                      # 人工明确框选，不报
        src = _s(row.get("原文"))
        if not _looks_like_sentence(src):
            continue
        if _LEGAL_RE.search(src) or _TITLE_FIELD_RE.search(_display_norm(src)):
            continue                      # 版权声明/图签字段合法跳过
        if re.search(r"://|www\.|[\w.]+@[\w.]+", src):
            continue                      # 文件路径/URL/邮箱合法跳过
        if re.fullmatch(r"DO NOT SCALE( THIS DRAWING)?\.?",
                        _display_norm(src), re.IGNORECASE):
            continue                      # 图签固定声明
        if reason == "版权/固定声明" or reason.startswith("说明编号"):
            continue
        if status == "跳过（右侧图框）":
            evidence = "右侧图框区域内的说明性文字被跳过，可能是说明区误判为图签"
            confidence = 0.8
        elif reason in _LEGIT_SKIP_REASONS:
            evidence = f"跳过原因「{reason}」与原文内容类型不匹配（原文为说明性文字）"
            confidence = 0.75
        else:
            evidence = f"说明性文字被跳过，原因「{reason or '未填写'}」无法确认合法"
            confidence = 0.65
        issues.append(_issue(
            "QC-012", _severity_for_text(src), "疑似", confidence, file_name,
            src, "", evidence, "说明文字应译；图签字段才可跳过",
            "人工确认该处是说明区还是图签区，误跳则补译",
            _location(file_name, idx, row)))
    return issues


def _qc015(file_name: str, units: List[_Unit],
           problems: List[dict]) -> List[dict]:
    issues = []
    for unit in units:
        if not unit.is_group or _is_skip(unit.first):
            continue
        bad = [(i, r) for i, r in unit.members
               if _s(r.get("状态")) != _PLACED]
        if bad and unit.inferred:
            bad_loc = "；".join(
                f"{_location(file_name, i, r)}状态「{_s(r.get('状态'))}」"
                for i, r in bad)
            issues.append(_issue(
                "QC-015", "P1", "确定性", 1.0, file_name, unit.source,
                unit.target,
                f"聚合组共 {len(unit.members)} 行，其中 {len(bad)} 行未落图："
                f"{bad_loc}",
                "聚合组每个成员都已译并落图",
                "补齐未落图成员，不要让聚合标记掩盖个体",
                unit.locations(), occurrence_count=len(unit.members)))
    for p in problems:
        row = p["row"]
        if p["kind"] == "orphan":
            evidence = (f"聚合标记行找不到对应的聚合组首行"
                        f"（聚合行数 {p['expected']}），无法确认覆盖")
        else:
            evidence = (f"聚合组应有 {p['expected']} 行，对照表只能反查到 "
                        f"{p['got']} 行，无法确认每个成员都已放置")
        issues.append(_issue(
            "QC-015", "P2", "疑似", 0.6, file_name, _s(row.get("原文")),
            _s(row.get("译文")), evidence,
            "聚合行可反查全部成员及放置状态",
            "核对对照表聚合信息是否完整",
            _location(file_name, p["idx"], row)))
    return issues


# ----------------------------------------------------------------------
# 汇总与对账
# ----------------------------------------------------------------------

def _normalize_files(files) -> List[Tuple[str, List[dict]]]:
    """接受 {文件名: rows} 或 [{name/文件名, rows/table/translation_table}]。"""
    out: List[Tuple[str, List[dict]]] = []
    if isinstance(files, dict):
        items = [{"name": k, "rows": v} for k, v in files.items()]
    else:
        items = list(files or [])
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            name, rows = item
        elif isinstance(item, dict):
            name = item.get("name") or item.get("文件名") or item.get("file_name") or ""
            rows = (item.get("rows") or item.get("table")
                    or item.get("translation_table") or [])
        else:
            continue
        out.append((_s(name) or "未命名图纸", list(rows or [])))
    return out


def _stats_summary(batch_stats: Optional[dict]) -> dict:
    if not batch_stats:
        return {}
    if isinstance(batch_stats.get("summary"), dict):
        return batch_stats["summary"]
    return batch_stats


def _reconcile(summary: dict, stats: dict) -> List[str]:
    """与成本报告对账：对不上指出差异，不静默通过。"""
    diffs: List[str] = []
    if not stats:
        return diffs
    checks = [
        ("文本总数", summary["文本总数"]),
        ("待翻译", summary["应译数"]),
        ("已落图", summary["已放置数"]),
        ("无空位", summary["无空位数"]),
        # 成本报告口径：跳过/预过滤 = 合法跳过 + 翻译失败跳过
        ("跳过/预过滤", summary["合法跳过数"] + summary["翻译失败数"]),
    ]
    for key, qc_val in checks:
        if key in stats and stats[key] is not None:
            try:
                cost_val = int(stats[key])
            except (TypeError, ValueError):
                continue
            if cost_val != qc_val:
                diffs.append(f"{key}：成本报告 {cost_val} ≠ 质检统计 {qc_val}")
    sent = stats.get("唯一送模型")
    if sent is not None:
        try:
            sent = int(sent)
        except (TypeError, ValueError):
            sent = None
        if sent is not None and sent > summary["唯一原文数"]:
            diffs.append(f"唯一送模型 {sent} > 唯一原文数 "
                         f"{summary['唯一原文数']}，口径异常")
    return diffs



def _infer_date_format(rows: List[dict], field: str, side: str):
    """文件级日期格式推断（单侧）：至少 2 个独立无歧义样本同向、
    零矛盾才可作为约定消歧；同一日期重复只算一个样本；有矛盾或
    样本不足一律不推断（歧义日期降疑似），不搞多数票。
    返回 (format_or_None, evidence_note)。"""
    samples = {"DD/MM/YYYY": set(), "MM/DD/YYYY": set()}
    for r in rows:
        text = unicodedata.normalize("NFKC", _s(r.get(field)))
        for m in re.finditer(
                r"(?<![A-Za-z0-9\-/])(\d{1,2})/(\d{1,2})/(\d{2,4})"
                r"(?![\d\-/])", text):
            a, b, y = int(m.group(1)), int(m.group(2)), _full_year(int(m.group(3)))
            if a > 12 and b <= 12:
                samples["DD/MM/YYYY"].add((a, b, y))
            elif b > 12 and a <= 12:
                samples["MM/DD/YYYY"].add((a, b, y))
    dd, mm = len(samples["DD/MM/YYYY"]), len(samples["MM/DD/YYYY"])
    if dd and mm:
        return None, (f"{side}侧证据矛盾（DD/MM 独立样本 {dd} 个、"
                      f"MM/DD 独立样本 {mm} 个），不推断")
    fmt, n = ("DD/MM/YYYY", dd) if dd else ("MM/DD/YYYY", mm)
    if n >= 2:
        return fmt, (f"{side}侧文件级推断 {fmt}：{n} 个独立无歧义样本"
                     "同向、零矛盾")
    if n == 1:
        return None, (f"{side}侧仅 1 个独立无歧义样本（{fmt} 方向），"
                      "低于 2 个门槛，不推断")
    return None, ""


def build_qc_report(files, batch_stats: Optional[dict] = None,
                    source_date_format: Optional[str] = None,
                    target_date_format: Optional[str] = None) -> dict:
    """files: 每文件对照表 rows；batch_stats: 成本报告或其 summary（可选）。

    source/target_date_format 为日期格式约定（如 MM/DD/YYYY），缺失时
    歧义斜杠日期按 QC-017 降级为疑似。返回批次摘要/问题清单/逐文件摘要。
    """
    file_list = _normalize_files(files)
    all_issues: List[dict] = []
    per_file: List[dict] = []
    total = should = translated = placed = legit_skip = failed = no_slot = 0
    unique_sources = set()

    for file_name, rows in file_list:
        units, agg_problems = _infer_units(file_name, rows)
        unit_of = {id(r): u for u in units for _, r in u.members}
        issues: List[dict] = []
        issues += _qc001(file_name, rows, unit_of)
        issues += _qc002_qc007(file_name, rows, unit_of)
        # 文件级日期格式推断：原文/译文两侧分别推断，至少 2 个独立
        # 无歧义样本同向、零矛盾才消歧；不混推、不跨侧套用。
        src_fmt, tgt_fmt = source_date_format, target_date_format
        src_note = tgt_note = ""
        if not src_fmt:
            src_fmt, src_note = _infer_date_format(rows, "原文", "原文")
        if not tgt_fmt:
            tgt_fmt, tgt_note = _infer_date_format(rows, "译文", "译文")
        issues += _qc003_qc004_qc017(file_name, units, src_fmt, tgt_fmt,
                                     (src_note, tgt_note))
        issues += _qc012(file_name, rows)
        issues += _qc015(file_name, units, agg_problems)
        all_issues += issues

        f_total = len(rows)
        f_skip = sum(1 for r in rows if _is_skip(r))
        f_should = f_total - f_skip
        f_placed = sum(1 for r in rows if _s(r.get("状态")) == _PLACED)
        f_translated = sum(
            1 for r in rows if not _is_skip(r)
            and _effective_target(r, unit_of).strip())
        total += f_total
        should += f_should
        placed += f_placed
        translated += f_translated
        legit_skip += f_skip
        failed += sum(1 for r in rows if _is_failed(r))
        no_slot += sum(1 for r in rows if _s(r.get("状态")) == "无空位")
        unique_sources.update(
            _norm(r.get("原文")) for r in rows
            if not _is_skip(r) and _norm(r.get("原文")))
        per_file.append({
            "文件名": file_name, "文本总数": f_total, "应译数": f_should,
            "已译数": f_translated, "已放置数": f_placed,
            "合法跳过数": f_skip,
            "覆盖率": round(f_placed / f_should, 4) if f_should else 1.0,
            "问题数": len(issues),
            "确定性问题数": sum(1 for i in issues if i["确定性"] == "确定性"),
            "疑似问题数": sum(1 for i in issues if i["确定性"] == "疑似"),
        })

    sev = Counter(i["严重程度"] for i in all_issues)
    deterministic = sum(1 for i in all_issues if i["确定性"] == "确定性")
    suspected = len(all_issues) - deterministic
    # 备注不等于判定：查到的问题在处置前一律算未处置，确定性与疑似
    # 分开计数不混报；结论由登记状态现算，不手写。确定性未处置只要
    # 有一条，结论动词就降到未达成，不许用「基本合格」磨平。
    unchecked = max(should - translated, 0)
    if deterministic:
        advice = "未达成：修复确定性问题后交付"
    elif suspected or unchecked:
        advice = "需人工抽查后交付"
    else:
        advice = "可交付"
    summary = {
        "文件数": len(file_list),
        "文本总数": total,
        "应译数": should,
        "已译数": translated,
        "已放置数": placed,
        "合法跳过数": legit_skip,
        "翻译失败数": failed,
        "无空位数": no_slot,
        "覆盖率": round(placed / should, 4) if should else 1.0,
        "唯一原文数": len(unique_sources),
        "唯一送模型": None,
        "问题总数": len(all_issues),
        "确定性问题数": deterministic,
        "疑似问题数": suspected,
        "P0": sev.get("P0", 0), "P1": sev.get("P1", 0),
        "P2": sev.get("P2", 0), "P3": sev.get("P3", 0),
        "每千应译文本问题数": round(len(all_issues) * 1000 / should, 1)
        if should else 0.0,
        "未处置确定性数": deterministic,
        "未处置疑似数": suspected,
        "没查文本数": unchecked,
        "交付建议": advice,
    }
    stats = _stats_summary(batch_stats)
    if stats.get("唯一送模型") is not None:
        try:
            summary["唯一送模型"] = int(stats["唯一送模型"])
        except (TypeError, ValueError):
            pass
    diffs = _reconcile(summary, stats)
    summary["对账差异"] = diffs
    summary["对账状态"] = ("未提供成本报告" if not stats
                           else "对账不一致" if diffs else "对账一致")
    if diffs and not deterministic:
        summary["交付建议"] = "需人工抽查后交付"
    # 结论句不可拆：判定词与三数绑在同一句，转述丢数按未判定读。
    summary["交付结论"] = (
        f"{summary['交付建议']}"
        f"（未处置确定性{deterministic}条、未处置疑似{suspected}条、"
        f"没查文本{unchecked}条、应译总数{should}条；"
        f"对账：{summary['对账状态']}）")

    order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    all_issues.sort(key=lambda i: (order.get(i["严重程度"], 9),
                                   i["规则"], i["文件名"], i["位置"]))
    return {"summary": summary, "issues": all_issues, "files": per_file}


# ----------------------------------------------------------------------
# CSV 输出
# ----------------------------------------------------------------------

def qc_issues_to_csv(issues: Sequence[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=ISSUE_COLUMNS, extrasaction="ignore")
    w.writeheader()
    for issue in issues or []:
        w.writerow({k: issue.get(k, "") for k in ISSUE_COLUMNS})
    return buf.getvalue()


def qc_report_to_csv(report: dict) -> str:
    """质检报告 CSV：批次摘要 → 对账 → 问题清单（调用方以 utf-8-sig 写出）。"""
    s = report.get("summary") or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["批量交付质检报告（第一期）"])
    if s.get("交付结论"):
        w.writerow(["交付结论", s["交付结论"]])
    for key in ["文件数", "文本总数", "应译数", "已译数", "已放置数",
                "合法跳过数", "翻译失败数", "无空位数", "覆盖率",
                "唯一原文数", "唯一送模型", "问题总数", "确定性问题数",
                "疑似问题数", "未处置确定性数", "未处置疑似数",
                "没查文本数", "P0", "P1", "P2", "P3",
                "每千应译文本问题数", "交付建议", "对账状态"]:
        w.writerow([key, "" if s.get(key) is None else s.get(key, "")])
    for diff in s.get("对账差异") or []:
        w.writerow(["对账差异", diff])
    w.writerow([])
    w.writerow(["逐文件摘要"])
    file_cols = ["文件名", "文本总数", "应译数", "已译数", "已放置数",
                 "合法跳过数", "覆盖率", "问题数", "确定性问题数", "疑似问题数"]
    w.writerow(file_cols)
    for f in report.get("files") or []:
        w.writerow([f.get(k, "") for k in file_cols])
    w.writerow([])
    w.writerow(["问题清单"])
    buf.write(qc_issues_to_csv(report.get("issues") or []))
    return buf.getvalue()
