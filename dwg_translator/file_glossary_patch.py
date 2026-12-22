# -*- coding: utf-8 -*-
"""文件翻译术语同步补丁（不改 app.py，运行时挂载）：

1. 文件翻译的「术语表」与图纸翻译共用同一份手动术语表；
2. 文件翻译侧边栏新增与图纸翻译一致的「📖 术语词典（搜索 / 翻页）+ 上传本地术语」；
3. 文件翻译实际翻译时自动合并 手动术语 + 自动词库 + 共享词库（优先级与图纸翻译一致）。
"""

from __future__ import annotations

import sys

import streamlit as st

from . import glossary_patch as gp

_PATCHED = False
_BASE_EXPANDER = None
_ORIG_TEXT_AREA = None
_TEXT_AREA_PATCHED = False
_FILE_TRANSLATE_PATCHED = False


def _app_globals_from_stack():
    """找到当前会话 app.py 的全局字典（并发 session 下不依赖全局 sys.modules['__main__']）。"""
    try:
        f = sys._getframe(1)
        for _ in range(40):
            if f is None:
                break
            g = f.f_globals
            if isinstance(g, dict):
                fp = str(g.get("__file__") or "").replace("\\", "/")
                if fp.endswith("/app.py") and ("SHARED_GLOSS_PATH" in g or "shared_gloss" in g):
                    return g
            f = f.f_back
    except Exception:
        pass
    try:
        m = sys.modules.get("__main__")
        if m is not None:
            g = getattr(m, "__dict__", None)
            if isinstance(g, dict):
                return g
    except Exception:
        pass
    return None


def _manual_text_now() -> str:
    val = st.session_state.get("dw_gl_w")
    if isinstance(val, str):
        return val
    g = _app_globals_from_stack() or {}
    for attr in ("glossary_text", "file_glossary_text"):
        v = g.get(attr)
        if isinstance(v, str) and v.strip():
            return v
    for key in ("dw_state_v2", "file_state_v2"):
        stt = st.session_state.get(key)
        if isinstance(stt, dict) and isinstance(stt.get("glossary_text"), str):
            return stt["glossary_text"]
    return ""


