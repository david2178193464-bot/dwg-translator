# -*- coding: utf-8 -*-
"""DXF 翻译优化补丁（运行时挂载，不改原 dxf_backend.py）。

本次优化：
1. 修复左侧长说明块被 `copyright` 全文匹配误跳过的问题：仅独立的版权短句/版权声明才跳过；
2. 长说明 MTEXT 按段落拆分翻译，并在原位替换为中文；英文原实体移到独立备份图层
   `EN_ORIGINAL_BACKUP`（关闭状态，可在 CAD 中打开图层对照），避免长文本自动找空位失败/叠字；
3. 整图翻译右侧图签时，只翻译关键内容（项目名、图名、阶段/状态、修订说明等）并原位替换，
   固定字段、公司信息、地址、版权声明、图号、日期等保持原文，避免图签被逐条译文挤乱。

P0 流水线（text_pipeline）：
4. 去重只省 API 调用：同一原文译文应用到每一处出现位置并分别落图；
5. 相邻对齐的多行碎片先聚合为完整短语/段落再翻译，长段落原位整段落图；
6. 专业缩略语确定性译法 + 术语表清洗，同一缩写不许多种译法；
7. 设备编号/路径/日期/尺寸等预过滤并记录跳过原因，统计口径对齐，
   产出原文→译文对照表（含跳过清单）；
8. 模型空间译文落点约束在所属图纸空间视口的模型范围内，不溢进图签。
"""

from __future__ import annotations

import os
import re
import shutil
from typing import Dict, List, Optional, Tuple

import ezdxf

from . import core
from . import dxf_backend as db
from .core import (
    Box, QAReport, TranslationMemory, clean_dxf_text, estimate_width,
    strip_drawing_codes, validate_config,
)
from .text_pipeline import (
    aggregate_items, classify_skip, containing_viewport,
    deterministic_translation, find_numbering_markers, has_numbering_marker,
    is_right_zone_content, sanitize_glossary,
    viewport_model_rects,
)

EN_BACKUP_LAYER = "EN_ORIGINAL_BACKUP"
ZH_BACKUP_LAYER = "ZH_ORIGINAL_BACKUP"

# 只在这些固定字段标签附近取值作为图签“关键内容”候选
_KEY_TITLE_LABELS = {
    "PROJECT", "PROJECT TITLE", "PROJECT NAME",
    "DRAWING TITLE", "TITLE", "DESCRIPTION",
    "PHASE", "STATUS", "STAGE", "TYPE",
    "REVISION", "REVISION DESCRIPTION",
}

_KEY_STATUS_RE = re.compile(
    r"^(?:"
    r"ISSUED\s+FOR\s+(?:CONSTRUCTION|APPROVAL|REVIEW|INFORMATION|TENDER|BID|AUTHORIZATION|PERMIT|RECORD)"
    r"|(?:FOR\s+)?(?:CONSTRUCTION|APPROVAL|REVIEW|INFORMATION|TENDER|BID|AUTHORIZATION|PERMIT)"
    r"|(?:DESIGN|SHOP|CONSTRUCTION|TENDER|BID|PRELIMINARY|CONCEPT|SCHEMATIC|DETAILED|AS[- ]BUILT|RECORD)"
    r"\s+(?:DRAWING|DESIGN|STAGE|PHASE)"
    r"|DESIGN\s+DRAWING|SHOP\s+DRAWING|AS[- ]BUILT\s+DRAWING|IFC|IFA|IFR|IFI|IFB|IFP"
    r")$", re.IGNORECASE,
)

# 除版权/联系方式外的原有跳过规则（保留原逻辑；版权/联系方式改为短文本独立判断）
_OTHER_SKIP_PATTERNS = [
    r"^scale\s*:",
    r"^drawing\s+no\.?\s*:", r"^revision\s*:", r"^date\s*:",
    r"^checked\s+by\s*:", r"^drawn\s+by\s*:", r"^approved\s+by\s*:",
    r"^reference\s+file\s*:",
]


def _should_translate(text: str, direction: str = "en2zh") -> bool:
    """增强版待翻译判断：长说明中出现 copyright 不再整块误杀。"""
    if direction == "zh2en":
        return core.should_translate(text, direction)
    s = clean_dxf_text(text)
    if not s:
        return False
    t = strip_drawing_codes(s)
    if not t:
        return False
    if re.fullmatch(r"[\d\s.,×xXΦφØø°º%/\\\-—+()\[\]{}:;]+", t):
        return False
    if core._STATIC_CODE_RE.fullmatch(t):
        return False
    if re.fullmatch(r"[A-Z]{1,8}[-_]?\d+[A-Z0-9_-]*", t):
        return False
    if re.fullmatch(r"[A-Z0-9][A-Z0-9.\-#/]*", t) and re.search(r"\d", t):
        return False
    if re.fullmatch(r"[A-Z]{1,3}[.\-]?", t):
        return False
    toks = re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-#/]*", t)
    meaningful = [
        w for w in toks
        if not (re.search(r"\d", w) and re.fullmatch(r"[A-Z0-9][A-Z0-9.\-#/]*", w))
    ]
    if not meaningful or all(len(w) <= 1 for w in meaningful):
        return False
    # 版权/联系方式：只有“独立短句/短行”才跳过；长说明里夹带 copyright/@/www 不跳过整块
    if len(t) <= 400 and re.search(r"^\s*(?:copyright\b|©|all\s+rights\s+reserved\b)", t, re.IGNORECASE):
        return False
    if len(t) <= 180 and not re.search(r"[\r\n]", t) and re.search(r"(?:all\s+rights\s+reserved|www\.|@)", t, re.IGNORECASE):
        return False
    if any(re.search(p, t, re.IGNORECASE) for p in _OTHER_SKIP_PATTERNS):
        return False
    if core._TITLE_FIELD_RE.match(t):
        return False
    return bool(re.search(r"[A-Za-z]", t)) and len(t) > 1


