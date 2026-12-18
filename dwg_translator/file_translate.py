# -*- coding: utf-8 -*-
"""通用文件翻译：Word(docx) / Excel(xlsx) / PDF / 图片，尽量保持原版式，只用火山方舟 API。

设计参考 DeepL 文件翻译的体验：上传原文件 -> 输出同格式译文文件，字体/表格/图片/公式尽量不动。
- DOCX：按段落/单元格翻译，保留段落样式、表格结构、图片；混合格式段落按 run 逐个翻译以保留加粗/斜体。
- XLSX：按单元格翻译，保留公式、样式、列宽、合并单元格；公式不翻译。
- PDF：PyMuPDF 文字层按块原位替换（盖原字 + 自适应字号重写）；扫描件无文字层时逐页走 OCR + 图片重绘。
- 图片：RapidOCR 本地识别文字框 -> 修复背景擦除原文 -> 按框重绘译文。
"""

from __future__ import annotations

import io
import os
import re
import tempfile
import time
from typing import Callable, Dict, List, Optional, Tuple

from .core import (
    QAReport, TranslationMemory, estimate_width, get_usage, record_usage,
    reset_usage, resolve_font_path, resolve_latin_font_path, split_batches,
    translate_batches_parallel, validate_config,
)

SUPPORTED_EXTS = (".docx", ".xlsx", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_MEANINGFUL_ASCII_RE = re.compile(r"[A-Za-z]{2,}")


def should_translate_doc(text: str, target: str = "en") -> bool:
    """文档文本过滤：中文→英文时只翻含汉字的；英文→中文时翻含英文单词的。"""
    t = (text or "").strip()
    if not t:
        return False
    if t.startswith(("http://", "https://", "www.")) or "@" in t and " " not in t:
        return False
    if target == "en":
        if not _CJK_RE.search(t):
            return False
        # 纯中文标点/数字/单个单位不翻
        if not re.sub(r"[\s\d.,:;!?()（）\[\]{}%+\-—_/\\|'\"“”‘’、。，；：！？]", "", t):
            return False
        return True
    # target == zh
    if not _MEANINGFUL_ASCII_RE.search(t):
        return False
    # 纯代号/尺寸/公式片段：如 DN100 / PN16 / M12x30 / Rev. A
    if re.fullmatch(r"[A-Za-z0-9.\-#/×xX+*()\[\]: ]+", t) and re.search(r"\d", t):
        return False
    return True


def _direction_for_target(target: str) -> str:
    return "zh2en" if target == "en" else "en2zh"


def _make_doc_cfg(cfg: Dict, target: str) -> Dict:
    c = dict(cfg)
    c["domain"] = "document"
    c["direction"] = _direction_for_target(target)
    c["profession"] = "通用文档"
    return validate_config(c)


def translate_texts_doc(texts: List[str], cfg: Dict, target: str,
                        memory: Optional[TranslationMemory] = None,
                        progress_cb: Optional[Callable[[str, Optional[float]], None]] = None):
    """并发批量翻译文档文本。返回 (与 texts 对齐的译文列表, 问题列表, 唯一文本数)。"""
    doc_cfg = _make_doc_cfg(cfg, target)
    if memory is None:
        memory = TranslationMemory(doc_cfg.get("cache_path", ""), doc_cfg.get("glossary"), doc_cfg["direction"])

    uniq: List[str] = []
    seen = set()
    for t in texts:
        k = (t or "").strip()
        if k and k.upper() not in seen:
            seen.add(k.upper())
            uniq.append(k)
    if not uniq:
        return ["" for _ in texts], [], 0

    batches = [list(b) for b in split_batches(uniq, doc_cfg["max_texts_per_request"])]
    t0 = time.time()

    def _on_done(done_n, total_n, _size):
        if progress_cb:
            try:
                progress_cb(f"翻译进度 {done_n}/{total_n} 批（{time.time() - t0:.0f}s）",
                            done_n / max(1, total_n))
            except Exception:
                pass

    results, problems = translate_batches_parallel(batches, doc_cfg, memory, on_done=_on_done)
    zmap: Dict[str, str] = {}
    for batch, tr in zip(batches, results):
        for src, dst in zip(batch, tr):
            zmap[src.strip().upper()] = dst
    out = [zmap.get((t or "").strip().upper(), "") for t in texts]
    return out, problems, len(uniq)


# ----------------------------------------------------------------------
# DOCX
# ----------------------------------------------------------------------
def _run_sig(run):
    f = getattr(run, "font", None)
    return (
        bool(run.bold), bool(run.italic), bool(run.underline),
        getattr(f, "name", None), getattr(f, "size", None),
    )


def _docx_paragraph_units(doc):
    """收集需要翻译的段落单元（正文、表格、页眉页脚）。"""
    units = []

    def add_para(p):
        text = (p.text or "").strip()
        if text:
            units.append(("para", p, text))

    def walk_table(tbl):
        for row in tbl.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    add_para(p)
                for t in cell.tables:
                    walk_table(t)

    def walk_story(story):
        for p in story.paragraphs:
            add_para(p)
        for t in story.tables:
            walk_table(t)

    walk_story(doc)
    for section in doc.sections:
        for container in (section.header, section.footer, section.first_page_header,
                          section.first_page_footer, section.even_page_header,
                          section.even_page_footer):
            try:
                walk_story(container)
            except Exception:
                pass
    return units


def _apply_docx_paragraph(p, original: str, translated: str) -> None:
    """把译文写回段落同时尽量保留格式：格式一致 -> 写入第一个 run；格式混合 -> 按 run 单独翻译。"""
    if not translated:
        return
    runs = [r for r in p.runs if r.text]
    if not runs:
        p.add_run(translated)
        return
    sigs = {_run_sig(r) for r in runs}
    if len(sigs) == 1:
        runs[0].text = translated
        for r in runs[1:]:
            r.text = ""
    else:
        # 混合格式：如果只有一个 run 有实际文字也直接替换
        non_ws = [r for r in runs if r.text.strip()]
        if len(non_ws) == 1:
            non_ws[0].text = translated
        else:
            # 按 run 长度比例拆分译文，保留第一个 run 的粗体/斜体等风格骨架
            total = sum(len(r.text) for r in runs) or 1
            pos = 0
            for idx, r in enumerate(runs):
                share = len(r.text) / total
                nxt = len(translated) if idx == len(runs) - 1 else min(len(translated), pos + max(1, round(len(translated) * share)))
                r.text = translated[pos:nxt]
                pos = nxt


def translate_docx(input_path: str, output_path: str, cfg: Dict, target: str = "en",
                   progress_cb: Optional[Callable] = None, memory=None) -> Tuple[QAReport, List[str]]:
    import docx
    qa = QAReport()
    logs: List[str] = []

    def log(msg, frac=None):
        logs.append(msg)
        if progress_cb:
            try:
                progress_cb(msg, frac)
            except TypeError:
                progress_cb(msg)

    log("正在读取 Word 文档…", 0.02)
    doc = docx.Document(input_path)
    units = _docx_paragraph_units(doc)
    todo = [u for u in units if should_translate_doc(u[2], target)]
    qa.total = len(units)
    texts_all = [u[2] for u in todo]
    uniq = sorted(set(texts_all), key=texts_all.index)
    qa.unique = len(uniq)
    log(f"共 {len(units)} 段文字，其中待翻译 {len(todo)} 段（去重后 {len(uniq)} 条）", 0.08)
    if not todo:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        doc.save(output_path)
        return qa, logs

    results, problems, _ = translate_texts_doc(texts_all, cfg, target, memory,
                                                progress_cb=lambda m, f=None: log(m, 0.1 + 0.8 * (f or 0)))
    for p in problems:
        qa.add_problem(p)
    zmap = {}
    for src, dst in zip(texts_all, results):
        if dst:
            zmap[src.strip().upper()] = dst
    for kind, p, text in todo:
        tr = zmap.get(text.strip().upper(), "")
        if not tr:
            qa.skipped += 1
            continue
        try:
            _apply_docx_paragraph(p, text, tr)
            qa.translated += 1
            qa.placed += 1
        except Exception as e:  # noqa: BLE001
            qa.add_problem(f"写入段落失败：{e}")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    doc.save(output_path)
    log(f"Word 翻译完成：已翻译 {qa.translated}/{qa.total} 段", 1.0)
    return qa, logs


# ----------------------------------------------------------------------
# XLSX
# ----------------------------------------------------------------------
def translate_xlsx(input_path: str, output_path: str, cfg: Dict, target: str = "en",
                   progress_cb: Optional[Callable] = None, memory=None) -> Tuple[QAReport, List[str]]:
    import openpyxl
    qa = QAReport()
    logs: List[str] = []

    def log(msg, frac=None):
        logs.append(msg)
        if progress_cb:
            try:
                progress_cb(msg, frac)
            except TypeError:
                progress_cb(msg)

    log("正在读取 Excel 工作簿…", 0.02)
    wb = openpyxl.load_workbook(input_path)
    cells = []
    total_cells = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is None:
                    continue
                total_cells += 1
                # 公式不翻译，只翻字符串单元格
                if isinstance(cell.value, str) and getattr(cell, "data_type", "") != "f":
                    if should_translate_doc(cell.value, target):
                        cells.append((ws.title, cell))
    qa.total = total_cells
    texts_all = [c.value for _, c in cells]
    uniq = sorted(set(texts_all), key=texts_all.index)
    qa.unique = len(uniq)
    log(f"共 {total_cells} 个非空单元格，其中待翻译 {len(cells)} 个（去重后 {len(uniq)} 条）", 0.08)
    if not cells:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        wb.save(output_path)
        return qa, logs

    results, problems, _ = translate_texts_doc(texts_all, cfg, target, memory,
                                                progress_cb=lambda m, f=None: log(m, 0.1 + 0.8 * (f or 0)))
    for p in problems:
        qa.add_problem(p)
    zmap = {}
    for src, dst in zip(texts_all, results):
        if dst:
            zmap[src.strip().upper()] = dst
    for (sheet, cell), src in zip(cells, texts_all):
        tr = zmap.get(src.strip().upper(), "")
        if not tr:
            qa.skipped += 1
            continue
        try:
            # 保留原样式；如果原来没开自动换行且译文较长，开启换行避免视觉上溢出
            cell.value = tr
            if len(tr) > len(src) * 1.25 and not cell.alignment.wrap_text:
                from copy import copy
                al = copy(cell.alignment)
                al.wrap_text = True
                cell.alignment = al
            qa.translated += 1
            qa.placed += 1
        except Exception as e:  # noqa: BLE001
            qa.add_problem(f"写入单元格失败：{e}")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    wb.save(output_path)
    log(f"Excel 翻译完成：已翻译 {qa.translated}/{qa.total} 个单元格", 1.0)
    return qa, logs


# ----------------------------------------------------------------------
# 图片
# ----------------------------------------------------------------------
_OCR = None


def _ocr_engine():
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR = RapidOCR()
    return _OCR


def _sample_text_color(img, bbox):
    """取文字框内最暗的一批像素中位数作为文字颜色，背景色取边缘中位数。"""
    import numpy as np
    x0, y0, x1, y1 = [int(v) for v in bbox]
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = max(x0 + 1, x1), max(y0 + 1, y1)
    crop = np.array(img.crop((x0, y0, x1, y1)).convert("RGB"))
    if crop.size == 0:
        return (0, 0, 0), (255, 255, 255)
    gray = crop.mean(axis=2)
    thr = np.percentile(gray, 12)
    dark = crop[gray <= thr]
    text_col = tuple(int(v) for v in np.median(dark, axis=0)) if len(dark) else (0, 0, 0)
    # 亮度限制，避免把浅底深字误判成浅色
    if sum(text_col) > 420:
        text_col = (0, 0, 0)
    border = np.concatenate([
        crop[0, :, :], crop[-1, :, :], crop[:, 0, :], crop[:, -1, :],
    ], axis=0)
    bg = tuple(int(v) for v in np.median(border, axis=0))
    return text_col, bg


def _group_ocr_boxes(items):
    """把同一水平行相邻的 OCR 文本框合并成一句，避免逐字词翻译丢上下文。"""
    if not items:
        return []
    # item: {"box": [x0,y0,x1,y1], "text": str}
    items = sorted(items, key=lambda d: (d["box"][1], d["box"][0]))
    rows = []
    for it in items:
        x0, y0, x1, y1 = it["box"]
        h = max(1, y1 - y0)
        placed = False
        for row in rows:
            ry0, ry1 = row["box"][1], row["box"][3]
            overlap = min(y1, ry1) - max(y0, ry0)
            if overlap > 0.5 * min(h, ry1 - ry0):
                row["items"].append(it)
                row["box"] = [min(row["box"][0], x0), min(ry0, y0),
                              max(row["box"][2], x1), max(ry1, y1)]
                placed = True
                break
        if not placed:
            rows.append({"box": [x0, y0, x1, y1], "items": [it]})
    groups = []
    for row in rows:
        row_items = sorted(row["items"], key=lambda d: d["box"][0])
        cur = [row_items[0]]
        for it in row_items[1:]:
            prev = cur[-1]
            gap = it["box"][0] - prev["box"][2]
            row_h = max(1, prev["box"][3] - prev["box"][1])
            if gap <= max(8.0, row_h * 1.2):
                cur.append(it)
            else:
                groups.append(_merge_group(cur))
                cur = [it]
        groups.append(_merge_group(cur))
    groups.sort(key=lambda d: (d["box"][1], d["box"][0]))
    return groups


def _merge_group(items):
    box = [min(i["box"][0] for i in items), min(i["box"][1] for i in items),
           max(i["box"][2] for i in items), max(i["box"][3] for i in items)]
    return {"box": box, "text": " ".join(i["text"].strip() for i in items if i["text"].strip())}


def _fit_font(text, font_path, max_w, max_h, start_size):
    from PIL import ImageFont
    size = max(8, int(start_size))
    while size > 6:
        font = ImageFont.truetype(font_path, size)
        # 允许最多 2 行
        bb = font.getbbox(text)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        if tw <= max_w * 1.08 and th <= max_h * 1.15:
            return font
        size = int(size * 0.88)
    return ImageFont.truetype(font_path, 7)


def _wrap_words(text, font, max_w):
    from PIL import ImageDraw
    dummy = ImageDraw.Draw(__import__("PIL").Image.new("RGB", (10, 10)))
    words = text.split()
    lines, cur = [], ""
    for w in words:
        cand = (cur + " " + w).strip()
        if not cur or dummy.textlength(cand, font=font) <= max_w:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines or [text]


def translate_image_obj(img, cfg: Dict, target: str = "en", memory=None,
                        progress_cb: Optional[Callable] = None):
    """翻译 PIL.Image 对象，返回 (翻译后的 Image, QAReport, logs, 译文映射)。"""
    import numpy as np
    from PIL import Image, ImageDraw
    qa = QAReport()
    logs: List[str] = []

    def log(m, frac=None):
        logs.append(m)
        if progress_cb:
            try:
                progress_cb(m, frac)
            except TypeError:
                progress_cb(m)

    log("正在识别图片文字…", 0.05)
    arr = np.array(img.convert("RGB"))
    ocr_res, _ = _ocr_engine()(arr)
    raw = []
    for line in (ocr_res or []):
        try:
            pts, txt, score = line[0], str(line[1]).strip(), float(line[2])
        except Exception:
            continue
        if score < 0.45 or not txt:
            continue
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        box = [min(xs), min(ys), max(xs), max(ys)]
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            continue
        raw.append({"box": box, "text": txt})
    groups = _group_ocr_boxes(raw)
    todo = [g for g in groups if should_translate_doc(g["text"], target)]
    qa.total = len(groups)
    qa.unique = len({g["text"].strip().upper() for g in todo})
    log(f"识别到 {len(groups)} 块文字，待翻译 {len(todo)} 块", 0.2)
    if not todo:
        return img, qa, logs, {}

    texts = [g["text"] for g in todo]
    results, problems, _ = translate_texts_doc(texts, cfg, target, memory,
                                                progress_cb=lambda m, f=None: log(m, 0.25 + 0.5 * (f or 0)))
    for p in problems:
        qa.add_problem(p)
    zmap = {}
    for s, t in zip(texts, results):
        if t:
            zmap[s.strip().upper()] = t

    out = img.convert("RGB").copy()
    # 1) 擦除原文字：OpenCV inpaint，背景复杂也比纯色块自然
    try:
        import cv2
        cv_arr = np.array(out)
        mask = np.zeros(cv_arr.shape[:2], dtype=np.uint8)
        for g in todo:
            x0, y0, x1, y1 = [int(v) for v in g["box"]]
            mask[max(0, y0 - 2):y1 + 2, max(0, x0 - 2):x1 + 2] = 255
        cv_arr = cv2.inpaint(cv_arr, mask, 3, cv2.INPAINT_TELEA)
        out = Image.fromarray(cv_arr)
    except Exception:
        d = ImageDraw.Draw(out)
        for g in todo:
            _, bg = _sample_text_color(out, g["box"])
            d.rectangle(g["box"], fill=bg)

    # 2) 重绘译文
    from PIL import ImageDraw
    draw = ImageDraw.Draw(out)
    font_path = resolve_latin_font_path("") if target == "en" else resolve_font_path("")
    for g in todo:
        tr = zmap.get(g["text"].strip().upper(), "")
        if not tr:
            qa.skipped += 1
            continue
        x0, y0, x1, y1 = g["box"]
        bw, bh = max(4.0, x1 - x0), max(4.0, y1 - y0)
        text_col, _ = _sample_text_color(img, g["box"])
        font = _fit_font(tr, font_path, bw, bh, max(10, bh * 0.92))
        lines = _wrap_words(tr, font, bw * 1.06) if target == "en" else [tr]
        if len(lines) > 2:
            lines = lines[:2]
            lines[-1] = lines[-1][: max(1, len(lines[-1]) - 1)] + "…"
        line_h = font.size * 1.05
        total_h = line_h * len(lines)
        # 译文比原文行高高时向上/向下扩一点；不超过图片边界
        ty = y0 + max(0, (bh - total_h) / 2)
        ty = max(0, min(ty, out.height - total_h - 1))
        for i, ln in enumerate(lines):
            draw.text((x0, ty + i * line_h), ln, font=font, fill=text_col)
        qa.translated += 1
        qa.placed += 1
    log(f"图片翻译完成：已重绘 {qa.placed}/{len(todo)} 块", 1.0)
    return out, qa, logs, zmap


def translate_image(input_path: str, output_path: str, cfg: Dict, target: str = "en",
                    progress_cb: Optional[Callable] = None, memory=None) -> Tuple[QAReport, List[str]]:
    from PIL import Image
    img = Image.open(input_path)
    out_img, qa, logs, _ = translate_image_obj(img, cfg, target, memory, progress_cb)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    ext = os.path.splitext(output_path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        out_img.convert("RGB").save(output_path, quality=95)
    else:
        out_img.save(output_path)
    return qa, logs


# ----------------------------------------------------------------------
# PDF
# ----------------------------------------------------------------------
def _is_scanned_pdf_page(page) -> bool:
    blocks = [b for b in (page.get_text("blocks") or []) if b[6] == 0 and str(b[4]).strip()]
    if blocks:
        return False
    return True


def _translate_pdf_page_vector(page, cfg: Dict, target: str, memory,
                               progress_cb: Optional[Callable] = None) -> Tuple[QAReport, List[str]]:
    """矢量/文字层 PDF 页：按文本块原位替换，保留图片、线条、表格边框。"""
    import pymupdf as fitz
    qa = QAReport()
    logs: List[str] = []

    blocks = [b for b in (page.get_text("blocks") or []) if b[6] == 0 and str(b[4]).strip()]
    todo = [b for b in blocks if should_translate_doc(str(b[4]).strip(), target)]
    qa.total = len(blocks)
    qa.unique = len({str(b[4]).strip().upper() for b in todo})
    if not todo:
        return qa, logs
    texts = [str(b[4]).strip().replace("\n", " ") for b in todo]
    results, problems, _ = translate_texts_doc(texts, cfg, target, memory, progress_cb)
    for p in problems:
        qa.add_problem(p)
    font_path = resolve_latin_font_path("") if target == "en" else resolve_font_path("")
    font_ok = bool(font_path) and os.path.isfile(font_path)

    for b, src, tr in zip(todo, texts, results):
        if not tr:
            qa.skipped += 1
            continue
        rect = fitz.Rect(b[:4])
        # 取原字号
        try:
            d = page.get_text("dict", clip=rect)
            sizes = [s.get("size", 10) for blk in d.get("blocks", []) for line in blk.get("lines", [])
                     for s in line.get("spans", []) if s.get("text", "").strip()]
            base_fs = max(sizes) if sizes else max(8.0, min(14.0, rect.height * 0.6))
        except Exception:
            base_fs = max(8.0, min(14.0, rect.height * 0.6))
        # 背景色：取块外缘像素中位数（先渲染这一小块）
        bg = (1, 1, 1)
        try:
            import numpy as np
            pix = page.get_pixmap(dpi=72, clip=rect)
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            border = np.concatenate([arr[0], arr[-1], arr[:, 0], arr[:, -1]], axis=0)[:, :3]
            med = np.median(border, axis=0) / 255.0
            bg = tuple(float(x) for x in med)
        except Exception:
            pass
        try:
            page.add_redact_annot(rect, fill=bg)
            page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
        except Exception:
            page.draw_rect(rect, color=None, fill=bg, overlay=True)
        # 自适应字号写入
        fs = base_fs
        placed = False
        fname = "Fdoc" if font_ok else ("helv" if target == "en" else "china-s")
        ffile = font_path if font_ok else None
        while fs >= 4.0:
            try:
                rc = page.insert_textbox(rect, tr, fontsize=fs, fontname=fname,
                                         fontfile=ffile,
                                         color=(0.05, 0.05, 0.05), align=0)
                if rc >= 0:
                    placed = True
                    break
            except Exception as e:
                qa.add_problem(f"PDF 写入字体失败：{e}")
                break
            fs *= 0.86
        if not placed:
            # 实在放不下：稍微扩展高度再试最小字号
            try:
                rect2 = fitz.Rect(rect.x0, rect.y0, rect.x1, min(page.rect.height, rect.y1 + rect.height * 0.5))
                rc = page.insert_textbox(rect2, tr, fontsize=max(4.0, fs), fontname=fname,
                                         fontfile=ffile, color=(0.05, 0.05, 0.05))
                if rc >= 0:
                    placed = True
            except Exception:
                pass
        if placed:
            qa.translated += 1
            qa.placed += 1
        else:
            qa.add_problem(f"文字块放不下：{src[:50]!r}")
    return qa, logs


def translate_pdf(input_path: str, output_path: str, cfg: Dict, target: str = "en",
                  progress_cb: Optional[Callable] = None, memory=None) -> Tuple[QAReport, List[str]]:
    import pymupdf as fitz
    from PIL import Image
    qa = QAReport()
    logs: List[str] = []

    def log(msg, frac=None):
        logs.append(msg)
        if progress_cb:
            try:
                progress_cb(msg, frac)
            except TypeError:
                progress_cb(msg)

    src_doc = fitz.open(input_path)
    out_doc = fitz.open()
    n = max(1, len(src_doc))
    for i in range(len(src_doc)):
        page = src_doc[i]
        base, span = i / n, 1.0 / n
        log(f"第 {i + 1}/{len(src_doc)} 页：正在处理…", base)
        if _is_scanned_pdf_page(page):
            log(f"第 {i + 1} 页无文字层，按扫描件 OCR 重绘…", base + 0.05 * span)
            pix = page.get_pixmap(dpi=200)
            img = Image.frombytes("RGB" if pix.n < 4 else "RGBA",
                                  (pix.width, pix.height), pix.samples).convert("RGB")
            out_img, pqa, _plogs, _ = translate_image_obj(
                img, cfg, target, memory,
                progress_cb=lambda m, f=None, _b=base, _s=span: log(m, _b + 0.7 * _s * (f or 0)))
            qa.total += pqa.total
            qa.unique += pqa.unique
            qa.translated += pqa.translated
            qa.placed += pqa.placed
            qa.problems.extend(pqa.problems)
            buf = io.BytesIO()
            out_img.save(buf, format="PNG")
            new_page = out_doc.new_page(width=page.rect.width, height=page.rect.height)
            new_page.insert_image(new_page.rect, stream=buf.getvalue())
        else:
            pqa, plogs = _translate_pdf_page_vector(
                page, cfg, target, memory,
                progress_cb=lambda m, f=None, _b=base, _s=span: log(m, _b + 0.8 * _s * (f or 0)))
            qa.total += pqa.total
            qa.unique += pqa.unique
            qa.translated += pqa.translated
            qa.placed += pqa.placed
            qa.problems.extend(pqa.problems)
            out_doc.insert_pdf(src_doc, from_page=i, to_page=i)
    src_doc.close()
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    out_doc.save(output_path, garbage=3, deflate=True)
    out_doc.close()
    log(f"PDF 翻译完成：共 {n} 页，已处理 {qa.placed} 处文字", 1.0)
    return qa, logs


# ----------------------------------------------------------------------
# 统一入口
# ----------------------------------------------------------------------
def translate_document_file(input_path: str, output_path: str, config: Dict,
                            target_lang: str = "en", progress_cb=None) -> Tuple[QAReport, List[str]]:
    """按扩展名翻译通用文件：docx / xlsx / pdf / 图片。返回 (QAReport, 日志)。"""
    ext = os.path.splitext(input_path)[1].lower()
    cfg = validate_config(config)
    reset_usage()
    memory = TranslationMemory(cfg.get("cache_path", ""), cfg.get("glossary"),
                               _direction_for_target(target_lang))
    if ext == ".docx":
        qa, logs = translate_docx(input_path, output_path, cfg, target_lang, progress_cb, memory)
    elif ext == ".xlsx":
        qa, logs = translate_xlsx(input_path, output_path, cfg, target_lang, progress_cb, memory)
    elif ext == ".pdf":
        qa, logs = translate_pdf(input_path, output_path, cfg, target_lang, progress_cb, memory)
    elif ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        qa, logs = translate_image(input_path, output_path, cfg, target_lang, progress_cb, memory)
    else:
        raise ValueError(f"不支持的文件格式：{ext}（支持 {', '.join(SUPPORTED_EXTS)}）")

    usage = get_usage()
    cost = (usage["prompt_tokens"] / 1e6 * cfg["price_input_per_m"]
            + usage["completion_tokens"] / 1e6 * cfg["price_output_per_m"])
    usage["cost_rmb"] = round(cost, 4)
    qa.extra["usage"] = usage
    logs.append(
        f"本次 API 调用 {usage['api_calls']} 次；消耗 tokens：输入 {usage['prompt_tokens']:,} / "
        f"输出 {usage['completion_tokens']:,} / 合计 {usage['total_tokens']:,}；"
        f"估算费用约 ¥{cost:.4f}")
    return qa, logs
