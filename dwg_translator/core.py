# -*- coding: utf-8 -*-
"""
工程图纸翻译核心内核（PDF / DXF 共用）
=====================================
移植自两个开源项目验证过的设计：
- 数字占位符保护、术语记忆库、返回校验：ru-drawing-cn-annotator
  (https://github.com/iZHENGjy/ru-drawing-cn-annotator)
- 三级字号适配、QA 清单：InSituCAD
  (https://github.com/u1366383566-cmd/InSituCAD)

本模块不依赖 PDF/DXF 具体库，只做：配置校验、文本过滤、占位符、
翻译调用、记忆库、排版避让、QA 统计。供命令行和 Streamlit 同时调用。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import requests

_USAGE_LOCK = threading.Lock()
_USAGE = {"api_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

# 同一缓存文件的保存串行化：多任务并发 save 时读-合并-替换必须互斥，
# 否则后写者会覆盖先写者刚落盘的条目。
_MEMORY_SAVE_LOCKS: Dict[str, threading.Lock] = {}
_MEMORY_SAVE_LOCKS_GUARD = threading.Lock()


def _memory_save_lock(path: str) -> threading.Lock:
    key = os.path.abspath(path)
    with _MEMORY_SAVE_LOCKS_GUARD:
        return _MEMORY_SAVE_LOCKS.setdefault(key, threading.Lock())


def reset_usage() -> None:
    """每次处理文件前清零 token 统计。"""
    with _USAGE_LOCK:
        _USAGE.update({"api_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})


def record_usage(usage: Optional[dict]) -> None:
    """累加一次 API 调用的 token 用量（火山方舟返回的 usage 字段）。"""
    if not isinstance(usage, dict):
        return
    with _USAGE_LOCK:
        _USAGE["api_calls"] += 1
        _USAGE["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
        _USAGE["completion_tokens"] += int(usage.get("completion_tokens") or 0)
        _USAGE["total_tokens"] += int(usage.get("total_tokens") or 0)


def get_usage() -> Dict[str, int]:
    with _USAGE_LOCK:
        return dict(_USAGE)

# ----------------------------------------------------------------------
# 默认配置（白名单基准：越界自动回退，防止调参把程序改崩）
# ----------------------------------------------------------------------
DEFAULT_CONFIG: Dict = {
    # API
    "volc_api_key": "",
    "volc_endpoint_id": "",
    "volc_base_url": "https://ark.cn-beijing.volces.com/api/v3",
    "api_timeout": 120,
    "api_max_retries": 3,
    "max_texts_per_request": 8,
    "concurrency": 4,   # 同时发出的批次数（并发提速）
    # 翻译
    "profession": "建筑工程",
    "output_suffix": "_翻译版",
    "glossary": {},
    "cache_path": "",
    # 排版（PDF 用 pt，DXF 用相对比例）
    "font_height_ratio": 0.8,
    "min_font_size": 6.0,
    "max_font_size": 10.0,
    "dxf_min_font_ratio": 0.55,   # DXF 缩字下限 = 原文字高 × 该比例
    "text_gap": 1.5,
    # DXF
    "skip_layers": {
        "DEFPOINTS", "DIM", "DIMENSION", "AXIS", "TITLE",
        "BORDER", "HATCH", "FRAME", "TABLE", "REVISION",
    },
    "translate_mode": "auto",   # auto 自动识别位置（附近找空位+自动缩小） / replace / above / right
    "direction": "en2zh",       # en2zh 英译中 / zh2en 中译英
    "domain": "drawing",        # drawing 工程图纸 / document 通用文档
    "include_block_text": True,
    "avoid_lines": True,
    # PDF
    "font_path": "",   # 留空自动查找（Windows 用系统字体，云端用项目自带 fonts/）
    "font_name": "SimHei",
    "font_size_ratio": 0.7,
    "page_margin": 16,
    "text_color": (0.0, 0.0, 0.75),
    "exclude_right_ratio": 0.0,   # 右侧忽略区域比例（0=全图都翻，标题栏想跳过可调大）
    "ocr_mode": "auto",           # PDF：auto 自动兜底 / force 强制整页 OCR / off 关闭
    "use_ocr_fallback": True,
    "ai_review": True,            # 翻译完 AI 复核修补未通过质检的条目
    "ai_plan": True,              # 翻译前先让 AI 看整张图，规划哪些该翻、哪些跳过
    "visual_review": True,        # 翻译完视觉审核小 Agent：检查版面美观并打分
    "visual_auto_fix": True,      # 视觉审核发现问题时自动微调（缩小/挪开重叠、回拉越界）
    "price_input_per_m": 3.2,     # 接入点模型单价：输入 元/百万 tokens（可自行修改）
    "price_output_per_m": 16.0,   # 接入点模型单价：输出 元/百万 tokens
}

# ----------------------------------------------------------------------
# 中文字体定位：兼容 Windows 本机 / Linux 云端（Streamlit Community Cloud）
# 优先顺序：配置指定 → 项目自带 fonts/ → 常见系统字体
# ----------------------------------------------------------------------
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUNDLED_FONT = os.path.join(_PROJECT_ROOT, "fonts", "NotoSansCJKsc-Regular.otf")
_SYSTEM_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
]


_LATIN_SYSTEM_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
]


def resolve_latin_font_path(preferred: str = "") -> str:
    """英文译文字体：优先 Arial / DejaVuSans，找不到时退回 CJK 字体（也含拉丁字形）。"""
    for p in [preferred, *_LATIN_SYSTEM_FONT_CANDIDATES]:
        if p and os.path.isfile(p):
            return p
    return resolve_font_path("")


def resolve_font_path(preferred: str = "") -> str:
    """返回第一个存在的中文字体路径，找不到返回空串。"""
    for p in [preferred, *_SYSTEM_FONT_CANDIDATES, BUNDLED_FONT]:
        if p and os.path.isfile(p):
            return p
    return ""


# 数值参数允许范围（白名单）
_NUM_RANGES = {
    "api_timeout": (30, 600),
    "api_max_retries": (0, 5),
    "max_texts_per_request": (1, 20),
    "concurrency": (1, 8),
    "price_input_per_m": (0.0, 1000.0),
    "price_output_per_m": (0.0, 1000.0),
    "font_height_ratio": (0.5, 1.2),
    "dxf_min_font_ratio": (0.3, 1.0),
    "min_font_size": (3.0, 20.0),
    "max_font_size": (3.0, 24.0),
    "text_gap": (0.5, 10.0),
    "page_margin": (0.0, 50.0),
    "exclude_right_ratio": (0.0, 0.9),
}
_INT_KEYS = {"max_texts_per_request", "api_max_retries", "concurrency"}


def validate_config(config: Dict) -> Dict:
    """参数校验：非法类型/越界自动回退默认值，防止调参改崩程序。"""
    cfg = DEFAULT_CONFIG.copy()
    if isinstance(config, dict):
        cfg.update({k: v for k, v in config.items() if k in DEFAULT_CONFIG})

    for key, (lo, hi) in _NUM_RANGES.items():
        try:
            value = float(cfg[key])
            cfg[key] = int(value) if key in _INT_KEYS else value
            cfg[key] = max(lo, min(hi, cfg[key]))
        except (TypeError, ValueError):
            cfg[key] = DEFAULT_CONFIG[key]

    if cfg["translate_mode"] not in {"replace", "above", "right", "auto"}:
        cfg["translate_mode"] = "auto"
    if cfg.get("direction") not in {"en2zh", "zh2en"}:
        cfg["direction"] = "en2zh"
    if cfg.get("domain") not in {"drawing", "document"}:
        cfg["domain"] = "drawing"
    if "visual_review" not in cfg:
        cfg["visual_review"] = DEFAULT_CONFIG["visual_review"]
    if "visual_auto_fix" not in cfg:
        cfg["visual_auto_fix"] = DEFAULT_CONFIG["visual_auto_fix"]
    if cfg.get("ocr_mode") not in {"auto", "force", "off"}:
        cfg["ocr_mode"] = "auto"
    if not cfg.get("use_ocr_fallback", True) and cfg.get("ocr_mode") == "auto":
        cfg["ocr_mode"] = "off"
    if not isinstance(cfg["skip_layers"], (set, list, tuple)):
        cfg["skip_layers"] = DEFAULT_CONFIG["skip_layers"]
    cfg["skip_layers"] = {str(x).upper() for x in cfg["skip_layers"]}
    if not isinstance(cfg["glossary"], dict):
        cfg["glossary"] = {}
    return cfg


# ----------------------------------------------------------------------
# 文本过滤 + 制图符号解码
# ----------------------------------------------------------------------
_STATIC_CODE_RE = re.compile(r"^[A-Za-z]{0,3}[\d.\-/:*×ΦφØø°]*\d[\d.\-/:*×ΦφØø°]*$")
_SKIP_PATTERNS = [
    r"copyright", r"all rights reserved", r"^scale\s*:",
    r"^drawing\s+no\.?\s*:", r"^revision\s*:", r"^date\s*:",
    r"^checked\s+by\s*:", r"^drawn\s+by\s*:", r"^approved\s+by\s*:",
    r"^reference\s+file\s*:", r"^www\.", r"@",
]

_DXF_CODE_MAP = {"%%d": "°", "%%c": "Ø", "%%p": "±"}
_DXF_TOGGLE_RE = re.compile(r"%%[uUoOkK]", re.IGNORECASE)
_DXF_UNICODE_RE = re.compile(r"\\U\+([0-9A-Fa-f]{4})")


def clean_dxf_text(text: str) -> str:
    """解码 DXF 里的 %%d/%%c/%%p 符号、\\U+XXXX 转义，去掉 %%u 等开关码。"""
    s = (text or "").strip()
    for k, v in _DXF_CODE_MAP.items():
        s = s.replace(k, v).replace(k.upper(), v)
    s = _DXF_TOGGLE_RE.sub("", s)
    try:
        s = _DXF_UNICODE_RE.sub(lambda m: chr(int(m.group(1), 16)), s)
    except Exception:  # noqa: BLE001
        pass
    return re.sub(r"\s+", " ", s).strip()


# 图纸编号 / 图号：如 RUM-20-MAG-P-DRW-HAC-004（OCR 可能把 - 认成 —）
_DRAWING_NO_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Z0-9\-—–]*\d)(?=[A-Z0-9\-—–]*[A-Z])"
    r"[A-Z]{1,5}(?:[-—–][A-Z0-9]+){2,}(?![A-Za-z0-9])")
_SHEET_NO_RE = re.compile(r"(?<![A-Za-z0-9])SH\d{1,3}(?![A-Za-z0-9])")
_TITLE_FIELD_RE = re.compile(
    r"^(?:PROJECT|PROJECT\s+(?:COMPANY|NAME)|STATUS|SCALE|DATE|REV\.?|TITLE|SIZE|"
    r"PAGE(?:\s*NO\.?)?|DRAWING\s+NO\.?|CONTRACT\s*NO\.?|EPC\s+CONTRACTOR|"
    r"OWNERS?\s+ENGINEERING|DEVELOPERS?|DESIGNER|OFFTAKER|DESIGNED(?:\s+BY)?|"
    r"CHECKED(?:\s+BY)?|APPROVED(?:\s+BY)?|DOCUMENT\s+OWNER)$", re.IGNORECASE)


def strip_drawing_codes(text: str) -> str:
    """去掉图纸编号/图幅号（RUM-xx-xxx / SH01），只留下需要翻译的描述文字。"""
    s = clean_dxf_text(text)
    s = _DRAWING_NO_RE.sub(" ", s)
    s = _SHEET_NO_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -—–_,;:")
    return s


_TITLE_FIELD_ZH_RE = re.compile(
    r"^(?:设计|校对|审核|批准|审定|日期|比例|图号|图幅|版次|版本|项目名称|工程名称|"
    r"建设单位|设计单位|施工单位|公司|签名|专业|阶段|图名|共\s*\d+\s*页|第\s*\d+\s*页)$")


def _should_translate_zh(text: str) -> bool:
    """中译英：只翻译含汉字的描述文字；纯数字/代号/图号/图签固定字段跳过。"""
    s = clean_dxf_text(text)
    if not s:
        return False
    t = strip_drawing_codes(s)
    if not t or not re.search(r"[\u4e00-\u9fff]", t):
        return False
    if _TITLE_FIELD_ZH_RE.match(t.strip()):
        return False
    # 去掉汉字后只剩数字/符号/单位（如 "DN100"、"2024年"）→ 不翻译
    if not re.sub(r"[\d\s.,×xXΦφØø°º%/\\\-—+()\[\]{}:;：，。、]|DN|PN|mm|m|kW|kV|V|Hz", "", t):
        return False
    return True


def should_translate(text: str, direction: str = "en2zh") -> bool:
    """判断一条文字是否需要翻译。纯数字/代号/图号/图签字段跳过。"""
    if direction == "zh2en":
        return _should_translate_zh(text)
    text = clean_dxf_text(text)
    if not text:
        return False
    # 整条只有图纸编号（如 RUM-20-MAG-P-DRW-HAC-004 SH01）：不翻译
    t = strip_drawing_codes(text)
    if not t:
        return False
    if re.fullmatch(r"[\d\s.,×xXΦφØø°º%/\\\-—+()\[\]{}:;]+", t):
        return False
    if _STATIC_CODE_RE.fullmatch(t):
        return False
    if re.fullmatch(r"[A-Z]{1,8}[-_]?\d+[A-Z0-9_-]*", t):
        return False
    # 全大写字母数字代号（SA106GR.B / B16.11 / TP02 / DN7200 / N1 等）：不翻译
    if re.fullmatch(r"[A-Z0-9][A-Z0-9.\-#/]*", t) and re.search(r"\d", t):
        return False
    # 纯大写短代号（FL / BW / SW / PT 等）：不翻译
    if re.fullmatch(r"[A-Z]{1,3}[.\-]?", t):
        return False
    # 拆成词后只剩代号/数字（如 "1 SA106GR.B"、"N1 20\""）：没有可翻译的英文词
    toks = re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-#/]*", t)
    meaningful = [
        w for w in toks
        if not (re.search(r"\d", w) and re.fullmatch(r"[A-Z0-9][A-Z0-9.\-#/]*", w))
    ]
    if not meaningful or all(len(w) <= 1 for w in meaningful):
        return False
    if any(re.search(p, t, re.IGNORECASE) for p in _SKIP_PATTERNS):
        return False
    # 图签栏固定字段（公司/项目/签名/日期/比例/图号等）：不翻译，避免整片图签被翻乱
    if _TITLE_FIELD_RE.match(t):
        return False
    return bool(re.search(r"[A-Za-z]", t)) and len(t) > 1


def looks_static(text: str) -> bool:
    """纯数字/尺寸/代号判定：不翻译，但作为不可侵犯的排版障碍。"""
    t = (text or "").strip()
    return bool(t and _STATIC_CODE_RE.fullmatch(t))


def estimate_width(text: str, height: float) -> float:
    """按字高估算文本宽度：中文全角=字高，英文/数字=0.58×字高，空格更窄。"""
    w = 0.0
    for c in text or "":
        if ord(c) > 127:
            w += height
        elif c == " ":
            w += height * 0.3
        else:
            w += height * 0.58
    return max(w, height)


# ----------------------------------------------------------------------
# 数字占位符保护（移植自 ru 项目 engine/tm.py）
# ----------------------------------------------------------------------
# 前导小数点必须进占位符：「.90 x 2.50m」曾因点在占位符外被模型丢掉译成 90
_NUM_RE = re.compile(r"(?<![A-Za-z0-9])\.\d+(?:[.,]\d+)*|\d+(?:[.,]\d+)*")
_PH_RE = re.compile(r"⟨(\d+)⟩")


def protect_numbers(text: str) -> Tuple[str, List[str]]:
    """把数字替换为占位符，返回 (占位后文本, 原始数字列表)。"""
    nums: List[str] = []

    def _rep(m: re.Match) -> str:
        nums.append(m.group(0))
        return f"⟨{len(nums)}⟩"

    return _NUM_RE.sub(_rep, text), nums


def restore_numbers(translation: str, nums: List[str]) -> str:
    """把占位符还原成原始数字；占位符对不上的原样保留。"""
    def _rep(m: re.Match) -> str:
        idx = int(m.group(1)) - 1
        return nums[idx] if 0 <= idx < len(nums) else m.group(0)

    return _PH_RE.sub(_rep, translation)


def missing_placeholders(src_key: str, zh: str) -> List[str]:
    """校验译文里的占位符和原文一致；返回对不上的占位符编号列表。"""
    want = sorted(_PH_RE.findall(src_key))
    got = sorted(_PH_RE.findall(zh or ""))
    return [x for x in want if x not in got]


_EN_NUM_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14",
    "fifteen": "15", "sixteen": "16", "seventeen": "17", "eighteen": "18",
    "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40",
    "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80",
    "ninety": "90", "hundred": "100", "half": "0.5", "single": "1",
    "double": "2", "triple": "3", "once": "1", "twice": "2",
    # 月份名译成数字月份是合理数字（June 2022 → 2022年6月），不算擅加；
    # 建筑详图册 Base Build 清单曾因此被 QA 整组误杀（多出数字 6）
    "january": "1", "february": "2", "march": "3", "april": "4",
    "may": "5", "june": "6", "july": "7", "august": "8",
    "september": "9", "october": "10", "november": "11", "december": "12",
    "jan": "1", "feb": "2", "mar": "3", "apr": "4", "jun": "6",
    "jul": "7", "aug": "8", "sep": "9", "sept": "9", "oct": "10",
    "nov": "11", "dec": "12",
}


def strip_stray_latin(zh: str, src: str) -> str:
    """清掉译文里多出的拉丁字母噪声（原文没有、模型/OCR 混进来的，如 '各面开孔内EA JING'）。"""
    if not zh:
        return zh
    src_up = (src or "").upper()

    def _repl(m):
        tok = m.group(0)
        return tok if tok.upper() in src_up else ""

    out = re.sub(r"[A-Za-z]{2,}", _repl, zh)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out or zh


def extra_numbers(zh: str, src: str) -> List[str]:
    """译文里出现了原文没有的数字（模型擅自加数字），返回多余数字列表。"""
    allowed = set()
    for n in _NUM_RE.findall(src or ""):
        n = n.replace(",", ".")
        allowed.add(n)
        if n.startswith("."):
            allowed.add("0" + n)  # .90 译成 0.90 是合理写法
        elif n.startswith("0."):
            allowed.add(n[1:])
    # 原文的英文数词（TWO NOS. / ONE BAR）翻成 "2 个 / 1 根" 是合理数字，不算擅加
    for w in re.findall(r"[A-Za-z]+", (src or "").lower()):
        if w in _EN_NUM_WORDS:
            allowed.add(_EN_NUM_WORDS[w])
    return sorted({n.replace(",", ".") for n in _NUM_RE.findall(zh or "")} - allowed)


# ----------------------------------------------------------------------
# 术语记忆库（JSON 落盘：同一短语全项目译法统一，重跑零成本）
# ----------------------------------------------------------------------
def glossary_for_direction(glossary: Optional[Dict], direction: str = "en2zh") -> Dict[str, str]:
    """术语表方向归一：en2zh 按英文=中文；zh2en 自动反转为 中文=英文（兼容用户仍按英文=中文填写）。"""
    out: Dict[str, str] = {}
    if not isinstance(glossary, dict):
        return out
    for k, v in glossary.items():
        k, v = str(k).strip(), str(v).strip()
        if not k or not v:
            continue
        if direction == "zh2en":
            k_has_cn = bool(re.search(r"[\u4e00-\u9fff]", k))
            v_has_cn = bool(re.search(r"[\u4e00-\u9fff]", v))
            if not k_has_cn and v_has_cn:
                k, v = v, k
        out[k] = v
    return out


class TranslationMemory:
    def __init__(self, path: str = "", glossary: Optional[Dict] = None, direction: str = "en2zh"):
        self.path = path
        self.direction = direction
        self._lock = threading.Lock()
        self.data: Dict[str, str] = {}
        self.glossary: Dict[str, str] = {}
        norm_gl = glossary_for_direction(glossary, direction)
        if norm_gl:
            for k, v in norm_gl.items():
                self.glossary[self._key(k)] = v
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    loaded = json.load(f)
                self.data = loaded if isinstance(loaded, dict) else {}
            except Exception:
                self.data = {}

    @staticmethod
    def _key(text: str) -> str:
        return re.sub(r"\s+", " ", (text or "").strip().upper())

    def _data_key(self, text: str) -> str:
        # 缓存文件在英译中/中译英之间共用同一路径，键必须带方向，
        # 否则同一原文在两个方向会互相命中错误译文。
        return f"{self.direction}\x00{self._key(text)}"

    def lookup(self, text: str) -> Optional[str]:
        k = self._key(text)
        if k in self.glossary:
            return self.glossary[k]
        hit = self.data.get(self._data_key(text))
        if hit is not None:
            return hit
        # 旧版缓存键不带方向（历史数据以英译中为主），仅英译中回退读取，
        # 中译英不读旧键，避免把英译中译文当成中译英结果。
        if self.direction == "en2zh":
            legacy = self.data.get(k)
            if legacy is not None:
                # 命中旧键时顺手迁移为带方向的新键并删旧键，避免两套键长期共存
                with self._lock:
                    self.data[self._data_key(text)] = legacy
                    self.data.pop(k, None)
            return legacy
        return None

    def remember(self, text: str, translation: str) -> None:
        if not translation:
            return
        with self._lock:
            self.data[self._data_key(text)] = translation

    def save(self) -> None:
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            with _memory_save_lock(self.path), self._lock:
                # 合并磁盘上其他任务/会话刚写入的条目，避免整文件覆盖丢失；
                # 本实例的条目优先。写临时文件后原子替换，防并发写坏缓存。
                merged: Dict[str, str] = {}
                if os.path.isfile(self.path):
                    try:
                        with open(self.path, encoding="utf-8") as f:
                            on_disk = json.load(f)
                        if isinstance(on_disk, dict):
                            merged.update(on_disk)
                    except Exception:
                        pass
                merged.update(self.data)
                # 已迁移为带方向键的旧键不再保留（磁盘合并会把旧键带回来）
                for old_key in [k for k in merged if "\x00" not in k]:
                    if f"en2zh\x00{old_key}" in merged:
                        merged.pop(old_key, None)
                self.data = merged
                snapshot = json.dumps(merged, ensure_ascii=False, indent=1)
                tmp_path = f"{self.path}.tmp{os.getpid()}.{threading.get_ident()}"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(snapshot)
                os.replace(tmp_path, self.path)
        except Exception:
            pass


# ----------------------------------------------------------------------
# API 调用 + 返回校验
# ----------------------------------------------------------------------
def _build_prompt(texts: List[str], profession: str, glossary: Dict,
                  direction: str = "en2zh", domain: str = "drawing",
                  strict_numbers: bool = False) -> str:
    if domain == "document":
        target = "英文" if direction == "zh2en" else "简体中文"
        gloss_lines = "\n".join(f"{k} = {v}" for k, v in glossary.items())
        parts = [
            f"你是专业翻译，请把以下文档内容准确、通顺地翻译成{target}。",
            "保持原文语义完整、语气与专业术语一致；数字、单位、专有名词缩写、标点和符号保持原意，不得新增或篡改数字。",
            "译文中用 ⟨1⟩ ⟨2⟩ 等占位符代表数字，位置和数量必须与原文一致。",
            "如果原文已经含有目标语言文字（如中文文档里的英文专名），保留不译。",
            "翻译要适合放入原文档版式：尽量简洁，不要扩写成原文没有的解释。",
            "严格按编号输出「编号. 译文」，不要解释、不要额外编号，每个编号都要有对应译文。",
        ]
        if gloss_lines:
            parts.append(f"术语统一按下表，不得自创：\n{gloss_lines}")
        parts.append("\n待翻译内容：\n")
        parts += [f"{i + 1}. {t}" for i, t in enumerate(texts)]
        return "\n".join(parts)
    if direction == "zh2en":
        gloss_lines = "\n".join(f"{k} = {v}" for k, v in glossary.items())
        parts = [
            f"你是资深{profession}工程翻译，按国际工程图纸标注习惯把中文图纸内容译成英文。",
            "数字、单位、尺寸、符号、图号、代号（如 DN100、PN16、Φ）原样保留，不得改动或新增数字。",
            "译文中用 ⟨1⟩ ⟨2⟩ 占位符代表数字，位置和数量必须与原文一致。",
            "译文简洁规范：短标注用英文工程名词短语并尽量全大写（如 给水管→WATER SUPPLY PIPE、平面图→PLAN）；"
            "完整句子/多行说明译成通顺专业的英文句子，句首大写。",
            "结合所属专业的工程语境意译，避免中式英语（如 家庭娱乐中心=FAMILY ENTERTAINMENT CENTER，"
            "游乐设施=AMUSEMENT EQUIPMENT，给排水=WATER SUPPLY AND DRAINAGE，强电=ELECTRICAL，暖通=HVAC）。",
            "原文来自 CAD 文字层，可能有断行或多余空格，请按通顺语义理解后翻译。",
            "公司名、人名、地址、纯代号直接保留原文或返回空；列入待翻译的说明文字都要给出译文。",
            "常见标题栏术语固定译法：剖面图=SECTION/SECTIONS，立面图=ELEVATION/ELEVATIONS，平面图=PLAN，"
            "施工图阶段=ISSUED FOR CONSTRUCTION，设计图纸=DESIGN DRAWING，图纸名称=DRAWING TITLE，"
            "设计阶段=DESIGN PHASE，分区=DISTRICT，图名=DRAWING TITLE，总说明=GENERAL NOTES。",
            "只输出英文译文，严格按编号输出「编号. 译文」，不要解释、不要额外编号。",
        ]
        if gloss_lines:
            parts.append(f"术语统一按下表，不得自创：\n{gloss_lines}")
        parts.append("\n待翻译内容：\n")
        parts += [f"{i + 1}. {t}" for i, t in enumerate(texts)]
        return "\n".join(parts)

    gloss_lines = "\n".join(f"{k} = {v}" for k, v in glossary.items())
    parts = [
        f"你是资深{profession}工程翻译，按国内工程图纸标注习惯英译中。",
        "数字、单位、尺寸、符号、图号、代号原样保留，不得改动或新增数字。",
        "译文中用 ⟨1⟩ ⟨2⟩ 占位符代表数字，位置和数量必须与原文一致。",
        "译文简洁：短标注用工程短语，完整句子/多行说明请译成通顺专业的中文句子。",
        "结合所属专业的工程语境意译，不要生硬字面直译（如娱乐/游乐建筑里 ATTRACTION 指游乐设施/游乐区而非“吸引力”，"
        "MARQUEE=雨篷，PORTAL=门廊，FOH=前场；FEC 是项目专名，保留 FEC 不展开）。",
        "原文来自 CAD 文字层，单词可能被多余空格或断行拆开（如 IN F ROM=IN FROM、TAN K=TANK、ROA D=ROAD），"
        "请按正确拼写理解后翻译，不要把拆开的字母逐段直译。",
        "公司名、人名、地址、纯代号直接保留原文或返回空；列入待翻译的说明文字都要给出译文。",
        "常见标题栏术语固定译法：SECTION/SECTIONS=剖面图，ELEVATION/ELEVATIONS=立面图，PLAN/PLANS=平面图，"
        "ISSUED FOR CONSTRUCTION=施工图阶段，DESIGN DRAWING=设计图纸，DRAWING TITLE=图纸名称，PHASE=设计阶段，"
        "DISTRICT=分区，DESCRIPTION=图名，GENERAL NOTES=总说明。",
        "严格按编号输出「编号. 译文」，不要解释、不要额外编号。",
    ]
    if strict_numbers:
        parts.append("【重试要求】上一版译文数字与原文对不上。本次必须逐字保留全部数字、"
                     "编号、日期和占位符 ⟨n⟩，不得新增、删除或改动任何数字；"
                     "英文月份可译为数字月份（如 June→6月），其余数字一律照抄。")
    if gloss_lines:
        parts.append(f"术语统一按下表，不得自创：\n{gloss_lines}")
    parts.append("\n待翻译内容：\n")
    parts += [f"{i + 1}. {t}" for i, t in enumerate(texts)]
    return "\n".join(parts)


def _parse_answer(content: str) -> Dict[int, str]:
    got: Dict[int, str] = {}
    for line in (content or "").splitlines():
        m = re.match(r"^\s*(\d+)\s*[.、:：]\s*(.*)$", line)
        if m:
            got[int(m.group(1))] = m.group(2).strip()
    return got


def translate_batch(
    texts: List[str],
    config: Dict,
    memory: Optional[TranslationMemory] = None,
    lenient: bool = False,
) -> Tuple[List[str], List[str]]:
    """
    批量翻译。返回 (译文列表, 问题清单)。
    - 命中记忆库直接返回；
    - 未命中走 API，编号不全/占位符对不上/多出数字 → QA 兜底链：
      1) 单条严格数字重试一次；2) 拆组逐段翻译；3) 仍失败则接受译文
      并在问题清单标「QA警告」（对照表同步标注），不再静默整组丢弃；
      译文为空才保留空值并明确计入问题清单。
    - 指数退避重试（网络/编号不完整）。
    """
    cfg = validate_config(config)
    problems: List[str] = []
    results: List[str] = [""] * len(texts)
    direction = cfg.get("direction", "en2zh")
    prompt_glossary = glossary_for_direction(cfg.get("glossary") or {}, direction)
    headers = {
        "Authorization": f"Bearer {cfg['volc_api_key']}",
        "Content-Type": "application/json",
    }

    def _api_call(protected: List[str], strict: bool = False) -> Dict[int, str]:
        """一次批量 API 调用（含退避重试），返回 {编号: 译文}，失败返回 {}。"""
        last_err: Optional[Exception] = None
        answer: Dict[int, str] = {}
        for attempt in range(cfg["api_max_retries"] + 1):
            try:
                payload = {
                    "model": cfg["volc_endpoint_id"],
                    "messages": [{
                        "role": "user",
                        "content": _build_prompt(protected, cfg["profession"],
                                                 prompt_glossary, direction,
                                                 cfg.get("domain", "drawing"),
                                                 strict_numbers=strict),
                    }],
                    "temperature": 0.1,
                    "max_tokens": 2048,
                }
                resp = requests.post(
                    cfg["volc_base_url"].rstrip("/") + "/chat/completions",
                    headers=headers, json=payload, timeout=cfg["api_timeout"],
                )
                resp.raise_for_status()
                rj = resp.json()
                record_usage(rj.get("usage"))
                content = rj["choices"][0]["message"]["content"] or ""
                answer = _parse_answer(content)
                if set(range(1, len(protected) + 1)).issubset(answer.keys()):
                    return answer
                raise ValueError("API 返回编号不完整")
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < cfg["api_max_retries"]:
                    time.sleep(2 ** attempt)
        if last_err is not None and not answer:
            problems.append(f"API 翻译失败：{last_err}")
        return answer

    def _validate(zh: str, src_protected: str, nums: List[str],
                  orig: str) -> Tuple[bool, str, str]:
        """校验一条译文。返回 (是否通过, 还原后译文, 失败原因)。"""
        zh = (zh or "").strip()
        if not zh:
            return False, "", "译文为空"
        bad_ph = missing_placeholders(src_protected, zh)
        if bad_ph:
            return False, restore_numbers(zh, nums), f"占位符缺失 {bad_ph}"
        restored = restore_numbers(zh, nums)
        extra = extra_numbers(restored, orig)
        if extra and not lenient:
            return False, restored, f"译文多出数字 {extra}"
        if direction == "en2zh":
            restored = strip_stray_latin(restored, orig)
        else:
            restored = re.sub(r"\s{2,}", " ", restored).strip()
        return True, restored, ""

    def _translate_one(orig: str, strict: bool = False) -> Tuple[bool, str, str]:
        """单条翻译+校验（QA 重试/拆组用）。"""
        protected, nums = protect_numbers(orig)
        answer = _api_call([protected], strict=strict)
        return _validate(answer.get(1, ""), protected, nums, orig)

    # 1. 先查记忆库
    todo_idx: List[int] = []
    for i, t in enumerate(texts):
        cached = memory.lookup(t) if memory else None
        if cached is not None:
            results[i] = cached
        else:
            todo_idx.append(i)

    if not todo_idx:
        return results, problems

    # 2. 带占位符保护送 API
    protected: List[str] = []
    nums_list: List[List[str]] = []
    for i in todo_idx:
        p, nums = protect_numbers(texts[i])
        protected.append(p)
        nums_list.append(nums)

    answer = _api_call(protected)
    if not answer:
        return results, problems

    # 3. 逐条校验 + 还原数字；失败进 QA 兜底链，不直接丢弃
    failed: List[Tuple[int, str, str]] = []  # (orig_idx, 候选译文, 失败原因)
    for local, orig_idx in enumerate(todo_idx, start=1):
        ok, zh, why = _validate(answer.get(local, ""), protected[local - 1],
                                nums_list[local - 1], texts[orig_idx])
        if ok:
            results[orig_idx] = zh
            if memory:
                memory.remember(texts[orig_idx], zh)
        else:
            failed.append((orig_idx, zh, why))

    for orig_idx, candidate, why in failed:
        orig = texts[orig_idx]
        # 兜底 1：单条严格数字重试
        ok, zh, why2 = _translate_one(orig, strict=True)
        if ok:
            results[orig_idx] = zh
            if memory:
                memory.remember(orig, zh)
            continue
        candidate = zh or candidate
        why = why2 or why
        # 兜底 2：拆组逐段（聚合段落按项目符号/分号拆开逐条译）
        segments = [s.strip() for s in re.split(r"\s+(?=\*)\s*|;\s+", orig) if s.strip()]
        if len(segments) > 1:
            seg_zh: List[str] = []
            seg_ok = True
            for seg in segments:
                ok_s, zh_s, _ = _translate_one(seg, strict=True)
                if not ok_s:
                    ok_s, zh_s, _ = _translate_one(seg, strict=True)
                if not ok_s or not zh_s:
                    seg_ok = False
                    break
                seg_zh.append(zh_s)
            if seg_ok:
                results[orig_idx] = " ".join(seg_zh)
                if memory:
                    memory.remember(orig, results[orig_idx])
                continue
        # 兜底 3：接受候选译文并标 QA 警告；无候选才明确失败
        if candidate:
            results[orig_idx] = candidate
            problems.append(
                f"QA警告（已接受译文，请人工核对{why}）：{orig!r}")
        else:
            problems.append(
                f"[{orig_idx + 1}] 翻译失败（保留原文，{why}）：{orig!r}")

    if memory:
        memory.save()
    return results, problems


def split_batches(items: List, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def auto_add_glossary_with_report(new_pairs: Dict[str, str], glossary_path: str,
                                  limit: int = 300):
    """
    从「原文 → 译文」里挑出像专业术语的短词，并入自动术语表
    glossary_auto.json（app.py 随后把新增术语并入共享词库同步 GitHub）。

    入库前统一走 glossary_filter 过滤：只收短的通用工程术语，设备位号/
    尺寸/合同项目编号/路径/长句/专名等客户专属词条一律不入库。
    返回 (本次新增术语 dict, 被过滤清单 [{src, dst, reason}])，供统计展示，
    不静默丢弃。
    """
    def _is_term_shape(src: str, zh: str) -> bool:
        """像术语的形状（短、非句子）；位号/尺寸等在此不拦，交给过滤分类。"""
        s = (src or "").strip()
        z = (zh or "").strip()
        if not s or not z or len(z) > 16 or len(s) > 45:
            return False
        words = s.split()
        if not (1 <= len(words) <= 4):
            return False
        if re.search(r"[\u4e00-\u9fff]", s):
            return False
        if re.search(r"[.,;!?()\[\]{}" + '"' + "“”]", s):
            return False
        low = " " + s.lower() + " "
        for bad in (" shall ", " must ", " may ", " will ", " is ", " are ", " be ",
                    " to ", " and ", " of ", " for ", " with ", " the ", " this ", " that "):
            if bad in low:
                return False
        caps = sum(1 for w in words if w.isupper() or (w[:1].isupper()))
        return caps >= max(1, int(len(words) * 0.6 + 0.999))

    candidates: Dict[str, str] = {}
    for src, zh in (new_pairs or {}).items():
        if not isinstance(src, str) or not isinstance(zh, str):
            continue
        if _is_term_shape(src, zh):
            candidates[src.strip().upper()] = zh.strip()

    # 已有确定性缩略语表覆盖的词不自动学习（不是外泄风险，静默跳过不计过滤）
    try:
        from .text_pipeline import abbreviations_for_profession
        known_abbr = abbreviations_for_profession("")
        candidates = {k: v for k, v in candidates.items() if k not in known_abbr}
    except Exception:
        pass

    from .glossary_filter import filter_glossary_dict
    added, rejected = filter_glossary_dict(candidates)
    if not added or not glossary_path:
        return added, rejected

    data: Dict[str, str] = {}
    if os.path.isfile(glossary_path):
        try:
            with open(glossary_path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    fresh: Dict[str, str] = {}
    for k, v in added.items():
        if k not in data and len(data) < limit:
            data[k] = v
            fresh[k] = v
    try:
        os.makedirs(os.path.dirname(os.path.abspath(glossary_path)), exist_ok=True)
        with open(glossary_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return fresh, rejected


def auto_add_glossary(new_pairs: Dict[str, str], glossary_path: str,
                      limit: int = 300) -> Dict[str, str]:
    """兼容旧接口：只返回本次新增术语（过滤逻辑见 _with_report 版）。"""
    fresh, _rejected = auto_add_glossary_with_report(new_pairs, glossary_path, limit)
    return fresh

def translate_batches_parallel(batches: List[List[str]], config: Dict,
                               memory: Optional[TranslationMemory] = None,
                               on_done: Optional[callable] = None
                               ) -> Tuple[List[List[str]], List[str]]:
    """
    多批并发翻译（同时发 concurrency 条请求，明显快于串行）。
    返回 (与 batches 对齐的译文列表, 问题清单)。on_done(已完成批数, 总批数, 本批条数) 在主线程回调。
    """
    cfg = validate_config(config)
    results: List[List[str]] = [[] for _ in batches]
    problems: List[str] = []
    if not batches:
        return results, problems

    workers = max(1, min(cfg["concurrency"], len(batches)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {ex.submit(translate_batch, list(b), cfg, memory): i
                   for i, b in enumerate(batches)}
        for done_n, fut in enumerate(as_completed(fut_map), 1):
            i = fut_map[fut]
            try:
                tr, prob = fut.result()
            except Exception as e:  # noqa: BLE001
                tr, prob = [""] * len(batches[i]), [f"批次异常：{e}"]
            results[i] = tr
            problems.extend(prob)
            if on_done:
                try:
                    on_done(done_n, len(batches), len(batches[i]))
                except Exception:
                    pass
    return results, problems


# ----------------------------------------------------------------------
# 排版避让 + 字号分级
# ----------------------------------------------------------------------
@dataclass
class Box:
    x0: float
    y_bottom: float
    x1: float
    y_top: float

    def overlaps(self, other: "Box", tolerance: float = 0.0) -> bool:
        return not (
            self.x1 <= other.x0 + tolerance or self.x0 >= other.x1 - tolerance
            or self.y_top <= other.y_bottom + tolerance
            or self.y_bottom >= other.y_top - tolerance
        )


def fit_font_size(natural: float, min_f: float, max_f: float) -> float:
    """三级适配第 1 级：把自然字号夹到 [下限, 上限]。"""
    return max(min_f, min(max_f, natural))


def shrink_step(fs: float, min_f: float, factor: float = 0.85) -> float:
    """三级适配第 2/3 级：等比缩小，不到可读下限就停。"""
    return max(min_f, fs * factor)


def _auto_candidates(block: Box, text_width: float, h: float, gap: float,
                     allow_left: bool = True):
    """自动排版候选位置：优先原文正下方（与原文水平居中对齐），其次上方，
    再右侧/左侧兜底。房间标签等居中标注若优先放右侧，译文会跨墙落进
    相邻房间（实测 MECHANICAL PLANT ROOM 译文右移 71 落入 CORRIDOR 1），
    故下方/上方候选限制横向位移：译文中心不得超出原文水平范围外扩
    一个字高，避免滑进相邻标注区域。下方被风量行等占住时靠碰撞检测
    自动改选上方/右侧（放不下时外层会继续缩小字号重试）。"""
    step_y = max(h * 0.95, gap * 0.8)
    step_x = max(text_width * 0.28, h * 1.6, gap * 2.0)
    # 右侧/左侧兜底的纵向滑动保留大范围：层高标注等右侧空间被占时
    # 需要上下滑几行才有空位（样本 GROUND LEVEL 靠上滑 4 步落图）
    shifts = [0.0, step_y, -step_y, 2 * step_y, -2 * step_y,
              3 * step_y, -3 * step_y, 4 * step_y, -4 * step_y,
              6 * step_y, -6 * step_y]
    center_x = (block.x0 + block.x1) / 2.0
    centered_x = center_x - text_width / 2.0
    max_center_shift = (block.x1 - block.x0) / 2.0 + h

    def _capped(x: float) -> bool:
        return abs((x + text_width / 2.0) - center_x) <= max_center_shift + 1e-9

    # 下方/上方的横向候选：居中优先，其次左对齐、右对齐，再小步滑动
    xs = [centered_x, block.x0, block.x1 - text_width]
    for k in (1, 2, 3, 4):
        xs.append(centered_x + k * step_x)
        xs.append(centered_x - k * step_x)
    xs = [x for x in xs if _capped(x)]

    cands = []
    # 1) 正下方（居中对齐原文中心）
    for x in xs:
        cands.append((x, block.y_bottom - gap - h))
    # 2) 正上方（居中对齐原文中心）
    for x in xs:
        cands.append((x, block.y_top + gap + h * 0.2))
    # 3) 右侧
    for dy in shifts:
        cands.append((block.x1 + gap, block.y_bottom + dy))
    # 4) 左侧（如果允许）
    if allow_left:
        for dy in shifts:
            cands.append((block.x0 - gap - text_width, block.y_bottom + dy))
    # 去重保序
    out = []
    seen = set()
    for x, y in cands:
        k = (round(x, 4), round(y, 4))
        if k not in seen:
            seen.add(k)
            out.append((x, y))
    return out


def find_slot(
    block: Box,
    text_width: float,
    font_size: float,
    page_w: float,
    page_h: float,
    obstacles: List[Box],
    placed: List[Box],
    gap: float,
    margin: float,
    prefer: str = "right",
    allow_left: bool = True,
    bounds: Optional[Tuple[float, float, float, float]] = None,
) -> Optional[Tuple[float, float, Box]]:
    """
    找落点：按 prefer 指定首选方向，其余方向依次兜底。
    边界外、压原文障碍、压已放译文都跳过。返回 (x, baseline, 落点矩形)。
    prefer="auto" 时在原文四周滑动找空白位置（放不下时外层会缩小字号再找）。
    allow_left=False 时不往原文左侧硬塞（右侧说明栏/图签区左侧就是图面，硬塞会把译文甩到别的图上）。
    """
    h = font_size
    right = (block.x1 + gap, block.y_bottom)
    below = (block.x0, block.y_bottom - gap - h)
    above = (block.x0, block.y_top + gap + h * 0.2)
    left = (block.x0 - gap - text_width, block.y_bottom)

    if prefer == "auto":
        candidates = _auto_candidates(block, text_width, h, gap, allow_left=allow_left)
    elif allow_left:
        order = {"right": [right, below, above, left],
                 "above": [above, right, below, left],
                 "below": [below, right, above, left]}
        candidates = order.get(prefer, order["right"])
    else:
        order = {"right": [right, below, above],
                 "above": [above, right, below],
                 "below": [below, right, above]}
        candidates = order.get(prefer, order["right"])

    for x, baseline in candidates:
        box = Box(x, baseline - h * 0.2, x + text_width, baseline + h * 0.8)
        bx0, by0, bx1, by1 = bounds if bounds else (0.0, 0.0, page_w, page_h)
        if box.x0 < bx0 + margin or box.x1 > bx1 - margin:
            continue
        if box.y_bottom < by0 + margin or box.y_top > by1 - margin:
            continue
        if any(box.overlaps(o) for o in obstacles):
            continue
        if any(box.overlaps(p) for p in placed):
            continue
        return x, baseline, box
    return None


# ----------------------------------------------------------------------
# QA 报告（实证清单：不漏、不压、数字对得上）
# ----------------------------------------------------------------------
@dataclass
class QAReport:
    total: int = 0
    unique: int = 0
    translated: int = 0
    skipped: int = 0
    placed: int = 0
    no_slot: int = 0
    problems: List[str] = field(default_factory=list)
    extra: Dict = field(default_factory=dict)

    def add_problem(self, msg: str) -> None:
        self.problems.append(msg)

    def summary(self) -> Dict:
        return {
            "待翻译": self.total,
            "去重后唯一文本": self.unique,
            "已翻译": self.translated,
            "跳过/空译文": self.skipped,
            "已落图": self.placed,
            "无空位": self.no_slot,
            "问题条数": len(self.problems),
            "问题清单": self.problems,
        }

    def text(self) -> str:
        s = self.summary()
        lines = [f"{k}: {v}" for k, v in s.items() if k != "问题清单"]
        if self.problems:
            lines.append("问题清单:")
            lines += [f"  - {p}" for p in self.problems]
        return "\n".join(lines)
