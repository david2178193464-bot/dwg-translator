# -*- coding: utf-8 -*-
"""DXF 图纸翻译：TEXT / MTEXT / 块内文字（递归）/ 模型空间与图纸空间布局，译文叠加到独立图层，原文不改。"""

from __future__ import annotations

import os
import re
import shutil
import time
from typing import Callable, Dict, List, Optional, Tuple

import ezdxf

from .core import (
    Box, QAReport, TranslationMemory, clean_dxf_text, estimate_width,
    find_slot, should_translate, split_batches, translate_batches_parallel,
    validate_config, strip_drawing_codes,
)

TRANSLATION_LAYER = "CN_TRANSLATION"
CN_TEXT_STYLE = "CN_TRANSLATION"
EN_TRANSLATION_LAYER = "EN_TRANSLATION"
EN_TEXT_STYLE = "EN_TRANSLATION"
MAX_BLOCK_DEPTH = 8


def ensure_cn_text_style(doc, direction: str = "en2zh") -> str:
    """译文必须用带对应字形的文字样式：中文用宋体（simsun.ttc），英文用 Arial（arial.ttf）。
    否则原图样式（txt.shx 等）会把汉字显示成 ?????、把英文写成错误字体。"""
    try:
        if direction == "zh2en":
            if EN_TEXT_STYLE in doc.styles:
                st = doc.styles.get(EN_TEXT_STYLE)
            else:
                st = doc.styles.add(EN_TEXT_STYLE, font="arial.ttf")
            st.dxf.font = "arial.ttf"
            try:
                st.dxf.bigfont = ""
            except Exception:  # noqa: BLE001
                pass
            return EN_TEXT_STYLE
        if CN_TEXT_STYLE in doc.styles:
            st = doc.styles.get(CN_TEXT_STYLE)
        else:
            st = doc.styles.add(CN_TEXT_STYLE, font="simsun.ttc")
        st.dxf.font = "simsun.ttc"
        try:
            st.dxf.bigfont = ""
        except Exception:  # noqa: BLE001
            pass
        return CN_TEXT_STYLE
    except Exception:  # noqa: BLE001
        return "Standard"