def _norm_label(text: str) -> str:
    s = clean_dxf_text(text or "").strip().upper()
    s = re.sub(r"\s+", " ", s).strip(":：")
    return s


def _looks_like_field_label(text: str) -> bool:
    s = _norm_label(text)
    if not s:
        return False
    if s in _KEY_TITLE_LABELS:
        return True
    if core._TITLE_FIELD_RE.match(s):
        return True
    raw = clean_dxf_text(text or "").strip()
    return raw.endswith(":") or raw.endswith("：")


def _layout_bounds(items: List[dict]) -> Dict[str, Tuple[float, float]]:
    ext: Dict[str, Tuple[float, float]] = {}
    for it in items:
        b = it["box"]
        name = it.get("layout_name", "Model")
        if name not in ext:
            ext[name] = (b.x0, b.x1)
        else:
            x0, x1 = ext[name]
            ext[name] = (min(x0, b.x0), max(x1, b.x1))
    return ext


def _detect_title_block_layouts(raw_items: List[dict]) -> set:
    """找出真正含图签字段（PROJECT TITLE / DRAWING TITLE / DRAWING NO 等）的布局，
    避免把模型空间的普通图纸标注误当“右侧图签”处理。"""
    markers = {
        "PROJECT TITLE", "PROJECT NAME", "DRAWING TITLE", "DRAWING NO", "DRAWING NUMBER",
        "CLIENT", "CONSULTANT", "SCALE", "REVISION", "REV", "DETAIL", "DESIGNED BY",
    }
    found = set()
    by_layout: Dict[str, set] = {}
    for it in raw_items:
        name = it.get("layout_name", "Model")
        n = _norm_label(it.get("text", ""))
        if n:
            by_layout.setdefault(name, set()).add(n)
    for name, labels in by_layout.items():
        if len(labels & markers) >= 2:
            found.add(name)
    return found


def _title_key_ids_fn(raw_items: List[dict], tb_layouts: set,
                   bounds: Dict[str, Tuple[float, float]], ratio: float) -> set:
    """在图签区域内，找出关键内容条目（用 id(it) 标记）：
    - 语义匹配阶段/状态/图纸类型（如 ISSUED FOR CONSTRUCTION、DESIGN DRAWING）；
    - 靠近关键字段标签（PROJECT TITLE、DRAWING TITLE、DESCRIPTION、PHASE、TYPE 等）的取值文字。
    """
    key_ids = set()
    grouped: Dict[str, List[dict]] = {}
    for it in raw_items:
        grouped.setdefault(it.get("layout_name", "Model"), []).append(it)

    for lname in tb_layouts:
        arr = grouped.get(lname, [])
        if not arr:
            continue
        b = bounds.get(lname)
        if not b:
            continue
        x0, x1 = b
        width = max(x1 - x0, 1e-9)
        threshold = x1 - ratio * width
        # 只考虑图签右侧区域
        tb_items = [it for it in arr if ((it["box"].x0 + it["box"].x1) / 2.0) > threshold]

        # 1) 阶段/状态/图纸类型语义匹配
        for it in tb_items:
            txt = strip_drawing_codes(it.get("text", "")).strip()
            if not txt or _looks_like_field_label(txt):
                continue
            if _KEY_STATUS_RE.match(txt):
                key_ids.add(id(it))

        # 2) 关键字段标签邻近取值（下方/上方最近的、非标签、可翻译文字）
        for lab in tb_items:
            nl = _norm_label(lab.get("text", ""))
            if nl not in _KEY_TITLE_LABELS:
                continue
            best = None
            best_score = None
            lx, ly = float(lab["x"]), float(lab["y"])
            lh = max(float(lab.get("height", 1.0) or 1.0), 0.1)
            for cand in tb_items:
                if cand is lab:
                    continue
                ctext = cand.get("text", "")
                if _looks_like_field_label(ctext):
                    continue
                if not _should_translate(ctext, "en2zh"):
                    continue
                cx, cy = float(cand["x"]), float(cand["y"])
                dx, dy = abs(cx - lx), abs(cy - ly)
                if dx > max(30.0, width * 0.06):
                    continue
                if dy > max(28.0, lh * 12.0):
                    continue
                # 优先正下方/正上方同列、距离近的取值
                same_col_bonus = 0.0 if dx <= max(3.0, lh * 1.5) else dx
                score = dy + same_col_bonus * 0.8 + dx * 0.2
                if best_score is None or score < best_score:
                    best, best_score = cand, score
            if best is not None:
                key_ids.add(id(best))
    return key_ids


def _is_long_note_item(it: dict) -> bool:
    """长说明块 MTEXT：正文较长且包含多段（空行分段）。"""
    if it.get("kind") != "MTEXT":
        return False
    e = it.get("entity")
    if e is None:
        return False
    try:
        raw = e.plain_text() or ""
    except Exception:  # noqa: BLE001
        return False
    if len(raw) < 300 or raw.count("\n") < 2:
        return False
    # 至少有 2 个非空段落（以空行分隔）或 >= 5 行
    paras = [p for p in re.split(r"\n\s*\n+", raw) if p.strip()]
    return len(paras) >= 2 or raw.count("\n") >= 5


