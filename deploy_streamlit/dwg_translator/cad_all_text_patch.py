# -*- coding: utf-8 -*-
"""CAD 图纸全量翻译补丁。

CAD 标注（同名房间、多个风阀/风量标注、重复尺寸等）虽然原文相同，但位于不同位置，
必须每处都翻译/落图；API 侧仍由 _translate_unique 按唯一文本去重，只调用一次 API，
不增加费用。本补丁对 CAD（DXF/DWG）强制关闭按位置跳过重复条目的去重逻辑；
PDF 的重复去重选项保持不变。
"""

from __future__ import annotations

_INSTALLED = False
_LABEL_INSTALLED = False


def _patch_ui():
    global _LABEL_INSTALLED
    if _LABEL_INSTALLED:
        return
    try:
        import streamlit as st
        orig_checkbox = st.checkbox

        def checkbox_wrapper(*args, **kwargs):
            try:
                if kwargs.get("key") == "dw_dedupe_w":
                    new_label = "PDF 图纸：相同原文只翻译一次（CAD 每处标注都会完整翻译）"
                    if args:
                        args = (new_label,) + tuple(args[1:])
                    else:
                        kwargs["label"] = new_label
                    kwargs["help"] = (
                        "PDF 图纸可开启去重：相同原文只翻第一处，版面更整洁；"
                        "CAD 图纸（DXF/DWG）始终翻译每处标注（如同名房间、多个风阀/风量标注），"
                        "相同原文仍只调用一次 API，不会增加翻译费用"
                    )
            except Exception:  # noqa: BLE001
                pass
            return orig_checkbox(*args, **kwargs)

        st.checkbox = checkbox_wrapper
        _LABEL_INSTALLED = True
    except Exception:  # noqa: BLE001
        pass


def install():
    global _INSTALLED
    _patch_ui()
    if _INSTALLED:
        return
    _INSTALLED = True
    from . import dxf_patch
    from . import dxf_backend as db

    orig = dxf_patch.process_dxf

    def process_dxf(input_path, output_path, config, progress_cb=None):
        cfg = dict(config) if isinstance(config, dict) else {}
        cfg["dedupe_repeated_text"] = False
        return orig(input_path, output_path, cfg, progress_cb=progress_cb)

    dxf_patch.process_dxf = process_dxf
    try:
        db.process_dxf = process_dxf
    except Exception:  # noqa: BLE001
        pass
    try:
        import sys
        pkg = sys.modules.get("dwg_translator")
        if pkg is not None:
            pkg.process_dxf = process_dxf
    except Exception:  # noqa: BLE001
        pass
    try:
        import __main__ as _m
        if getattr(_m, "process_dxf", None) is not None:
            _m.process_dxf = process_dxf
    except Exception:  # noqa: BLE001
        pass
