# -*- coding: utf-8 -*-
"""PDF 后端中译英兼容补丁：不替换原 pdf_backend.py，仅运行时包装少量函数。

作用：
- 让 PDF 后端按配置的 direction 过滤待翻译文本（中译英只翻含汉字的条目）；
- 中译英时英文字体优先用 Arial / DejaVuSans，英文按单词折行而不是逐字符断词；
- 用线程局部变量保存方向，多用户并发互不干扰。
"""

from __future__ import annotations

import os
import threading

from . import pdf_backend as pb
from .core import estimate_width, resolve_latin_font_path, should_translate

_TLS = threading.local()


def _dir() -> str:
    return getattr(_TLS, "direction", "en2zh")


def _should(text: str, direction: str = None) -> bool:
    return should_translate(text, direction or _dir())


def _wrap(text: str, max_w: float, fs: float):
    if _dir() != "zh2en":
        return _ORIG_WRAP(text, max_w, fs)
    lines = []
    for para in (text or "").split("\n"):
        cur = ""
        for word in para.split():
            cand = (cur + " " + word).strip()
            if not cur or estimate_width(cand, fs) <= max_w:
                cur = cand
            else:
                lines.append(cur)
                cur = word
            while estimate_width(cur, fs) > max_w and len(cur) > 1:
                cut = len(cur)
                while cut > 1 and estimate_width(cur[:cut], fs) > max_w:
                    cut -= 1
                lines.append(cur[:cut])
                cur = cur[cut:]
        if cur or not lines:
            lines.append(cur)
    return lines


def _write_text(page, page_h, x, baseline, text, fs, font_ok, font_path, cfg):
    latin = _dir() == "zh2en"
    path = resolve_latin_font_path("") if latin else font_path
    ok = bool(path) and os.path.isfile(path)
    kw = dict(fontsize=fs, color=tuple(cfg["text_color"]))
    if ok:
        page.insert_text(pb.fitz.Point(x, page_h - baseline), text,
                         fontname="cnfont", fontfile=path, **kw)
    else:
        page.insert_text(pb.fitz.Point(x, page_h - baseline), text,
                         fontname="helv" if latin else "china-s", **kw)


_ORIG_PROCESS = pb.process_pdf
_ORIG_WRAP = pb._wrap_cjk
_APPLIED = False


def apply() -> None:
    global _APPLIED
    # 界面主题补丁：每次 rerun 都要重新挂载（侧边栏品牌头/样式/背景居中 JS）
    try:
        from . import ui_theme
        ui_theme.render()
    except Exception:
        pass
    # 费用估算单价设置：每次 rerun 同步侧边栏输入值到 DEFAULT_CONFIG，供下方 validate_config 读取
    try:
        from . import cost_patch
        cost_patch.render()
    except Exception:
        pass
    # 本地术语上传补丁：在「📖 术语词典」折叠区顶部加入上传入口
    try:
        from . import glossary_patch
        glossary_patch.install()
    except Exception:
        pass
    # 文件翻译术语同步补丁：共用术语表 + 文件侧词典/上传入口 + 翻译合并共享/自动词库
    try:
        from . import file_glossary_patch
        file_glossary_patch.install()
    except Exception:
        pass
    # 多人并发隔离补丁：会话级临时目录/用量隔离/缓存原子写/共享词库合并写/单价隔离
    try:
        from . import concurrency_patch
        concurrency_patch.install()
    except Exception:
        pass
    if _APPLIED:
        return
    _APPLIED = True
    pb.should_translate = _should
    pb._wrap_cjk = _wrap
    pb._write_text = _write_text
    from . import pdf_layout_fix
    pdf_layout_fix.apply()
    from . import dxf_patch
    dxf_patch.apply()
    # 原图层写回补丁：replace 模式按原实体原位写回，保留图层/块属性/块内文字/图框结构
    try:
        from . import layer_preserve_patch
        layer_preserve_patch.install()
    except Exception:
        pass
    # CAD 全量翻译补丁：每处标注都翻译，相同原文仍只调用一次 API（PDF 去重选项不变）
    try:
        from . import cad_all_text_patch
        cad_all_text_patch.install()
    except Exception:
        pass

    def process_pdf(input_path, output_path, config, progress_cb=None):
        _TLS.direction = (config or {}).get("direction", "en2zh")
        try:
            return _ORIG_PROCESS(input_path, output_path, config, progress_cb=progress_cb)
        finally:
            _TLS.direction = "en2zh"

    pb.process_pdf = process_pdf
    try:
        import sys
        pkg = sys.modules.get("dwg_translator")
        if pkg is not None:
            pkg.process_pdf = process_pdf
    except Exception:
        pass