def _extract_note_units(it: dict) -> List[str]:
    """把长说明 MTEXT 拆成适合逐条翻译的段落/行，保留顺序和段落层次。"""
    e = it["entity"]
    try:
        raw = e.plain_text() or ""
    except Exception:  # noqa: BLE001
        raw = it.get("text", "")
    paras = [p.strip() for p in re.split(r"\n\s*\n+", raw) if p.strip()]
    units: List[str] = []
    for p in paras:
        lines = [ln.strip() for ln in p.splitlines() if ln.strip()]
        # 含制表符的段落是表格/图例，一行一条；其余把硬换行合并回同一段（保留 NOTE 标题与正文同条）
        if len(lines) >= 2 and "\t" in p:
            units.extend(lines)
        else:
            units.append(" ".join(p.split()))
    cleaned: List[str] = []
    for u in units:
        c = clean_dxf_text(u)
        if c:
            cleaned.append(c)
    return cleaned


def _is_direct_entity(it: dict) -> bool:
    e = it.get("entity")
    lay = it.get("layout")
    if e is None or lay is None:
        return False
    try:
        return getattr(e.dxf, "owner", None) == getattr(lay, "layout_key", None)
    except Exception:  # noqa: BLE001
        return False


def _ensure_backup_layer(doc, name: str):
    if name not in doc.layers:
        layer = doc.layers.add(name, color=8)
    else:
        layer = doc.layers.get(name)
    try:
        layer.color = 8
    except Exception:  # noqa: BLE001
        pass
    try:
        layer.off()
    except Exception:  # noqa: BLE001
        pass
    try:
        layer.lock()
    except Exception:  # noqa: BLE001
        pass
    return layer


def _fit_mtext_height(zh: str, orig_h: float, width: float, avail_h: float) -> float:
    """MTEXT 若估算高度超过原文本框高度，按比例缩小字高（尽量在原位放得下）。"""
    if width <= 0 or avail_h <= 0:
        return orig_h
    total_w = estimate_width(zh, orig_h)
    lines = max(1.0, total_w / max(width, orig_h))
    if lines <= 1.05:
        return orig_h
    est_h = lines * orig_h * 1.45
    if est_h <= avail_h * 1.02:
        return orig_h
    scale = max(0.35, min(1.0, (avail_h / est_h) ** 0.5))
    return orig_h * scale


