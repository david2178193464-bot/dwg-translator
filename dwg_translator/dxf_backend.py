# -*- coding: utf-8 -*-
"""DXF 图纸翻译：TEXT / MTEXT / 块内文字，译文叠加到独立图层，原文不改。"""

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


def collect_entities(doc, skip_layers, include_blocks: bool = True) -> List[dict]:
    """
    收集模型空间内文字实体：
    - TEXT / MTEXT（顶层）
    - INSERT 的 ATTRIB 属性文字
    - INSERT 的块内 TEXT / MTEXT（virtual_entities 变换到世界坐标）
    返回描述字典列表。同时统计全部文字实体（含不翻译的）。
    """
    msp = doc.modelspace()
    items: List[dict] = []
    skip = {str(s).upper() for s in skip_layers}

    def add(kind: str, text: str, x: float, y: float, height: float,
            rotation: float, layer: str, entity=None, color: int = 7):
        text = clean_dxf_text(text)
        items.append({
            "kind": kind, "entity": entity, "text": text,
            "x": x, "y": y, "height": max(float(height or 1.0), 0.01),
            "rotation": float(rotation or 0.0), "layer": layer, "color": color,
        })

    for entity in msp:
        etype = entity.dxftype()
        layer = entity.dxf.layer
        if etype == "TEXT":
            if layer.upper() in skip:
                continue
            ins = entity.dxf.insert
            add("TEXT", entity.dxf.text, ins.x, ins.y, entity.dxf.height,
                entity.dxf.get("rotation", 0), layer, entity, entity.dxf.color)
        elif etype == "MTEXT":
            if layer.upper() in skip:
                continue
            ins = entity.dxf.insert
            add("MTEXT", _mtext_plain(entity), ins.x, ins.y, entity.dxf.char_height,
                entity.dxf.get("rotation", 0), layer, entity, entity.dxf.color)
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
                        attrib, attrib.dxf.color)
            except Exception:
                pass
            # 2) 块内文字（虚拟实体，已按插入点/缩放/旋转变换）
            if not include_blocks:
                continue
            try:
                for virt in entity.virtual_entities():
                    vt = virt.dxftype()
                    if vt == "TEXT":
                        ins = virt.dxf.insert
                        add("BLOCK_TEXT", virt.dxf.text, ins.x, ins.y,
                            virt.dxf.height, virt.dxf.get("rotation", 0),
                            layer, None, entity.dxf.color)
                    elif vt == "MTEXT":
                        ins = virt.dxf.insert
                        add("BLOCK_MTEXT", _mtext_plain(virt), ins.x, ins.y,
                            virt.dxf.char_height, virt.dxf.get("rotation", 0),
                            layer, None, entity.dxf.color)
            except Exception:
                continue

    for it in items:
        it["w"] = estimate_width(it["text"], it["height"])
        it["box"] = _bbox(it["x"], it["y"], it["height"], it["w"], it["rotation"])
    return items


def collect_line_obstacles(doc, thickness: float) -> List[Box]:
    """把水平/竖直线（表格线、图框线）也当成障碍，防止译文跨过表格线。"""
    boxes: List[Box] = []
    for e in doc.modelspace():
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
        except Exception:
            continue
    return boxes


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
        msg = (f"   翻译进度 {done_n}/{total_n} 批完成"
               f"（已用时 {time.time() - t0:.0f} 秒）")
        logs.append(msg)
        if progress_cb:
            progress_cb(msg, frac)

    results, problems = translate_batches_parallel(batches, cfg, memory, on_done=_on_done)
    for batch, tr in zip(batches, results):
        for t, zh in zip(batch, tr):
            result_map[t.upper()] = zh
    return result_map, problems, len(unique_texts)