def repair_libredwg_dxf(path: str) -> bool:
    """修复旧版 LibreDWG（0.13.x）写 DXF 的缺陷：字符串超过 255 字节会被硬拆成多行，
    后面「组码 / 值」全部错位，ezdxf 报 Invalid group code。把续行拼回原值，原地修复。
    返回是否改动了文件。"""
    code_re = re.compile(rb"^\s*-?\d+\s*$")
    tmp = path + ".fix"
    changed = False
    try:
        with open(path, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                c = fi.readline()
                if not c:
                    break
                cs = c.rstrip(b"\r\n")
                if not cs.strip():
                    continue
                if not code_re.match(cs):
                    # 找不到所属组码的孤立续行：原样写出，避免丢内容
                    fo.write(cs + b"\r\n")
                    continue
                v = fi.readline()
                if not v:
                    fo.write(cs + b"\r\n")
                    break
                vs = v.rstrip(b"\r\n")
                while True:
                    pos = fi.tell()
                    cand = fi.readline()
                    if not cand:
                        break
                    ns = cand.rstrip(b"\r\n")
                    if code_re.match(ns):
                        fi.seek(pos)
                        break
                    changed = True
                    vs += ns
                fo.write(cs + b"\r\n" + vs + b"\r\n")
        if changed:
            os.replace(tmp, path)
        else:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return changed
    except Exception:  # noqa: BLE001
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def fix_broken_materials(doc) -> None:
    """LibreDWG 输出的 MATERIAL 对象可能缺失，ezdxf 保存时报 'str' object has no attribute 'dxf'。
    清掉失效引用并重建标准材质，保证另存不报错。"""
    try:
        m = doc.materials
        od = m.object_dict
        broken = []
        for k in list(od.keys()):
            try:
                v = od.get(k)
            except Exception:  # noqa: BLE001
                v = None
            if not hasattr(v, "dxf"):
                broken.append(k)
        for k in broken:
            try:
                od.discard(k)
            except Exception:  # noqa: BLE001
                pass
        if broken:
            m.create_required_entries()
    except Exception:  # noqa: BLE001
        pass


def fix_paper_viewports(doc) -> int:
    """修复 LibreDWG 转出 DXF 的布局视口错位：新版/旧版都会把「模型空间浮动视口」写在第一位并标成 id=1，
    而 AutoCAD 规定 id=1/第一个 VIEWPORT 必须是图纸空间主视口，结果打开布局一片空白（模型内容不显示）。
    这里把浮动视口重编号为 >=2，并把主视口放到第一位（覆盖整张图纸、view_center=图纸中心）。"""
    try:
        from ezdxf import bbox as _bbox
    except Exception:  # noqa: BLE001
        return 0
    fixed = 0
    for layout in doc.layouts:
        try:
            if getattr(layout, "name", "") == "Model":
                continue
            vps = [e for e in layout if e.is_alive and e.dxftype() == "VIEWPORT"]
        except Exception:  # noqa: BLE001
            continue
        if not vps:
            continue
        # 图纸空间非视口实体的范围（即图纸/图框范围）
        try:
            others = [e for e in layout if e.is_alive and e.dxftype() != "VIEWPORT"]
            ext = _bbox.extents(others) if others else None
        except Exception:  # noqa: BLE001
            ext = None
        if ext is not None and ext.has_data:
            px0, py0 = ext.extmin.x, ext.extmin.y
            px1, py1 = ext.extmax.x, ext.extmax.y
        else:
            try:
                pw = float(layout.dxf_layout.dxf.paper_width) or 841.0
                ph = float(layout.dxf_layout.dxf.paper_height) or 594.0
            except Exception:  # noqa: BLE001
                pw, ph = 841.0, 594.0
            px0, py0, px1, py1 = 0.0, 0.0, pw, ph
        pw, ph = max(px1 - px0, 1.0), max(py1 - py0, 1.0)
        pcx, pcy = (px0 + px1) / 2.0, (py0 + py1) / 2.0

        floating, paperish = [], []
        for vp in vps:
            try:
                c = vp.dxf.center
                vc = vp.dxf.view_center_point
                vh = float(vp.dxf.view_height or 0.0)
                h = float(vp.dxf.height or 0.0)
                w = float(vp.dxf.width or 0.0)
                tol = 0.02 * max(pw, ph)
                # 视口中心在图纸内、且视野与视口框同量级 → 疑似主视口（LibreDWG 写成一个 12x9 的小占位符）
                is_paperish = (abs(vc.x - c.x) <= tol and abs(vc.y - c.y) <= tol
                               and (vh <= max(h, 1.0) * 5.0 or vh <= 0.0))
                if w < 30 and h < 30 and is_paperish:
                    is_paperish = True
                if is_paperish:
                    paperish.append(vp)
                else:
                    floating.append(vp)
            except Exception:  # noqa: BLE001
                floating.append(vp)

        if not floating and len(paperish) == 1:
            # 只有一个正常主视口（没有被 LibreDWG 写错的浮动视口）时不动它
            vp = paperish[0]
            if vp.dxf.get("id", 0) == 1 and vp.dxf.get("status", 0) == 1:
                continue

        # 1) 浮动（模型空间）视口统一重编号 >=2、状态 2
        nid = 2
        for vp in floating:
            vp.dxf.id = nid
            try:
                if int(vp.dxf.get("status", 2)) != 0:
                    vp.dxf.status = 2
            except Exception:  # noqa: BLE001
                pass
            nid += 1
            fixed += 1

        # 2) 主视口：复用占位符或新建，放第一位、id=1、覆盖整张图纸
        main = None
        for vp in paperish:
            if vp.dxf.get("id", 0) == 1 or vp.dxf.get("status", 0) == 1:
                main = vp
                break
        if main is None and paperish:
            main = paperish[0]
        # 多余的占位视口删除，避免干扰
        for vp in paperish:
            if vp is main:
                continue
            try:
                layout.delete_entity(vp)
            except Exception:  # noqa: BLE001
                pass
        if main is None:
            try:
                main = layout.add_viewport(center=(pcx, pcy), size=(pw, ph),
                                           view_center_point=(pcx, pcy), view_height=ph)
            except Exception:  # noqa: BLE001
                continue
        try:
            main.dxf.id = 1
            main.dxf.status = 1
            main.dxf.flags = 557088  # AutoCAD 主视口默认 flags
            main.dxf.layer = "Defpoints" if "Defpoints" in doc.layers else "0"
            main.dxf.center = (pcx, pcy, 0.0)
            main.dxf.width = pw
            main.dxf.height = ph
            main.dxf.view_center_point = (pcx, pcy)
            main.dxf.view_height = ph
            main.dxf.view_direction_vector = (0.0, 0.0, 1.0)
            main.dxf.view_target_point = (0.0, 0.0, 0.0)
            # 移到实体空间最前面（CAD 把第一个 VIEWPORT 当主视口）
            try:
                esp = layout.entity_space
                esp.remove(main)
                esp.insert(0, main)
            except Exception:  # noqa: BLE001
                try:
                    layout.entity_space.pop()
                    layout.entity_space.insert(0, main)
                except Exception:  # noqa: BLE001
                    pass
            layout.dxf_layout.dxf.viewport_handle = main.dxf.handle
            fixed += 1
        except Exception:  # noqa: BLE001
            pass
    return fixed


def _mtext_plain(entity) -> str:
    """MTEXT 取纯文本：去掉 {\\fArial|...;...} 这类格式码。"""
    try:
        return entity.plain_text() or ""
    except Exception:
        try:
            return entity.dxf.text or ""
        except Exception:
            return ""


def _bbox(x: float, y: float, h: float, w: float, rot: float) -> Box:
    """按旋转角粗略估算文字包围盒（DXF 角度：逆时针度数）。"""
    r = rot % 360
    if 45 <= r < 135:      # 竖排向上
        return Box(x, y, x + h, y + w)
    if 225 <= r < 315:     # 竖排向下
        return Box(x - h, y - w, x, y)
    return Box(x, y, x + w, y + h)


def _iter_layouts(doc):
    """模型空间 + 非空的图纸空间布局（Revit 等导出的 DWG 图面经常在 Layout1 等布局里）。"""
    yield doc.modelspace()
    try:
        layouts = list(doc.layouts)
    except Exception:  # noqa: BLE001
        layouts = []
    for layout in layouts:
        if getattr(layout, "name", "") == "Model":
            continue
        try:
            if len(layout) > 0:
                yield layout
        except Exception:  # noqa: BLE001
            continue


def collect_entities(doc, skip_layers, include_blocks: bool = True) -> List[dict]:
    """
    收集所有布局（模型空间 + 图纸空间）内文字实体：
    - TEXT / MTEXT（顶层）
    - INSERT 的 ATTRIB 属性文字
    - INSERT 的块内 TEXT / MTEXT（递归展开 virtual_entities，已变换到所在布局坐标）
    每个条目带 "layout"（所属布局对象）与 "layout_name"。
    """
    items: List[dict] = []
    skip = {str(s).upper() for s in skip_layers}

    def add(kind, text, x, y, height, rotation, layer, layout, entity=None, color=7):
        text = clean_dxf_text(text)
        if not text.strip():
            return
        items.append({
            "kind": kind, "entity": entity, "text": text,
            "x": x, "y": y, "height": max(float(height or 1.0), 0.01),
            "rotation": float(rotation or 0.0), "layer": layer, "color": color,
            "layout": layout, "layout_name": getattr(layout, "name", "Model"),
        })

    def walk(container, layout, depth):
        for entity in container:
            try:
                etype = entity.dxftype()
            except Exception:  # noqa: BLE001
                continue
            layer = entity.dxf.layer
            if etype == "TEXT":
                if layer.upper() in skip:
                    continue
                ins = entity.dxf.insert
                add("TEXT", entity.dxf.text, ins.x, ins.y, entity.dxf.height,
                    entity.dxf.get("rotation", 0), layer, layout, entity, entity.dxf.color)
            elif etype == "MTEXT":
                if layer.upper() in skip:
                    continue
                ins = entity.dxf.insert
                add("MTEXT", _mtext_plain(entity), ins.x, ins.y, entity.dxf.char_height,
                    entity.dxf.get("rotation", 0), layer, layout, entity, entity.dxf.color)
            elif etype == "INSERT":
                if layer.upper() in skip:
                    continue
                # 1) 属性文字 ATTRIB
                try:
                    for attrib in entity.attribs:
                        ins = attrib.dxf.insert
                        add("ATTRIB", attrib.dxf.text, ins.x, ins.y, attrib.dxf.height,
                            attrib.dxf.get("rotation", entity.dxf.get("rotation", 0)),
                            attrib.dxf.layer if attrib.dxf.layer != "0" else layer,
                            layout, attrib, attrib.dxf.color)
                except Exception:  # noqa: BLE001
                    pass
                # 2) 块内文字（递归虚拟实体，已按插入点/缩放/旋转变换）
                if not include_blocks or depth >= MAX_BLOCK_DEPTH:
                    continue
                try:
                    walk(list(entity.virtual_entities()), layout, depth + 1)
                except Exception:  # noqa: BLE001
                    continue

    for layout in _iter_layouts(doc):
        walk(layout, layout, 0)

    for it in items:
        w = estimate_width(it["text"], it["height"])
        it["w"] = w
        it["box"] = _item_box(it, w)
    return items


def _item_box(it: dict, est_w: float) -> Box:
    """优先用 ezdxf 计算实体真实包围盒（MTEXT 多行/多行换行会占多行高度，旧算法只按单行算，
    导致译文放在原文下方时仍压住多行原文）。失败时回退到粗略估算。"""
    ent = it.get("entity")
    if ent is not None and it.get("kind") in ("TEXT", "MTEXT", "ATTRIB"):
        try:
            from ezdxf import bbox as _ezbbox
            ext = _ezbbox.extents([ent])
            if ext.has_data:
                x0, y0 = float(ext.extmin.x), float(ext.extmin.y)
                x1, y1 = float(ext.extmax.x), float(ext.extmax.y)
                if x1 > x0 and y1 > y0:
                    return Box(x0, y0, x1, y1)
        except Exception:  # noqa: BLE001
            pass
    return _bbox(it["x"], it["y"], it["height"], est_w, it["rotation"])


def collect_line_obstacles(layout, thickness: float) -> List[Box]:
    """把水平/竖直线（表格线、图框线，含块内线）当成障碍，防止译文跨过表格线。"""
    boxes: List[Box] = []

    def add_line(e):
        try:
            t = e.dxftype()
            if t == "LINE":
                s, en = e.dxf.start, e.dxf.end
                if abs(s.y - en.y) <= 1e-6:
                    boxes.append(Box(min(s.x, en.x), s.y - thickness,
                                     max(s.x, en.x), s.y + thickness))
                elif abs(s.x - en.x) <= 1e-6:
                    boxes.append(Box(s.x - thickness, min(s.y, en.y),
                                     s.x + thickness, max(s.y, en.y)))
            elif t == "LWPOLYLINE":
                pts = [(p[0], p[1]) for p in e.get_points("xy")]
                if e.closed and pts:
                    pts = pts + [pts[0]]
                for a, b in zip(pts, pts[1:]):
                    if abs(a[1] - b[1]) <= 1e-6:
                        boxes.append(Box(min(a[0], b[0]), a[1] - thickness,
                                         max(a[0], b[0]), a[1] + thickness))
                    elif abs(a[0] - b[0]) <= 1e-6:
                        boxes.append(Box(a[0] - thickness, min(a[1], b[1]),
                                         a[0] + thickness, max(a[1], b[1])))
        except Exception:  # noqa: BLE001
            pass

    def walk(container, depth):
        for e in container:
            try:
                t = e.dxftype()
            except Exception:  # noqa: BLE001
                continue
            if t in ("LINE", "LWPOLYLINE"):
                add_line(e)
            elif t == "INSERT" and depth < MAX_BLOCK_DEPTH:
                try:
                    walk(list(e.virtual_entities()), depth + 1)
                except Exception:  # noqa: BLE001
                    pass

    walk(layout, 0)
    return boxes


def _bounds_of(boxes: List[Box], min_pad: float = 2.0) -> Tuple[float, float, float, float]:
    """从一堆包围盒估算所在布局的图面范围（四周留 3% 余量，至少 min_pad+1）。"""
    if not boxes:
        return (0.0, 0.0, 1e7, 1e7)
    x0 = min(b.x0 for b in boxes)
    y0 = min(b.y_bottom for b in boxes)
    x1 = max(b.x1 for b in boxes)
    y1 = max(b.y_top for b in boxes)
    pad = max(0.03 * max(x1 - x0, y1 - y0, 1.0), min_pad + 1.0)
    return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)


