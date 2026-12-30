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
    auto_add_glossary, auto_add_glossary_with_report, reset_usage, get_usage,
)
from .dxf_backend import process_dxf, repair_libredwg_dxf
from .pdf_backend import process_pdf
from .preview import (
    bar_chart, compare_bar_chart, render_dxf_png, render_dxf_compare,
    render_pdf_png, render_pdf_compare, export_dxf_to_pdf,
)

__all__ = [
    "DEFAULT_CONFIG", "QAReport", "TranslationMemory", "validate_config",
    "protect_numbers", "restore_numbers", "should_translate", "resolve_font_path",
    "auto_add_glossary", "auto_add_glossary_with_report",
    "process_dxf", "process_pdf", "process_file", "convert_dwg_to_dxf", "repair_libredwg_dxf",
    "convert_dxf_to_dwg", "find_dxf2dwg_cli",
    "find_oda_converter", "find_libredwg_cli", "find_accoreconsole",
    "ensure_libredwg_download", "dwg_converter_status",
    "render_dxf_png", "render_dxf_compare", "render_pdf_png",
    "render_pdf_compare", "export_dxf_to_pdf", "bar_chart", "compare_bar_chart",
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


def _copy_verified(src: str, dst: str) -> str:
    """拷贝并校验大小一致；大 DXF（>100MB）拷贝曾被截断成前缀文件，
    后续 ezdxf 报 missing ENDSEC。大小对不上重试一次，仍对不上报错。"""
    for _ in range(2):
        shutil.copy(src, dst)
        if os.path.getsize(dst) == os.path.getsize(src):
            return dst
    raise IOError(f"DXF 拷贝不完整：{src} -> {dst}")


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


# 便携版 LibreDWG：
# - Windows：首次遇到 DWG 时自动下载官方 64 位便携版到用户目录，之后离线可用；
# - Linux / 云端（Streamlit）：优先解压仓库自带的 bin/dwg2dxf.xz（GitHub Actions 在
#   Ubuntu 22.04 上编译的 Linux 版，不需要用户机器联网下载），缓存到临时目录。
if os.name == "nt":
    LIBREDWG_CACHE_DIR = os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "dwg_translator", "libredwg")
else:
    LIBREDWG_CACHE_DIR = os.path.join(tempfile.gettempdir(), "dwg_translator", "libredwg")
LIBREDWG_WIN_ZIP_URL = (
    "https://github.com/LibreDWG/libredwg/releases/download/0.15.9622/libredwg-0.15.9622-win64.zip")
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _extract_bundled_tool(tool: str, progress=None) -> str:
    """解压仓库自带的 bin/<tool>.xz（Linux 版）到缓存目录并赋可执行权限。失败返回空串。"""
    if os.name == "nt":
        return ""
    xz_path = os.path.join(_REPO_ROOT, "bin", f"{tool}.xz")
    if not os.path.isfile(xz_path):
        return ""
    try:
        os.makedirs(LIBREDWG_CACHE_DIR, exist_ok=True)
        dst = os.path.join(LIBREDWG_CACHE_DIR, tool)
        ver = dst + ".ver"
        want = str(os.path.getsize(xz_path))
        cur = ""
        try:
            with open(ver, encoding="utf-8") as f:
                cur = f.read().strip()
        except OSError:
            cur = ""
        # 仓库里更新过转换器（xz 大小变了）就重新解压，避免一直用旧缓存
        if not (os.path.isfile(dst) and os.path.getsize(dst) > 0 and cur == want):
            if progress:
                progress("正在解压内置的 DWG 转换组件（仅首次，约 2 秒）…", 0.5)
            import lzma
            tmp = dst + ".tmp"
            with lzma.open(xz_path, "rb") as fi, open(tmp, "wb") as fo:
                shutil.copyfileobj(fi, fo, length=1024 * 1024)
            os.replace(tmp, dst)
            os.chmod(dst, 0o755)
            try:
                with open(ver, "w", encoding="utf-8") as f:
                    f.write(want)
            except OSError:
                pass
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            return dst
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _extract_bundled_libredwg(progress=None) -> str:
    return _extract_bundled_tool("dwg2dxf", progress=progress)


