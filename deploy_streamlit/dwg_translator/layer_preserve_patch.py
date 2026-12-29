# -*- coding: utf-8 -*-
"""原图层写回补丁（Belin Doc 风格的原位 CAD 翻译）。

当用户选择 `translate_mode == "replace"`（直接替换原文）时：
- 仍复用 dxf_patch.process_dxf 完成读取/过滤/术语/长说明分段/图签关键项/API 翻译/QA 统计；
- 在临时输出上捕获每条文字的实际译文后，重新从原图生成输出，把译文直接写回原实体：
  * 顶层 TEXT / MTEXT / ATTRIB 修改实体本身，保留原图层、块属性、位置、宽度、块引用结构；
  * 块定义内 TEXT / MTEXT 修改块定义实体，所有块引用同步生效，保留图层/比例/旋转/块结构；
  * 长说明、图签关键内容同样原位写回原图层；
  * 原文统一备份到隐藏锁定的 EN_ORIGINAL_BACKUP / ZH_ORIGINAL_BACKUP 图层（默认关闭，可打开对照）；
- 不再为普通条目在 CN_TRANSLATION 图层新建散乱文字，解决原版 replace 模式对 MTEXT/ATTRIB/
  块内文字仍叠加新文字的问题。
非 replace 模式完全走原逻辑，不受影响。
"""

from __future__ import annotations

import contextvars
import os
import shutil
import tempfile
from typing import Dict, List, Optional, Tuple

import ezdxf

from . import dxf_patch
from . import dxf_backend as db
from .core import clean_dxf_text, strip_drawing_codes, validate_config

_CAP: contextvars.ContextVar = contextvars.ContextVar("dw_layer_capture", default=None)
_ORIG_PROCESS = None
_ORIG_TRANSLATE_UNIQUE = None
_ORIG_ADD_INPLACE = None
_INSTALLED = False
_LABEL_INSTALLED = False


# ---------------------------------------------------------------------------
# 捕获实际翻译结果（线程/会话安全：contextvars 隔离）
# ---------------------------------------------------------------------------
def _wrap_translate_unique():
    global _ORIG_TRANSLATE_UNIQUE
    if _ORIG_TRANSLATE_UNIQUE is not None:
        return
    _ORIG_TRANSLATE_UNIQUE = db._translate_unique

    def wrapped(items, cfg, memory, logs, progress_cb=None):
        cap = _CAP.get()
        result = _ORIG_TRANSLATE_UNIQUE(items, cfg, memory, logs, progress_cb=progress_cb)
        if cap is None:
            return result
        result_map = result[0] or {}
        try:
            for it in items:
                if not isinstance(it, dict) or "kind" not in it:
                    # 长说明逐段翻译传入的是 {"text": u, "tr_text": u}，由 _add_inplace_translation 捕获最终合并译文
                    continue
                src_key = (it.get("tr_text") or it.get("text") or "").strip()
                if not src_key:
                    continue
                zh = (result_map.get(src_key.upper()) or "").strip()
                if not zh:
                    continue
                ent = it.get("entity")
                handle = None
                if ent is not None:
                    try:
                        handle = ent.dxf.handle
                    except Exception:  # noqa: BLE001
                        handle = None
                box = it.get("box")
                try:
                    bw = max(float(box.x1 - box.x0), 0.1) if box is not None else 0.0
                    bh = max(float(box.y_top - box.y_bottom), 0.1) if box is not None else 0.0
                except Exception:  # noqa: BLE001
                    bw = bh = 0.0
                cap["items"].append({
                    "kind": it.get("kind") or "",
                    "handle": handle,
                    "text": it.get("text") or "",
                    "tr_text": it.get("tr_text") or it.get("text") or "",
                    "layer": it.get("layer") or "0",
                    "layout_name": it.get("layout_name") or "Model",
                    "height": float(it.get("height") or 1.0),
                    "rotation": float(it.get("rotation") or 0.0),
                    "bbox_w": bw,
                    "bbox_h": bh,
                    "mode": it.get("_mode") or "",
                    "zh": zh,
                })
        except Exception:  # noqa: BLE001
            pass
        return result

    db._translate_unique = wrapped