def _shift_box(b: Box, dx: float, dy: float) -> Box:
    return Box(b.x0 + dx, b.y_bottom + dy, b.x1 + dx, b.y_top + dy)


def _translate_unique(items: List[dict], cfg: Dict, memory: TranslationMemory,
                      logs: List[str], progress_cb: Optional[Callable[..., None]] = None):
    """去重后并发批量翻译：同一条英文只送一次 API，多批同时发。"""
    unique_texts: List[str] = []
    seen = set()
    for it in items:
        src_key = (it.get("tr_text") or it["text"]).strip()
        key = src_key
        if key and key.upper() not in seen:
            seen.add(key.upper())
            unique_texts.append(key)

    result_map: Dict[str, str] = {}
    batches = [list(b) for b in split_batches(unique_texts, cfg["max_texts_per_request"])]
    n_batches = len(batches)
    workers = max(1, min(cfg["concurrency"], n_batches))
    msg0 = f"待翻译唯一文本 {len(unique_texts)} 条，分 {n_batches} 批，同时发 {workers} 批…"
    logs.append(msg0)
    if progress_cb:
        progress_cb(msg0, 0.05)
    t0 = time.time()

    def _on_done(done_n, total_n, _size):
        frac = 0.05 + 0.8 * done_n / max(1, total_n)
        msg = (f"  翻译进度 {done_n}/{total_n} 批完成"
               f"（已用时 {time.time() - t0:.0f} 秒）")
        logs.append(msg)
        if progress_cb:
            progress_cb(msg, frac)

    results, problems = translate_batches_parallel(batches, cfg, memory, on_done=_on_done)
    for batch, tr in zip(batches, results):
        for t, zh in zip(batch, tr):
            result_map[t.upper()] = zh
    return result_map, problems, len(unique_texts)


