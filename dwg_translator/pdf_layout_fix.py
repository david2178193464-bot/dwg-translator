# -*- coding: utf-8 -*-
"""PDF 竖排标注 / 重复标注 / 译文排版修正补丁（运行时包装 pdf_backend，不替换原文件）。

解决的问题：
1. CAD 导出的竖排标注（旋转 90°/270°）按列拆开翻译会把 TREASURE COVE 拆成
   TREASURE / COVE 分别翻出“寻宝游乐设施”“灯槽”且互相叠字。这里按「同一标签多列」
   整块合并后再送翻译，译文保持竖排（多列自动折列、放不下自动缩字）贴原文旁。
2. 三个相同完整标注（名称+长宽高）只翻译第一处；但纯长宽高行不能因为别处翻过
   就跳过本处，且尺寸不能被 AI 整图规划当作纯代号跳过。
3. 多行横排译文断行时不把数字/单位/英文单词从中间劈开，并清理重复短句。
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Tuple

from . import core as _core
from . import pdf_backend as pb
from .core import estimate_width, resolve_font_path, resolve_latin_font_path

_APPLIED = False

_DIM_UNIT = r"[WLHDBT]\d+(?:\.\d+)?"
_DIM_ALL_RE = re.compile(r"(?:^|[^A-Za-z])[WLHDT]\s*\d+(?:\.\d+)?\s*[xX×*]\s*(?:[WLHD]\s*)?\d+", re.IGNORECASE)
_VTOK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.%+\-/×xX#]*|\s+|.", re.S)
_NOTE_START_RE = re.compile(r"^\s*(?:\d+\s*[.)、]|[-•*]\s+)")


def _is_dimension_only(text: str) -> bool:
    s = str(text or "").upper().replace("×", "X").replace("*", "X")
    s = re.sub(r"[\s,;:()\[\]{}]", "", s)
    if not s:
        return False
    parts = re.findall(r"[WLHDBT]\d+(?:\.\d+)?", s)
    if not parts:
        return False
    rest = re.sub(r"[WLHDBT]\d+(?:\.\d+)?|X", "", s)
    return not rest


def _has_dimension_label(text: str) -> bool:
    if _is_dimension_only(text):
        return True
    return bool(_DIM_ALL_RE.search(str(text or "")))


def _group_vertical_blocks(vlines: List[dict]) -> List[dict]:
    clusters: List[dict] = []
    for ln in sorted(vlines, key=lambda x: (x["x0"], -x["y_top"])):
        target = None
        for c in clusters:
            if c["vdir"] != ln["vdir"]:
                continue
            ov = min(c["y_top"], ln["y_top"]) - max(c["y_bottom"], ln["y_bottom"])
            min_h = min(c["y_top"] - c["y_bottom"], ln["y_top"] - ln["y_bottom"])
            if min_h <= 0 or ov < 0.45 * min_h:
                continue
            last = c["lines"][-1]
            gap = ln["x0"] - last["x1"]
            max_gap = max(1.7 * max(ln["glyph_h"], last["glyph_h"]), 5.0)
            if gap < -0.45 * ln["glyph_h"] or gap > max_gap:
                continue
            if not (0.5 <= ln["glyph_h"] / max(last["glyph_h"], 1e-6) <= 2.2):
                continue
            target = c
            break
        if target is None:
            clusters.append({"vdir": ln["vdir"], "lines": [ln], "x0": ln["x0"], "x1": ln["x1"],
                             "y_bottom": ln["y_bottom"], "y_top": ln["y_top"]})
        else:
            target["lines"].append(ln)
            target["x0"] = min(target["x0"], ln["x0"])
            target["x1"] = max(target["x1"], ln["x1"])
            target["y_bottom"] = min(target["y_bottom"], ln["y_bottom"])
            target["y_top"] = max(target["y_top"], ln["y_top"])

    out: List[dict] = []
    for c in clusters:
        lines = c["lines"]
        if c["vdir"] > 0:
            lines = sorted(lines, key=lambda l: -l["x0"])
        else:
            lines = sorted(lines, key=lambda l: l["x0"])
        text = ""
        for ln in lines:
            t = str(ln["text"]).strip()
            if not t:
                continue
            if not text:
                text = t
            elif t.startswith("-") or text.endswith("-"):
                text += t
            else:
                text += " " + t
        if not text:
            continue
        hs = sorted(l["glyph_h"] for l in lines)
        gh = max(1.0, float(hs[len(hs) // 2]))
        out.append({
            "text": text, "x0": c["x0"], "x1": c["x1"],
            "y_bottom": c["y_bottom"], "y_top": c["y_top"],
            "height": gh, "glyph_h": gh,
            "vertical": True, "vdir": c["vdir"], "cols": [l["text"] for l in lines],
        })
    return out


def _extract_blocks(page, page_w: float, page_h: float, exclude_right_ratio: float) -> List[dict]:
    fitz = pb.fitz
    vlines: List[dict] = []
    vrects = []
    try:
        dct = page.get_text("dict")
    except Exception:
        dct = {"blocks": []}
    for b in dct.get("blocks", []):
        if b.get("type") != 0:
            continue
        for l in b.get("lines", []):
            dr = l.get("dir") or (1.0, 0.0)
            if not (abs(dr[0]) < 0.3 and abs(dr[1]) > 0.7):
                continue
            spans = [s for s in (l.get("spans") or []) if str(s.get("text", "")).strip()]
            if not spans:
                continue
            txt = " ".join(str(s.get("text", "")).strip() for s in spans).strip()
            if not txt:
                continue
            r = fitz.Rect(l.get("bbox") or (0, 0, 0, 0))
            if r.x1 <= r.x0 or r.y1 <= r.y0:
                continue
            glyph_h = max([float(s.get("size", 0) or 0) for s in spans] + [r.width, 1.0])
            glyph_h = min(glyph_h, max(r.width, 1.0)) if r.width > 0 else glyph_h
            vlines.append({
                "text": txt, "x0": float(r.x0), "x1": float(r.x1),
                "y_bottom": float(page_h - r.y1), "y_top": float(page_h - r.y0),
                "glyph_h": max(1.0, float(glyph_h)),
                "vdir": 1 if float(dr[1]) > 0 else -1,
            })
            vrects.append(r)

    words = page.get_text("words")
    vis = []
    for w in words:
        x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4]
        cx = (x0 + x1) / 2
        cy = (y0 + y1) / 2
        in_v = False
        for vr in vrects:
            if vr.x0 - 0.6 <= cx <= vr.x1 + 0.6 and vr.y0 - 0.6 <= cy <= vr.y1 + 0.6:
                in_v = True
                break
        if in_v:
            continue
        if exclude_right_ratio > 0 and cx / page_w > 1 - exclude_right_ratio:
            continue
        vis.append({
            "text": str(text).strip(),
            "x0": float(x0), "x1": float(x1),
            "top": page_h - float(y0), "bottom": page_h - float(y1),
        })
    blocks = pb._group_rows(vis, gap_factor=1.8)
    for vb in _group_vertical_blocks(vlines):
        if exclude_right_ratio > 0:
            cx = (vb["x0"] + vb["x1"]) / 2
            if cx / page_w > 1 - exclude_right_ratio:
                continue
        blocks.append(vb)
    return blocks


def _dedupe_repeated_blocks(blocks: List[dict]) -> Tuple[List[dict], int]:
    seen = set()
    kept: List[dict] = []
    removed = 0
    for b in blocks:
        raw = str(b.get("text", ""))
        key = re.sub(r"\s+", " ", raw).strip().upper()
        if not key or _is_dimension_only(raw):
            kept.append(b)
            continue
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        kept.append(b)
    return kept, removed


def _split_translation(zh: str, parts: List[dict]) -> List[str]:
    n = len(parts)
    if n <= 1:
        return [zh]
    weights = [max(1, len(str(p.get("text", "")).strip())) for p in parts]
    total = sum(weights)
    punct = "，,、。；;：:）)"
    ascii_tok = re.compile(r"[A-Za-z0-9.%+\-/×xX#]")

    def _is_tok(ch: str) -> bool:
        return bool(ch) and bool(ascii_tok.match(ch))

    def _cut_ok(cand: int) -> int:
        left, right = zh[cand - 1], zh[cand]
        if left in punct:
            return 0
        if left == " " or right == " ":
            return 0
        if left in "×xX" or right in "×xX":
            return 1 if (left in "×xX" and right in "宽深高长") else 99
        if _is_tok(left) and _is_tok(right):
            return 99
        if _is_tok(left) and right in "宽深高长":
            return 1
        return 1

    pieces: List[str] = []
    pos = 0
    acc = 0
    for i, w in enumerate(weights):
        acc += w
        if i == n - 1:
            end = len(zh)
        else:
            target = round(len(zh) * acc / total)
            target = max(pos + 1, min(len(zh) - 1, target))
            best = None
            for off in range(0, max(3, len(zh))):
                for cand in (target + off, target - off):
                    if pos < cand < len(zh):
                        cost = _cut_ok(cand)
                        if cost < 99:
                            key = (cost, off)
                            if best is None or key < best[0]:
                                best = (key, cand)
                if best is not None and best[0][0] == 0 and off >= 2:
                    break
            end = best[1] if best is not None else target
            end = max(pos + 1, min(len(zh), end))
        pieces.append(zh[pos:end])
        pos = end
    return pieces


def _normalize_translation(zh: str) -> str:
    s = str(zh or "").replace("\u00a0", " ").replace("\u200b", "").replace("\u200c", "")
    s = re.sub(r"\s+", " ", s).strip()
    m = re.fullmatch(r"(.{2,40}?)(?:\s+|，|,)+\1", s)
    if m:
        s = m.group(1).strip()
    return s


def _wrap_vertical_columns(text: str, max_len: float, fs: float) -> List[str]:
    tokens = _VTOK_RE.findall(str(text or ""))
    cols: List[str] = []
    cur = ""
    for tok in tokens:
        if tok == "\n":
            if cur:
                cols.append(cur)
                cur = ""
            continue
        if tok.isspace():
            if cur and not cur.endswith(" "):
                cur += " "
            continue
        cand = cur + tok
        if estimate_width(cand, fs) <= max_len:
            cur = cand
            continue
        if cur.strip():
            cols.append(cur.strip())
            cur = ""
        if estimate_width(tok, fs) <= max_len:
            cur = tok
            continue
        buf = ""
        for ch in tok:
            if buf and estimate_width(buf + ch, fs) > max_len:
                cols.append(buf)
                buf = ch
            else:
                buf += ch
        cur = buf
    if cur.strip() or not cols:
        cols.append(cur.strip())
    return cols


def _write_vertical_text(page, page_h: float, x_left: float, y_anchor: float,
                         text: str, fs: float, font_ok: bool, font_path: str,
                         cfg: Dict, up: bool = True) -> None:
    fitz = pb.fitz
    kw = dict(fontsize=fs, color=tuple(cfg["text_color"]))
    latin = cfg.get("direction", "en2zh") == "zh2en"
    if up:
        rot = 90
        ox = x_left + fs * 0.95
        oy = page_h - y_anchor
    else:
        rot = 270
        ox = x_left + fs * 0.30
        oy = page_h - y_anchor
    if font_ok and font_path and os.path.isfile(font_path):
        page.insert_text(fitz.Point(ox, oy), text, fontname="cnfont",
                         fontfile=font_path, rotate=rot, **kw)
    else:
        page.insert_text(fitz.Point(ox, oy), text,
                         fontname="helv" if latin else "china-s", rotate=rot, **kw)


def _try_vertical_place(block: dict, zh: str, page, page_h: float, page_w: float,
                        obstacles: List, placed: List, cfg: Dict,
                        std_fs, fs_floor: float, font_ok: bool, font_path: str):
    src_len = max(3.0, float(block["y_top"]) - float(block["y_bottom"]))
    gh = float(block.get("glyph_h") or block.get("height") or 3.0)
    base = min(std_fs(gh), max(3.4, gh * 1.7))
    base = max(base, fs_floor * 0.9)
    floor = max(2.4, fs_floor * 0.8)
    up = int(block.get("vdir", -1)) < 0
    gap = max(1.2, float(cfg["text_gap"]))
    margin = float(cfg["page_margin"])
    fs = base
    seen_fs = set()
    while fs >= floor - 1e-9:
        fsk = round(fs, 2)
        if fsk in seen_fs:
            break
        seen_fs.add(fsk)
        for stretch in (1.05, 1.65):
            max_col = max(src_len * stretch, fs * 3.0)
            cols = _wrap_vertical_columns(zh, max_col, fs)
            if not cols:
                continue
            col_w = fs * 1.12
            total_w = col_w * len(cols)
            for side in ("right", "left"):
                if side == "right":
                    x_start = float(block["x1"]) + gap
                else:
                    x_start = float(block["x0"]) - gap - total_w
                boxes = []
                ok = True
                for i, col in enumerate(cols):
                    colx = x_start + i * col_w
                    length = estimate_width(col, fs) + fs * 0.25
                    if up:
                        yb = float(block["y_bottom"])
                        yt = yb + length
                    else:
                        yt = float(block["y_top"])
                        yb = yt - length
                    box = pb.Box(colx, yb, colx + col_w, yt)
                    if (box.x0 < margin or box.x1 > page_w - margin
                            or box.y_bottom < margin or box.y_top > page_h - margin
                            or any(box.overlaps(o) for o in obstacles)
                            or any(box.overlaps(p) for p in placed)
                            or any(box.overlaps(b) for b in boxes)):
                        ok = False
                        break
                    boxes.append(box)
                if ok and boxes:
                    try:
                        anchor = float(block["y_bottom"]) if up else float(block["y_top"])
                        for col, box in zip(cols, boxes):
                            _write_vertical_text(page, page_h, box.x0, anchor, col, fs,
                                                 font_ok, font_path, cfg, up=up)
                        return boxes, fs
                    except Exception:
                        continue
        nxt = pb.shrink_step(fs, floor)
        if nxt >= fs - 1e-9:
            break
        fs = nxt
    return None


def apply() -> None:
    global _APPLIED
    if _APPLIED:
        return
    _APPLIED = True

    orig_merge = pb._merge_multiline_blocks
    orig_plan = pb._ai_plan_page
    orig_place = pb._place_and_write

    pb._is_dimension_only = _is_dimension_only
    pb._has_dimension_label = _has_dimension_label
    pb._group_vertical_blocks = _group_vertical_blocks
    pb.extract_blocks = _extract_blocks
    pb._dedupe_repeated_blocks = _dedupe_repeated_blocks
    pb._split_translation = _split_translation
    pb._normalize_translation = _normalize_translation
    pb._wrap_vertical_columns = _wrap_vertical_columns
    pb._write_vertical_text = _write_vertical_text

    def _merge_multiline_blocks(blocks, direction="en2zh"):
        if not blocks:
            return []
        vblocks = [dict(b) for b in blocks if b.get("vertical")]
        horiz = [b for b in blocks if not b.get("vertical")]
        out = orig_merge(horiz, direction) if horiz else []
        out.extend(vblocks)
        out.sort(key=lambda x: (-x["y_top"], x["x0"]))
        return out

    def _ai_plan_page(page, blocks, cfg, log):
        out = orig_plan(page, blocks, cfg, log)
        kept_ids = {id(b) for b in out}
        protected_ids = {id(b) for b in blocks if _has_dimension_label(b.get("text", ""))}
        if protected_ids - kept_ids:
            kept_ids |= protected_ids
            out = [b for b in blocks if id(b) in kept_ids]
        return out

    def _place_and_write(page, page_h, blocks, translations, cfg, qa, pno, log=None):
        if log is None:
            def log(_m):
                return None
        if not blocks:
            return orig_place(page, page_h, blocks, translations, cfg, qa, pno, log=log)
        norm = [_normalize_translation(z or "") for z in translations]
        page_w = page.rect.width
        v_idx = [i for i, b in enumerate(blocks) if b.get("vertical")]
        handled = set()
        extra_blocks, extra_trans = [], []
        if v_idx:
            obstacles = []
            for b in blocks:
                for p in (b.get("parts") or [b]):
                    obstacles.append(pb.Box(p["x0"], p["y_bottom"], p["x1"], p["y_top"]))
            placed_v = []
            font_path = (resolve_latin_font_path(cfg.get("font_path", ""))
                         if cfg.get("direction") == "zh2en" else resolve_font_path(cfg.get("font_path", "")))
            font_ok = bool(font_path) and os.path.isfile(font_path)
            _hs = sorted(p.get("height", 0.0) for b in blocks
                         for p in (b.get("parts") or [b]) if p.get("height", 0.0) > 0.5)
            _med_h = _hs[len(_hs) // 2] if _hs else 8.0
            _scale = float(cfg.get("_ai_font_scale", 1.0) or 1.0)
            _fs_floor = max(3.0, cfg["min_font_size"] * 0.55)

            def _std_fs(h):
                if h > _med_h * 2.0:
                    base = min(h, _med_h * 2.4) * cfg["font_size_ratio"]
                else:
                    base = _med_h * cfg["font_size_ratio"]
                base = pb.fit_font_size(base, cfg["min_font_size"], cfg["max_font_size"])
                return max(_fs_floor, min(cfg["max_font_size"], base * _scale))

            for i in v_idx:
                b = blocks[i]
                zh = norm[i]
                if not zh or zh.upper() == b["text"].strip().upper():
                    continue
                res = _try_vertical_place(b, zh, page, page_h, page_w, obstacles, placed_v,
                                          cfg, _std_fs, _fs_floor, font_ok, font_path)
                if res is None:
                    continue
                boxes, _fs = res
                placed_v.extend(boxes)
                handled.add(i)
                qa.translated += 1
                qa.placed += 1
                for bx in boxes:
                    extra_blocks.append({"text": zh, "x0": bx.x0, "x1": bx.x1,
                                         "y_bottom": bx.y_bottom, "y_top": bx.y_top,
                                         "height": 0.1})
                    extra_trans.append(zh)

        rem_b, rem_z = [], []
        for i, (b, z) in enumerate(zip(blocks, norm)):
            if i in handled:
                continue
            rem_b.append(b)
            rem_z.append(z)
        before_skip = qa.skipped
        missed = orig_place(page, page_h, rem_b + extra_blocks, rem_z + extra_trans,
                            cfg, qa, pno, log=log)
        if extra_blocks:
            qa.skipped = max(before_skip, qa.skipped - len(extra_blocks))
        return missed

    pb._merge_multiline_blocks = _merge_multiline_blocks
    pb._ai_plan_page = _ai_plan_page
    pb._place_and_write = _place_and_write

    # 提示词：调用原 _build_prompt 后追加中文译文规则（已有同样规则的本地新版自动跳过）
    orig_build = _core._build_prompt

    def _build_prompt(texts, profession, glossary, direction="en2zh", domain="drawing",
                      **kwargs):
        p = orig_build(texts, profession, glossary, direction=direction, domain=domain,
                       **kwargs)
        if direction != "en2zh" or domain != "drawing" or "专有名称" in p:
            return p
        extra = (
            "\n额外规则：\n"
            "- 游乐项目/设备/品牌等专有名称要作为一个整体意译，不要逐词拆开；"
            "如 MONOPOLY ROLL N GO=大富翁滚球游乐设施，TREASURE COVE=寻宝湾/寻宝乐园（项目名里的 COVE 不是“灯槽”）。\n"
            "- 设备/项目名称后附的长宽高尺寸（如 W2108xD1321xH3022、W830xD2170xH2560）必须完整译出，"
            "写成“宽2108×深1321×高3022”这种形式，不能省略、不能只翻译名称；原文按多列竖排给的名称+尺寸要合成一句完整标注翻译。\n"
        )
        return p + extra

    _core._build_prompt = _build_prompt