def _add_inplace_translation(layout, it: dict, zh: str, trans_layer: str, cn_style: str) -> None:
    orig = it["entity"]
    kind = it.get("kind", "")
    h = float(it.get("height", 1.0) or 1.0)
    bbox_w = max(float(it["box"].x1 - it["box"].x0), h)
    bbox_h = max(float(it["box"].y_top - it["box"].y_bottom), h)
    if kind == "MTEXT":
        try:
            width = float(orig.dxf.get("width", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            width = 0.0
        try:
            attachment = int(orig.dxf.get("attachment_point", 1) or 1)
        except Exception:  # noqa: BLE001
            attachment = 1
        new_h = h
        if width > 0:
            new_h = _fit_mtext_height(zh, h, width, bbox_h)
        else:
            need_w = estimate_width(zh, h)
            if need_w > bbox_w * 1.05 and need_w > 0:
                new_h = max(h * 0.55, h * bbox_w * 1.05 / need_w)
        attribs = {
            "layer": trans_layer,
            "style": cn_style,
            "char_height": new_h,
            "attachment_point": attachment,
        }
        try:
            rot = float(orig.dxf.get("rotation", 0.0) or 0.0)
            if rot:
                attribs["rotation"] = rot
        except Exception:  # noqa: BLE001
            pass
        m = layout.add_mtext(zh, dxfattribs=attribs)
        m.dxf.insert = orig.dxf.insert
        if width > 0:
            m.dxf.width = width
        for attr in ("line_spacing_factor", "line_spacing_style"):
            try:
                v = orig.dxf.get(attr, None)
                if v not in (None, 0):
                    setattr(m.dxf, attr, v)
            except Exception:  # noqa: BLE001
                pass
    else:
        new_h = h
        need_w = estimate_width(zh, h)
        if need_w > bbox_w * 1.05 and need_w > 0:
            new_h = max(h * 0.55, h * bbox_w * 1.05 / need_w)
        attribs = {"layer": trans_layer, "style": cn_style, "height": new_h}
        try:
            rot = float(it.get("rotation", 0.0) or 0.0)
            if rot:
                attribs["rotation"] = rot
        except Exception:  # noqa: BLE001
            pass
        t = layout.add_text(zh, dxfattribs=attribs)
        t.dxf.insert = orig.dxf.insert


def _occ(it: dict) -> int:
    """一个翻译单元覆盖的原文出现处数（聚合单元 = 成员行数）。"""
    return int(it.get("agg_n", 1) or 1)


def _add_agg_note_translation(layout, it: dict, zh: str, trans_layer: str,
                              cn_style: str, font_ratio: float,
                              max_width: Optional[float] = None) -> None:
    """聚合长段落原位整段落图：MTEXT 放在原文并集框内自动换行，
    保证经图纸空间视口打印时仍落在原说明区域，不溢进图签。"""
    box = it["box"]
    width = max(float(box.x1 - box.x0), float(it["height"]))
    if max_width and max_width > float(it["height"]):
        width = min(width, float(max_width))
    avail_h = max(float(box.y_top - box.y_bottom), float(it["height"]))
    h = float(it["height"]) * max(0.3, min(float(font_ratio or 0.8), 1.2))
    h = _fit_mtext_height(zh, h, width, avail_h)
    m = layout.add_mtext(zh, dxfattribs={
        "layer": trans_layer, "style": cn_style,
        "char_height": h, "attachment_point": 1,
    })
    m.dxf.insert = (float(box.x0), float(box.y_top))
    m.dxf.width = width


def process_dxf(input_path: str, output_path: str, config: Dict,
                progress_cb=None) -> Tuple[QAReport, List[str]]:
    raw_cfg = config if isinstance(config, dict) else {}
    _tb_mode = str(raw_cfg.get("cad_title_block", "skip") or "skip")
    if _tb_mode not in {"skip", "translate"}:
        _tb_mode = "skip"
    try:
        _tb_ratio = float(raw_cfg.get("cad_right_ratio", 0.30))
    except (TypeError, ValueError):
        _tb_ratio = 0.30
    _tb_ratio = max(0.05, min(0.7, _tb_ratio))
    _dedupe_rep = bool(raw_cfg.get("dedupe_repeated_text", True))

    # 手动框选区域（不翻译区域）
    _manual_layout = ""
    _manual_rects: List[Tuple[float, float, float, float]] = []
    _mb = raw_cfg.get("cad_manual_box")
    if isinstance(_mb, dict):
        _raw_rects = _mb.get("rects")
        if not isinstance(_raw_rects, (list, tuple)):
            _raw_rects = [_mb.get("rect")] if _mb.get("rect") is not None else []
        if (_raw_rects and isinstance(_raw_rects[0], (int, float)) and len(_raw_rects) == 4):
            _raw_rects = [_raw_rects]
        for _r in _raw_rects:
            try:
                if isinstance(_r, (list, tuple)) and len(_r) == 4:
                    _rx0, _ry0, _rx1, _ry1 = (float(v) for v in _r)
                    if _rx1 > _rx0 and _ry1 > _ry0:
                        _manual_rects.append((_rx0, _ry0, _rx1, _ry1))
            except (TypeError, ValueError):
                continue
        if _manual_rects:
            _manual_layout = str(_mb.get("layout") or "Model")

    cfg = validate_config(config)
    direction = cfg.get("direction", "en2zh")
    profession = str(cfg.get("profession") or "")
    if direction == "en2zh":
        # 清洗共享/自动术语表中的历史误译并强制并入专业缩略语
        cfg["glossary"] = sanitize_glossary(cfg.get("glossary"), profession)
    trans_layer = db.EN_TRANSLATION_LAYER if direction == "zh2en" else db.TRANSLATION_LAYER
    logs: List[str] = []
    qa = QAReport()

    def log(msg: str, frac: Optional[float] = None):
        logs.append(msg)
        if progress_cb:
            try:
                progress_cb(msg, frac)
            except TypeError:
                progress_cb(msg)

    try:
        doc = ezdxf.readfile(input_path, errors="ignore")
    except Exception as e:  # noqa: BLE001
        try:
            rep = input_path + ".repaired.dxf"
            shutil.copyfile(input_path, rep)
            if db.repair_libredwg_dxf(rep):
                log("检测到 DXF 字符串被硬换行截断，已自动修复后续行结构")
                doc = ezdxf.readfile(rep, errors="ignore")
                log(f"修复后读取成功：{e}")
            else:
                raise e
        except Exception as e2:  # noqa: BLE001
            log(f"读取失败：{e2}")
            qa.add_problem(f"读取失败：{e2}")
            return qa, logs

    n_vp = db.fix_paper_viewports(doc)
    if n_vp:
        log(f"已修复布局视口（主视口/浮动视口错位）{n_vp} 处")

    raw_items = db.collect_entities(doc, cfg["skip_layers"], cfg["include_block_text"])
    # 对照表：每个原文实体一行，状态随流水线更新；统计以此对齐
    _rows: Dict[int, dict] = {}
    for it in raw_items:
        _rows[id(it)] = {
            "原文": it["text"], "译文": "", "状态": "待处理", "原因": "",
            "布局": it.get("layout_name", "Model"), "图层": it.get("layer", ""),
            "聚合行数": 1,
        }

    def _mark(it: dict, status: str, reason: str = "", zh: str = "") -> None:
        members = it.get("items") or [it]
        for idx, m in enumerate(members):
            row = _rows.get(id(m))
            if row is None:
                continue
            row["状态"] = status
            row["原因"] = reason
            if zh:
                # 聚合组只在首行填整组译文，其余标「同上（聚合）」，
                # 否则对照表碎片行对应整句译文，看着像串译（真实图纸实测）
                row["译文"] = zh if idx == 0 or len(members) == 1 else "同上（聚合）"
            row["聚合行数"] = len(members)

    def _finalize_stats() -> None:
        """统计口径对齐：全部文字实体 = 各状态之和；对照表随 QA 返回供 UI 下载。"""
        stats: Dict[str, int] = {}
        for row in _rows.values():
            stats[row["状态"]] = stats.get(row["状态"], 0) + 1
        qa.extra["stats"] = stats
        qa.extra["skip_reasons"] = dict(_skip_reasons)
        qa.extra["translation_table"] = [_rows[id(it)] for it in raw_items]
        total = len(raw_items)
        accounted = sum(stats.values())
        detail = " + ".join(f"{k} {v}" for k, v in
                             sorted(stats.items(), key=lambda kv: -kv[1]))
        log(f"统计对齐：全部文字 {total} 处 = {detail}"
            + ("" if accounted == total else f"（警告：分类合计 {accounted} ≠ 总数）"))

    # 说明编号实体（「2.」独立实体）：不送翻译、原位保留与译文逐条对应，
    # 同时作为聚合断段信号，防止相邻条目合成整段（建筑详图册实测）
    _numbering_markers = find_numbering_markers(raw_items)
    _marker_ids = {id(m) for m in _numbering_markers}
    if _numbering_markers:
        log(f"识别说明编号 {len(_numbering_markers)} 处（原位保留，聚合按编号断段）")

    _skip_reasons: Dict[str, int] = {}
    items = []
    for it in raw_items:
        src = it["text"]
        cleaned = strip_drawing_codes(src)
        it["tr_text"] = cleaned if cleaned else src
        reason = classify_skip(src, direction, profession)
        if reason is None and cleaned and cleaned != src:
            if classify_skip(cleaned, direction, profession) is None:
                it["tr_text"] = cleaned
            else:
                it["tr_text"] = src
        # 参见图号类：图号是译文的一部分，不能剥掉（确定性译法保留图号）；
        # 必须在上面的 cleaned 覆盖之后再恢复原文
        if direction == "en2zh" and deterministic_translation(src, profession) \
                and re.match(r"^\s*(?:REFER\s+TO|SEE|REF\.?)\b", src, re.IGNORECASE):
            it["tr_text"] = src
        if reason is not None:
            if id(it) in _marker_ids:
                reason = "说明编号（原位保留，与译文逐条对应）"
            _skip_reasons[reason] = _skip_reasons.get(reason, 0) + 1
            _mark(it, "跳过（预过滤）", reason)
            continue
        items.append(it)
    if _skip_reasons:
        detail = "、".join(f"{k} {v} 处" for k, v in
                            sorted(_skip_reasons.items(), key=lambda kv: -kv[1]))
        log(f"预过滤跳过 {sum(_skip_reasons.values())} 处（{detail}）")

    # ---------- 图签 / 不翻译区域 ----------
    _tb_layouts = _detect_title_block_layouts(raw_items)
    _bounds = _layout_bounds(raw_items)
    _title_key_n = 0
    _title_skip_n = 0
    _title_key_ids = set()
    if _tb_mode == "skip":
        if _manual_rects:
            _before_ids = {id(x) for x in items}
            items, _skipped_box = db.filter_manual_box(items, _manual_layout, _manual_rects)
            for _x in raw_items:
                if id(_x) in _before_ids and all(_x is not y for y in items):
                    _mark(_x, "跳过（手动框选）", "手动框选不翻译区域")
            log(f"已按手动框选（{len(_manual_rects)} 个区域）跳过「{_manual_layout}」布局框选区域内文字 {_skipped_box} 处"
                f"（其他布局不套用自动占比；想改回自动识别请点「清空全部」）")
            if _skipped_box == 0:
                log("提示：手动框选区域内没有找到待翻译文字，请检查框选位置，或改回自动识别。")
        elif _tb_ratio > 0:
            # 仅对真正有图签的布局按右侧比例跳过，避免误伤模型空间正常标注
            kept_auto = []
            skipped_auto = 0
            for it in items:
                lname = it.get("layout_name", "Model")
                if lname in _tb_layouts and lname in _bounds:
                    x0b, x1b = _bounds[lname]
                    width = max(x1b - x0b, 1e-9)
                    threshold = x1b - _tb_ratio * width
                    cx = (it["box"].x0 + it["box"].x1) / 2.0
                    # 表格/总说明常排在图签左侧同属右侧区域，是图纸内容
                    # 不是图签：豁免右侧跳过（真实图纸 GFL 面积表 45 翻/51 跳、
                    # 电气图整块总说明 64 行被误跳实测）
                    if cx > threshold and not is_right_zone_content(
                            it.get("text", ""), it.get("layer", "")):
                        skipped_auto += 1
                        _mark(it, "跳过（右侧图框）", "右侧图框/标题栏不翻译")
                        continue
                kept_auto.append(it)
            items = kept_auto
            if skipped_auto:
                log(f"按自动识别跳过右侧图框区域文字 {skipped_auto} 处（右侧 {int(round(_tb_ratio * 100))}% 宽度不翻译）")
    else:
        # 整图翻译：右侧图签只翻关键信息（项目名/图名/阶段状态/修订说明等），原位整齐替换
        _title_key_ids = _title_key_ids_fn(raw_items, _tb_layouts, _bounds, _tb_ratio)
        kept = []
        for it in items:
            lname = it.get("layout_name", "Model")
            in_tb = False
            if lname in _tb_layouts and lname in _bounds:
                x0b, x1b = _bounds[lname]
                threshold = x1b - _tb_ratio * max(x1b - x0b, 1e-9)
                cx = (it["box"].x0 + it["box"].x1) / 2.0
                in_tb = cx > threshold and not is_right_zone_content(
                    it.get("text", ""), it.get("layer", ""))
            if in_tb:
                if id(it) in _title_key_ids and _is_direct_entity(it):
                    it["_mode"] = "title_key"
                    it["_keep_all"] = True
                    _title_key_n += 1
                    kept.append(it)
                else:
                    _title_skip_n += 1
                    _mark(it, "跳过（右侧图框）", "整图模式下图签非关键栏位保持原文")
            else:
                kept.append(it)
        items = kept
        if _title_key_n or _title_skip_n:
            log(f"整图翻译：右侧图签仅翻译关键信息 {_title_key_n} 处，其余固定栏位/公司地址/版权说明/图号等 {_title_skip_n} 处保持原文")

    # ---------- 左侧/非图签区长说明块：原位替换为中文，英文移到备份图层 ----------
    _long_notes = []
    for it in items:
        if it.get("_mode") == "title_key":
            continue
        if _is_long_note_item(it) and _is_direct_entity(it):
            units = _extract_note_units(it)
            if len(units) >= 2:
                it["_mode"] = "long_note"
                it["_keep_all"] = True
                it["_units"] = units
                _long_notes.append(it)

    # ---------- 多行碎片聚合（相邻对齐上下行合并为完整短语/段落） ----------
    _special = [it for it in items if it.get("_mode")]
    _agg_pool = [it for it in items if not it.get("_mode")]
    _units = aggregate_items(_agg_pool, markers=_numbering_markers)
    _agg_groups = [u for u in _units if _occ(u) > 1]
    for u in _units:
        if (_occ(u) > 1 and len(str(u.get("tr_text") or "")) >= 80) \
                or (has_numbering_marker(u, _numbering_markers)
                    and _is_direct_entity(u)):
            # 聚合长段落/编号说明条目：原位整段落图，与编号逐条对应，
            # 避免碎片溢进图签/打印范围外或被自动找空位挪到相邻区域
            u["_mode"] = "agg_note"
            u["_keep_all"] = True
    items = _special + _units
    if _agg_groups:
        log(f"多行碎片聚合 {len(_agg_groups)} 组（共 {sum(_occ(u) for u in _agg_groups)} 行"
            f"合并为完整短语/段落翻译）")

    # 去重只省 API 调用：相同原文只送一次翻译，译文逐处落图，不再删重复出现
    _occ_total = sum(_occ(it) for it in items)
    _uniq_keys = {" ".join(str(it.get("tr_text") or it["text"]).split()).strip().upper()
                  for it in items}
    _dup_occ = _occ_total - len(_uniq_keys)
    if _dup_occ > 0:
        log(f"相同原文只调用一次翻译：唯一文本 {len(_uniq_keys)} 条，"
            f"重复出现 {_dup_occ} 处将逐处落图")

    qa.total = _occ_total
    qa.extra["all_text"] = len(raw_items)
    _lay_names = sorted({it["layout_name"] for it in raw_items})
    _msp_n = sum(1 for it in raw_items if it["layout_name"] == "Model")
    _ps_n = len(raw_items) - _msp_n
    log(f"全部文字实体 {len(raw_items)} 处（模型空间 {_msp_n}、图纸空间 {_ps_n}，布局：{', '.join(_lay_names)}），"
        f"其中待翻译 {_occ_total} 处", 0.02)

    _qa_warnings: List[str] = []

    def _warning_for(src_key: str) -> str:
        """QA 兜底接受的译文在对照表原因列标注警告（问题清单同步记录）。"""
        for p in _qa_warnings:
            if src_key and src_key in p:
                return "QA警告：译文经重试/拆组仍有数字差异，已接受请人工核对"
        return ""

    memory = TranslationMemory(cfg.get("cache_path", ""), cfg["glossary"], direction)

    if not items:
        try:
            db.fix_broken_materials(doc)
            doc.saveas(output_path)
            log("无待翻译内容，已原样保存")
        except Exception as e:  # noqa: BLE001
            log(f"保存失败：{e}")
            qa.add_problem(f"保存失败：{e}")
        _finalize_stats()
        return qa, logs

    # ---------- 长说明逐段翻译（每段单独请求，避免超出 max_tokens / 多行被截断） ----------
    note_result_map: Dict[str, str] = {}
    note_unique = 0
    note_units = []
    for it in _long_notes:
        for u in it.get("_units", []):
            note_units.append({"text": u, "tr_text": u})
    if note_units:
        log(f"长说明块 {len(_long_notes)} 处，拆分为 {len(note_units)} 段逐段翻译…", 0.04)
        cfg_long = dict(cfg)
        cfg_long["max_texts_per_request"] = 1
        cfg_long["concurrency"] = max(1, min(int(cfg.get("concurrency", 2) or 2), 4))
        note_result_map, note_problems, note_unique = db._translate_unique(
            note_units, cfg_long, memory, logs, progress_cb=None)
        for p in note_problems:
            qa.add_problem(p)
            if p.startswith("QA警告"):
                _qa_warnings.append(p)
        for it in _long_notes:
            parts = []
            missing = 0
            for u in it.get("_units", []):
                zh = (note_result_map.get(u.strip().upper()) or "").strip()
                if zh:
                    parts.append(zh)
                else:
                    missing += 1
                    parts.append(u)
            if missing:
                qa.add_problem(f"长说明有 {missing} 段未译出，已保留原文：{it.get('text', '')[:30]!r}")
            it["_zh"] = "\n\n".join(parts)

    # ---------- 常规条目翻译（缩略语确定性译法优先，不送模型） ----------
    trans_items = [it for it in items if it.get("_mode") != "long_note"]
    result_map: Dict[str, str] = {}
    unique_n = note_unique
    api_items = []
    det_unique = set()
    for it in trans_items:
        src_key = (it.get("tr_text") or it["text"]).strip()
        det = deterministic_translation(src_key, profession) \
            if direction == "en2zh" else None
        if det:
            result_map[src_key.upper()] = det
            det_unique.add(src_key.upper())
        else:
            api_items.append(it)
    if det_unique:
        log(f"专业缩略语确定性译法 {len(det_unique)} 条唯一文本（不调用 API，译法强制一致）")
    unique_n += len(det_unique)
    regular_unique = 0
    if api_items:
        api_map, problems, regular_unique = db._translate_unique(
            api_items, cfg, memory, logs, progress_cb)
        result_map.update(api_map)
        unique_n += regular_unique
        for p in problems:
            qa.add_problem(p)
            if p.startswith("QA警告"):
                _qa_warnings.append(p)
    qa.unique = unique_n
    # 真正送模型的唯一条数（不含缩略语确定性译法），供每单成本报告
    qa.extra["sent_unique"] = note_unique + regular_unique
    qa.extra["deterministic_unique"] = len(det_unique)

    log("正在排版落图…", 0.86)
    if trans_layer not in doc.layers:
        doc.layers.add(trans_layer, color=1)
    else:
        try:
            doc.layers.get(trans_layer).color = 1
        except Exception:  # noqa: BLE001
            pass
    cn_style = db.ensure_cn_text_style(doc, direction)

    # ---------- 原位替换（长说明块 + 图签关键条目） ----------
    special_items = [it for it in items if it.get("_mode")]
    backup_name = ZH_BACKUP_LAYER if direction == "zh2en" else EN_BACKUP_LAYER
    if special_items:
        _ensure_backup_layer(doc, backup_name)
        for it in special_items:
            mode = it.get("_mode")
            if mode == "long_note":
                zh = (it.get("_zh") or "").strip()
            else:
                src_key = (it.get("tr_text") or it["text"]).strip()
                zh = (result_map.get(src_key.upper()) or "").strip()
            if not zh or (direction == "en2zh" and zh.upper() == (it.get("text") or "").strip().upper()):
                qa.skipped += _occ(it)
                _mark(it, "翻译失败（保留原文）", "模型未返回译文或与原文相同，QA兜底后仍失败", zh)
                continue
            try:
                if mode == "agg_note":
                    for m in it.get("items") or [it]:
                        if _is_direct_entity(m):
                            m["entity"].dxf.layer = backup_name
                    _vp = containing_viewport(
                        viewport_model_rects(doc),
                        (it["box"].x0 + it["box"].x1) / 2.0,
                        (it["box"].y_bottom + it["box"].y_top) / 2.0) \
                        if it.get("layout_name") == "Model" else None
                    _max_w = (_vp["x1"] - float(it["box"].x0)) if _vp else None
                    _add_agg_note_translation(it["layout"], it, zh, trans_layer,
                                              cn_style, cfg["font_height_ratio"],
                                              max_width=_max_w)
                else:
                    it["entity"].dxf.layer = backup_name
                    _add_inplace_translation(it["layout"], it, zh, trans_layer, cn_style)
                qa.translated += _occ(it)
                qa.placed += _occ(it)
                _reason = "原位整段替换" if mode in ("agg_note", "long_note") else ""
                _warn = _warning_for((it.get("tr_text") or it["text"]).strip())
                if _warn:
                    _reason = f"{_reason}；{_warn}" if _reason else _warn
                _mark(it, "已落图", _reason, zh)
            except Exception as e:  # noqa: BLE001
                qa.add_problem(f"原位替换失败：{it.get('text', '')[:30]!r}（{e}）")
                _mark(it, "落图失败", str(e), zh)
        log(f"原位替换 {len([x for x in special_items if x.get('_mode') in ('long_note', 'agg_note')])} 处长说明、"
            f"{len([x for x in special_items if x.get('_mode') == 'title_key'])} 处图签关键内容；"
            f"英文原文字体已移至备份图层 {backup_name}（默认关闭，可打开对照）", 0.9)

    # ---------- 其余常规条目：自动找空位 ----------
    by_layout: Dict[int, dict] = {}
    for it in raw_items:
        key = id(it["layout"])
        by_layout.setdefault(key, {"layout": it["layout"], "items": [], "lines": [], "placed": []})
        by_layout[key]["items"].append(it)

    normal_items = [it for it in items if not it.get("_mode")]
    hs_all = sorted(it["height"] for it in normal_items) if normal_items else []
    thickness = max(1.0, 0.03 * hs_all[len(hs_all) // 2]) if hs_all else 1.0
    for grp in by_layout.values():
        if cfg.get("avoid_lines", True):
            try:
                grp["lines"] = db.collect_line_obstacles(grp["layout"], thickness)
            except Exception:  # noqa: BLE001
                grp["lines"] = []
        txt_boxes = [it["box"] for it in grp["items"]]
        margin = max(cfg["page_margin"], 0.0)
        bx0, by0, bx1, by1 = db._bounds_of(txt_boxes + grp["lines"], margin)
        dx, dy = -bx0, -by0
        grp["offset"] = (bx0, by0)
        grp["page_w"], grp["page_h"] = bx1 - bx0, by1 - by0
        grp["text_obstacles"] = [db._shift_box(b, dx, dy) for b in txt_boxes]
        grp["lines"] = [db._shift_box(b, dx, dy) for b in grp["lines"]]
        for it in grp["items"]:
            it["box_local"] = db._shift_box(it["box"], dx, dy)

    placed: List[Box] = []
    crossed = 0
    _vp_rects = viewport_model_rects(doc)

    for it in normal_items:
        src_key = (it.get("tr_text") or it["text"])
        zh = (result_map.get(src_key.strip().upper()) or "").strip()
        if not zh or zh.upper() == src_key.strip().upper():
            qa.skipped += _occ(it)
            _mark(it, "翻译失败（保留原文）", "模型未返回译文或与原文相同，QA兜底后仍失败", zh)
            continue

        grp = by_layout[id(it["layout"])]
        line_obstacles = grp["lines"]
        text_obstacles = grp["text_obstacles"]
        placed_grp = grp["placed"]
        obstacles: List[Box] = text_obstacles + line_obstacles
        page_w, page_h = grp["page_w"], grp["page_h"]
        off_x, off_y = grp["offset"]
        local_box = db._shift_box(it["box"], -off_x, -off_y)
        # 模型空间文字经图纸空间视口打印：落点约束在所属视口的模型范围内，
        # 避免译文溢进图签或打印范围外（说明文字碎片压标题栏的根源）
        slot_bounds = None
        if it.get("layout_name") == "Model" and _vp_rects:
            cx = (it["box"].x0 + it["box"].x1) / 2.0
            cy = (it["box"].y_bottom + it["box"].y_top) / 2.0
            vp = containing_viewport(_vp_rects, cx, cy)
            if vp is not None:
                slot_bounds = (vp["x0"] - off_x, vp["y0"] - off_y,
                               vp["x1"] - off_x, vp["y1"] - off_y)
        # 原条目如已移入备份图层，不再作为常规条目；正常条目都未移动
        natural = it["height"] * cfg["font_height_ratio"]
        mode = cfg["translate_mode"]
        if mode == "auto":
            min_fs = natural * max(0.40, min(float(cfg["dxf_min_font_ratio"]), 0.50))
        else:
            min_fs = natural * cfg["dxf_min_font_ratio"]
        prefer = mode if mode in {"right", "above", "auto"} else "right"
        attempts = []
        if prefer == "auto":
            seq = []
            f = natural
            while f >= min_fs - 1e-9:
                seq.append(f)
                f *= 0.85
            if seq and seq[-1] > min_fs + 1e-6:
                seq.append(min_fs)
            for cand_fs in seq:
                attempts.append((cand_fs, obstacles, False))
            for cand_fs in seq:
                attempts.append((cand_fs, text_obstacles, bool(line_obstacles)))
        else:
            if line_obstacles:
                attempts.append((natural, obstacles, False))
                attempts.append((max(min_fs, natural * 0.85), obstacles, False))
            attempts.append((natural, text_obstacles, bool(line_obstacles)))
            f = natural * 0.85
            while f >= min_fs - 1e-9:
                attempts.append((f, text_obstacles, bool(line_obstacles)))
                f *= 0.85

        slot = None
        fs = natural
        crossing = False
        for cand_fs, obs, is_cross in attempts:
            tw = estimate_width(zh, cand_fs)
            # page_margin 是 PDF 点数尺度（默认 16），DXF 模型单位下字高仅约 4，
            # 直接套用会禁止视口底边 16 单位内落图，底部房间标签正下方全被拒；
            # 钳到字号量级，只留防贴边余量
            slot = db.find_slot(local_box, tw, cand_fs, page_w, page_h, obs, placed_grp,
                                cfg["text_gap"], min(cfg["page_margin"], natural),
                                prefer=prefer, bounds=slot_bounds)
            if slot is not None:
                fs = cand_fs
                crossing = is_cross
                break
        if slot is not None and crossing:
            crossed += 1

        if slot is None:
            qa.no_slot += _occ(it)
            qa.add_problem(f"无空位放置：{it['text']!r}")
            _mark(it, "无空位", "原文附近无足够空白（或超出所属视口范围）", zh)
            continue

        lx, lbaseline, lbox = slot
        x, baseline, box = lx + off_x, lbaseline + off_y, db._shift_box(lbox, off_x, off_y)
        placed_grp.append(lbox)

        if (cfg["translate_mode"] == "replace" and it["entity"] is not None
                and it["kind"] == "TEXT" and src_key.strip() == it["text"].strip()):
            it["entity"].dxf.text = zh
            it["entity"].dxf.height = fs
            it["entity"].dxf.style = cn_style
        else:
            lay = it["layout"]
            new_ent = lay.add_text(zh, dxfattribs={
                "height": fs,
                "layer": trans_layer,
                "style": cn_style,
                "rotation": it["rotation"],
            })
            new_ent.dxf.insert = (x, baseline)

        qa.translated += _occ(it)
        qa.placed += _occ(it)
        _mark(it, "已落图", _warning_for(src_key.strip()), zh)

    try:
        db.fix_broken_materials(doc)
        doc.saveas(output_path)
        log(f"已落图 {qa.placed} 处（其中跨线 {crossed} 处），无空位 {qa.no_slot} 处，跳过 {qa.skipped} 处", 0.98)
    except Exception as e:  # noqa: BLE001
        log(f"保存失败：{e}")
        qa.add_problem(f"保存失败：{e}")

    _finalize_stats()
    log(qa.text(), 1.0)
    return qa, logs


def apply() -> None:
    db.process_dxf = process_dxf
    try:
        db.should_translate = _should_translate
    except Exception:  # noqa: BLE001
        pass
    try:
        import sys
        pkg = sys.modules.get("dwg_translator")
        if pkg is not None:
            pkg.process_dxf = process_dxf
    except Exception:  # noqa: BLE001
        pass