def filter_right_title_block(items: List[dict], ratio: float) -> Tuple[List[dict], int]:
    """CAD 图纸：按布局图面总宽，把最右侧 ratio 宽度内的文字（图框/标题栏/说明/Logo 等）排除不翻译。
    返回 (保留条目, 被排除条数)。ratio<=0 时原样返回。"""
    if not items or ratio <= 0:
        return items, 0
    ext: Dict[str, List[float]] = {}
    for it in items:
        b = it["box"]
        name = it.get("layout_name", "Model")
        x0, x1 = ext.get(name, [b.x0, b.x1])
        ext[name] = [min(x0, b.x0), max(x1, b.x1)]
    kept: List[dict] = []
    skipped = 0
    for it in items:
        b = it["box"]
        x0, x1 = ext[it.get("layout_name", "Model")]
        width = x1 - x0
        if width <= 0:
            kept.append(it)
            continue
        threshold = x1 - ratio * width
        cx = (b.x0 + b.x1) / 2.0
        if cx > threshold:
            skipped += 1
            continue
        kept.append(it)
    return kept, skipped


def filter_manual_box(items: List[dict], layout_name: str,
                      rect) -> Tuple[List[dict], int]:
    """CAD 图纸：按用户在预览图上手动框选的一个或多个区域排除不翻译文字。
    rect 可以是单个 (x_min,y_min,x_max,y_max)，也可以是矩形列表；图纸坐标；
    只作用于 layout_name 对应布局，其他布局原样保留。框选区域内文字中心点落入任一矩形则跳过。
    返回 (保留条目, 被排除条数)。"""
    if not items:
        return items, 0
    if rect is None:
        return items, 0
    if isinstance(rect, (list, tuple)) and rect and isinstance(rect[0], (int, float)):
        raw_rects = [rect]
    elif isinstance(rect, (list, tuple)):
        raw_rects = list(rect)
    else:
        return items, 0
    rects: List[Tuple[float, float, float, float]] = []
    for r in raw_rects:
        try:
            if isinstance(r, (list, tuple)) and len(r) == 4:
                x0, y0, x1, y1 = (float(v) for v in r)
                if x1 > x0 and y1 > y0:
                    rects.append((x0, y0, x1, y1))
        except (TypeError, ValueError):
            continue
    if not rects:
        return items, 0
    kept: List[dict] = []
    skipped = 0
    for it in items:
        if it.get("layout_name", "Model") != layout_name:
            kept.append(it)
            continue
        b = it["box"]
        cx = (b.x0 + b.x1) / 2.0
        cy = (b.y_bottom + b.y_top) / 2.0
        if any(x0 <= cx <= x1 and y0 <= cy <= y1 for x0, y0, x1, y1 in rects):
            skipped += 1
            continue
        kept.append(it)
    return kept, skipped


