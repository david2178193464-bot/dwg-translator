# -*- coding: utf-8 -*-
"""PDF 图纸翻译：PyMuPDF 文字层提取 + 透明叠加文字；文字层稀少时走 OCR 兜底。原文不动。"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Callable, Dict, List, Optional, Tuple

import pymupdf as fitz

from .core import (
    Box, QAReport, TranslationMemory, estimate_width, find_slot,
    fit_font_size, shrink_step, should_translate, split_batches,
    translate_batches_parallel, translate_batch, validate_config, resolve_font_path,
    resolve_latin_font_path, strip_drawing_codes,
)

OCR_MIN_WORDS = 8       # 文字层少于这么多词就认为没有可用文字层，走 OCR
OCR_DPI = 300
OCR_MIN_SCORE = 0.55

_OCR_ENGINE = None


def _ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _row_key(top: float, tol: float = 4.0) -> int:
    return round(top / tol) * int(tol)


def _make_block(words: List[dict]) -> dict:
    text = " ".join(w["text"] for w in words)
    x0 = min(w["x0"] for w in words)
    x1 = max(w["x1"] for w in words)
    y_bottom = min(w["bottom"] for w in words)
    y_top = max(w["top"] for w in words)
    return {
        "text": text, "x0": x0, "x1": x1,
        "y_bottom": y_bottom, "y_top": y_top,
        "height": max(1.0, y_top - y_bottom),
    }


def _filter_manual_boxes(blocks: List[dict], page_w: float, page_h: float,
                         boxes) -> Tuple[List[dict], int]:
    """PDF 图纸：按用户在预览图（第一页）上手动框选的一个或多个归一化矩形（0~1，左上为原点）
    跳过不翻译文字；同一份 PDF 的每一页按相同归一化位置应用。"""
    if not blocks or not boxes:
        return blocks, 0
    rects: List[Tuple[float, float, float, float]] = []
    for r in boxes:
        if not isinstance(r, dict):
            continue
        try:
            x0 = max(0.0, min(1.0, float(r.get("x0"))))
            y0 = max(0.0, min(1.0, float(r.get("y0"))))
            x1 = max(0.0, min(1.0, float(r.get("x1"))))
            y1 = max(0.0, min(1.0, float(r.get("y1"))))
        except (TypeError, ValueError):
            continue
        if x1 > x0 and y1 > y0:
            rects.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    if not rects:
        return blocks, 0
    kept: List[dict] = []
    skipped = 0
    pw = max(float(page_w), 1e-9)
    ph = max(float(page_h), 1e-9)
    for b in blocks:
        cx = (b["x0"] + b["x1"]) / 2.0
        cy = (b["y_bottom"] + b["y_top"]) / 2.0
        nx = cx / pw
        ny = 1.0 - cy / ph   # 块坐标 y 自下而上；归一化坐标 y 自上而下
        if any(x0 <= nx <= x1 and y0 <= ny <= y1 for x0, y0, x1, y1 in rects):
            skipped += 1
            continue
        kept.append(b)
    return kept, skipped


def _dedupe_repeated_blocks(blocks: List[dict]) -> Tuple[List[dict], int]:
    """相同原文只保留第一次出现的块（避免同一标注在图上重复翻译/重复落图）。"""
    seen = set()
    kept: List[dict] = []
    removed = 0
    for b in blocks:
        key = re.sub(r"\s+", " ", str(b.get("text", ""))).strip().upper()
        alt = re.sub(r"^[A-Z]\s+(?=[WLHD]\d)", "", key)
        if key and (key in seen or alt in seen):
            removed += 1
            continue
        if key:
            seen.add(key)
            seen.add(alt)
        kept.append(b)
    return kept, removed


def _group_rows(words: List[dict], gap_factor: float = 1.8) -> List[dict]:
    """把词按行合并成块（words 的坐标约定：bottom/top 为自下而上的 y）。"""
    rows: Dict[int, list] = {}
    for w in words:
        rows.setdefault(_row_key(w["top"]), []).append(w)

    blocks: List[dict] = []
    for row_words in rows.values():
        row_words.sort(key=lambda w: w["x0"])
        group = [row_words[0]]
        for w in row_words[1:]:
            prev = group[-1]
            gap = w["x0"] - prev["x1"]
            avg_char_w = (prev["x1"] - prev["x0"]) / max(len(prev["text"]), 1)
            if gap > avg_char_w * gap_factor:
                blocks.append(_make_block(group))
                group = [w]
            else:
                group.append(w)
        blocks.append(_make_block(group))
    return blocks


def extract_blocks(page, page_w: float, page_h: float, exclude_right_ratio: float) -> List[dict]:
    """从 PDF 文字层提取块。page_h 用于把 fitz 的 y 转成自下而上坐标。"""
    words = page.get_text("words")
    vis = []
    for w in words:
        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4]
        cx = (x0 + x1) / 2
        if exclude_right_ratio > 0 and cx / page_w > 1 - exclude_right_ratio:
            continue
        vis.append({
            "text": str(text).strip(),
            "x0": float(x0), "x1": float(x1),
            "top": page_h - float(y0), "bottom": page_h - float(y1),
        })
    blocks = _group_rows(vis, gap_factor=1.8)
    return blocks


def _ocr_blocks(page, page_h: float, dpi: int = OCR_DPI,
                tile_pt: float = 480.0, overlap_pt: float = 40.0,
                on_tile=None) -> List[dict]:
    """
    整页渲染 → 分块 OCR → 按行合并成块。
    CAD 导出的 A1 大图整页渲染会被 OCR 引擎缩小到看不清，所以切成带重叠的小块分别识别，
    小字可读性明显提高，坐标再拼回整页。
    """
    import numpy as np

    page_w = float(page.rect.width)
    page_h_pt = float(page.rect.height)
    step = max(50.0, tile_pt - overlap_pt)
    xs = []
    x = 0.0
    while x < page_w - 1:
        xs.append(x)
        x += step
    ys = []
    y = 0.0
    while y < page_h_pt - 1:
        ys.append(y)
        y += step
    tiles = [(x0, y0, min(page_w, x0 + tile_pt), min(page_h_pt, y0 + tile_pt))
             for y0 in ys for x0 in xs]
    if not tiles:
        tiles = [(0.0, 0.0, page_w, page_h_pt)]

    engine = _ocr_engine()
    scale = dpi / 72.0
    seen = set()
    words: List[dict] = []
    for ti, (x0, y0, x1, y1) in enumerate(tiles, 1):
        clip = fitz.Rect(x0, y0, x1, y1)
        try:
            pix = page.get_pixmap(dpi=dpi, clip=clip)
            img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            if pix.n >= 4:
                img = img[:, :, :3]
            img = img[:, :, ::-1].copy()
            result, _ = engine(img)
        except Exception:
            result = []
        for item in result or []:
            quad, text, score = item[0], str(item[1]).strip(), float(item[2])
            if not text or score < OCR_MIN_SCORE:
                continue
            xs_ = [p[0] / scale + x0 for p in quad]
            ys_ = [p[1] / scale + y0 for p in quad]
            xa, xb = min(xs_), max(xs_)
            ya, yb = min(ys_), max(ys_)
            key = (text, round((xa + xb) / 2 / 4), round((ya + yb) / 2 / 4))
            if key in seen:
                continue
            seen.add(key)
            words.append({
                "text": text, "x0": xa, "x1": xb,
                "top": page_h - ya, "bottom": page_h - yb,
            })
        if on_tile:
            try:
                on_tile(ti, len(tiles))
            except Exception:
                pass

    blocks = _group_rows(words, gap_factor=1.8)
    return blocks


def _clean_blocks(blocks: List[dict], direction: str = "en2zh") -> List[dict]:
    """去掉块里的图纸编号（只翻译描述文字），并过滤纯编号/纯代号块。"""
    out: List[dict] = []
    for b in blocks:
        t = b["text"].strip()
        cleaned = strip_drawing_codes(t)
        if cleaned != t:
            if not cleaned:
                continue  # 整块就是图纸编号（如 RUM-xx-... SH05）：不翻译
            b = dict(b)
            b["text"] = cleaned
        if should_translate(b["text"], direction):
            out.append(b)
    return out


def _overlap_ratio(a: dict, b: dict) -> float:
    w = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
    h = min(a["y_top"], b["y_top"]) - max(a["y_bottom"], b["y_bottom"])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    area = min((a["x1"] - a["x0"]) * (a["y_top"] - a["y_bottom"]),
               (b["x1"] - b["x0"]) * (b["y_top"] - b["y_bottom"]))
    return inter / area if area > 0 else 0.0


def _dedupe_blocks(blocks: List[dict]) -> List[dict]:
    """OCR 分块有重叠，同一处文字可能被识别两次；重叠度高时保留更长的那条。"""
    out: List[dict] = []
    for b in sorted(blocks, key=lambda x: -len(x["text"])):
        if any(_overlap_ratio(b, k) > 0.55 for k in out):
            continue
        out.append(b)
    out.sort(key=lambda x: (-x["y_top"], x["x0"]))
    return out


_NOTE_START_RE = re.compile(r"^\s*(?:\d+\s*[.)、]|[-•*]\s+)")


def _merge_multiline_blocks(blocks: List[dict], direction: str = "en2zh") -> List[dict]:
    """
    把同一段标注的多行文字合并成一块，整句送翻译。
    避免 "CONSTRUCTION / JOINT" 被拆成 "施工" "接缝" 这类按行翻错的问题。
    同一水平行有多个块（表格/多列）时视为表格，不合并。
    """
    if not blocks:
        return []
    # 竖排文字/超大标题（高度明显超过常规行高）不参与“同行表格”判定，
    # 否则一个 40pt 高的竖排字会跨好几行，把旁边说明栏的行误锁成表格导致无法合并
    _hs_all = sorted(b["height"] for b in blocks)
    _med_h_all = _hs_all[len(_hs_all) // 2] if _hs_all else 9.0
    normal_blocks, locked_early = [], []
    for b in blocks:
        is_vertical = (b["height"] > 2.2 * _med_h_all
                       or (b["height"] > 1.6 * max(b["x1"] - b["x0"], 1e-6)
                           and (b["x1"] - b["x0"]) < 1.8 * _med_h_all))
        if is_vertical:
            locked_early.append(b)
        else:
            normal_blocks.append(b)

    rows: List[List[dict]] = []
    for b in sorted(normal_blocks, key=lambda x: -x["y_top"]):
        placed_row = False
        for row in rows:
            rb = row[0]
            ov = min(rb["y_top"], b["y_top"]) - max(rb["y_bottom"], b["y_bottom"])
            if ov > 0.5 * min(rb["height"], b["height"]):
                row.append(b)
                placed_row = True
                break
        if not placed_row:
            rows.append([b])

    # 表格行判定：同一行里出现图号/图幅号（如 RUM-xx-... / SH01）的，整行锁定不纵向合并
    from .core import _DRAWING_NO_RE, _SHEET_NO_RE
    _code_re = re.compile(r"RUM[-\u2014\u2013]|SH\d|\b[A-Z]{1,5}[-—–][A-Z0-9]+[-—–][A-Z0-9]+")

    # 同一行里「紧挨着」的多个块才算表格多列（相距很远的横向不相关文字不算）；
    # 图号锁定也只锁它自己所在的那一段，不能把同一水平线远处说明栏的行一起锁死
    singles: List[dict] = []
    locked: List[dict] = list(locked_early)
    for row in rows:
        if len(row) == 1:
            if _code_re.search(row[0]["text"]):
                locked.append(row[0])
            else:
                singles.append(row[0])
            continue
        row.sort(key=lambda x: x["x0"])
        row_h = max(b["height"] for b in row)
        chain = [row[0]]
        chains = []
        for b in row[1:]:
            if b["x0"] - chain[-1]["x1"] <= 6.0 * row_h:
                chain.append(b)
            else:
                chains.append(chain)
                chain = [b]
        chains.append(chain)
        for ch in chains:
            if len(ch) > 1 or any(_code_re.search(b["text"]) for b in ch):
                locked.extend(ch)
            else:
                singles.append(ch[0])
    singles.sort(key=lambda x: -x["y_top"])

    def _copy(b):
        d = dict(b)
        d["parts"] = [dict(b)]
        return d

    def _can_merge(cur: dict, nxt: dict) -> bool:
        last = cur["parts"][-1]
        h = max(last["height"], nxt["height"], 1e-6)
        gap = last["y_bottom"] - nxt["y_top"]
        if gap < -0.35 * h or gap > 0.85 * h:
            return False
        if not (0.5 <= nxt["height"] / max(last["height"], 1e-6) <= 2.0):
            return False
        if abs(nxt["x0"] - cur["x0"]) > 2.3 * h:
            return False
        lt = last["text"].strip()
        nt = nxt["text"].strip()
        if not lt or not nt:
            return False
        # 图例/目录行（以图号开头）和重复的表格行不合并，避免一整列被并成一段
        if (_code_re.search(lt) or _code_re.search(nt)):
            return False
        if lt.upper() == nt.upper():
            return False
        if lt.endswith(":") or nt.startswith(":") or _NOTE_START_RE.match(nt):
            return False
        return True

    merged: List[dict] = []
    chains: List[dict] = []
    for b in singles:
        target = None
        for c in chains:
            if _can_merge(c, b):
                target = c
                break
        if target is not None:
            target["parts"].append(dict(b))
            target["text"] = target["text"] + " " + b["text"].strip()
            target["x0"] = min(target["x0"], b["x0"])
            target["x1"] = max(target["x1"], b["x1"])
            target["y_bottom"] = min(target["y_bottom"], b["y_bottom"])
            target["y_top"] = max(target["y_top"], b["y_top"])
        else:
            chains.append(_copy(b))
    merged = chains

    out: List[dict] = []
    for m in merged:
        if len(m["parts"]) > 1 and not should_translate(m["text"], direction):
            out.extend(dict(p) for p in m["parts"])
        else:
            out.append(m)
    out.extend(dict(b) for b in locked)
    out.sort(key=lambda x: (-x["y_top"], x["x0"]))
    return out


def _split_translation(zh: str, parts: List[dict]) -> List[str]:
    """把整句译文按原英文各行的长度比例重新分行，贴回对应行旁边。优先切在标点后。"""
    n = len(parts)
    if n <= 1:
        return [zh]
    weights = [max(1, len(p["text"].strip())) for p in parts]
    total = sum(weights)
    pieces: List[str] = []
    pos = 0
    acc = 0
    punct = "，,、。；;：:）)"
    for i, w in enumerate(weights):
        acc += w
        if i == n - 1:
            end = len(zh)
        else:
            target = round(len(zh) * acc / total)
            end = max(pos + 1, min(len(zh), target))
            found = None
            for off in range(0, 6):
                for cand in (target + off, target - off):
                    if pos < cand < len(zh) and zh[cand - 1] in punct:
                        found = cand
                        break
                if found is not None:
                    break
            if found is not None:
                end = found
        pieces.append(zh[pos:end])
        pos = end
    return pieces


def _write_text(page, page_h: float, x: float, baseline: float, text: str, fs: float,
                font_ok: bool, font_path: str, cfg: Dict) -> None:
    kw = dict(fontsize=fs, color=tuple(cfg["text_color"]))
    latin = cfg.get("direction", "en2zh") == "zh2en"
    if font_ok:
        page.insert_text(fitz.Point(x, page_h - baseline), text,
                         fontname="cnfont", fontfile=font_path, **kw)
    else:
        page.insert_text(fitz.Point(x, page_h - baseline), text,
                         fontname="helv" if latin else "china-s", **kw)


def _wrap_text(text: str, max_w: float, fs: float, direction: str = "en2zh") -> List[str]:
    """按宽度折行：中文逐字符折；英文按单词折（单词超宽再按字符折）。"""
    if direction == "zh2en":
        lines: List[str] = []
        for para in (text or "").split("\n"):
            cur = ""
            for word in para.split():
                cand = (cur + " " + word).strip()
                if not cur or estimate_width(cand, fs) <= max_w:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = word
                while estimate_width(cur, fs) > max_w and len(cur) > 1:
                    cut = len(cur)
                    while cut > 1 and estimate_width(cur[:cut], fs) > max_w:
                        cut -= 1
                    lines.append(cur[:cut])
                    cur = cur[cut:]
            if cur or not lines:
                lines.append(cur)
        return lines
    return _wrap_cjk(text, max_w, fs)


def _wrap_cjk(text: str, max_w: float, fs: float) -> List[str]:
    """按宽度把中文折成多行（逐字符折行）。"""
    lines: List[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if cur and estimate_width(cur + ch, fs) > max_w:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur or not lines:
        lines.append(cur)
    return lines


def _write_replace(page, page_h: float, src_box: Box, text: str, base_fs: float,
                   min_fs: float, font_ok: bool, font_path: str, cfg: Dict,
                   cover: bool = True) -> None:
    """原位替换：白底盖住原英文框，在框内写入中文（自动缩字/折行），版式与原图一致。"""
    bw = max(1.0, src_box.x1 - src_box.x0)
    bh = max(1.0, src_box.y_top - src_box.y_bottom)
    fs = base_fs
    hard_min = min_fs
    while True:
        lines = _wrap_text(text, bw, fs, cfg.get("direction", "en2zh"))
        max_lines = max(1, int((bh + fs * 0.2) // (fs * 1.05)))
        fits = len(lines) <= max_lines
        if fits or fs <= hard_min + 1e-9:
            break
        fs = shrink_step(fs, hard_min)
    # 最低字号仍放不下：只画框内能放下的行，避免压到下一行
    line_h = fs * 1.05
    max_lines = max(1, int((bh + fs * 0.2) // line_h))
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        if lines:
            lines[-1] = lines[-1].rstrip("，,、。;；") + "…"
    if cover:
        rect = fitz.Rect(src_box.x0 - 0.5, page_h - src_box.y_top - 0.5,
                         src_box.x1 + 0.5, page_h - src_box.y_bottom + 0.5)
        page.draw_rect(rect, color=None, fill=(1, 1, 1), overlay=True)
    for i, ln in enumerate(lines):
        baseline = src_box.y_top - fs * 0.85 - i * line_h
        _write_text(page, page_h, src_box.x0, baseline, ln, fs, font_ok, font_path, cfg)


def _try_slots(src_box: Box, text: str, base_fs: float, min_fs: float,
               page_w: float, page_h: float, obstacles: List[Box], placed: List[Box],
               cfg: Dict, tries: int = 5, prefer: str = "right", allow_left: bool = True):
    fs = base_fs
    for _ in range(tries):
        tw = estimate_width(text, fs)
        slot = find_slot(src_box, tw, fs, page_w, page_h, obstacles, placed,
                         cfg["text_gap"], cfg["page_margin"], prefer=prefer,
                         allow_left=allow_left)
        if slot is not None:
            return slot, fs
        fs2 = shrink_step(fs, min_fs)
        if fs2 >= fs - 1e-9:
            break
        fs = fs2
    return None, fs


def _ai_plan_page(page, blocks: List[dict], cfg: Dict, log) -> List[dict]:
    """AI 整图规划：把整页缩略图 + 识别出的文字清单发给视觉模型，由它决定哪些需要翻译。
    例如图签栏只保留图名（TITLE），公司名/签名/日期/比例等跳过。失败则原样返回，不影响翻译。"""
    if not blocks:
        return blocks
    try:
        import base64
        import requests
    except Exception:
        return blocks
    try:
        pix = page.get_pixmap(dpi=100)
        img_b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        page_w = max(1.0, float(page.rect.width))
        page_h = max(1.0, float(page.rect.height))
        lines = []
        for i, b in enumerate(blocks):
            cx = (b["x0"] + b["x1"]) / 2 / page_w * 100
            cy = (b["y_top"] + b["y_bottom"]) / 2 / page_h * 100  # 0%=底部，100%=顶部
            lines.append(f"{i}. [x={cx:.0f}%, y={cy:.0f}%] {b['text'][:110]}")
        if cfg.get("direction", "en2zh") == "zh2en":
            dir_note = ("这是中文工程图纸（缩略图+文字清单），要翻译成英文。图签/标题栏里：\n"
                        "   · 必须翻译：图名（如 平面图/剖面图/立面图/详图）、设计阶段、图纸类型；\n"
                        "   · 跳过：公司名/项目名称/签名/校审人/日期/比例/合同号/图号/图幅/版次/纯代号数字。\n")
        else:
            dir_note = ("这是英文工程图纸（缩略图+文字清单），要翻译成中文。图签/标题栏里：\n"
                        "   · 图名（TITLE / DESCRIPTION）、设计阶段、图纸类型必须翻译；\n"
                        "   · 公司名/项目名称/签名/日期/比例/合同号/图号/图幅/版次/纯代号跳过。\n")
        prompt = (
            "这是工程图纸整页缩略图和识别出的文字清单（格式：编号. [x%,y%] 文字；x 0→100% 从左到右，y 0→100% 从下到上）。"
            "请作为图纸翻译项目经理判断「哪些不翻译」，其余默认全部翻译。\n"
            + dir_note +
            "只有以下情况才列入 skip：\n"
            "1) 图签/标题栏里的固定字段：公司名/机构名/品牌名、项目名称、签名/设计/校核/批准人、日期/比例/合同号/"
            "图号/图幅/修订记录、状态栏等；\n"
            "2) 纯图纸编号/图幅号、纯代号/材质牌号/规格尺寸数字。\n"
            "特别注意：施工说明、设计说明、技术要求（含 GENERAL NOTES 整段）、材料表/管口表表头及内容、"
            "设备/管道/阀门标注、节点详图引出标注、图例/目录描述等都必须翻译，不要因为文字多、字小或看起来次要就跳过；"
            "拿不准时一律保留翻译。\n"
            "同时观察整图文字密度，给出适合整页译文的字号系数 font_scale（0.55~1.0）："
            "表格/文字密集给 0.6~0.8（矢量图放大仍能看清），空旷清晰给 0.9~1.0。\n"
            '只输出 JSON：{"skip": [{"id": 编号, "reason": "title_block|company|code|signature"}, ...], "font_scale": 0.8}'
        )
        payload = {
            "model": cfg["volc_endpoint_id"],
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                {"type": "text", "text": prompt + "\n\n文字清单：\n" + "\n".join(lines)},
            ]}],
            "temperature": 0.1,
            "max_tokens": 2048,
        }
        resp = requests.post(
            cfg["volc_base_url"].rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {cfg['volc_api_key']}",
                     "Content-Type": "application/json"},
            json=payload, timeout=min(120, cfg["api_timeout"]),
        )
        resp.raise_for_status()
        rj = resp.json()
        try:
            from .core import record_usage
            record_usage(rj.get("usage"))
        except Exception:
            pass
        content = rj["choices"][0]["message"]["content"] or ""
        m = re.search(r"\{[\s\S]*\}", content)
        data = json.loads(m.group(0)) if m else {}
        # AI 根据整图文字密度建议的字号系数（0.55~1.0），小一点没关系，矢量图放大仍可看清
        sc = data.get("font_scale")
        try:
            sc = float(sc)
            if 0.45 <= sc <= 1.05:
                cfg["_ai_font_scale"] = max(0.55, min(1.0, sc))
                log(f"AI 整图规划：建议整页译文字号系数 {cfg['_ai_font_scale']:.2f}"
                    f"（基准 6pt → 约 {6.0 * cfg['_ai_font_scale']:.1f}pt）")
        except (TypeError, ValueError):
            pass

        n = len(blocks)
        raw_skip = set()
        allowed_reason = ("title", "图签", "标题栏", "company", "公司", "机构", "品牌", "code",
                          "编号", "图号", "代号", "signature", "签名", "日期", "比例", "project", "项目名")
        sl = data.get("skip")
        keep_list = data.get("translate")
        if isinstance(sl, list):
            for item in sl:
                sid, reason = None, ""
                if isinstance(item, dict):
                    sid = item.get("id")
                    reason = str(item.get("reason", "")).lower()
                elif isinstance(item, (int, str)):
                    sid, reason = item, "title_block"
                if sid is None or not str(sid).lstrip("-").isdigit():
                    continue
                sid = int(sid)
                if 0 <= sid < n and (not reason or any(w in reason for w in allowed_reason)):
                    raw_skip.add(sid)
        elif isinstance(keep_list, list):
            # 兼容旧格式：只认它明确保留的编号，且同一文字只要有一处保留就全部保留
            keep_idx = {int(x) for x in keep_list if str(x).lstrip("-").isdigit()
                        and 0 <= int(x) < n}
            raw_skip = set(range(n)) - keep_idx
        else:
            log("AI 整图规划：模型返回格式不对，跳过规划，全部照常翻译")
            return blocks

        # 重复文字一致性：同一句话在图上出现多次（如左右各一处 BIG WINDOW），
        # 只有「所有出现位置都被 AI 判为跳过」才跳过；只要有一处要翻，全部位置都翻
        from collections import defaultdict
        groups: Dict[str, List[int]] = defaultdict(list)
        for i, b in enumerate(blocks):
            groups[b["text"].strip().upper()].append(i)
        skip_idx = set()
        for _t, ids in groups.items():
            if all(i in raw_skip for i in ids):
                skip_idx.update(ids)
        # 安全阀：如果 AI 跳过超过 75% 的条目，多半是误判，保守起见全部翻译
        if n and len(skip_idx) > 0.6 * n:
            log(f"AI 整图规划：模型想跳过 {len(skip_idx)}/{n} 条（超过 60%），疑似误判，改为全部照常翻译")
            return blocks
        kept = [i for i in range(n) if i not in skip_idx]
        log(f"AI 整图规划：整页 {n} 条文字，计划翻译 {len(kept)} 条，跳过 {len(skip_idx)} 条"
            f"（图签字段/公司名/纯代号等；重复文字已统一处理）")
        return [blocks[i] for i in kept]
    except Exception as e:  # noqa: BLE001
        log(f"AI 整图规划调用失败（{e}），本次照常全部翻译")
        return blocks


def _best_soft_slot(block: dict, zh: str, fs: float, page_w: float, page_h: float,
                    obstacles: List[Box], placed: List[Box], cfg: Dict):
    """正常位置都放不下时，在原文四周找「重叠面积最小」的候选落点（允许轻微重叠）。"""
    h = fs
    tw = estimate_width(zh, fs)
    b = block
    gap = float(cfg["text_gap"])
    margin = float(cfg["page_margin"])
    anchors = []
    for dy in (0.0, -0.35 * h, 0.35 * h, -0.7 * h, 0.7 * h):
        anchors.append((b["x1"] + gap * 0.5, b["y_bottom"] + dy))
        anchors.append((b["x1"] + 0.2, b["y_bottom"] + dy))
        anchors.append((b["x0"] - tw - gap * 0.5, b["y_bottom"] + dy))
    for dx in (0.0, 0.35 * h, -0.35 * h, 0.8 * h, -0.8 * h):
        anchors.append((b["x0"] + dx, b["y_bottom"] - gap - h))
        anchors.append((b["x0"] + dx, b["y_top"] + gap))
    all_obs = obstacles + placed
    best = None
    for x, baseline in anchors:
        box = Box(x, baseline - h * 0.2, x + tw, baseline + h * 0.8)
        if (box.x0 < margin or box.x1 > page_w - margin
                or box.y_bottom < margin or box.y_top > page_h - margin):
            continue
        ov = 0.0
        for o in all_obs:
            if box.overlaps(o):
                iw = min(box.x1, o.x1) - max(box.x0, o.x0)
                ih = min(box.y_top, o.y_top) - max(box.y_bottom, o.y_bottom)
                if iw > 0 and ih > 0:
                    ov += iw * ih
        ratio = ov / max(1e-6, (box.x1 - box.x0) * (box.y_top - box.y_bottom))
        if best is None or ratio < best[0]:
            best = (ratio, x, baseline, box)
    return best


def _ai_review_overlaps(page, page_h: float, cands: List[dict], cfg: Dict, log) -> Tuple[set, dict]:
    """把「没空位」的候选落点在整页预览图上用红框标出来，交给视觉 AI 审核能不能贴（轻微压线可接受）。
    返回 (接受的编号集合, {编号: 拒绝原因})。调用失败时按重叠比例规则兜底。"""
    import base64
    import io
    import requests
    from PIL import Image, ImageDraw

    accept, reasons = set(), {}
    try:
        pix = page.get_pixmap(dpi=110)
        mode = "RGBA" if pix.n == 4 else "RGB"
        img = Image.frombytes(mode, (pix.width, pix.height), pix.samples).convert("RGB")
        draw = ImageDraw.Draw(img)
        sx = pix.width / max(1.0, page.rect.width)
        sy = pix.height / max(1.0, page.rect.height)
        for c in cands:
            bx = c["box"]
            x0, y0 = bx.x0 * sx, (page_h - bx.y_top) * sy
            x1, y1 = bx.x1 * sx, (page_h - bx.y_bottom) * sy
            draw.rectangle([x0, y0, x1, y1], outline=(255, 0, 0), width=2)
            draw.text((x0 + 2, max(0, y0 - 12)), str(c["id"]), fill=(255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        lines = []
        for c in cands:
            bx = c["box"]
            cx = (bx.x0 + bx.x1) / 2 / max(1.0, page.rect.width) * 100
            cy = (bx.y_top + bx.y_bottom) / 2 / page_h * 100
            lines.append(f"{c['id']}. [x={cx:.0f}%, y={cy:.0f}%] 原文:{c['text'][:60]} "
                         f"→ 译文:{c['zh'][:40]} (与周围重叠约{c['ov']:.0%})")
        prompt = (
            "这是工程图纸整页预览。图上红框+编号（1..N）是程序找不到空位、准备「挤一挤」补放中文译文的位置，"
            "可能轻微压到线条、空白或原英文。请你审核每个位置贴上去后是否不影响读图：\n"
            "- 可以接受：只压到空白/网格线/无关装饰线、或只轻微碰到不关键英文/不影响辨认；\n"
            "- 不能接受：明显盖住关键设备轮廓、重要尺寸数字、表格线导致串行读错、或压住别的译文。\n"
            "返回 JSON：{\"accept\": [可以接受的编号...], \"reject_reason\": {\"编号\": \"简短原因\"}}\n"
            "候选清单：\n" + "\n".join(lines)
        )
        payload = {
            "model": cfg["volc_endpoint_id"],
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                {"type": "text", "text": prompt},
            ]}],
            "temperature": 0.1,
            "max_tokens": 1024,
        }
        resp = requests.post(
            cfg["volc_base_url"].rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {cfg['volc_api_key']}",
                     "Content-Type": "application/json"},
            json=payload, timeout=min(120, cfg["api_timeout"]),
        )
        resp.raise_for_status()
        rj = resp.json()
        try:
            from .core import record_usage
            record_usage(rj.get("usage"))
        except Exception:
            pass
        content = rj["choices"][0]["message"]["content"] or ""
        m = re.search(r"\{[\s\S]*\}", content)
        data = json.loads(m.group(0)) if m else {}
        acc = data.get("accept")
        if isinstance(acc, list):
            accept = {int(x) for x in acc if str(x).lstrip("-").isdigit()}
            rr = data.get("reject_reason")
            if isinstance(rr, dict):
                reasons = {str(k): str(v)[:40] for k, v in rr.items()}
            return accept, reasons
    except Exception as e:  # noqa: BLE001
        log(f"  AI 漏翻复核调用失败（{e}），改用重叠比例兜底")
    # 兜底规则：重叠很小就接受
    accept = {c["id"] for c in cands if c["ov"] <= 0.15}
    return accept, reasons


def _place_and_write(page, page_h: float, blocks: List[dict], translations: List[str],
                     cfg: Dict, qa: QAReport, pno: int, log=None) -> List[dict]:
    """把译文用 PyMuPDF 写到页面（透明叠加，不盖原文）。返回没落上的块（漏翻位置）。"""
    if log is None:
        def log(_m):
            return None
    page_w = page.rect.width
    missed: List[dict] = []
    obstacles: List[Box] = []
    for b in blocks:
        for p in (b.get("parts") or [b]):
            obstacles.append(Box(p["x0"], p["y_bottom"], p["x1"], p["y_top"]))
    placed: List[Box] = []
    font_path = (resolve_latin_font_path(cfg.get("font_path", ""))
                 if cfg.get("direction") == "zh2en" else resolve_font_path(cfg.get("font_path", "")))
    font_ok = bool(font_path) and os.path.isfile(font_path)

    # 字号拉齐：同一页以中位字高为基准统一字号（避免大的大、小的小）；
    # 只有明显比普通文字大一倍以上的大标题才允许大一档
    _hs = sorted(p.get("height", 0.0) for b in blocks
                 for p in (b.get("parts") or [b]) if p.get("height", 0.0) > 0.5)
    _med_h = _hs[len(_hs) // 2] if _hs else 8.0
    _scale = float(cfg.get("_ai_font_scale", 1.0) or 1.0)
    # 位置不够时可以一路缩到 3.3pt 左右（矢量图放大仍能看清），优先贴进去不漏翻
    _fs_floor = max(3.0, cfg["min_font_size"] * 0.55)

    def _std_fs(h: float) -> float:
        if h > _med_h * 2.0:
            base = min(h, _med_h * 2.4) * cfg["font_size_ratio"]
        else:
            base = _med_h * cfg["font_size_ratio"]
        base = fit_font_size(base, cfg["min_font_size"], cfg["max_font_size"])
        # AI 建议的字号系数：密集图纸可整体小一档
        return max(_fs_floor, min(cfg["max_font_size"], base * _scale))

    # 原位替换模式：先统一盖白底，再统一写中文，避免后画的白框把前面的中文截断
    if cfg.get("translate_mode") == "replace":
        for _b, _z in zip(blocks, translations):
            _z = (_z or "").strip()
            if not _z or _z.upper() == _b["text"].strip().upper():
                continue
            _ps = _b.get("parts") or [_b]
            _ub = Box(min(p["x0"] for p in _ps), min(p["y_bottom"] for p in _ps),
                      max(p["x1"] for p in _ps), max(p["y_top"] for p in _ps))
            page.draw_rect(
                fitz.Rect(_ub.x0 - 0.5, page_h - _ub.y_top - 0.5,
                          _ub.x1 + 0.5, page_h - _ub.y_bottom + 0.5),
                color=None, fill=(1, 1, 1), overlay=True)

    deferred: List[dict] = []
    for block, zh in zip(blocks, translations):
        zh = (zh or "").strip()
        if not zh or zh.upper() == block["text"].strip().upper():
            qa.skipped += 1
            continue

        parts = block.get("parts") or [block]
        mode = cfg.get("translate_mode", "right")
        prefer = mode if mode in {"right", "above"} else "right"

        # 原位替换：盖住原英文框、框内写中文，输出版面与原图一致（最干净）
        if mode == "replace":
            ub = Box(min(p["x0"] for p in parts), min(p["y_bottom"] for p in parts),
                     max(p["x1"] for p in parts), max(p["y_top"] for p in parts))
            natural = _std_fs(min(p["height"] for p in parts))
            base_fs = fit_font_size(natural, cfg["min_font_size"], cfg["max_font_size"])
            try:
                _write_replace(page, page_h, ub, zh, base_fs, _fs_floor,
                               font_ok, font_path, cfg, cover=False)
                placed.append(ub)
                qa.translated += 1
                qa.placed += 1
                continue
            except Exception as e:  # noqa: BLE001
                qa.add_problem(f"第 {pno + 1} 页原位替换失败：{e}")
                # 失败则回退到右侧叠加

        written = False

        # 多行合并块：译文按原行比例分行，逐行贴到对应英文行右侧
        if len(parts) > 1:
            pieces = _split_translation(zh, parts)
            tentative: List[Box] = []
            writes: List[tuple] = []
            ok = True
            for p, piece in zip(parts, pieces):
                piece = piece.strip()
                if not piece:
                    continue
                natural = _std_fs(p["height"])
                base_fs = fit_font_size(natural, cfg["min_font_size"], cfg["max_font_size"])
                src_box = Box(p["x0"], p["y_bottom"], p["x1"], p["y_top"])
                slot, used_fs = _try_slots(
                    src_box, piece, base_fs, _fs_floor, page_w, page_h,
                    obstacles, placed + tentative, cfg, prefer=prefer, allow_left=False)
                if slot is None:
                    ok = False
                    break
                x, baseline, box = slot
                tentative.append(box)
                writes.append((x, baseline, piece, used_fs))
            if ok and writes:
                try:
                    for x, baseline, piece, used_fs in writes:
                        _write_text(page, page_h, x, baseline, piece, used_fs,
                                    font_ok, font_path, cfg)
                    placed.extend(tentative)
                    qa.translated += 1
                    qa.placed += 1
                    written = True
                except Exception as e:  # noqa: BLE001
                    qa.no_slot += 1
                    qa.add_problem(f"第 {pno + 1} 页写入失败：{e}")
                    continue

        if written:
            continue

        # 单行块，或多行逐行放不下时的兜底：整句一句放在块旁边（只允许右/下/上，不许乱漂）
        natural = _std_fs(block["height"])
        base_fs = fit_font_size(natural, cfg["min_font_size"], cfg["max_font_size"])
        src_box = Box(block["x0"], block["y_bottom"], block["x1"], block["y_top"])
        slot, used_fs = _try_slots(src_box, zh, base_fs, _fs_floor,
                                   page_w, page_h, obstacles, placed, cfg,
                                   prefer=prefer, allow_left=False)
        if slot is not None:
            x, baseline, box = slot
            try:
                _write_text(page, page_h, x, baseline, zh, used_fs, font_ok, font_path, cfg)
                placed.append(box)
                qa.translated += 1
                qa.placed += 1
                continue
            except Exception as e:  # noqa: BLE001
                qa.add_problem(f"第 {pno + 1} 页写入失败：{e}")

        # 旁边实在没空位（说明栏/图签/密集表格）：原位白底覆盖英文、框内折行写中文，
        # 绝不把译文甩到远处图面上造成“飞到别处 / 压图”。
        ub = Box(min(p["x0"] for p in parts), min(p["y_bottom"] for p in parts),
                 max(p["x1"] for p in parts), max(p["y_top"] for p in parts))
        try:
            _write_replace(page, page_h, ub, zh,
                           fit_font_size(_std_fs(min(p["height"] for p in parts)),
                                         cfg["min_font_size"], cfg["max_font_size"]),
                           _fs_floor, font_ok, font_path, cfg, cover=True)
            placed.append(ub)
            qa.translated += 1
            qa.placed += 1
            qa.extra["replace_fallback"] = qa.extra.get("replace_fallback", 0) + 1
        except Exception as e:  # noqa: BLE001
            qa.add_problem(f"第 {pno + 1} 页原位替换兜底失败：{e}")
            deferred.append({"block": block, "zh": zh})

    # ---------- 兜底：正常位置放不下的，缩到最小字号找「最不挤」的落点，再请 AI 审核能不能贴 ----------
    if deferred:
        log(f"  {len(deferred)} 条文字正常位置放不下，已缩到最小字号约 {_fs_floor:.1f}pt 找补放位置，请 AI 审核…")
        cands = []
        for j, d in enumerate(deferred, 1):
            d["id"] = j
            best = _best_soft_slot(d["block"], d["zh"], _fs_floor, page_w, page_h,
                                   obstacles, placed, cfg)
            if best is not None:
                d["best"] = best
                cands.append({"id": j, "text": d["block"]["text"], "zh": d["zh"],
                              "box": best[3], "ov": best[0]})
        if cands:
            accept, reasons = _ai_review_overlaps(page, page_h, cands, cfg, log)
            log(f"  AI 漏翻复核：补放候选 {len(cands)} 处，接受 {len([c for c in cands if c['id'] in accept])} 处，"
                f"拒绝 {len([c for c in cands if c['id'] not in accept])} 处")
        else:
            accept, reasons = set(), {}
        for d in deferred:
            b = d["block"]
            if d.get("best") is not None and d["id"] in accept:
                ratio, x, baseline, box = d["best"]
                try:
                    _write_text(page, page_h, x, baseline, d["zh"], _fs_floor,
                                font_ok, font_path, cfg)
                    placed.append(box)
                    qa.translated += 1
                    qa.placed += 1
                    qa.extra["soft_placed"] = qa.extra.get("soft_placed", 0) + 1
                    continue
                except Exception as e:  # noqa: BLE001
                    qa.add_problem(f"第 {pno + 1} 页补放写入失败：{e}")
            qa.no_slot += 1
            why = reasons.get(str(d.get("id", "")), "")
            if not why and d.get("best") is not None:
                why = f"重叠约{d['best'][0]:.0%}"
            qa.add_problem(f"第 {pno + 1} 页无空位：{b['text']!r}"
                           + (f"（AI 审核：{why}）" if why else ""))
            missed.append(b)
    return missed


_EMPTY_OK_RE = re.compile(
    r"copyright|all rights reserved|transmitted or distributed|prior written permission|"
    r"liability|reliance on or use", re.IGNORECASE)


def _repair_missing_translations(blocks: List[dict], translations: List[str], cfg: Dict,
                                 memory: TranslationMemory, log, qa: QAReport) -> List[str]:
    """AI 复核：对译文缺失/没通过质检的条目重新翻译一遍（放宽数字校验）。
    整批一次送 API（不再逐条串行，省时省 token）；版权/免责声明类本身允许不译，不送修补。"""
    idx = [i for i, z in enumerate(translations)
           if not (z or "").strip() and not _EMPTY_OK_RE.search(blocks[i]["text"] or "")]
    if not idx:
        return translations
    log(f"  AI 复核：{len(idx)} 条译文缺失或未通过质检，正在批量重新翻译修补…")
    fixed = 0
    try:
        size = max(1, int(cfg.get("max_texts_per_request", 8)))
    except (TypeError, ValueError):
        size = 8
    for s in range(0, len(idx), size):
        chunk = idx[s:s + size]
        try:
            tr, _ = translate_batch([blocks[i]["text"] for i in chunk], cfg, memory, lenient=True)
        except Exception:  # noqa: BLE001
            tr = [""] * len(chunk)
        for i, z in zip(chunk, tr):
            z = (z or "").strip()
            if z and z.upper() != blocks[i]["text"].strip().upper():
                translations[i] = z
                fixed += 1
    log(f"  AI 复核修补完成：{fixed}/{len(idx)} 条")
    qa.extra["repaired"] = qa.extra.get("repaired", 0) + fixed
    return translations


def _save_missed_images(page, page_h: float, missed: List[dict], output_path: str,
                        pno: int, qa: QAReport) -> None:
    """把没翻上的位置在页面上用红框圈出来，并裁出局部小图，供人工复核。"""
    if not missed:
        return
    try:
        from PIL import Image, ImageDraw
        pix = page.get_pixmap(dpi=110)
        mode = "RGBA" if pix.n == 4 else "RGB"
        img = Image.frombytes(mode, (pix.width, pix.height), pix.samples).convert("RGB")
        draw = ImageDraw.Draw(img)
        sx = pix.width / max(1.0, page.rect.width)
        sy = pix.height / max(1.0, page.rect.height)
        base, _ext = os.path.splitext(output_path)
        for b in missed[:30]:
            x0, x1 = sorted((b["x0"] * sx, b["x1"] * sx))
            y0, y1 = sorted((b["y_bottom"] * sy, b["y_top"] * sy))
            draw.rectangle([x0 - 4, y0 - 4, x1 + 4, y1 + 4], outline=(255, 0, 0), width=3)
        overview = f"{base}_漏翻标注_第{pno + 1}页.png"
        os.makedirs(os.path.dirname(os.path.abspath(overview)), exist_ok=True)
        img.save(overview)
        crops = []
        for j, b in enumerate(missed[:8], 1):
            pad_pt = max(8.0, b["height"] * 1.5)
            _ytop, _ybot = sorted((b["y_bottom"], b["y_top"]))
            cx0 = max(0, int((b["x0"] - pad_pt) * sx))
            cx1 = min(img.width, int((b["x1"] + pad_pt) * sx))
            cy0 = max(0, int((_ytop - pad_pt) * sy))
            cy1 = min(img.height, int((_ybot + pad_pt) * sy))
            if cx1 <= cx0 or cy1 <= cy0:
                continue
            cp = f"{base}_漏翻明细_第{pno + 1}页_{j}.png"
            img.crop((cx0, cy0, cx1, cy1)).save(cp)
            crops.append({"path": cp, "text": b["text"]})
        qa.extra.setdefault("missed_overview", []).append(overview)
        qa.extra.setdefault("missed_crops", []).extend(crops)
    except Exception:  # noqa: BLE001
        pass
    qa.extra["missed_total"] = qa.extra.get("missed_total", 0) + len(missed)


def process_pdf(input_path: str, output_path: str, config: Dict,
                progress_cb: Optional[Callable[..., None]] = None,
                ) -> Tuple[QAReport, List[str]]:
    raw_cfg = config if isinstance(config, dict) else {}
    _pdf_manual_boxes = raw_cfg.get("pdf_manual_boxes") or []
    if isinstance(_pdf_manual_boxes, dict):
        _pdf_manual_boxes = _pdf_manual_boxes.get("norm") or _pdf_manual_boxes.get("boxes") or []
    if not isinstance(_pdf_manual_boxes, (list, tuple)):
        _pdf_manual_boxes = []
    _dedupe_rep = bool(raw_cfg.get("dedupe_repeated_text", True))
    cfg = validate_config(config)
    logs: List[str] = []
    qa = QAReport()

    def log(msg: str, frac: Optional[float] = None):
        logs.append(msg)
        if progress_cb:
            try:
                progress_cb(msg, frac)
            except TypeError:
                progress_cb(msg)

    memory = TranslationMemory(cfg.get("cache_path", ""), cfg["glossary"],
                               cfg.get("direction", "en2zh"))
    doc = fitz.open(input_path)
    n_pages = max(1, len(doc))

    try:
        for pno in range(len(doc)):
            page = doc[pno]
            log(f"第 {pno + 1} 页：正在提取文字…", 0.02 + 0.02 * pno / n_pages)
            # 旋转页面先转正，坐标就和肉眼一致
            try:
                if page.rotation:
                    page.remove_rotation()
            except Exception:
                pass
            page_w, page_h = float(page.rect.width), float(page.rect.height)

            words_count = len(page.get_text("words") or [])
            blocks = extract_blocks(page, page_w, page_h, cfg["exclude_right_ratio"])

            # OCR 模式：auto=文字层缺失/稀少时兜底；force=整页强制 OCR（CAD 矢量导出、扫描件）；off=不 OCR
            mode = cfg.get("ocr_mode", "auto")
            need_ocr = mode == "force" or (mode == "auto" and (words_count < OCR_MIN_WORDS or not blocks))
            # CAD 矢量导出：文字全是线条/文字层只有零星几十条，而图元上万 → 自动兜底整页 OCR
            if mode == "auto" and not need_ocr and len(blocks) < 80:
                try:
                    n_draw = len(page.get_drawings())
                except Exception:
                    n_draw = 0
                if n_draw > 3000:
                    need_ocr = True
                    log(f"第 {pno + 1} 页：文字层仅 {len(blocks)} 条但矢量图元 {n_draw} 个，"
                        "判断为 CAD 导出图，自动改用整页 OCR")
            if need_ocr:
                ocr_p_base = 0.02 + 0.02 * pno / n_pages
                if mode == "force" or not blocks:
                    blocks = []
                try:
                    def _on_tile(ti, tn, _base=ocr_p_base):
                        log(f"第 {pno + 1} 页：分块 OCR 识别中 {ti}/{tn}",
                            min(0.16, _base + 0.12 * ti / max(1, tn)))
                    ocr_blocks = _ocr_blocks(page, page_h, on_tile=_on_tile)
                except Exception as e:  # noqa: BLE001
                    log(f"第 {pno + 1} 页 OCR 失败：{e}")
                    ocr_blocks = []
                if ocr_blocks:
                    log(f"第 {pno + 1} 页：OCR 识别到 {len(ocr_blocks)} 块文字"
                        f"（文字层仅 {words_count} 词）", 0.18 + 0.02 * pno / n_pages)
                    blocks = ocr_blocks

            blocks = _dedupe_blocks(blocks)
            raw_n = len(blocks)
            blocks = _merge_multiline_blocks(blocks, cfg.get("direction", "en2zh"))
            before_code = len(blocks)
            blocks = _clean_blocks(blocks, cfg.get("direction", "en2zh"))
            if raw_n != len(blocks):
                log(f"第 {pno + 1} 页：{raw_n} 行文字去重/归并/剔除图号后 {len(blocks)} 条"
                    f"（整句翻译，避免按行拆错）")

            # 手动框选不翻译区域（归一化坐标，应用到每一页的相同位置）
            if _pdf_manual_boxes:
                blocks, _skip_mb = _filter_manual_boxes(blocks, page_w, page_h, _pdf_manual_boxes)
                if _skip_mb or pno == 0:
                    log(f"第 {pno + 1} 页：已按手动框选（{len(_pdf_manual_boxes)} 个区域）跳过文字 {_skip_mb} 条")

            # AI 整图规划：先看整页缩略图决定哪些需要翻译（图签只留图名等）
            if cfg.get("ai_plan", True) and blocks:
                before_plan = len(blocks)
                blocks = _ai_plan_page(page, blocks, cfg, log)
                qa.extra["plan_skipped"] = (qa.extra.get("plan_skipped", 0)
                                             + before_plan - len(blocks))

            # 相同原文只调用一次 API，但每一处都落图（与 DXF 路径及 UI 文案一致）。
            # 旧行为直接删掉重复块，导致重复标注只有第一处有译文；API 层去重
            # 在下方 uniq 构造处已实现，这里只统计重复处数供日志/对账。
            if blocks:
                _seen_keys = set()
                _dup_n = 0
                for _b in blocks:
                    _k = " ".join(str(_b.get("text", "")).split()).upper()
                    if _k and _k in _seen_keys:
                        _dup_n += 1
                    elif _k:
                        _seen_keys.add(_k)
                if _dup_n:
                    qa.extra["repeated_placed"] = qa.extra.get("repeated_placed", 0) + _dup_n
                    log(f"第 {pno + 1} 页：相同原文 {_dup_n} 处重复出现，"
                        f"只调用一次翻译、每处都落图")

            qa.total += len(blocks)
            log(f"第 {pno + 1} 页：确认待翻译 {len(blocks)} 条", 0.04 + 0.02 * pno / n_pages)
            if not blocks:
                continue

            # 去重：同一英文只送一次 API
            texts = [b["text"] for b in blocks]
            uniq, seen = [], set()
            for t in texts:
                k = t.strip().upper()
                if k and k not in seen:
                    seen.add(k)
                    uniq.append(t)
            batches = [list(b) for b in split_batches(uniq, cfg["max_texts_per_request"])]
            qa.unique += len(uniq)
            n_batches = max(1, len(batches))
            p_base = (pno + 0.15) / n_pages
            p_span = 0.8 / n_pages
            t0 = time.time()
            log(f"第 {pno + 1} 页：唯一文本 {len(uniq)} 条，分 {n_batches} 批并发翻译…",
                min(0.97, p_base))

            def _on_done(done_n, total_n, _size, _base=p_base, _span=p_span, _t0=t0):
                msg = f"  第 {pno + 1} 页翻译进度 {done_n}/{total_n} 批（已用时 {time.time() - _t0:.0f} 秒）"
                logs.append(msg)
                if progress_cb:
                    try:
                        progress_cb(msg, min(0.97, _base + _span * done_n / max(1, total_n)))
                    except TypeError:
                        progress_cb(msg)

            res, prob = translate_batches_parallel(batches, cfg, memory, on_done=_on_done)
            zmap = {}
            for batch, tr in zip(batches, res):
                for t, zh in zip(batch, tr):
                    zmap[t.strip().upper()] = zh
            translations: List[str] = [zmap.get(t.strip().upper(), "") for t in texts]
            for p in prob:
                qa.add_problem(p)

            # AI 复核：对译文缺失/没通过质检的条目重新翻译修补
            if cfg.get("ai_review", True):
                translations = _repair_missing_translations(blocks, translations, cfg, memory, log, qa)

            log(f"第 {pno + 1} 页：正在排版落图…", min(0.98, p_base + p_span))
            missed = _place_and_write(page, page_h, blocks, translations, cfg, qa, pno, log=log)
            if missed:
                log(f"第 {pno + 1} 页：有 {len(missed)} 处没落中文，已生成红框标注截图供复核")
                _save_missed_images(page, page_h, missed, output_path, pno, qa)

        try:
            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            doc.save(output_path, garbage=3, deflate=True)
            log(f"已落图 {qa.placed} 处，无空位 {qa.no_slot} 处", 0.99)
        except Exception as e:  # noqa: BLE001
            log(f"保存失败：{e}")
            qa.add_problem(f"保存失败：{e}")
    finally:
        doc.close()

    log(qa.text(), 1.0)
    return qa, logs