def find_libredwg_cli() -> str:
    """查找 GNU LibreDWG 的 dwg2dxf 命令行工具（apt/brew 安装、便携缓存或自带二进制）。"""
    cands = [os.environ.get("DWG2DXF", "")]
    for name in ("dwg2dxf", "dwg2dxf.exe"):
        p = shutil.which(name)
        if p:
            cands.append(p)
    # 之前自动下载/解压的便携版
    cands += glob.glob(os.path.join(LIBREDWG_CACHE_DIR, "**", "dwg2dxf.exe"), recursive=True)
    cands += glob.glob(os.path.join(LIBREDWG_CACHE_DIR, "**", "dwg2dxf"), recursive=True)
    if os.name == "nt":
        for root in (r"C:\Program Files\LibreDWG", r"C:\LibreDWG", r"C:\Program Files (x86)\LibreDWG"):
            cands += glob.glob(os.path.join(root, "**", "dwg2dxf.exe"), recursive=True)
    # 应用自带便携二进制（仓库 bin/ 目录，如有）
    for name in ("dwg2dxf", "dwg2dxf.exe"):
        cands += glob.glob(os.path.join(_REPO_ROOT, "bin", "**", name), recursive=True)
    for p in cands:
        if p and os.path.isfile(p):
            return p
    # 最后尝试：仓库自带 bin/dwg2dxf.xz（云端 Linux 走这里，首次解压约 2 秒）
    return _extract_bundled_libredwg()