def process_dxf(input_path: str, output_path: str, config: Dict,
                progress_cb: Optional[Callable[..., None]] = None,
                ) -> Tuple[QAReport, List[str]]:
    """
    处理单个 DXF。返回 QA 报告和日志列表。
    译文写进独立图层 CN_TRANSLATION（红色），不改任何原图元。
    """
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

    all_items = collect_entities(doc, cfg["skip_layers"], cfg["include_block_text"])
    items = []
    for it in all_items:
        src = it["text"]
        cleaned = strip_drawing_codes(src)
        it["tr_text"] = cleaned if cleaned else src
        # 整条只有图号/代号的跳过；带图号前缀的描述只翻描述部分
        if should_translate(src):
            if cleaned and cleaned != src and should_translate(cleaned):
                items.append(it)
            elif cleaned == src:
                items.append(it)
    qa.total = len(items)
    qa.extra["all_text"] = len(all_items)
    log(f"全部文字实体 {len(all_items)} 处，其中待翻译 {len(items)} 处", 0.02)

    memory = TranslationMemory(cfg.get("cache_path", ""), cfg["glossary"])

    if not items:
        try:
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
    msp = doc.modelspace()
    if TRANSLATION_LAYER not in doc.layers:
        doc.layers.add(TRANSLATION_LAYER, color=1)   # 红色，方便对照
    else:
        try:
            doc.layers.get(TRANSLATION_LAYER).color = 1
        except Exception:
            pass

    # 所有文字实体都是障碍（含不翻译的纯数字/代号），译文不得压上去
    text_obstacles: List[Box] = [it["box"] for it in all_items]
    # 表格线、图框线也算障碍（粗 3% 字高），优先不跨线
    line_obstacles: List[Box] = []
    if items and cfg.get("avoid_lines", True):
        hs = sorted(it["height"] for it in items)
        thickness = max(1.0, 0.03 * hs[len(hs) // 2])
        line_obstacles = collect_line_obstacles(doc, thickness)
    obstacles: List[Box] = text_obstacles + line_obstacles
    placed: List[Box] = []
    crossed = 0

    # 页面边界：取图面范围，兜底一个很大的值
    try:
        emin = doc.header.get("$EXTMIN")
        emax = doc.header.get("$EXTMAX")
        page_x0, page_y0 = float(emin[0]), float(emin[1])
        page_x1, page_y1 = float(emax[0]), float(emax[1])
    except Exception:
        page_x0, page_y0, page_x1, page_y1 = 0.0, 0.0, 1e7, 1e7
    page_w = page_x1 if page_x1 > 0 else 1e7
    page_h = page_y1 if page_y1 > 0 else 1e7
    margin = max(cfg["page_margin"], 0.0)

    for it in items:
        src_key = (it.get("tr_text") or it["text"])
        zh = (result_map.get(src_key.strip().upper()) or "").strip()
        if not zh or zh.upper() == src_key.strip().upper():
            qa.skipped += 1
            continue

        natural = it["height"] * cfg["font_height_ratio"]
        min_fs = natural * cfg["dxf_min_font_ratio"]
        fs = natural
        tw = estimate_width(zh, fs)

        prefer = cfg["translate_mode"] if cfg["translate_mode"] in {"right", "above"} else "right"
        # 尝试顺序：避开表格线 → 缩一档仍避线 → 放弃避线保原字号 → 放弃避线并逐档缩字到下限
        attempts = []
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
            slot = find_slot(it["box"], tw, cand_fs, page_w, page_h, obs, placed,
                             cfg["text_gap"], margin, prefer=prefer)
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

        x, baseline, box = slot
        placed.append(box)

        if (cfg["translate_mode"] == "replace" and it["entity"] is not None
                and it["kind"] == "TEXT" and src_key.strip() == it["text"].strip()):
            it["entity"].dxf.text = zh
            it["entity"].dxf.height = fs
        else:
            new_ent = msp.add_text(zh, dxfattribs={
                "height": fs,
                "layer": TRANSLATION_LAYER,
                "rotation": it["rotation"],
            })
            new_ent.dxf.insert = (x, baseline)

        qa.translated += 1
        qa.placed += 1

    try:
        doc.saveas(output_path)
        log(f"已落图 {qa.placed} 处（其中跨线 {crossed} 处），无空位 {qa.no_slot} 处，跳过 {qa.skipped} 处", 0.98)
    except Exception as e:  # noqa: BLE001
        log(f"保存失败：{e}")
        qa.add_problem(f"保存失败：{e}")

    log(qa.text(), 1.0)
    return qa, logs