def render_dxf_selection_preview(input_path: str, png_path: str,
                                 width_px: int = 1200, dpi: int = 110) -> Dict:
    """把 CAD 图纸渲染成一张预览 PNG（用于网页上手动框选右侧图框区域），
    同时返回渲染布局名与坐标轴范围 (xlim / ylim)，供前端框选的归一化坐标换算成图纸坐标。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf.addons.drawing import RenderContext, Frontend
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy
    from ezdxf import bbox as _bbox

    try:
        doc = ezdxf.readfile(input_path, errors="ignore")
    except Exception as e:  # noqa: BLE001
        rep = input_path + ".repaired.dxf"
        try:
            shutil.copyfile(input_path, rep)
            if not repair_libredwg_dxf(rep):
                raise
            doc = ezdxf.readfile(rep, errors="ignore")
        except Exception:
            raise e
    fix_paper_viewports(doc)

    # 预览优先显示有内容的图纸空间布局（图框 + 视口里的图面），与导出 PDF 的取图逻辑一致；
    # 没有图纸空间布局时再显示模型空间。
    best, best_n = None, 0
    try:
        for l in doc.layouts:
            if getattr(l, "name", "") == "Model":
                continue
            n = sum(1 for e in l if e.is_alive and e.dxftype() != "VIEWPORT")
            if n > best_n:
                best, best_n = l, n
    except Exception:  # noqa: BLE001
        best = None
    lay = best if (best is not None and best_n > 0) else doc.modelspace()

    bw, bh = 420.0, 297.0
    try:
        ext = _bbox.extents([e for e in lay if e.is_alive and e.dxftype() != "VIEWPORT"])
        if not ext.has_data:
            ext = _bbox.extents(lay)
        if ext.has_data and ext.size.x > 0 and ext.size.y > 0:
            bw, bh = float(ext.size.x), float(ext.size.y)
    except Exception:  # noqa: BLE001
        pass

    fig_w = width_px / float(dpi)
    fig_h = max(3.2, min(24.0, fig_w * bh / max(bw, 1e-9)))
    fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi)
    ax = fig.add_axes([0, 0, 1, 1])
    try:
        cfg = Configuration(background_policy=BackgroundPolicy.WHITE)
        ctx = RenderContext(doc)
        backend = MatplotlibBackend(ax)
        fe = Frontend(ctx, backend, config=cfg)
        fe.draw_layout(lay, finalize=True)
    except Exception:  # noqa: BLE001
        # 老版本 ezdxf 没有 Configuration 参数
        ctx = RenderContext(doc)
        backend = MatplotlibBackend(ax)
        fe = Frontend(ctx, backend)
        fe.draw_layout(lay, finalize=True)
    ax.set_axis_off()
    try:
        fig.canvas.draw()
    except Exception:  # noqa: BLE001
        pass
    xlim = ax.get_xlim()
    ylim = ax.get_ylim()
    os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
    fig.savefig(png_path, dpi=dpi, facecolor="white")
    plt.close(fig)
    return {
        "png_path": png_path,
        "layout": getattr(lay, "name", "Model"),
        "xlim": [float(xlim[0]), float(xlim[1])],
        "ylim": [float(ylim[0]), float(ylim[1])],
        "width_px": int(round(fig_w * dpi)),
        "height_px": int(round(fig_h * dpi)),
    }


def process_dxf(input_path: str, output_path: str, config: Dict,
                progress_cb: Optional[Callable[..., None]] = None,
                ) -> Tuple[QAReport, List[str]]:
    """
    处理单个 DXF。返回 QA 报告和日志列表。
    模型空间和图纸空间布局都会处理；译文写进各布局的独立图层 CN_TRANSLATION（红色），不改原图元。

    P0 起统一走 dxf_patch 的流水线（预过滤/聚合/逐处落图/统计对齐），
    避免未挂载补丁时走旧逻辑（重复标注只落第一处等）。下方旧实现保留作参考。
    """
    from .dxf_patch import process_dxf as _p0_process_dxf
    return _p0_process_dxf(input_path, output_path, config, progress_cb=progress_cb)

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
    # 手动框选区域（网页预览图上框出的“不翻译区域”）：支持一个或多个矩形
    # {"layout": "...", "rects": [[x0,y0,x1,y1], ...], "rect": [x0,y0,x1,y1]}（rect 为旧版兼容）
    _manual_layout = ""
    _manual_rects: List[Tuple[float, float, float, float]] = []
    _mb = raw_cfg.get("cad_manual_box")
    if isinstance(_mb, dict):
        _raw_rects = _mb.get("rects")
        if not isinstance(_raw_rects, (list, tuple)):
            _raw_rects = [_mb.get("rect")] if _mb.get("rect") is not None else []
        # 兼容 rects 直接是单个矩形 [x0,y0,x1,y1]
        if (_raw_rects and isinstance(_raw_rects[0], (int, float))
                and len(_raw_rects) == 4):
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
    trans_layer = EN_TRANSLATION_LAYER if direction == "zh2en" else TRANSLATION_LAYER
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
        # 旧版 LibreDWG 转出来的 DXF 可能字符串被硬换行截断：修复副本后重试
        try:
            rep = input_path + ".repaired.dxf"
            shutil.copyfile(input_path, rep)
            if repair_libredwg_dxf(rep):
                log("检测到 DXF 字符串被硬换行截断，已自动修复后续行结构")
                doc = ezdxf.readfile(rep, errors="ignore")
                log(f"修复后读取成功：{e}")
            else:
                raise e
        except Exception as e2:  # noqa: BLE001
            log(f"读取失败：{e2}")
            qa.add_problem(f"读取失败：{e2}")
            return qa, logs

    n_vp = fix_paper_viewports(doc)
    if n_vp:
        log(f"已修复布局视口（主视口/浮动视口错位）{n_vp} 处")

    all_items = collect_entities(doc, cfg["skip_layers"], cfg["include_block_text"])
    items = []
    for it in all_items:
        src = it["text"]
        cleaned = strip_drawing_codes(src)
        it["tr_text"] = cleaned if cleaned else src
        # 整条只有图号/代号的跳过；带图号前缀的描述只翻描述部分
        if should_translate(src, direction):
            if cleaned and cleaned != src and should_translate(cleaned, direction):
                items.append(it)
            elif cleaned == src:
                items.append(it)
    if _tb_mode == "skip":
        if _manual_rects:
            items, _skipped_box = filter_manual_box(items, _manual_layout, _manual_rects)
            log(f"已按手动框选（{len(_manual_rects)} 个区域）跳过「{_manual_layout}」布局框选区域内文字 {_skipped_box} 处"
                f"（其他布局不套用自动占比；想改回自动识别请点「清空全部」）")
            if _skipped_box == 0:
                log("提示：手动框选区域内没有找到待翻译文字，请检查框选位置，或改回自动识别。")
        elif _tb_ratio > 0:
            items, _skipped_right = filter_right_title_block(items, _tb_ratio)
            if _skipped_right:
                log(f"按自动识别跳过右侧图框区域文字 {_skipped_right} 处（右侧 {int(round(_tb_ratio * 100))}% 宽度不翻译）")
    # 相同原文只翻译/落图一次（同一布局内重复的相同标注只保留第一处）
    if _dedupe_rep and items:
        _seen_rep = set()
        _uniq_items = []
        _dup_n = 0
        for it in items:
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
    qa.extra["all_text"] = len(all_items)
    _lay_names = sorted({it["layout_name"] for it in all_items})
    _msp_n = sum(1 for it in all_items if it["layout_name"] == "Model")
    _ps_n = len(all_items) - _msp_n
    log(f"全部文字实体 {len(all_items)} 处（模型空间 {_msp_n}、图纸空间 {_ps_n}，布局：{', '.join(_lay_names)}），"
        f"其中待翻译 {len(items)} 处", 0.02)

    memory = TranslationMemory(cfg.get("cache_path", ""), cfg["glossary"], direction)

    if not items:
        try:
            fix_broken_materials(doc)
            doc.saveas(output_path)
            log("无待翻译内容，已原样保存")
        except Exception as e:  # noqa: BLE001
            log(f"保存失败：{e}")
            qa.add_problem(f"保存失败：{e}")
        return qa, logs

    # 去重翻译
    result_map, problems, unique_n = _translate_unique(items, cfg, memory, logs, progress_cb)
    qa.unique = unique_n
    for p in problems:
        qa.add_problem(p)

    log("正在排版落图…", 0.86)
    if trans_layer not in doc.layers:
        doc.layers.add(trans_layer, color=1)   # 红色，方便对照
    else:
        try:
            doc.layers.get(trans_layer).color = 1
        except Exception:  # noqa: BLE001
            pass
    cn_style = ensure_cn_text_style(doc, direction)

    # 按布局分组：每个布局单独算障碍、已放译文、图面边界
    by_layout: Dict[int, dict] = {}
    for it in all_items:
        key = id(it["layout"])
        by_layout.setdefault(key, {"layout": it["layout"], "items": [], "lines": [], "placed": []})
        by_layout[key]["items"].append(it)

    hs_all = sorted(it["height"] for it in items)
    thickness = max(1.0, 0.03 * hs_all[len(hs_all) // 2]) if hs_all else 1.0
    for grp in by_layout.values():
        if cfg.get("avoid_lines", True):
            try:
                grp["lines"] = collect_line_obstacles(grp["layout"], thickness)
            except Exception:  # noqa: BLE001
                grp["lines"] = []
        txt_boxes = [it["box"] for it in grp["items"]]
        margin = max(cfg["page_margin"], 0.0)
        bx0, by0, bx1, by1 = _bounds_of(txt_boxes + grp["lines"], margin)
        # find_slot 以 (0,0) 为页面左上角：整组坐标平移到布局范围起点，算完再平移回去
        dx, dy = -bx0, -by0
        grp["offset"] = (bx0, by0)
        grp["page_w"], grp["page_h"] = bx1 - bx0, by1 - by0
        grp["text_obstacles"] = [_shift_box(b, dx, dy) for b in txt_boxes]
        grp["lines"] = [_shift_box(b, dx, dy) for b in grp["lines"]]
        for it in grp["items"]:
            it["box_local"] = _shift_box(it["box"], dx, dy)

    placed: List[Box] = []
    crossed = 0

    for it in items:
        src_key = (it.get("tr_text") or it["text"])
        zh = (result_map.get(src_key.strip().upper()) or "").strip()
        if not zh or zh.upper() == src_key.strip().upper():
            qa.skipped += 1
            continue

        grp = by_layout[id(it["layout"])]
        line_obstacles = grp["lines"]
        text_obstacles = grp["text_obstacles"]
        placed = grp["placed"]
        obstacles: List[Box] = text_obstacles + line_obstacles
        page_w, page_h = grp["page_w"], grp["page_h"]
        off_x, off_y = grp["offset"]
        local_box = it["box_local"]

        natural = it["height"] * cfg["font_height_ratio"]
        mode = cfg["translate_mode"]
        if mode == "auto":
            # 自动识别：允许比普通模式再小一点，尽量在原文附近放下
            min_fs = natural * max(0.40, min(float(cfg["dxf_min_font_ratio"]), 0.50))
        else:
            min_fs = natural * cfg["dxf_min_font_ratio"]

        prefer = mode if mode in {"right", "above", "auto"} else "right"
        attempts = []
        if prefer == "auto":
            # 先用全部障碍（文字+表格线）逐档缩小找空位，优先不压线；实在放不下才放宽线障碍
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
            # 尝试顺序：避开表格线 → 缩一档仍避线 → 放弃避线保原字号 → 放弃避线并逐档缩字到下限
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
            slot = find_slot(local_box, tw, cand_fs, page_w, page_h, obs, placed,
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
        x, baseline, box = lx + off_x, lbaseline + off_y, _shift_box(lbox, off_x, off_y)
        placed.append(lbox)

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
        fix_broken_materials(doc)
        doc.saveas(output_path)
        log(f"已落图 {qa.placed} 处（其中跨线 {crossed} 处），无空位 {qa.no_slot} 处，跳过 {qa.skipped} 处", 0.98)
    except Exception as e:  # noqa: BLE001
        log(f"保存失败：{e}")
        qa.add_problem(f"保存失败：{e}")

    log(qa.text(), 1.0)
    return qa, logs
