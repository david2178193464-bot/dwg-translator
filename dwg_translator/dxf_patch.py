# -*- coding: utf-8 -*-
"""DXF 翻译优化补丁（运行时挂载，不改原 dxf_backend.py）。

本次优化：
1. 修复左侧长说明块被 `copyright` 全文匹配误跳过的问题：仅独立的版权短句/版权声明才跳过；
2. 长说明 MTEXT 按段落拆分翻译，并在原位替换为中文；英文原实体移到独立备份图层
   `EN_ORIGINAL_BACKUP`（关闭状态，可在 CAD 中打开图层对照），避免长文本自动找空位失败/叠字；
3. 整图翻译右侧图签时，只翻译关键内容（项目名、图名、阶段/状态、修订说明等）并原位替换，
   固定字段、公司信息、地址、版权声明、图号、日期等保持原文，避免图签被逐条译文挤乱。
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
    items = []
    for it in raw_items:
        src = it["text"]
        cleaned = strip_drawing_codes(src)
        it["tr_text"] = cleaned if cleaned else src
        if _should_translate(src, direction):
            if cleaned and cleaned != src and _should_translate(cleaned, direction):
                items.append(it)
            elif cleaned == src:
                items.append(it)

    # ---------- 图签 / 不翻译区域 ----------
    _tb_layouts = _detect_title_block_layouts(raw_items)
    _bounds = _layout_bounds(raw_items)
    _title_key_n = 0
    _title_skip_n = 0
    _title_key_ids = set()
    if _tb_mode == "skip":
        if _manual_rects:
            items, _skipped_box = db.filter_manual_box(items, _manual_layout, _manual_rects)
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
                    if cx > threshold:
                        skipped_auto += 1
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
                in_tb = cx > threshold
            if in_tb:
                if id(it) in _title_key_ids and _is_direct_entity(it):
                    it["_mode"] = "title_key"
                    it["_keep_all"] = True
                    _title_key_n += 1
                    kept.append(it)
                else:
                    _title_skip_n += 1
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

    # 去重（长说明/关键图签条目不去重，保证原位替换完整）
    if _dedupe_rep and items:
        _seen_rep = set()
        _uniq_items = []
        _dup_n = 0
        for it in items:
            if it.get("_keep_all"):
                _uniq_items.append(it)
                continue
            _rep_key = (it.get("layout_name", ""),
                        " ".join(str(it.get("tr_text") or it["text"]).split()).strip().upper())
            if _rep_key[1] and _rep_key in _seen_rep:
                _dup_n += 1
                continue
            _seen_rep.add(_rep_key)
            _uniq_items.append(it)
        items = _uniq_items
        if _dup_n:
            log(f"相同原文只翻译一次：跳过重复文字 {_dup_n} 处（每处保留首次出现）")

    qa.total = len(items)
    qa.extra["all_text"] = len(raw_items)
    _lay_names = sorted({it["layout_name"] for it in raw_items})
    _msp_n = sum(1 for it in raw_items if it["layout_name"] == "Model")
    _ps_n = len(raw_items) - _msp_n
    log(f"全部文字实体 {len(raw_items)} 处（模型空间 {_msp_n}、图纸空间 {_ps_n}，布局：{', '.join(_lay_names)}），"
        f"其中待翻译 {len(items)} 处", 0.02)

    memory = TranslationMemory(cfg.get("cache_path", ""), cfg["glossary"], direction)

    if not items:
        try:
            db.fix_broken_materials(doc)
            doc.saveas(output_path)
            log("无待翻译内容，已原样保存")
        except Exception as e:  # noqa: BLE001
            log(f"保存失败：{e}")
            qa.add_problem(f"保存失败：{e}")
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

    # ---------- 常规条目翻译 ----------
    trans_items = [it for it in items if it.get("_mode") != "long_note"]
    result_map: Dict[str, str] = {}
    unique_n = note_unique
    if trans_items:
        result_map, problems, regular_unique = db._translate_unique(
            trans_items, cfg, memory, logs, progress_cb)
        unique_n += regular_unique
        for p in problems:
            qa.add_problem(p)
    qa.unique = unique_n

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
                qa.skipped += 1
                continue
            try:
                it["entity"].dxf.layer = backup_name
                _add_inplace_translation(it["layout"], it, zh, trans_layer, cn_style)
                qa.translated += 1
                qa.placed += 1
            except Exception as e:  # noqa: BLE001
                qa.add_problem(f"原位替换失败：{it.get('text', '')[:30]!r}（{e}）")
        log(f"原位替换 {len([x for x in special_items if x.get('_mode') == 'long_note'])} 处长说明、"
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

    for it in normal_items:
        src_key = (it.get("tr_text") or it["text"])
        zh = (result_map.get(src_key.strip().upper()) or "").strip()
        if not zh or zh.upper() == src_key.strip().upper():
            qa.skipped += 1
            continue

        grp = by_layout[id(it["layout"])]
        line_obstacles = grp["lines"]
        text_obstacles = grp["text_obstacles"]
        placed_grp = grp["placed"]
        obstacles: List[Box] = text_obstacles + line_obstacles
        page_w, page_h = grp["page_w"], grp["page_h"]
        off_x, off_y = grp["offset"]
        local_box = it["box_local"]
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
            slot = db.find_slot(local_box, tw, cand_fs, page_w, page_h, obs, placed_grp,
                                cfg["text_gap"], cfg["page_margin"], prefer=prefer)
            if slot is not None:
                fs = cand_fs
                crossing = is_cross
                break
        if slot is not None and crossing:
            crossed += 1

        if slot is None:
            qa.no_slot += 1
            qa.add_problem(f"无空位放置：{it['text']!r}")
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

        qa.translated += 1
        qa.placed += 1

    try:
        db.fix_broken_materials(doc)
        doc.saveas(output_path)
        log(f"已落图 {qa.placed} 处（其中跨线 {crossed} 处），无空位 {qa.no_slot} 处，跳过 {qa.skipped} 处", 0.98)
    except Exception as e:  # noqa: BLE001
        log(f"保存失败：{e}")
        qa.add_problem(f"保存失败：{e}")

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
