# -*- coding: utf-8 -*-
"""预览图与对比图渲染：DXF -> PNG（轻量 matplotlib，不依赖 ezdxf drawing addon），PDF -> PNG。"""

from __future__ import annotations

import os
from typing import Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Arc, Circle  # noqa: E402

import ezdxf  # noqa: E402

TRANSLATION_LAYER = "CN_TRANSLATION"
_FONT_CANDIDATES = []


def _cjk_font() -> Optional[str]:
    from .core import resolve_font_path
    p = resolve_font_path()
    return p or None


def _geom_bbox(doc) -> Tuple[float, float, float, float]:
    try:
        emin = doc.header.get("$EXTMIN")
        emax = doc.header.get("$EXTMAX")
        x0, y0 = float(emin[0]), float(emin[1])
        x1, y1 = float(emax[0]), float(emax[1])
        if x1 > x0 and y1 > y0:
            return x0, y0, x1, y1
    except Exception:
        pass
    return 0.0, 0.0, 1000.0, 1000.0


def _iter_texts(msp):
    """产出 (text, x, y, height, rotation, is_translation)。"""
    for e in msp:
        try:
            if e.dxftype() == "TEXT":
                ins = e.dxf.insert
                yield (e.dxf.text, ins.x, ins.y, float(e.dxf.height),
                       float(e.dxf.get("rotation", 0)), e.dxf.layer == TRANSLATION_LAYER)
            elif e.dxftype() == "MTEXT":
                ins = e.dxf.insert
                yield (e.plain_text(), ins.x, ins.y, float(e.dxf.char_height),
                       float(e.dxf.get("rotation", 0)), e.dxf.layer == TRANSLATION_LAYER)
        except Exception:
            continue


def _draw_dxf(ax, doc, bbox: Optional[Tuple[float, float, float, float]] = None,
              show_text: bool = True):
    msp = doc.modelspace()
    x0, y0, x1, y1 = bbox or _geom_bbox(doc)

    # 图形：线、多段线、圆、弧
    for e in msp:
        try:
            t = e.dxftype()
            if t == "LINE":
                s, en = e.dxf.start, e.dxf.end
                ax.plot([s.x, en.x], [s.y, en.y], color="#444444", linewidth=0.4)
            elif t == "LWPOLYLINE":
                pts = [(p[0], p[1]) for p in e.get_points("xy")]
                if pts:
                    xs = [p[0] for p in pts] + ([pts[0][0]] if e.closed else [])
                    ys = [p[1] for p in pts] + ([pts[0][1]] if e.closed else [])
                    ax.plot(xs, ys, color="#444444", linewidth=0.4)
            elif t == "CIRCLE":
                c = e.dxf.center
                ax.add_patch(Circle((c.x, c.y), e.dxf.radius, fill=False,
                                    edgecolor="#444444", linewidth=0.4))
            elif t == "ARC":
                c = e.dxf.center
                ax.add_patch(Arc((c.x, c.y), 2 * e.dxf.radius, 2 * e.dxf.radius,
                                 theta1=e.dxf.start_angle, theta2=e.dxf.end_angle,
                                 edgecolor="#444444", linewidth=0.4))
        except Exception:
            continue

    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    ax.set_aspect("equal", adjustable="box")
    ax.set_axis_off()

    if not show_text:
        return

    # 文本：字号按数据坐标换算成点
    fig_w_in = ax.figure.get_size_inches()[0] * ax.get_position().width
    pt_per_unit = fig_w_in * 72.0 / max(x1 - x0, 1e-9)
    font = _cjk_font()
    for text, x, y, h, rot, is_tr in _iter_texts(msp):
        if not text or not text.strip():
            continue
        fs = max(2.0, min(40.0, h * pt_per_unit))
        color = "#CC0000" if is_tr else "#111111"
        kw = dict(fontsize=fs, rotation=rot, ha="left", va="baseline", color=color,
                  clip_on=True)
        if font:
            kw["fontproperties"] = matplotlib.font_manager.FontProperties(fname=font, size=fs)
        try:
            ax.text(x, y, text.strip()[:80], **kw)
        except Exception:
            continue


def render_dxf_png(dxf_path: str, png_path: str,
                   bbox: Optional[Tuple[float, float, float, float]] = None,
                   width_px: int = 1400, dpi: int = 110) -> str:
    """渲染一个 DXF 为 PNG（用于 Streamlit 预览和对比）。"""
    doc = ezdxf.readfile(dxf_path, errors="ignore")
    w_in = width_px / dpi
    fig = plt.figure(figsize=(w_in, w_in * 0.72), dpi=dpi)
    ax = fig.add_axes([0.01, 0.01, 0.98, 0.98])
    _draw_dxf(ax, doc, bbox)
    os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
    fig.savefig(png_path, dpi=dpi, facecolor="white")
    plt.close(fig)
    return png_path