def _render_file_glossary_expander():
    """文件翻译侧边栏：与图纸翻译同款的「术语词典（搜索 / 翻页）+ 上传」。"""
    g = _app_globals_from_stack() or {}
    shared = g.get("shared_gloss")
    if not isinstance(shared, dict):
        shared = gp._load_json_dict(gp._SHARED_PATH)
    auto = g.get("auto_gloss")
    if not isinstance(auto, dict):
        auto = {}

    manual = {}
    for line in _manual_text_now().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip():
                manual[k.strip()] = v.strip()
    all_gl = dict(shared or {})
    all_gl.update(auto or {})
    all_gl.update(manual)
    title = f"📖 术语词典：共 {len(all_gl)} 条（搜索 / 翻页）"
    orig_exp = gp._ORIG_EXPANDER or st.expander
    with orig_exp(title, expanded=False):
        st.caption("与图纸翻译共用同一术语库：这里上传或编辑术语表，图纸翻译同步生效。")
        try:
            gp._render_glossary_uploader()
        except Exception:
            pass
        _q = st.text_input("搜索术语", key="gloss_search", placeholder="如 JOINT / 施工缝")
        _items = sorted(all_gl.items())
        if _q.strip():
            _qq = _q.strip().lower()
            _items = [(k, v) for k, v in _items if _qq in k.lower() or _qq in v.lower()]
        _per = 10
        _total_p = max(1, (len(_items) + _per - 1) // _per)
        _page = int(st.session_state.get("gloss_page", 0))
        _page = max(0, min(_page, _total_p - 1))
        _b1, _b2, _b3 = st.columns([1, 2, 1])
        if _b1.button("◀ 上一页", key="gloss_prev", disabled=_page <= 0):
            st.session_state["gloss_page"] = _page - 1
        _b2.markdown(
            f"<div style='text-align:center;padding-top:0.4rem'>第 {_page + 1} / {_total_p} 页"
            f"（{len(_items)} 条）</div>", unsafe_allow_html=True)
        if _b3.button("下一页 ▶", key="gloss_next", disabled=_page >= _total_p - 1):
            st.session_state["gloss_page"] = _page + 1
        _chunk = _items[_page * _per:(_page + 1) * _per]
        if _chunk:
            st.markdown("\n".join(f"- **{k}** → {v}" for k, v in _chunk))
        else:
            st.write("没有匹配的术语")


class _FileConfigExpanderProxy:
    """拦截「📄 文件翻译配置」expander，在其下方追加术语词典/上传区。"""

    def __init__(self, dg):
        self._dg = dg

    def __enter__(self):
        return self._dg.__enter__()

    def __exit__(self, exc_type, exc, tb):
        ret = self._dg.__exit__(exc_type, exc, tb)
        if exc_type is None:
            try:
                _render_file_glossary_expander()
            except Exception:
                pass
        return ret

    def __getattr__(self, name):
        return getattr(self._dg, name)


def _merged_file_glossary(cfg_glossary):
    """文件翻译实际使用的术语表：手动术语优先，其余与图纸翻译同源（自动词库 + 共享词库）。"""
    manual = {}
    if isinstance(cfg_glossary, dict):
        for k, v in cfg_glossary.items():
            pair = gp._clean_pair(k, v)
            if pair:
                manual[pair[0]] = pair[1]
    g = _app_globals_from_stack()
    if isinstance(g, dict):
        for attr in ("glossary_text", "file_glossary_text"):
            txt = g.get(attr)
            if isinstance(txt, str):
                for k, v in gp._existing_pairs_from_text(txt):
                    manual.setdefault(k, v)
    layers = [manual]
    if isinstance(g, dict):
        for attr in ("glossary", "auto_gloss", "shared_gloss"):
            d = g.get(attr)
            if isinstance(d, dict):
                layers.append(d)
    layers.append(gp._load_json_dict(gp._SHARED_PATH))
    return gp._merge_shared_dicts(*layers)


def _patch_text_area():
    """把图纸「术语表（dw_gl_w）」与文件「术语表（file_gl_w）」统一成同一个控件/状态。"""
    global _ORIG_TEXT_AREA, _TEXT_AREA_PATCHED
    if _TEXT_AREA_PATCHED:
        return
    _ORIG_TEXT_AREA = st.text_area
    _TEXT_AREA_PATCHED = True

    def _patched_text_area(label, *args, **kwargs):
        key = kwargs.get("key")
        if key in ("dw_gl_w", "file_gl_w"):
            dw_state = st.session_state.get("dw_state_v2")
            file_state = st.session_state.get("file_state_v2")
            if not isinstance(dw_state, dict):
                dw_state = {}
            if not isinstance(file_state, dict):
                file_state = {}
            # 首次切到文件翻译时，把旧的文件专用术语并入统一术语表，避免丢失
            if key == "file_gl_w":
                try:
                    old_file_text = kwargs.get("value", "")
                    if isinstance(old_file_text, str) and old_file_text.strip():
                        base = str(dw_state.get("glossary_text", "") or "")
                        merged_txt, added, _dup = gp.merge_glossary_pairs(
                            base, gp._existing_pairs_from_text(old_file_text))
                        if added:
                            dw_state["glossary_text"] = merged_txt
                            file_state["glossary_text"] = merged_txt
                except Exception:
                    pass
            # 统一取图纸侧缓存的术语表文本
            cur = ""
            for src in (st.session_state.get("dw_gl_w"), dw_state.get("glossary_text"),
                        kwargs.get("value"), file_state.get("glossary_text")):
                if isinstance(src, str) and src.strip():
                    cur = src
                    break
            if not isinstance(cur, str):
                cur = ""
            kw = dict(kwargs)
            kw["key"] = "dw_gl_w"
            kw["value"] = cur
            kw.pop("placeholder", None)
            kw.setdefault("height", 130)
            unified_label = "术语表（可选，图纸与文件翻译共用；每行：原文=译文，中译英可填中文=英文）"
            val = _ORIG_TEXT_AREA(unified_label, *args, **kw)
            try:
                dw_state["glossary_text"] = val
                file_state["glossary_text"] = val
                g = _app_globals_from_stack()
                if isinstance(g, dict):
                    try:
                        g["glossary_text"] = val
                        g["file_glossary_text"] = val
                    except Exception:
                        pass
            except Exception:
                pass
            return val
        return _ORIG_TEXT_AREA(label, *args, **kwargs)

    st.text_area = _patched_text_area


def _patch_file_translate():
    """包装 translate_document_file：把与图纸相同的共享/自动/手动术语表合并进文件翻译配置。"""
    global _FILE_TRANSLATE_PATCHED
    if _FILE_TRANSLATE_PATCHED:
        return
    try:
        from . import file_translate as ft
    except Exception:
        return
    orig = getattr(ft, "translate_document_file", None)
    if orig is None:
        return

    def _wrapper(input_path, output_path, config, target_lang="en", progress_cb=None):
        cfg = dict(config or {})
        try:
            cfg["glossary"] = _merged_file_glossary(cfg.get("glossary"))
        except Exception:
            pass
        return orig(input_path, output_path, cfg, target_lang, progress_cb=progress_cb)

    try:
        _wrapper.__name__ = getattr(orig, "__name__", "translate_document_file")
        _wrapper.__doc__ = getattr(orig, "__doc__", None)
    except Exception:
        pass
    ft.translate_document_file = _wrapper
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "translate_document_file"):
        try:
            main.translate_document_file = _wrapper
        except Exception:
            pass
    _FILE_TRANSLATE_PATCHED = True


def install() -> None:
    """挂载文本域统一 / 文件翻译术语合并 / 文件侧术语词典（幂等，每次 rerun 开头调用）。"""
    global _PATCHED, _BASE_EXPANDER
    try:
        _patch_text_area()
        _patch_file_translate()
    except Exception:
        pass
    if _PATCHED:
        return
    _PATCHED = True
    _BASE_EXPANDER = st.expander

    def _patched_expander(label, expanded=False, *args, **kwargs):
        dg = _BASE_EXPANDER(label, expanded=expanded, *args, **kwargs)
        try:
            if isinstance(label, str) and label.startswith("📄 文件翻译配置"):
                return _FileConfigExpanderProxy(dg)
        except Exception:
            pass
        return dg

    st.expander = _patched_expander
