# -*- coding: utf-8 -*-
"""工程图纸翻译包：PDF / DXF 统一入口，供命令行和 Streamlit 调用。"""

import glob
import os
import shutil
import subprocess
import tempfile

from .core import (
    DEFAULT_CONFIG, QAReport, TranslationMemory, validate_config,
    protect_numbers, restore_numbers, should_translate, resolve_font_path,
    auto_add_glossary, reset_usage, get_usage,
)
from .dxf_backend import process_dxf
from .pdf_backend import process_pdf
from .preview import (
    bar_chart, compare_bar_chart, render_dxf_png, render_dxf_compare,
    render_pdf_png, render_pdf_compare,
)

__all__ = [
    "DEFAULT_CONFIG", "QAReport", "TranslationMemory", "validate_config",
    "protect_numbers", "restore_numbers", "should_translate", "resolve_font_path",
    "auto_add_glossary",
    "process_dxf", "process_pdf", "process_file", "convert_dwg_to_dxf", "find_oda_converter",
    "render_dxf_png", "render_dxf_compare", "render_pdf_png",
    "render_pdf_compare", "bar_chart", "compare_bar_chart",
]


def process_file(input_path: str, output_path: str, config: dict, progress_cb=None):
    """按扩展名自动选后端。返回 (QAReport, 日志列表)。附带本次 API token 用量与费用估算。"""
    ext = os.path.splitext(input_path)[1].lower()
    reset_usage()
    if ext == ".dxf":
        qa, logs = process_dxf(input_path, output_path, config, progress_cb=progress_cb)
    elif ext == ".pdf":
        qa, logs = process_pdf(input_path, output_path, config, progress_cb=progress_cb)
    else:
        raise ValueError(f"不支持的格式：{ext}（仅 .pdf / .dxf / .dwg）")

    usage = get_usage()
    cfg = validate_config(config if isinstance(config, dict) else {})
    cost = (usage["prompt_tokens"] / 1e6 * cfg["price_input_per_m"]
            + usage["completion_tokens"] / 1e6 * cfg["price_output_per_m"])
    usage["cost_rmb"] = round(cost, 4)
    qa.extra["usage"] = usage
    logs.append(
        f"本次 API 调用 {usage['api_calls']} 次；消耗 tokens：输入 {usage['prompt_tokens']:,} / "
        f"输出 {usage['completion_tokens']:,} / 合计 {usage['total_tokens']:,}；"
        f"估算费用约 ¥{cost:.4f}（按输入 ¥{cfg['price_input_per_m']}/百万、"
        f"输出 ¥{cfg['price_output_per_m']}/百万 tokens 计）"
    )
    return qa, logs


def find_oda_converter() -> str:
    """查找本机安装的免费 ODA File Converter（用于 DWG → DXF 转换）。"""
    cands = [os.environ.get("ODA_CONVERTER", "")]
    for root in (r"C:\Program Files\ODA", r"C:\Program Files (x86)\ODA"):
        cands += glob.glob(os.path.join(root, "*", "ODAFileConverter.exe"))
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return ""


def convert_dwg_to_dxf(dwg_path: str, out_dir: str = "") -> str:
    """DWG 是闭源二进制格式，借 ODA File Converter 无损转成 DXF 再翻译。"""
    exe = find_oda_converter()
    if not exe:
        raise RuntimeError(
            "DWG 需要先转成 DXF 才能翻译：请安装免费的 ODA File Converter"
            "（官网 opendesign.com 下载），或直接在 CAD 里另存为 DXF 再上传。"
        )
    in_dir = tempfile.mkdtemp(prefix="dwg_in_")
    out_dir = out_dir or tempfile.mkdtemp(prefix="dwg_out_")
    shutil.copy(dwg_path, os.path.join(in_dir, os.path.basename(dwg_path)))
    subprocess.run(
        [exe, in_dir, out_dir, "ACAD2018", "DXF", "0", "1", "*.DWG"],
        timeout=180, check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    dxfs = glob.glob(os.path.join(out_dir, "*.dxf")) + glob.glob(os.path.join(out_dir, "*.DXF"))
    if not dxfs:
        raise RuntimeError("ODA File Converter 没有产出 DXF，可能是 DWG 版本过高或损坏")
    return dxfs[0]