def render_dxf_compare(before_dxf: str, after_dxf: str, png_path: str,
                       bbox: Optional[Tuple[float, float, float, float]] = None,
                       width_px: int = 1600, dpi: int = 110) -> str:
    """原图 / 译文图 左右并排成一张对比图。"""
    doc_b = ezdxf.readfile(before_dxf, errors="ignore")
    doc_a = ezdxf.readfile(after_dxf, errors="ignore")
    if bbox is None:
        bbox = _geom_bbox(doc_b)

    w_in = width_px / dpi
    fig, axes = plt.subplots(1, 2, figsize=(w_in, w_in * 0.38), dpi=dpi)
    fig.patch.set_facecolor("white")
    for ax, doc, title in ((axes[0], doc_b, "原文"), (axes[1], doc_a, "译文（红色为新增中文）")):
        _draw_dxf(ax, doc, bbox)
        ax.set_title(title, fontsize=12)

    font = _cjk_font()
    if font:
        for ax in axes:
            ax.title.set_fontproperties(matplotlib.font_manager.FontProperties(fname=font, size=12))

    os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
    fig.savefig(png_path, dpi=dpi, facecolor="white", bbox_inches="tight")
    plt.close(fig)
    return png_path


def render_pdf_png(pdf_path: str, png_path: str, page_no: int = 0, dpi: int = 110) -> str:
    """PDF 页面渲染为 PNG。"""
    import fitz  # PyMuPDF
    doc = fitz.open(pdf_path)
    try:
        page = doc[page_no]
        pix = page.get_pixmap(dpi=dpi)
        os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
        pix.save(png_path)
    finally:
        doc.close()
    return png_path


def render_pdf_compare(before_pdf: str, after_pdf: str, png_path: str,
                       page_no: int = 0, dpi: int = 110) -> str:
    """PDF 原图 / 译文图 左右并排对比图。"""
    import fitz
    from PIL import Image

    def _page_png(path):
        d = fitz.open(path)
        try:
            pix = d[page_no].get_pixmap(dpi=dpi)
            return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        finally:
            d.close()

    img_b, img_a = _page_png(before_pdf), _page_png(after_pdf)
    h = max(img_b.height, img_a.height)
    canvas = Image.new("RGB", (img_b.width + img_a.width + 20, h), "white")
    canvas.paste(img_b, (0, 0))
    canvas.paste(img_a, (img_b.width + 20, 0))
    os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
    canvas.save(png_path)
    return png_path


def bar_chart(labels: List[str], values: List[float], out_png: str,
              title: str = "", width_px: int = 900, dpi: int = 110) -> str:
    """简单柱状图（用于 Streamlit 数据对比）。"""
    fig, ax = plt.subplots(figsize=(width_px / dpi, 3.2), dpi=dpi)
    bars = ax.bar(labels, values, color=["#3B82F6", "#10B981", "#F59E0B", "#EF4444", "#8B5CF6"][:len(labels)])
    for b, v in zip(bars, values):
        ax.text(b.get_x() + b.get_width() / 2, b.get_height(), f"{v:g}",
                ha="center", va="bottom", fontsize=10)
    ax.set_title(title)
    ax.spines[["top", "right"]].set_visible(False)
    font = _cjk_font()
    if font:
        fp = matplotlib.font_manager.FontProperties(fname=font, size=10)
        ax.title.set_fontproperties(fp)
        for lab in ax.get_xticklabels():
            lab.set_fontproperties(fp)
    fig.tight_layout()
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    fig.savefig(out_png, dpi=dpi)
    plt.close(fig)
    return out_png


def compare_bar_chart(categories: List[str], old_vals: List[float], new_vals: List[float],
                      out_png: str, title: str = "优化前后对比", width_px: int = 1000,
                      dpi: int = 110) -> str:
    """优化前 vs 优化后 分组柱状图。"""
    import numpy as np
    x = np.arange(len(categories))
    w = 0.36
    fig, ax = plt.subplots(figsize=(width_px / dpi, 3.4), dpi=dpi)
    b1 = ax.bar(x - w / 2, old_vals, w, label="优化前", color="#9CA3AF")
    b2 = ax.bar(x + w / 2, new_vals, w, label="优化后", color="#3B82F6")
    for bars in (b1, b2):
        for b in bars:
            ax.text(b.get_x() + b.get_width() / 2, b.get_height(), f"{b.get_height():g}",
                    ha="center", va="bottom", fontsize=9)
    ax.set_xticks(x)
    ax.set_xticklabels(categories)
    ax.set_title(title)
    ax.legend()
    ax.spines[["top", "right"]].set_visible(False)
    font = _cjk_font()
    if font:
        fp = matplotlib.font_manager.FontProperties(fname=font, size=10)
        ax.title.set_fontproperties(fp)
        ax.legend(prop=fp)
        for lab in ax.get_xticklabels():
            lab.set_fontproperties(fp)
    fig.tight_layout()
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    fig.savefig(out_png, dpi=dpi)
    plt.close(fig)
    return out_png
