# -*- coding: utf-8 -*-
"""工程图纸翻译包：PDF / DXF 统一入口，供命令行和 Streamlit 调用。"""

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
import urllib.request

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
    "process_dxf", "process_pdf", "process_file", "convert_dwg_to_dxf",
    "find_oda_converter", "find_libredwg_cli", "find_accoreconsole",
    "ensure_libredwg_download", "dwg_converter_status",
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


# ----------------------------------------------------------------------
# DWG → DXF：多引擎探测（ODA File Converter / LibreDWG dwg2dxf / AutoCAD accoreconsole）
# ----------------------------------------------------------------------
def find_oda_converter() -> str:
    """查找本机安装的免费 ODA File Converter（Windows / Linux / macOS 均查找）。"""
    cands = [os.environ.get("ODA_CONVERTER", "")]
    if os.name == "nt":
        for root in (r"C:\Program Files\ODA", r"C:\Program Files (x86)\ODA"):
            cands += glob.glob(os.path.join(root, "*", "ODAFileConverter*.exe"))
        for base in (os.environ.get("LOCALAPPDATA", ""),):
            if base:
                cands += glob.glob(os.path.join(base, "Programs", "ODA", "*", "ODAFileConverter*.exe"))
        cands += [shutil.which("ODAFileConverter.exe") or ""]
    else:
        cands += [
            "/usr/bin/ODAFileConverter", "/usr/local/bin/ODAFileConverter",
            "/opt/ODAFileConverter/ODAFileConverter",
            "/Applications/ODAFileConverter.app/Contents/MacOS/ODAFileConverter",
        ]
        cands += glob.glob("/opt/ODA*/ODAFileConverter*")
        cands += glob.glob("/usr/local/ODA*/ODAFileConverter*")
        cands += glob.glob(os.path.expanduser("~/ODA*/ODAFileConverter*"))
        cands += [shutil.which("ODAFileConverter") or ""]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return ""


# 便携版 LibreDWG（Windows）：首次遇到 DWG 时自动下载到用户目录，之后离线可用
LIBREDWG_CACHE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "dwg_translator", "libredwg")
LIBREDWG_WIN_ZIP_URL = (
    "https://github.com/LibreDWG/libredwg/releases/download/0.15.9622/libredwg-0.15.9622-win64.zip")


def find_libredwg_cli() -> str:
    """查找 GNU LibreDWG 的 dwg2dxf 命令行工具（apt/brew 安装、便携缓存或自带二进制）。"""
    cands = [os.environ.get("DWG2DXF", "")]
    for name in ("dwg2dxf", "dwg2dxf.exe"):
        p = shutil.which(name)
        if p:
            cands.append(p)
    # 之前自动下载的便携版
    cands += glob.glob(os.path.join(LIBREDWG_CACHE_DIR, "**", "dwg2dxf.exe"), recursive=True)
    cands += glob.glob(os.path.join(LIBREDWG_CACHE_DIR, "**", "dwg2dxf"), recursive=True)
    if os.name == "nt":
        for root in (r"C:\Program Files\LibreDWG", r"C:\LibreDWG", r"C:\Program Files (x86)\LibreDWG"):
            cands += glob.glob(os.path.join(root, "**", "dwg2dxf.exe"), recursive=True)
    # 应用自带便携二进制（仓库 bin/ 目录，如有）
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    for name in ("dwg2dxf", "dwg2dxf.exe"):
        cands += glob.glob(os.path.join(root, "bin", "**", name), recursive=True)
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return ""