def _wrap_add_inplace():
    global _ORIG_ADD_INPLACE
    if _ORIG_ADD_INPLACE is not None:
        return
    _ORIG_ADD_INPLACE = dxf_patch._add_inplace_translation

    def wrapped(layout, it, zh, trans_layer, cn_style):
        cap = _CAP.get()
        if cap is not None:
            try:
                ent = it.get("entity")
                handle = None
                if ent is not None:
                    try:
                        handle = ent.dxf.handle
                    except Exception:  # noqa: BLE001
                        handle = None
                box = it.get("box")
                try:
                    bw = max(float(box.x1 - box.x0), 0.1) if box is not None else 0.0
                    bh = max(float(box.y_top - box.y_bottom), 0.1) if box is not None else 0.0
                except Exception:  # noqa: BLE001
                    bw = bh = 0.0
                cap["special"].append({
                    "kind": it.get("kind") or "",
                    "handle": handle,
                    "text": it.get("text") or "",
                    "tr_text": it.get("tr_text") or it.get("text") or "",
                    "layer": it.get("layer") or "0",
                    "layout_name": it.get("layout_name") or "Model",
                    "height": float(it.get("height") or 1.0),
                    "rotation": float(it.get("rotation") or 0.0),
                    "bbox_w": bw,
                    "bbox_h": bh,
                    "mode": it.get("_mode") or "",
                    "zh": (zh or "").strip(),
                })
            except Exception:  # noqa: BLE001
                pass
        return _ORIG_ADD_INPLACE(layout, it, zh, trans_layer, cn_style)

    dxf_patch._add_inplace_translation = wrapped


# ---------------------------------------------------------------------------
# 原图重新读入 + 原位写回
# ---------------------------------------------------------------------------
def _read_fresh_doc(input_path: str, logs: List[str]):
    try:
        return ezdxf.readfile(input_path, errors="ignore")
    except Exception:
        rep = os.path.join(tempfile.mkdtemp(prefix="dw_layer_rep_"), "repair.dxf")
        try:
            shutil.copyfile(input_path, rep)
            if db.repair_libredwg_dxf(rep):
                return ezdxf.readfile(rep, errors="ignore")
        except Exception:  # noqa: BLE001
            pass
        raise


def _norm_key(text: str) -> str:
    return (text or "").strip().upper()


def _key_candidates(raw_text: str) -> List[str]:
    keys: List[str] = []
    c = clean_dxf_text(raw_text or "")
    if c.strip():
        keys.append(_norm_key(c))
    s = strip_drawing_codes(raw_text or "")
    if s.strip():
        k = _norm_key(s)
        if k not in keys:
            keys.append(k)
    k0 = _norm_key(raw_text or "")
    if k0 and k0 not in keys:
        keys.append(k0)
    return keys


def _single_new_h(zh: str, h: float, bbox_w: float) -> float:
    if bbox_w <= 0:
        return h
    need_w = db.estimate_width(zh, h)
    if need_w > bbox_w * 1.05 and need_w > 0:
        return max(h * 0.55, h * bbox_w * 1.05 / need_w)
    return h


def _mtext_new_h(zh: str, h: float, orig, bbox_w: float, bbox_h: float) -> float:
    try:
        width = float(orig.dxf.get("width", 0.0) or 0.0)
    except Exception:  # noqa: BLE001
        width = 0.0
    if width > 0:
        return dxf_patch._fit_mtext_height(zh, h, width, bbox_h or max(h * 4.0, 1.0))
    return _single_new_h(zh, h, bbox_w)


