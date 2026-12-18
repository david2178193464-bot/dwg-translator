# -*- coding: utf-8 -*-
"""图纸翻译视觉审核小 Agent。

流程：
1. 把译文（DXF 先导出 PDF）渲染成页面图片；
2. 本地几何检查：译文重叠、压线/超出边界、乱码问号、字号过小；
3. 视觉大模型审核整页美观度：重叠/遮挡/溢出/乱码/字号/对比度/错位，给出评分、问题清单和修改建议；
4. 自动微调修复（DXF）：只修几何检测确认的碰撞/越界，修完重渲染复核；
5. 生成标注问题框的预览图，供页面展示。
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import time
from typing import Callable, Dict, List, Optional, Tuple

from .core import Box, DEFAULT_CONFIG, estimate_width, record_usage, validate_config


def _render_pdf_to_pngs(pdf_path: str, out_dir: str, dpi: int = 110, max_pages: int = 4) -> List[str]:
    import pymupdf as fitz
    os.makedirs(out_dir, exist_ok=True)
    doc = fitz.open(pdf_path)
    paths: List[str] = []
    try:
        for i in range(min(len(doc), max_pages)):
            pix = doc[i].get_pixmap(dpi=dpi)
            p = os.path.join(out_dir, f"review_page_{i + 1}.png")
            pix.save(p)
            paths.append(p)
    finally:
        doc.close()
    return paths


def _dxf_translation_boxes(dxf_path: str, direction: str = "en2zh"):
    """读取 DXF 的所有布局里译文图层的 TEXT/MTEXT，返回 [(layout_name, entity, Box, text)] 及范围。"""
    import ezdxf
    from .dxf_backend import _bbox
    try:
        doc = ezdxf.readfile(dxf_path, errors="ignore")
    except Exception:
        return [], {}
    layers = {"EN_TRANSLATION", "CN_TRANSLATION"}
    trans = []
    bounds = {}
    for layout in doc.layouts:
        name = layout.name
        xs, ys = [], []
        for e in layout:
            try:
                if e.dxftype() in ("TEXT", "MTEXT"):
                    t = e.dxf.text if e.dxftype() == "TEXT" else (e.plain_text() or "")
                    ins = e.dxf.insert
                    h = float(e.dxf.height if e.dxftype() == "TEXT" else e.dxf.char_height)
                    rot = float(e.dxf.get("rotation", 0))
                    w = estimate_width(t, h)
                    if e.dxf.layer.upper() in layers:
                        trans.append((name, e, _bbox(ins.x, ins.y, h, w, rot), t))
                    else:
                        xs += [ins.x, ins.x + w]
                        ys += [ins.y, ins.y + h]
                elif e.dxftype() == "LINE":
                    xs += [e.dxf.start.x, e.dxf.end.x]
                    ys += [e.dxf.start.y, e.dxf.end.y]
                elif e.dxftype() == "LWPOLYLINE":
                    for px, py, *_ in e.get_points():
                        xs.append(px)
                        ys.append(py)
            except Exception:
                continue
        if xs and ys:
            bounds[name] = (min(xs), min(ys), max(xs), max(ys))
    return trans, bounds


def _bounds_usable(bounds, trans) -> bool:
    """非译文图元范围是否足以作为「图框/图面边界」：太小（如只有一条线/全是译文）时不用于越界判定。"""
    if not bounds or not trans:
        return False
    x0, y0, x1, y1 = bounds
    bw, bh = x1 - x0, y1 - y0
    max_tw = max((b.x1 - b.x0) for _, _, b, _ in trans) if trans else 1.0
    max_th = max((b.y_top - b.y_bottom) for _, _, b, _ in trans) if trans else 1.0
    return bw > max(max_tw * 2.0, 1.0) and bh > max(max_th * 3.0, 1.0)


def _detect_dxf_issues(dxf_path: str) -> List[dict]:
    """本地几何检测：重叠、超出边界、乱码问号、字号异常。"""
    from collections import defaultdict
    issues: List[dict] = []
    trans, bounds = _dxf_translation_boxes(dxf_path)
    if not trans:
        return issues
    by_layout = defaultdict(list)
    for name, e, box, text in trans:
        by_layout[name].append((e, box, text))

    for name, items in by_layout.items():
        trans_for_layout = [(name, e, box, text) for e, box, text in items]
        # 乱码检测（按 DXF 实际文字内容，不受预览字体影响）
        for e, box, text in items:
            if re.search(r"\?{3,}", text or ""):
                issues.append({"severity": "high", "type": "garbled", "location": f"{name} 布局",
                               "description": f"疑似字体缺字/乱码：{(text or '')[:40]}",
                               "suggestion": "检查文字样式字体是否支持对应语言文字", "source": "geometry"})
        # 重叠检测
        n_ov = 0
        for i in range(len(items)):
            e1, b1, t1 = items[i]
            for j in range(i + 1, len(items)):
                e2, b2, t2 = items[j]
                if b1.overlaps(b2):
                    w = min(b1.x1, b2.x1) - max(b1.x0, b2.x0)
                    h = min(b1.y_top, b2.y_top) - max(b1.y_bottom, b2.y_bottom)
                    if w > 0 and h > 0:
                        ratio = (w * h) / max(1e-9, min((b1.x1 - b1.x0) * (b1.y_top - b1.y_bottom),
                                                        (b2.x1 - b2.x0) * (b2.y_top - b2.y_bottom)))
                        if ratio > 0.18:
                            n_ov += 1
        if n_ov:
            issues.append({"severity": "medium" if n_ov < 5 else "high", "type": "overlap",
                           "location": f"{name} 布局", "description": f"检测到 {n_ov} 对译文文字框相互重叠",
                           "suggestion": "自动缩小/挪开重叠译文", "source": "geometry"})
        # 超出图面边界
        if name in bounds and _bounds_usable(bounds.get(name), trans_for_layout):
            x0, y0, x1, y1 = bounds[name]
            pad = 0.02 * max(x1 - x0, y1 - y0, 1.0)
            n_out = 0
            for e, box, text in items:
                if box.x0 < x0 - pad or box.y_bottom < y0 - pad or box.x1 > x1 + pad or box.y_top > y1 + pad:
                    n_out += 1
            if n_out:
                issues.append({"severity": "medium", "type": "overflow", "location": f"{name} 布局",
                               "description": f"有 {n_out} 处译文超出图面/图框边界", "suggestion": "自动回拉到图面内",
                               "source": "geometry"})
        # 字号过小：字高小于本布局译文高度的 45%
        hs = sorted(max(0.01, b.y_top - b.y_bottom) for _, b, _ in items)
        if len(hs) >= 6:
            med = hs[len(hs) // 2]
            tiny = sum(1 for h in hs if h < med * 0.45)
            if tiny >= max(3, len(hs) * 0.1):
                issues.append({"severity": "low", "type": "font_size", "location": f"{name} 布局",
                               "description": f"有 {tiny} 处译文明显小于同页其他译文，可能偏小不易读",
                               "suggestion": "适当放大或减少文字重叠", "source": "geometry"})
    return issues


def _auto_fix_dxf(dxf_path: str, backup_path: str = "") -> Tuple[int, List[str]]:
    """自动微调修复 DXF 译文层：重叠译文缩小并错开、越界译文拉回边界内。原地保存。"""
    import ezdxf
    from .dxf_backend import _bbox
    logs: List[str] = []
    fixed = 0
    try:
        doc = ezdxf.readfile(dxf_path, errors="ignore")
    except Exception as e:
        return 0, [f"修复读取失败：{e}"]
    if backup_path:
        try:
            shutil.copyfile(dxf_path, backup_path)
        except Exception:
            pass
    layers = {"EN_TRANSLATION", "CN_TRANSLATION"}
    for layout in doc.layouts:
        ents = []
        xs, ys = [], []
        for e in layout:
            try:
                if e.dxftype() == "TEXT":
                    t = e.dxf.text
                    ins = e.dxf.insert
                    h = float(e.dxf.height or 1)
                    rot = float(e.dxf.get("rotation", 0))
                    box = _bbox(ins.x, ins.y, h, estimate_width(t, h), rot)
                    if e.dxf.layer.upper() in layers:
                        ents.append((e, t, h, box))
                    else:
                        xs += [ins.x, ins.x + estimate_width(t, h)]
                        ys += [ins.y, ins.y + h]
                elif e.dxftype() in ("LINE", "LWPOLYLINE"):
                    if e.dxftype() == "LINE":
                        xs += [e.dxf.start.x, e.dxf.end.x]
                        ys += [e.dxf.start.y, e.dxf.end.y]
                    else:
                        for px, py, *_ in e.get_points():
                            xs.append(px)
                            ys.append(py)
            except Exception:
                continue
        if not ents:
            continue
        bx0, by0, bx1, by1 = (min(xs), min(ys), max(xs), max(ys)) if xs else (0, 0, 0, 0)
        has_bounds = bool(xs) and _bounds_usable((bx0, by0, bx1, by1),
                                                 [(layout.name, e, b, t) for e, t, h, b in ents])
        if has_bounds:
            # 给边界留 2% 余量，避免贴边文字被误判/来回回拉
            padx, pady = 0.02 * (bx1 - bx0), 0.02 * (by1 - by0)
            bx0, by0, bx1, by1 = bx0 + padx, by0 + pady, bx1 - padx, by1 - pady
        # 按文字面积从小到大排：小的先让位/缩小，大的保持优先级低
        for i in range(len(ents)):
            e1, t1, h1, b1 = ents[i]
            # 1) 越界回拉
            if has_bounds:
                dx = dy = 0.0
                if b1.x0 < bx0:
                    dx += bx0 - b1.x0
                if b1.x1 > bx1:
                    dx -= b1.x1 - bx1
                if b1.y_bottom < by0:
                    dy += by0 - b1.y_bottom
                if b1.y_top > by1:
                    dy -= b1.y_top - by1
                if abs(dx) > 1e-6 or abs(dy) > 1e-6:
                    ins = e1.dxf.insert
                    e1.dxf.insert = (ins.x + dx, ins.y + dy)
                    b1 = Box(b1.x0 + dx, b1.y_bottom + dy, b1.x1 + dx, b1.y_top + dy)
                    ents[i] = (e1, t1, h1, b1)
                    fixed += 1
                    logs.append(f"回拉越界译文：{t1[:30]}")
            # 2) 与前面译文碰撞：缩小字高并挪位
            for j in range(i):
                e2, t2, h2, b2 = ents[j]
                if not b1.overlaps(b2):
                    continue
                old_h, old_x, old_y = h1, e1.dxf.insert.x, e1.dxf.insert.y
                rot = float(e1.dxf.get("rotation", 0))
                new_h = h1
                nb = b1
                for _ in range(4):
                    new_h *= 0.86
                    nb = _bbox(old_x, old_y, new_h, estimate_width(t1, new_h), rot)
                    if not nb.overlaps(b2):
                        break
                nx, ny = old_x, old_y
                if nb.overlaps(b2):
                    step = max(new_h * 0.9, 0.5)
                    for k in range(1, 13):
                        for cx, cy in ((old_x + step * k, old_y),
                                       (old_x, old_y + step * k),
                                       (old_x + step * k, old_y + step * k)):
                            if has_bounds and (cx < bx0 or cy < by0):
                                continue
                            cb = _bbox(cx, cy, new_h, estimate_width(t1, new_h), rot)
                            if has_bounds and (cb.x1 > bx1 or cb.y_top > by1):
                                continue
                            if not cb.overlaps(b2):
                                nx, ny, nb = cx, cy, cb
                                break
                        if not nb.overlaps(b2):
                            break
                e1.dxf.height = max(0.5, new_h)
                e1.dxf.insert = (nx, ny)
                if abs(new_h - old_h) > 1e-9 or abs(nx - old_x) > 1e-9 or abs(ny - old_y) > 1e-9:
                    h1, b1 = new_h, nb
                    ents[i] = (e1, t1, h1, b1)
                    fixed += 1
                    logs.append(f"重叠微调：{t1[:30]}（字号→{new_h:.2f}，平移→({nx:.1f},{ny:.1f})）")
                    break
    if fixed:
        try:
            from .dxf_backend import fix_broken_materials
            fix_broken_materials(doc)
        except Exception:
            pass
        try:
            doc.saveas(dxf_path)
        except Exception as e:
            logs.append(f"保存修复结果失败：{e}")
            return 0, logs
    return fixed, logs


def _vision_review_page(png_path: str, cfg: Dict, direction: str = "en2zh",
                        log: Optional[Callable] = None) -> dict:
    """把单页译文预览图交给视觉模型审核，返回 {score, summary, issues}。失败返回空 dict。"""
    import requests
    try:
        with open(png_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        target = "英文（EN_TRANSLATION 图层/新增文字）" if direction == "zh2en" else "中文（CN_TRANSLATION 图层/新增文字）"
        lang_src = "中文图纸翻译成英文" if direction == "zh2en" else "英文图纸翻译成中文"
        prompt = (
            f"你是一名资深工程图纸审校，正在审核一张「{lang_src}」后的工程图纸预览图。"
            f"新增的 {target} 叠加在图纸上（可能是红色或蓝色）。请从视觉美观和可读性角度检查：\n"
            "1) 译文与原文或图元重叠/互相遮挡；2) 译文压住关键尺寸、设备轮廓、表格线；"
            "3) 译文超出图框/跑到空白区或飞到远处；4) 乱码、问号、字体缺字；"
            "5) 字号过大/过小、比例不协调；6) 颜色与底色对比度不足看不清；7) 明显位置错位或漏译重要标注。\n"
            "注意：双语模式下红色译文紧贴原英文是正常的，只要不遮挡关键内容即可；不要因为译文颜色不是黑色就扣分。\n"
            "重要：预览图是程序用内置渲染器转出来的，不是 AutoCAD 截图；渲染字体和 CAD 字体可能不同，"
            "预览里出现方框/缺字/位置偏移不代表 CAD 源文件真的乱码或错位。只有图片里能明确看到问号串 ??? 才报 garbled，"
            "字体外观差异请用 low 级别提示或忽略，不要报 high。\n"
            "请给出严格 JSON（不要 markdown 代码块以外解释）：\n"
            '{"score": 0-100 整数, "summary": "一句话总评", "issues": ['
            '{"severity": "high|medium|low", "type": "overlap|occluded|overflow|garbled|font_size|contrast|misaligned|missing|other", '
            '"location": "图纸上的位置描述", "bbox": [x0,y0,x1,y1], '
            '"description": "问题描述", "suggestion": "修改建议"}]}\n'
            "bbox 为该问题区域在整张图中的百分比坐标 [左,上,右,下]，取值 0~100，没有把握可写 null。"
            "没发现问题时 issues 返回空数组，score 给 85~100。"
        )
        payload = {
            "model": cfg["volc_endpoint_id"],
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                {"type": "text", "text": prompt},
            ]}],
            "temperature": 0.1,
            "max_tokens": 1600,
        }
        resp = requests.post(
            cfg["volc_base_url"].rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {cfg['volc_api_key']}", "Content-Type": "application/json"},
            json=payload, timeout=min(120, cfg.get("api_timeout", 120)),
        )
        resp.raise_for_status()
        rj = resp.json()
        try:
            record_usage(rj.get("usage"))
        except Exception:
            pass
        content = rj["choices"][0]["message"]["content"] or ""
        m = re.search(r"\{[\s\S]*\}", content)
        if not m:
            return {}
        data = json.loads(m.group(0))
        issues = []
        for it in (data.get("issues") or []):
            if not isinstance(it, dict):
                continue
            bbox = it.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                try:
                    bbox = [float(x) for x in bbox]
                except Exception:
                    bbox = None
            else:
                bbox = None
            issues.append({
                "severity": str(it.get("severity", "low")).lower(),
                "type": str(it.get("type", "other")).lower(),
                "location": str(it.get("location", "")),
                "description": str(it.get("description", "")),
                "suggestion": str(it.get("suggestion", "")),
                "bbox": bbox, "source": "vision",
            })
        try:
            score = int(round(float(data.get("score", 85))))
        except Exception:
            score = 85
        score = max(0, min(100, score))
        return {"score": score, "summary": str(data.get("summary", "")), "issues": issues}
    except Exception as e:  # noqa: BLE001
        if log:
            log(f"视觉审核调用失败：{e}")
        return {}


def _annotate_page(png_path: str, issues: List[dict], out_path: str) -> str:
    try:
        from PIL import Image, ImageDraw
        img = Image.open(png_path).convert("RGB")
        draw = ImageDraw.Draw(img)
        w, h = img.size
        colors = {"high": (220, 30, 30), "medium": (255, 140, 0), "low": (255, 200, 0)}
        idx = 0
        for it in issues:
            bb = it.get("bbox")
            if not bb or len(bb) != 4:
                continue
            idx += 1
            x0, y0, x1, y1 = [float(v) for v in bb]
            # 允许模型返回 0~1 小数或 0~100 百分比
            if max(abs(x0), abs(y0), abs(x1), abs(y1)) <= 1.0:
                x0, y0, x1, y1 = x0 * 100, y0 * 100, x1 * 100, y1 * 100
            px0, py0 = x0 / 100 * w, y0 / 100 * h
            px1, py1 = x1 / 100 * w, y1 / 100 * h
            col = colors.get(it.get("severity", "low"), colors["low"])
            draw.rectangle([px0, py0, px1, py1], outline=col, width=4)
            draw.text((max(2, px0 + 3), max(2, py0 - 16)), f"{idx}", fill=col)
        img.save(out_path)
        return out_path
    except Exception:
        return ""


def run_visual_review(source_path: str, rendered_path: str, cfg_dict: Dict,
                      progress_cb: Optional[Callable] = None,
                      fallback_render: Optional[Callable[[str, str], None]] = None) -> dict:
    """
    对翻译后的图纸做视觉审核 + 自动微调修复。
    source_path: 当前译文文件（DXF 或 PDF）；rendered_path: 用于渲染的 PDF（DXF 时由 preview 导出）。
    fallback_render(dxf, pdf_path): 若未提供 rendered_path，用它将 DXF 渲染成 PDF。
    返回审核结果字典（含 score / issues / fixed / before_png / annotated_png / after_png / log）。
    """
    import requests  # noqa: F401
    cfg = validate_config(cfg_dict)
    direction = cfg.get("direction", "en2zh")
    result: dict = {
        "score": None, "summary": "", "issues": [], "fixed": 0, "fix_log": [],
        "before_png": "", "annotated_png": "", "after_png": "", "logs": [],
        "usage": {},
    }

    def log(msg, frac=None):
        result["logs"].append(msg)
        if progress_cb:
            try:
                progress_cb(msg, frac)
            except TypeError:
                progress_cb(msg)

    work_dir = os.path.join(os.path.dirname(os.path.abspath(source_path)), "_visual_review")
    os.makedirs(work_dir, exist_ok=True)
    is_dxf = source_path.lower().endswith(".dxf")
    if not rendered_path:
        if is_dxf and fallback_render:
            rendered_path = os.path.join(work_dir, "review_render.pdf")
            log("正在渲染译文预览（约需 20~40 秒）…", 0.05)
            fallback_render(source_path, rendered_path)
        elif not is_dxf:
            rendered_path = source_path
        else:
            log("未提供 DXF 预览渲染器，跳过视觉审核")
            return result
    if not rendered_path or not os.path.isfile(rendered_path):
        log("没有可渲染的译文文件，跳过视觉审核")
        return result

    # 1) 几何检测
    geom_issues: List[dict] = []
    if is_dxf:
        try:
            geom_issues = _detect_dxf_issues(source_path)
        except Exception as e:  # noqa: BLE001
            log(f"几何检测异常：{e}")
    log(f"本地几何检测发现 {len(geom_issues)} 类问题", 0.15)

    # 2) 渲染页面
    pngs = _render_pdf_to_pngs(rendered_path, work_dir)
    if not pngs:
        log("渲染预览失败，跳过视觉审核")
        result["issues"] = geom_issues
        return result
    result["before_png"] = pngs[0]

    # 3) 视觉模型审核首页（多页图纸最多看前 2 页，节省时间）
    vision_issues: List[dict] = []
    scores = []
    summary = ""
    has_key = bool(cfg.get("volc_api_key") and cfg.get("volc_endpoint_id"))
    if has_key:
        log("正在请视觉模型审核译文版面…", 0.3)
        for p in pngs[:2]:
            vr = _vision_review_page(p, cfg, direction, log)
            if vr:
                scores.append(int(vr.get("score", 85)))
                summary = summary or str(vr.get("summary", ""))
                vision_issues.extend(vr.get("issues") or [])
    else:
        log("未填写 API Key/接入点，跳过视觉模型审核，仅作几何检测")

    all_issues = geom_issues + vision_issues
    # 去重：vision 可能按页重复报告
    dedup, seen = [], set()
    for it in all_issues:
        key = (it.get("type"), (it.get("description") or "")[:30])
        if key in seen:
            continue
        seen.add(key)
        dedup.append(it)
    all_issues = dedup
    result["issues"] = all_issues

    if scores:
        score = int(round(sum(scores) / len(scores)))
    else:
        high = sum(1 for it in all_issues if it.get("severity") == "high")
        med = sum(1 for it in all_issues if it.get("severity") == "medium")
        low = sum(1 for it in all_issues if it.get("severity") == "low")
        score = max(40, 100 - high * 12 - med * 6 - low * 2)
    result["score"] = score
    result["summary"] = summary or ("版面检查基本正常" if not all_issues else "发现若干版面问题，建议查看清单")

    # 4) 自动微调修复（DXF）——只对本地几何检测确认的重叠/越界动手，
    #    避免预览渲染字体差异（非 CAD 打开效果）误触发缩小/挪位，破坏本来正确的排版。
    auto_fix = cfg.get("visual_auto_fix", True)
    geom_fixable = any(it.get("source") == "geometry" and it.get("type") in ("overlap", "overflow")
                       for it in all_issues)
    if auto_fix and is_dxf and geom_fixable:
        log("正在自动微调译文（缩小重叠、回拉越界）…", 0.55)
        backup = os.path.join(work_dir, "before_fix.dxf")
        fixed_n, fix_logs = _auto_fix_dxf(source_path, backup_path=backup)
        result["fixed"] = fixed_n
        result["fix_log"] = fix_logs[:60]
        if fixed_n:
            result["issue_count_before"] = len(all_issues)
            log(f"已自动微调 {fixed_n} 处译文，正在重新渲染复核…", 0.65)
            if fallback_render:
                try:
                    fixed_pdf = os.path.join(work_dir, "review_render_fixed.pdf")
                    fallback_render(source_path, fixed_pdf)
                    fixed_pngs = _render_pdf_to_pngs(fixed_pdf, work_dir)
                    if fixed_pngs:
                        result["after_png"] = fixed_pngs[0]
                        # 复检几何 + 视觉
                        new_geom = _detect_dxf_issues(source_path)
                        new_score = None
                        if has_key:
                            vr2 = _vision_review_page(fixed_pngs[0], cfg, direction, log)
                            if vr2:
                                new_score = int(vr2.get("score", 85))
                                result["issues"] = new_geom + (vr2.get("issues") or [])
                        if new_score is not None:
                            result["score_before"] = result["score"]
                            result["score"] = new_score
                        result["score"] = max(result["score"], 0)
                except Exception as e:  # noqa: BLE001
                    log(f"修复后复核失败：{e}")

    # 5) 标注预览图
    ann = _annotate_page(pngs[0], result["issues"], os.path.join(work_dir, "review_annotated.png"))
    result["annotated_png"] = ann

    # 用量统计（如果外部没包 usage，这里补一个）
    try:
        from .core import get_usage
        result["usage"] = get_usage()
    except Exception:
        pass
    log(f"视觉审核完成：评分 {result['score']}，问题 {len(result['issues'])} 条，自动微调 {result['fixed']} 处", 1.0)
    return result