def ensure_libredwg_download(progress=None) -> str:
    """Windows 电脑上没有 ODA/AutoCAD 时：自动下载 GNU LibreDWG 官方预编译版作为兜底转换器。
    首次约 32MB，下完解压到用户目录缓存，后续直接复用。失败返回空串（不影响主流程，只影响 DWG）。"""
    found = find_libredwg_cli()
    if found:
        return found
    if os.name != "nt":
        return ""
    try:
        os.makedirs(LIBREDWG_CACHE_DIR, exist_ok=True)
        zip_path = os.path.join(LIBREDWG_CACHE_DIR, "libredwg-win64.zip")
        if progress:
            progress("正在下载 DWG 转换组件（LibreDWG，约 32MB，仅首次）…")
        req = urllib.request.Request(LIBREDWG_WIN_ZIP_URL, headers={"User-Agent": "dwg-translator"})
        with urllib.request.urlopen(req, timeout=180) as resp, open(zip_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        if progress:
            progress("DWG 转换组件下载完成，正在解压…")
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(LIBREDWG_CACHE_DIR)
        try:
            os.remove(zip_path)
        except OSError:
            pass
    except Exception:  # noqa: BLE001
        return ""
    return find_libredwg_cli()


def find_accoreconsole() -> str:
    """Windows 上如果装了 AutoCAD，可用其无界面核心 accoreconsole.exe 转 DXF。"""
    if os.name != "nt":
        return ""
    cands = [os.environ.get("ACCORE_CONSOLE", "")]
    for root in (r"C:\Program Files\Autodesk", r"C:\Program Files (x86)\Autodesk"):
        cands += glob.glob(os.path.join(root, "AutoCAD *", "accoreconsole.exe"))
        cands += glob.glob(os.path.join(root, "AutoCAD *", "*", "accoreconsole.exe"))
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return ""


def _oda_convert(exe: str, dwg_path: str) -> str:
    in_dir = tempfile.mkdtemp(prefix="dwg_in_")
    out_dir = tempfile.mkdtemp(prefix="dwg_out_")
    shutil.copy(dwg_path, os.path.join(in_dir, "input.dwg"))
    env = dict(os.environ)
    if sys.platform.startswith("linux") and not env.get("DISPLAY"):
        # 无桌面环境的云端，Qt 走离屏渲染
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
    subprocess.run(
        [exe, in_dir, out_dir, "ACAD2018", "DXF", "0", "1", "*.DWG"],
        timeout=240, check=False, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    dxfs = sorted(glob.glob(os.path.join(out_dir, "*.dxf")) + glob.glob(os.path.join(out_dir, "*.DXF")))
    return dxfs[0] if dxfs else ""


def _libredwg_convert(exe: str, dwg_path: str) -> str:
    out_dir = tempfile.mkdtemp(prefix="dwg_out_")
    out_dxf = os.path.join(out_dir, "input.dxf")
    subprocess.run(
        [exe, "--overwrite", "-o", out_dxf, dwg_path],
        timeout=240, check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if os.path.isfile(out_dxf) and os.path.getsize(out_dxf) > 0:
        return out_dxf
    return ""


def _accore_convert(exe: str, dwg_path: str) -> str:
    out_dir = tempfile.mkdtemp(prefix="dwg_out_")
    out_dxf = os.path.join(out_dir, "input.dxf")
    scr = os.path.join(out_dir, "conv.scr")
    with open(scr, "w", encoding="ascii", errors="ignore") as f:
        f.write("FILEDIA\n0\nDXFOUT\n" + out_dxf.replace("\\", "\\\\") + "\n16\nQUIT\n")
    subprocess.run(
        [exe, "/i", dwg_path, "/s", scr],
        timeout=240, check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if os.path.isfile(out_dxf) and os.path.getsize(out_dxf) > 0:
        return out_dxf
    return ""


def dwg_converter_status() -> tuple:
    """返回 (引擎名, 可执行文件路径)；一个都没找到时返回 ("", "")。"""
    exe = find_oda_converter()
    if exe:
        return ("ODA File Converter", exe)
    exe = find_libredwg_cli()
    if exe:
        return ("GNU LibreDWG dwg2dxf", exe)
    exe = find_accoreconsole()
    if exe:
        return ("AutoCAD accoreconsole", exe)
    return ("", "")


def convert_dwg_to_dxf(dwg_path: str, out_dir: str = "") -> str:
    """DWG 是闭源二进制格式，借本机免费转换器无损转成 DXF 再翻译。

    依次尝试：ODA File Converter → GNU LibreDWG(dwg2dxf) → AutoCAD accoreconsole。
    全都没有时给出按系统区分的安装指引。
    """
    errors = []

    exe = find_oda_converter()
    if exe:
        try:
            dxf = _oda_convert(exe, dwg_path)
            if dxf:
                if out_dir:
                    dst = os.path.join(out_dir, os.path.basename(dxf))
                    shutil.copy(dxf, dst)
                    return dst
                return dxf
            errors.append("ODA File Converter 没有产出 DXF（DWG 版本过高或损坏）")
        except Exception as e:  # noqa: BLE001
            errors.append(f"ODA File Converter 失败：{e}")

    exe = find_libredwg_cli()
    if not exe and os.name == "nt":
        # 这台电脑什么都没装：首次自动联网下载官方便携版 LibreDWG（约 32MB）
        exe = ensure_libredwg_download()
    if exe:
        try:
            dxf = _libredwg_convert(exe, dwg_path)
            if dxf:
                if out_dir:
                    dst = os.path.join(out_dir, os.path.basename(dxf))
                    shutil.copy(dxf, dst)
                    return dst
                return dxf
            errors.append("LibreDWG dwg2dxf 没有产出 DXF")
        except Exception as e:  # noqa: BLE001
            errors.append(f"LibreDWG dwg2dxf 失败：{e}")

    exe = find_accoreconsole()
    if exe:
        try:
            dxf = _accore_convert(exe, dwg_path)
            if dxf:
                if out_dir:
                    dst = os.path.join(out_dir, os.path.basename(dxf))
                    shutil.copy(dxf, dst)
                    return dst
                return dxf
            errors.append("AutoCAD accoreconsole 没有产出 DXF")
        except Exception as e:  # noqa: BLE001
            errors.append(f"AutoCAD accoreconsole 失败：{e}")

    detail = ("；".join(errors) + "。") if errors else ""
    if os.name == "nt":
        guide = ("这台电脑没找到可用的 DWG 转换器，且自动下载 LibreDWG 也失败了（可能是网络原因）。"
                 "请检查网络后重试，或安装免费的 ODA File Converter"
                 "（opendesign.com → Downloads → ODA File Converter），"
                 "或在 AutoCAD 里把图纸另存为 DXF 再上传。")
    else:
        guide = ("当前是网页云端/无桌面 Linux，服务器上没有 DWG 转换器，无法直接读 DWG："
                 "请在电脑上用 AutoCAD 另存为 DXF（或导出 PDF）后上传；"
                 "本机部署 Linux 可 `sudo apt install libredwg-tools`（或编译 LibreDWG）提供 dwg2dxf 自动识别。")
    raise RuntimeError(f"DWG 无法转换：{detail}{guide}")