def ensure_libredwg_download(progress=None) -> str:
    """没有现成转换器时自动获取 LibreDWG（progress 回调签名为 progress(消息, 0~1 进度)）：
    - Linux / 云端：解压仓库自带的 bin/dwg2dxf.xz（不联网、约 2 秒）；
    - Windows：联网下载官方 64 位便携版（约 32MB，仅首次），期间实时回报下载进度。
    失败返回空串（不影响主流程，只影响 DWG）。"""
    found = find_libredwg_cli()
    if found:
        return found
    if os.name != "nt":
        return _extract_bundled_libredwg(progress=progress)

    def _report(msg, frac):
        if progress:
            try:
                progress(msg, frac)
            except TypeError:
                progress(msg)

    try:
        os.makedirs(LIBREDWG_CACHE_DIR, exist_ok=True)
        zip_path = os.path.join(LIBREDWG_CACHE_DIR, "libredwg-win64.zip")
        _report("正在下载 DWG 转换组件（LibreDWG，约 32MB，仅首次）… 0%", 0.0)
        req = urllib.request.Request(LIBREDWG_WIN_ZIP_URL, headers={"User-Agent": "dwg-translator"})
        with urllib.request.urlopen(req, timeout=180) as resp, open(zip_path, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if total:
                    frac = min(1.0, done / total)
                    _report(f"正在下载 DWG 转换组件… {done / 1048576:.1f} MB / "
                            f"{total / 1048576:.1f} MB（{frac:.0%}）",
                            0.05 + 0.85 * frac)
                else:
                    _report(f"正在下载 DWG 转换组件… {done / 1048576:.1f} MB", 0.45)
        _report("DWG 转换组件下载完成，正在解压…", 0.92)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(LIBREDWG_CACHE_DIR)
        try:
            os.remove(zip_path)
        except OSError:
            pass
    except Exception:  # noqa: BLE001
        return ""
    _report("DWG 转换组件准备完成", 1.0)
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
        # 旧版 LibreDWG 会把超长字符串硬拆成多行，先把续行拼回去，避免后续读取失败
        try:
            repair_libredwg_dxf(out_dxf)
        except Exception:  # noqa: BLE001
            pass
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


def convert_dwg_to_dxf(dwg_path: str, out_dir: str = "", progress=None) -> str:
    """DWG 是闭源二进制格式，借本机免费转换器无损转成 DXF 再翻译。

    依次尝试：ODA File Converter → GNU LibreDWG(dwg2dxf) → AutoCAD accoreconsole。
    progress(消息, 0~1) 用于回报转换组件的下载/解压进度。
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
                    _copy_verified(dxf, dst)
                    return dst
                return dxf
            errors.append("ODA File Converter 没有产出 DXF（DWG 版本过高或损坏）")
        except Exception as e:  # noqa: BLE001
            errors.append(f"ODA File Converter 失败：{e}")

    exe = find_libredwg_cli()
    if not exe:
        # 首次：Windows 联网下载官方便携版（约 32MB，带进度）；Linux/云端解压仓库自带 bin/dwg2dxf.xz
        exe = ensure_libredwg_download(progress=progress)
    if exe:
        if progress:
            try:
                progress("正在把 DWG 转成 DXF（大图约需 1~2 分钟）…", 1.0)
            except TypeError:
                progress("正在把 DWG 转成 DXF（大图约需 1~2 分钟）…")
        try:
            dxf = _libredwg_convert(exe, dwg_path)
            if dxf:
                if out_dir:
                    dst = os.path.join(out_dir, os.path.basename(dxf))
                    _copy_verified(dxf, dst)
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
                    _copy_verified(dxf, dst)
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
        guide = ("当前服务器上没有可用的 DWG 转换器（云端缺 bin/dwg2dxf.xz 或解压失败）："
                 "请在 GitHub 仓库的 Actions 里重新运行 build-linux-dwg2dxf 生成 bin/dwg2dxf.xz，"
                 "或安装 ODA File Converter / LibreDWG；临时可在电脑上用 AutoCAD 另存为 DXF（或导出 PDF）后上传。")
    raise RuntimeError(f"DWG 无法转换：{detail}{guide}")


# ----------------------------------------------------------------------
# DXF → DWG：LibreDWG dxf2dwg（Windows 便携版自带；云端用 bin/dxf2dwg.xz）/ ODA File Converter
# ----------------------------------------------------------------------
def find_dxf2dwg_cli() -> str:
    """查找 GNU LibreDWG 的 dxf2dwg 命令行工具（便携缓存、PATH、自带二进制、云端内置 xz）。"""
    cands = [os.environ.get("DXF2DWG", "")]
    for name in ("dxf2dwg", "dxf2dwg.exe"):
        p = shutil.which(name)
        if p:
            cands.append(p)
    cands += glob.glob(os.path.join(LIBREDWG_CACHE_DIR, "**", "dxf2dwg.exe"), recursive=True)
    cands += glob.glob(os.path.join(LIBREDWG_CACHE_DIR, "**", "dxf2dwg"), recursive=True)
    if os.name == "nt":
        for root in (r"C:\Program Files\LibreDWG", r"C:\LibreDWG", r"C:\Program Files (x86)\LibreDWG"):
            cands += glob.glob(os.path.join(root, "**", "dxf2dwg.exe"), recursive=True)
    for name in ("dxf2dwg", "dxf2dwg.exe"):
        cands += glob.glob(os.path.join(_REPO_ROOT, "bin", "**", name), recursive=True)
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return _extract_bundled_tool("dxf2dwg")


def _oda_dxf_to_dwg(exe: str, dxf_path: str) -> str:
    in_dir = tempfile.mkdtemp(prefix="dxf_in_")
    out_dir = tempfile.mkdtemp(prefix="dwg_out_")
    shutil.copy(dxf_path, os.path.join(in_dir, "input.dxf"))
    env = dict(os.environ)
    if sys.platform.startswith("linux") and not env.get("DISPLAY"):
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
    subprocess.run(
        [exe, in_dir, out_dir, "ACAD2018", "DWG", "0", "1", "*.DXF"],
        timeout=300, check=False, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    dwgs = sorted(glob.glob(os.path.join(out_dir, "*.dwg")) + glob.glob(os.path.join(out_dir, "*.DWG")))
    return dwgs[0] if dwgs else ""


def convert_dxf_to_dwg(dxf_path: str, out_dir: str = "", progress=None) -> str:
    """把翻译后的 DXF 转成 DWG（LibreDWG dxf2dwg → ODA File Converter）。失败抛 RuntimeError。"""
    def _report(msg, frac):
        if progress:
            try:
                progress(msg, frac)
            except TypeError:
                progress(msg)

    errors = []
    oda = find_oda_converter()
    if oda:
        try:
            dwg = _oda_dxf_to_dwg(oda, dxf_path)
            if dwg:
                if out_dir:
                    dst = os.path.join(out_dir, os.path.basename(dwg))
                    shutil.copy(dwg, dst)
                    return dst
                return dwg
            errors.append("ODA File Converter 没有产出 DWG")
        except Exception as e:  # noqa: BLE001
            errors.append(f"ODA File Converter 失败：{e}")

    exe = find_dxf2dwg_cli()
    if not exe and os.name == "nt":
        # Windows 首次：下载的 LibreDWG 便携包（32MB）里同时含 dwg2dxf.exe 和 dxf2dwg.exe
        ensure_libredwg_download(progress=progress)
        exe = find_dxf2dwg_cli()
    if exe:
        _report("正在转换成 DWG（LibreDWG dxf2dwg）…", 0.85)
        try:
            tmp_dir = tempfile.mkdtemp(prefix="dxf2dwg_")
            out_dwg = os.path.join(tmp_dir, "output.dwg")
            subprocess.run(
                [exe, "--overwrite", "-y", "-o", out_dwg, dxf_path],
                timeout=300, check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if os.path.isfile(out_dwg) and os.path.getsize(out_dwg) > 0:
                if out_dir:
                    os.makedirs(out_dir, exist_ok=True)
                    dst = os.path.join(out_dir, os.path.basename(out_dwg))
                    shutil.copy(out_dwg, dst)
                    return dst
                return out_dwg
            errors.append("LibreDWG dxf2dwg 没有产出 DWG")
        except Exception as e:  # noqa: BLE001
            errors.append(f"LibreDWG dxf2dwg 失败：{e}")

    detail = ("；".join(errors) + "。") if errors else ""
    raise RuntimeError(
        f"DXF 转 DWG 失败：{detail}"
        "云端需要仓库 bin/dxf2dwg.xz（GitHub Actions 构建）或 ODA File Converter；"
        "本机可安装 ODA File Converter / LibreDWG 后重试，或先下载 DXF 在 CAD 里另存为 DWG。")
