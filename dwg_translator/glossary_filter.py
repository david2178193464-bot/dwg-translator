# -*- coding: utf-8 -*-
"""共享词库入库过滤：只收短的通用工程术语，拦客户/项目专属词条。

背景：共享词库默认开启，公司员工翻译时贡献新术语，命中复用省 token、
统一译法。但共享词库会同步到 GitHub 且网页所有人可见，所以入库前必须
过滤：设备位号、尺寸规格、合同/项目/图纸编号、文件路径、长句、专名
特征、纯数字/代码串一律不入库，并给出原因分类供统计/报告，不静默丢弃。

两条入库路径都必须走这里：
- app.py 翻译后自动贡献（经 core.auto_add_glossary 的候选再过滤）；
- glossary_patch.sync_shared_upload 网页手动上传术语文件。

纯函数、无第三方依赖，可离线单测。
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# 原因分类（报告/统计用，顺序即判定优先级的大致顺序）
REASON_PATH = "文件路径/链接"
REASON_CODE = "纯数字/代码串"
REASON_DIMENSION = "尺寸规格"
REASON_TAG = "设备位号/编号"
REASON_DOC_NO = "合同/项目/图纸编号"
REASON_PROPER = "客户/项目专名特征"
REASON_SENTENCE = "长句/整段说明"
REASON_FORMAT = "格式异常"

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LETTER_RE = re.compile(r"[A-Za-z\u4e00-\u9fff]")

# 通用标准代码白名单：长得像编号但其实是通用术语，手动上传不要误杀
_GENERIC_CODE_RE = re.compile(
    r"^(?:IP\d{2}|IK\d{2}|C\d{2}|M\d{1,2}|R\d{3}[A-Z]?|"
    r"DN\d+|PN\d+|SCH\d+|ASTM|ASME|ISO|GB|BS|EN|DIN|JIS)$",
    re.IGNORECASE,
)

# 文件路径 / 链接 / 邮箱 / 文件名
_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|https?://|www\.|@[\w.-]+\.[A-Za-z]{2,}|"
    r"\.(?:dwg|dxf|pdf|xlsx?|docx?|csv|txt|json|zip|png|jpe?g)\b|"
    r"(?:^|[\s\"'(])/(?:home|users|tmp|var|etc|root|mnt|data)/)",
    re.IGNORECASE,
)
# 尺寸规格：900X600 / 500x400 / 12MM / Ø100 / W=100 / 100 THICK / 3/4" 等
_DIMENSION_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*[xX×]\s*\d+"
    r"|^[ØøΦ]?\s*\d+(?:\.\d+)?\s*(?:mm|cm|m|inch|in|\"|″|')"
    r"|\b\d+(?:\.\d+)?\s*(?:mm|cm)\b"
    r"|\b[WHDL]\s*=\s*\d+"
    r"|^\d+\s*(?:thick|thk)\b"
    r"|\bDN\s?\d+\b"
    r"|\b\d+\s*/\s*\d+\s*(?:\"|inch|in)\b)",
    re.IGNORECASE,
)
# 通用灭火剂代号白名单：IG-541 / FM-200 等是通用术语，不是设备位号
_GENERIC_AGENT_RE = re.compile(r"\b(?:IG-541|FM-200|NOVEC\s?1230|HFC-227EA)\b", re.IGNORECASE)
# 设备位号/编号：AHU-01 / P-101 / FD-01 / AHU-RF-01 / 句中夹带的同类标记
_TAG_RE = re.compile(r"\b[A-Z]{1,6}(?:[-_][A-Z0-9]+)*[-_]\d{1,4}[A-Z]?\b")
# 无分隔符位号：AHU01 / FCU2（白名单通用代码除外，见 _GENERIC_CODE_RE）
_TAG_NOSPLIT_RE = re.compile(r"^[A-Z]{2,6}\d{1,4}[A-Z]?$")
# 房间/楼层/分区编号：ROOM 101 / CORRIDOR 1 / LEVEL 2 / ZONE 3
_ROOM_NO_RE = re.compile(
    r"^(?:ROOM|CORRIDOR|LEVEL|FLOOR|ZONE|AREA|BLOCK|TOWER|BUILDING|"
    r"STAIR|RISER|SHAFT|GRID|AXIS|BAY)\s+\d+[A-Z]?$",
    re.IGNORECASE,
)
# 合同/项目/图纸编号：带编号关键词，或长混合代码串（3HASA13-...-82003、ABC-2026-001）
# 编号关键词必须带具体值才拦（DOCUMENT NO 本身是通用图签词，不拦）
_DOC_KEYWORD_RE = re.compile(
    r"\b(?:CONTRACT|PROJECT|DRAWING|DWG|JOB|REF|DOCUMENT|DOC|PO|"
    r"REQUISITION|TENDER)\s*(?:NO\.?|NUMBER|#|ID)\s*[:：]?\s*"
    r"(?=[A-Z0-9_-]*\d)[A-Z0-9][A-Z0-9_-]*",
    re.IGNORECASE,
)
_LONG_CODE_RE = re.compile(
    r"^(?=[A-Z0-9_-]*\d)(?=[A-Z0-9_-]*[A-Z])"
    r"[A-Z0-9]{2,}(?:[-_][A-Z0-9]{2,}){2,}$"
)
_YEAR_CODE_RE = re.compile(r"\b(?:19|20)\d{2}[-_/]\d+\b")
_DATE_RE = re.compile(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b|\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b")
_PHONE_RE = re.compile(r"(?:\+\d{1,3}[\s-]?)?(?:\d[\s-]?){7,}\d")
# 专名特征：公司/机构后缀、客户/业主/项目名类标记
_PROPER_RE = re.compile(
    r"(?:\b(?:LTD\.?|LLC|INC\.?|CORP\.?|COMPANY|GROUP\s+HOLDINGS)\b"
    r"|\b(?:CLIENT|PROJECT|SITE|LOCATION|OWNER|EMPLOYER)\s*[:：]\s*\S)",
    re.IGNORECASE,
)
_PROPER_ZH_RE = re.compile(r"(?:有限公司|集团公司|客户名称|项目名称|工程名称|业主单位|建设单位)[:：]")
# 句子特征：情态/指令动词 + 较长，或句末标点
_SENTENCE_WORD_RE = re.compile(
    r"\b(?:shall|must|should|will|provide|install|ensure|refer|see|note that|"
    r"in accordance|as per|as shown|unless otherwise|prior to|"
    r"contractor shall|to be)\b",
    re.IGNORECASE,
)

_MAX_SRC_LEN = 48        # 英文术语最长字符（PENDENT SPRINKLER HEAD INSTALLATION=35）
_MAX_SRC_WORDS = 6
_MAX_DST_LEN = 24        # 中文译文最长字符
_MAX_ZH_SRC_LEN = 16     # 中文作原文时（手动上传中英颠倒）


def _sides(src: str, dst: str) -> Tuple[str, str]:
    """返回 (英文侧, 中文侧)；无法区分时按原样返回。"""
    s, d = (src or "").strip(), (dst or "").strip()
    if _CJK_RE.search(s) and not _CJK_RE.search(d):
        return d, s
    return s, d


def classify_term(src: str, dst: str, manual: bool = False) -> Optional[str]:
    """判定一条术语能否进共享词库。能进返回 None，被拦返回原因分类。

    manual=True 表示员工主动上传：放宽长度与缩略语（常见工程术语/缩略语
    不误杀），但位号/尺寸/编号/路径/专名照样拦。
    """
    s_raw, d_raw = (src or "").strip(), (dst or "").strip()
    if not s_raw or not d_raw:
        return REASON_FORMAT
    en, zh = _sides(s_raw, d_raw)
    both = f"{s_raw} {d_raw}"

    # 路径/链接/邮箱/文件名：任一侧命中即拦
    if _PATH_RE.search(both) or "\\" in both:
        return REASON_PATH
    # 尺寸规格优先于代码串判定（300MM 应归尺寸而非代码）
    if _DIMENSION_RE.search(s_raw) or _DIMENSION_RE.search(d_raw):
        return REASON_DIMENSION
    # 纯数字/符号/代码串：没有字母也没有汉字，或两侧完全相同且含数字
    if not _LETTER_RE.search(s_raw) or not _LETTER_RE.search(d_raw):
        return REASON_CODE
    if s_raw.upper() == d_raw.upper() and re.search(r"\d", s_raw):
        return REASON_CODE
    if re.fullmatch(r"[\d\s.,:%°+\-/=<>#*]+", s_raw) or re.fullmatch(
            r"[\d\s.,:%°+\-/=<>#*]+", d_raw):
        return REASON_CODE

    en_up = en.upper()
    # 合同/项目/图纸编号（先于位号判定，长代码串归此类）
    if (_DOC_KEYWORD_RE.search(en) or _YEAR_CODE_RE.search(both)
            or _DATE_RE.search(both) or _LONG_CODE_RE.match(en_up.replace(" ", ""))):
        return REASON_DOC_NO
    # 设备位号/编号：AHU-01、句中 FD-01、ROOM 101、无分隔符 AHU01
    if _TAG_RE.search(_GENERIC_AGENT_RE.sub("", en_up)) or _ROOM_NO_RE.match(en_up):
        return REASON_TAG
    if _TAG_NOSPLIT_RE.match(en_up) and not _GENERIC_CODE_RE.match(en_up):
        return REASON_TAG
    if re.search(r"(?:位号|编号|合同号|项目号|图号)[:：]?\s*[A-Za-z0-9]", zh):
        return REASON_DOC_NO
    # 专名特征
    if _PROPER_RE.search(en) or _PROPER_ZH_RE.search(zh):
        return REASON_PROPER
    # 长句/整段：词数、长度、句子动词、句末标点
    words = en.split()
    max_words = _MAX_SRC_WORDS + (2 if manual else 0)
    max_len = _MAX_SRC_LEN + (12 if manual else 0)
    max_dst = _MAX_DST_LEN + (8 if manual else 0)
    if len(words) > max_words or len(en) > max_len or len(zh) > max_dst:
        return REASON_SENTENCE
    if _CJK_RE.search(s_raw) and len(s_raw) > _MAX_ZH_SRC_LEN + (8 if manual else 0):
        return REASON_SENTENCE
    if re.search(r"[。；;.!?！？]\s*$", zh) and len(zh) > 8:
        return REASON_SENTENCE
    if len(words) >= 4 and _SENTENCE_WORD_RE.search(en):
        return REASON_SENTENCE
    # 格式异常：无空格超长连写（OCR 粘连）、怪字符、电话号码串
    if ":" in en or "：" in en:
        return REASON_FORMAT
    if not manual and "/" in en:
        return REASON_FORMAT
    if " " not in en and len(en) > 20:
        return REASON_FORMAT
    if re.search(r"[<>@$%^*~`|]", both):
        return REASON_FORMAT
    if _PHONE_RE.search(en) and len(re.sub(r"\D", "", en)) >= 8:
        return REASON_CODE
    return None


def filter_glossary_dict(pairs: Dict[str, str], manual: bool = False
                         ) -> Tuple[Dict[str, str], List[Dict[str, str]]]:
    """过滤 dict 形式术语。返回 (保留 dict, 被拦清单[{src,dst,reason}])。"""
    kept: Dict[str, str] = {}
    rejected: List[Dict[str, str]] = []
    for src, dst in (pairs or {}).items():
        reason = classify_term(str(src), str(dst), manual=manual)
        if reason is None:
            kept[str(src)] = str(dst)
        else:
            rejected.append({"src": str(src), "dst": str(dst), "reason": reason})
    return kept, rejected


def filter_glossary_pairs(pairs: Sequence[Tuple[str, str]], manual: bool = False
                          ) -> Tuple[List[Tuple[str, str]], List[Dict[str, str]]]:
    """过滤 [(原文, 译文)] 形式术语。返回 (保留 list, 被拦清单)。"""
    kept: List[Tuple[str, str]] = []
    rejected: List[Dict[str, str]] = []
    for pair in pairs or []:
        if not pair or len(pair) < 2:
            continue
        src, dst = str(pair[0]), str(pair[1])
        reason = classify_term(src, dst, manual=manual)
        if reason is None:
            kept.append((src, dst))
        else:
            rejected.append({"src": src, "dst": dst, "reason": reason})
    return kept, rejected


def rejection_summary(rejected: Iterable[Dict[str, str]]) -> Dict[str, int]:
    """被拦原因计数，如 {'设备位号/编号': 3, '尺寸规格': 2}。"""
    return dict(Counter(r.get("reason", REASON_FORMAT) for r in rejected or []))


def format_rejection_summary(rejected: Iterable[Dict[str, str]]) -> str:
    """一行中文汇总，如「过滤 5 条（设备位号/编号 3、尺寸规格 2）」；无被拦返回 ''。"""
    rejected = list(rejected or [])
    if not rejected:
        return ""
    parts = "、".join(f"{k} {v}" for k, v in
                       sorted(rejection_summary(rejected).items(), key=lambda x: -x[1]))
    return f"过滤 {len(rejected)} 条（{parts}）"