def _mtext_raw(zh: str) -> str:
    return (zh or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\P")


def _backup_clone(entity, container, backup_layer: str, kind: str, layout=None):
    """把原实体复制一份到备份层（原实体随后原地修改）。返回是否成功。"""
    try:
        if kind == "ATTRIB" and layout is not None:
            ins = entity.dxf.insert
            bk = layout.add_text(entity.dxf.text, dxfattribs={
                "layer": backup_layer,
                "height": float(getattr(entity.dxf, "height", 1.0) or 1.0),
                "style": getattr(entity.dxf, "style", "Standard") or "Standard",
                "rotation": float(getattr(entity.dxf, "rotation", 0.0) or 0.0),
            })
            bk.dxf.insert = ins
            try:
                bk.dxf.color = entity.dxf.color
            except Exception:  # noqa: BLE001
                pass
            return True
        clone = entity.copy()
        clone.dxf.layer = backup_layer
        container.add_entity(clone)
        return True
    except Exception:  # noqa: BLE001
        return False


def _edit_entity_inplace(entity, kind: str, zh: str, cn_style: str,
                         backup_layer: str, container, layout=None,
                         bbox_w: float = 0.0, bbox_h: float = 0.0) -> bool:
    """将圆整后的译文直接写入实体，保留图层/位置/宽度/旋转等属性。"""
    if kind == "TEXT":
        h = float(getattr(entity.dxf, "height", 1.0) or 1.0)
        _backup_clone(entity, container, backup_layer, kind, layout)
        entity.dxf.text = zh
        entity.dxf.height = _single_new_h(zh, h, bbox_w)
        try:
            entity.dxf.style = cn_style
        except Exception:  # noqa: BLE001
            pass
        return True
    if kind == "MTEXT":
        h = float(getattr(entity.dxf, "char_height", 1.0) or 1.0)
        _backup_clone(entity, container, backup_layer, kind, layout)
        try:
            entity.text = _mtext_raw(zh)
        except Exception:  # noqa: BLE001
            return False
        try:
            entity.dxf.char_height = _mtext_new_h(zh, h, entity, bbox_w, bbox_h)
        except Exception:  # noqa: BLE001
            pass
        try:
            entity.dxf.style = cn_style
        except Exception:  # noqa: BLE001
            pass
        return True
    if kind == "ATTRIB":
        h = float(getattr(entity.dxf, "height", 1.0) or 1.0)
        _backup_clone(entity, container, backup_layer, kind, layout)
        entity.dxf.text = zh
        try:
            entity.dxf.height = _single_new_h(zh, h, bbox_w)
        except Exception:  # noqa: BLE001
            pass
        try:
            entity.dxf.style = cn_style
        except Exception:  # noqa: BLE001
            pass
        return True
    return False


def _apply_replacements(doc, cap: dict, direction: str, logs: List[str]) -> Tuple[int, int, int]:
    """在原图上执行原位写回。返回 (成功处数, 失败处数, 块定义内处数)。"""
    backup_name = dxf_patch.ZH_BACKUP_LAYER if direction == "zh2en" else dxf_patch.EN_BACKUP_LAYER
    dxf_patch._ensure_backup_layer(doc, backup_name)
    cn_style = db.ensure_cn_text_style(doc, direction)

    # 1) 汇总所有已译文本 -> 译文（用于块定义内文字按文本匹配）
    block_map: Dict[str, Tuple[str, str, float, float]] = {}
    #    key -> (zh, kind, bbox_w, bbox_h)  bbox 在块内未必准确，仅作字号缩放参考
    for rec in cap.get("items", []):
        kind = rec.get("kind") or ""
        if kind in ("TEXT", "MTEXT"):
            for k in _key_candidates(rec.get("text") or rec.get("tr_text") or ""):
                block_map.setdefault(k, (rec.get("zh") or "", kind, rec.get("bbox_w") or 0.0, rec.get("bbox_h") or 0.0))
    for rec in cap.get("special", []):
        kind = rec.get("kind") or ""
        if kind in ("TEXT", "MTEXT"):
            for k in _key_candidates(rec.get("text") or rec.get("tr_text") or ""):
                block_map.setdefault(k, (rec.get("zh") or "", kind, rec.get("bbox_w") or 0.0, rec.get("bbox_h") or 0.0))
    # 只保留真有译文的
    block_map = {k: v for k, v in block_map.items() if (v[0] or "").strip()}

    done_handles = set()
    applied = 0
    block_applied = 0
    failed = 0

    def is_same_lang(src: str, zh: str) -> bool:
        return direction == "en2zh" and _norm_key(zh) == _norm_key(src)

    # 2) 顶层 TEXT/MTEXT/ATTRIB 与长说明/图签关键项（按 handle 定位原实体）
    direct_recs = list(cap.get("special", [])) + list(cap.get("items", []))
    # special 优先覆盖同 handle 的普通记录
    seen_rec_h = set()
    ordered = []
    for rec in direct_recs:
        h = rec.get("handle")
        if not h or h in seen_rec_h:
            continue
        seen_rec_h.add(h)
        ordered.append(rec)

    for rec in ordered:
        handle = rec.get("handle")
        zh = (rec.get("zh") or "").strip()
        kind = rec.get("kind") or ""
        src = rec.get("text") or rec.get("tr_text") or ""
        if not handle or not zh or kind not in ("TEXT", "MTEXT", "ATTRIB"):
            continue
        if handle in done_handles:
            continue
        if is_same_lang(src, zh):
            continue
        try:
            ent = doc.entitydb.get(handle)
        except Exception:  # noqa: BLE001
            ent = None
        if ent is None:
            continue
        try:
            etype = ent.dxftype()
        except Exception:  # noqa: BLE001
            continue
        if etype != kind:
            continue
        # 定位所属容器（模型空间/图纸空间/块定义）
        container = None
        layout_obj = None
        try:
            owner = doc.entitydb.get(ent.dxf.owner) if getattr(ent.dxf, "owner", None) else None
            if owner is not None and owner.dxftype() in ("BLOCK", "ENDBLK"):
                container = doc.blocks.get(owner.dxf.name)
            else:
                layout_obj = ent.get_layout() if hasattr(ent, "get_layout") else None
                container = layout_obj
        except Exception:  # noqa: BLE001
            container = None
        if container is None:
            # 回退：在布局和块定义中查找 owner 对应的容器
            try:
                if getattr(ent.dxf, "owner", None):
                    for lay in db._iter_layouts(doc):
                        if getattr(lay, "layout_key", None) == ent.dxf.owner:
                            container = lay
                            layout_obj = lay
                            break
            except Exception:  # noqa: BLE001
                pass
        if container is None:
            # ATTRIB 不在布局中，按 insert 找到所属布局即可（备份文本放到布局）
            try:
                for lay in db._iter_layouts(doc):
                    for ins in lay.query("INSERT"):
                        try:
                            if ent in list(ins.attribs):
                                container = lay
                                layout_obj = lay
                                break
                        except Exception:  # noqa: BLE001
                            continue
                    if container is not None:
                        break
            except Exception:  # noqa: BLE001
                pass
        if container is None:
            failed += 1
            continue
        ok = _edit_entity_inplace(
            ent, kind, zh, cn_style, backup_name,
            container if layout_obj is None or kind == "ATTRIB" else layout_obj,
            layout_obj,
            rec.get("bbox_w") or 0.0, rec.get("bbox_h") or 0.0,
        )
        if ok:
            done_handles.add(handle)
            applied += 1
        else:
            failed += 1

    # 3) 块定义内 TEXT/MTEXT：按文本匹配，原位修改块定义实体，所有插入引用同步生效
    try:
        for block in doc.blocks:
            name = getattr(block, "name", "") or ""
            if name.startswith("*Model_Space") or name.startswith("*Paper_Space"):
                continue
            for ent in list(block):
                try:
                    etype = ent.dxftype()
                except Exception:  # noqa: BLE001
                    continue
                if etype not in ("TEXT", "MTEXT"):
                    continue
                try:
                    if ent.dxf.layer == backup_name:
                        continue
                except Exception:  # noqa: BLE001
                    pass
                raw = ent.dxf.text if etype == "TEXT" else db._mtext_plain(ent)
                zh_info = None
                for k in _key_candidates(raw):
                    if k in block_map:
                        zh_info = block_map[k]
                        break
                if zh_info is None:
                    continue
                zh = (zh_info[0] or "").strip()
                if not zh or is_same_lang(raw, zh):
                    continue
                # 块内字号按本地文本宽度比例缩放（不套用布局世界坐标 bbox）
                h = float(ent.dxf.height if etype == "TEXT" else ent.dxf.char_height) or 1.0
                local_w = db.estimate_width(clean_dxf_text(raw), h)
                ok = _edit_entity_inplace(
                    ent, etype, zh, cn_style, backup_name, block, None,
                    local_w, max(local_w * 0.5, h),
                )
                if ok:
                    applied += 1
                    block_applied += 1
                else:
                    failed += 1
    except Exception as e:  # noqa: BLE001
        logs.append(f"块定义原位替换异常：{e}")

    return applied, failed, block_applied


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def _process_dxf_layer_preserve(input_path: str, output_path: str, config: Dict,
                                progress_cb=None):
    raw_cfg = config if isinstance(config, dict) else {}
    try:
        cfg_try = validate_config(config)
        mode = str(cfg_try.get("translate_mode", "auto") or "auto")
        direction = cfg_try.get("direction", "en2zh")
    except Exception:  # noqa: BLE001
        mode = str(raw_cfg.get("translate_mode", "auto") or "auto")
        direction = str(raw_cfg.get("direction", "en2zh") or "en2zh")
    if mode != "replace" or _ORIG_PROCESS is None:
        return _ORIG_PROCESS(input_path, output_path, config, progress_cb=progress_cb)

    cap = {"items": [], "special": []}
    token = _CAP.set(cap)
    tmp_dir = tempfile.mkdtemp(prefix="dw_layer_")
    tmp_out = os.path.join(tmp_dir, "tmp_replace.dxf")
    try:
        try:
            qa, logs = _ORIG_PROCESS(input_path, tmp_out, config, progress_cb=progress_cb)
        except Exception:
            # 原逻辑异常直接抛出，不影响既有错误处理
            raise
    finally:
        _CAP.reset(token)

    has_any = bool(cap["items"] or cap["special"])
    if not has_any:
        try:
            if os.path.isfile(tmp_out):
                shutil.copyfile(tmp_out, output_path)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return qa, logs

    try:
        fresh = _read_fresh_doc(input_path, logs)
        try:
            db.fix_paper_viewports(fresh)
        except Exception:  # noqa: BLE001
            pass
        applied, failed, block_applied = _apply_replacements(fresh, cap, direction, logs)
        if applied <= 0:
            # 一处都没写回：退回原逻辑输出，避免产出空白结果
            if os.path.isfile(tmp_out):
                shutil.copyfile(tmp_out, output_path)
            logs.append("原图层写回未命中实体，已回退为原 replace 逻辑输出")
            return qa, logs
        try:
            db.fix_broken_materials(fresh)
        except Exception:  # noqa: BLE001
            pass
        fresh.saveas(output_path)
        # 汇总统计：replace 模式不再依赖“找空位”，所有捕获条目均可原位写回
        qa.no_slot = 0
        try:
            qa.problems = [p for p in (qa.problems or []) if not str(p).startswith("无空位放置")]
        except Exception:  # noqa: BLE001
            pass
        qa.translated = applied
        qa.placed = applied
        try:
            qa.total = max(int(getattr(qa, "total", 0) or 0), applied)
        except Exception:  # noqa: BLE001
            pass
        try:
            qa.extra = dict(qa.extra or {})
            qa.extra["layer_preserve"] = applied
            qa.extra["layer_preserve_block"] = block_applied
        except Exception:  # noqa: BLE001
            pass
        # 清理原逻辑“自动找空位”产生的过时日志，避免与最终原图层写回结果混淆
        drop_tokens = (
            "正在排版落图", "已落图", "无空位", "问题条数:", "问题清单:",
            " - 无空位放置", "已翻译:", "跳过/空译文:",
        )
        clean_logs = []
        for ln in logs:
            s = str(ln)
            if any(tok in s for tok in drop_tokens):
                continue
            clean_logs.append(ln)
        logs = clean_logs
        logs.append(
            f"原图层写回：已原地替换 {applied} 处文字"
            f"（直接实体 {applied - block_applied} 处、块定义内 {block_applied} 处），"
            f"保留原图层、块属性与图框结构；原文已备份至隐藏图层 "
            f"{dxf_patch.ZH_BACKUP_LAYER if direction == 'zh2en' else dxf_patch.EN_BACKUP_LAYER}"
            + (f"；另有 {failed} 处未能写回" if failed else "")
        )
        return qa, logs
    except Exception as e:  # noqa: BLE001
        # 万一重建失败，退回原逻辑输出，保证任务仍能交付
        try:
            if os.path.isfile(tmp_out):
                shutil.copyfile(tmp_out, output_path)
            logs.append(f"原图层写回异常，已回退为原 replace 逻辑输出：{e}")
        except Exception:  # noqa: BLE001
            logs.append(f"原图层写回异常：{e}")
        return qa, logs
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _patch_ui_label():
    """把图纸翻译「译文位置」里的 replace 选项文案更新为原图层写回说明。"""
    global _LABEL_INSTALLED
    if _LABEL_INSTALLED:
        return
    try:
        import streamlit as st
        orig_selectbox = st.selectbox

        def selectbox_wrapper(*args, **kwargs):
            try:
                if kwargs.get("key") == "dw_mode_w2":
                    fmt = kwargs.get("format_func")
                    if callable(fmt):
                        def fmt_new(x):
                            if x == "replace":
                                return "原位写回原图层（保留图层/块属性/图框结构，版式最干净）"
                            return fmt(x)
                        kwargs["format_func"] = fmt_new
                    kwargs["help"] = (
                        "CAD 图纸空间大：自动模式在原文附近找空位放双语对照；"
                        "「原位写回原图层」直接在原文字实体上替换译文并保留原图层、块属性、"
                        "块内文字与图框结构，原文自动备份到隐藏图层，最接近 Belin Doc 的 CAD 翻译方式"
                    )
            except Exception:  # noqa: BLE001
                pass
            return orig_selectbox(*args, **kwargs)

        st.selectbox = selectbox_wrapper
        _LABEL_INSTALLED = True
    except Exception:  # noqa: BLE001
        pass


def install():
    global _ORIG_PROCESS, _INSTALLED
    _patch_ui_label()
    if _INSTALLED:
        return
    _INSTALLED = True
    _wrap_translate_unique()
    _wrap_add_inplace()
    _ORIG_PROCESS = dxf_patch.process_dxf
    dxf_patch.process_dxf = _process_dxf_layer_preserve
    try:
        db.process_dxf = _process_dxf_layer_preserve
    except Exception:  # noqa: BLE001
        pass
    try:
        import sys
        pkg = sys.modules.get("dwg_translator")
        if pkg is not None:
            pkg.process_dxf = _process_dxf_layer_preserve
    except Exception:  # noqa: BLE001
        pass
    try:
        import __main__ as _m
        if getattr(_m, "process_dxf", None) is not None:
            _m.process_dxf = _process_dxf_layer_preserve
    except Exception:  # noqa: BLE001
        pass
