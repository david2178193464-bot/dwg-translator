# -*- coding: utf-8 -*-
"""预览图与对比图渲染：DXF -> PNG（ezdxf 绘图插件，支持块与布局），PDF -> PNG。"""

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


def _pick_render_layout(doc):
    """优先模型空间（有实体时）；否则选第一个有内容的图纸空间布局。"""
    try:
        msp = doc.modelspace()
        if len(msp) > 0:
            return msp
    except Exception:
        pass
    best, best_n = None, 0
    try:
        for l in doc.layouts:
            if getattr(l, "name", "") == "Model":
                continue
            n = len(l)
            if n > best_n:
                best, best_n = l, n
    except Exception:
        pass
    return best or doc.modelspace()


def _draw_dxf(ax, doc, bbox=None, show_text=True, layout_name: Optional[str] = None):
    """用 ezdxf 官方绘图插件渲染（块引用、图纸空间布局、缩放都能正确画出来）。"""
    lay = None
    if layout_name:
        try:
            lay = doc.layouts.get(layout_name)
        except Exception:
            lay = None
    if lay is None:
        lay = _pick_render_layout(doc)
    from ezdxf.addons.drawing import RenderContext, Frontend
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    cfg = None
    try:
        from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy
        cfg = Configuration(background_policy=BackgroundPolicy.WHITE)
    except Exception:
        cfg = None
    ctx = RenderContext(doc)
    backend = MatplotlibBackend(ax)
    fe = Frontend(ctx, backend, config=cfg) if cfg is not None else Frontend(ctx, backend)
    fe.draw_layout(lay, finalize=True)
    ax.set_axis_off()


def export_dxf_to_pdf(dxf_path: str, pdf_path: str, layout_name: Optional[str] = None) -> str:
    """把翻译版 DXF 导出为矢量 PDF（整张图纸：含图框、图签、布局视口里的模型内容及红色中文译文）。"""
    from ezdxf.addons.drawing import RenderContext, Frontend
    from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
    from ezdxf.addons.drawing import layout as dlayout
    from ezdxf import bbox as _bbox

    doc = ezdxf.readfile(dxf_path, errors="ignore")
    lay = None
    if layout_name:
        try:
            lay = doc.layouts.get(layout_name)
        except Exception:
            lay = None
    if lay is None:
        # 优先有内容的图纸空间布局（图框+视口），没有再用模型空间
        best, best_n = None, 0
        try:
            for l in doc.layouts:
                if getattr(l, "name", "") == "Model":
                    continue
                n = sum(1 for e in l if e.is_alive and e.dxftype() != "VIEWPORT")
                if n > best_n:
                    best, best_n = l, n
        except Exception:
            best = None
        lay = best if best is not None else doc.modelspace()

    # 取内容范围算页面长宽比（页面宽度按 A1 841mm 或 A2 594mm 归一）
    w, h = 841.0, 594.0
    try:
        ext = _bbox.extents([e for e in lay if e.is_alive and e.dxftype() != "VIEWPORT"])
        if not ext.has_data:
            ext = _bbox.extents(lay)
        if ext.has_data and ext.size.x > 0 and ext.size.y > 0:
            bw, bh = float(ext.size.x), float(ext.size.y)
            if bw >= bh:
                w, h = 841.0, 841.0 * bh / bw
            else:
                w, h = 594.0 * bw / bh, 594.0
    except Exception:
        pass

    ctx = RenderContext(doc)
    backend = PyMuPdfBackend()
    fe = Frontend(ctx, backend)
    fe.draw_layout(lay, finalize=True)
    page = dlayout.Page(w, h, dlayout.Units.mm, dlayout.Margins(0, 0, 0, 0))
    pdf_bytes = backend.get_pdf_bytes(page, settings=dlayout.Settings(fit_page=True))
    os.makedirs(os.path.dirname(os.path.abspath(pdf_path)), exist_ok=True)
    with open(pdf_path, "wb") as f:
        f.write(pdf_bytes)
    return pdf_path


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
    fig.savefig(png_path, dpi=dpi, facecolor="white", bbox_inches="tight")
    plt.close(fig)
    return png_path


def render_dxf_compare(before_dxf: str, after_dxf: str, png_path: str,
                       bbox: Optional[Tuple[float, float, float, float]] = None,
                       width_px: int = 1600, dpi: int = 110) -> str:
    """原图 / 译文图 左右并排成一张对比图。"""
    doc_b = ezdxf.readfile(before_dxf, errors="ignore")
    doc_a = ezdxf.readfile(after_dxf, errors="ignore")
    lay_name = getattr(_pick_render_layout(doc_b), "name", "Model")
    w_in = width_px / dpi
    fig, axes = plt.subplots(1, 2, figsize=(w_in, w_in * 0.42), dpi=dpi)
    fig.patch.set_facecolor("white")
    for ax, doc, title in ((axes[0], doc_b, "原文"), (axes[1], doc_a, "译文（红色为新增中文）")):
        _draw_dxf(ax, doc, bbox, layout_name=lay_name)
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
    import pymupdf as fitz  # PyMuPDF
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
    import pymupdf as fitz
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
