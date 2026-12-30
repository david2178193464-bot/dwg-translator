# -*- coding: utf-8 -*-
"""Streamlit 网页界面：工程图纸翻译（PDF / DXF / DWG） + 通用文件翻译（Word / Excel / PDF / 图片）。

启动：双击「启动翻译工具.bat」，或命令行：
    streamlit run app.py
"""

import base64
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import time
import zipfile

import streamlit as st
import streamlit.components.v1 as components

from dwg_translator import (
    DEFAULT_CONFIG, auto_add_glossary_with_report, compare_bar_chart, convert_dwg_to_dxf,
    convert_dxf_to_dwg, dwg_converter_status, export_dxf_to_pdf, process_file,
    render_dxf_compare, render_pdf_compare, validate_config,
)
from dwg_translator.dxf_backend import render_dxf_selection_preview
from dwg_translator.text_pipeline import rows_to_csv
from dwg_translator.file_translate import (
    SUPPORTED_EXTS as FILE_SUPPORTED_EXTS, translate_document_file,
)
from dwg_translator.visual_review import run_visual_review
from dwg_translator.ux_helpers import (
    KEY_GUIDE_MD, PRIVACY_MD, SAMPLE_NAME, SAMPLE_PROFESSION, build_sample_drawing,
    existing_queue,
)
from dwg_translator.glossary_filter import format_rejection_summary
from dwg_translator.batch_report import build_batch_report, build_batch_zip, report_to_csv
from dwg_translator.preview import bar_chart
from dwg_translator import pdf_patch
pdf_patch.apply()

ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(ROOT, "output")
EVIDENCE_DIR = os.path.join(OUTPUT_DIR, "evidence")
DEFAULT_FOLDER = r"D:\沙特项目\奇迪亚\cad"
SHARED_GLOSS_PATH = os.path.join(ROOT, "glossary_shared.json")
GH_GLOSS_REPO_DEFAULT = "david2178193464-bot/dwg-translator"
ZIP_MIN_FILES = 5

st.set_page_config(page_title="工程图纸 / 文件翻译工具", layout="wide")

# 自定义框选组件：在图纸预览图上拖动鼠标框出「不翻译区域」
CAD_BBOX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dwg_translator", "bbox_selector")
try:
    cad_bbox_component = components.declare_component("cad_bbox_selector", path=CAD_BBOX_DIR)
except Exception:  # noqa: BLE001
    cad_bbox_component = None


def _author_img_tag() -> str:
    """作者名后的小图（转成 base64 内联，本地/云端都能显示）。"""
    import base64
    p = os.path.join(ROOT, "assets", "author.jpg")
    b64 = ""
    try:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
    except Exception:
        try:
            with open(os.path.join(ROOT, "assets", "author.b64"), encoding="utf-8") as f:
                b64 = f.read().strip()
        except Exception:
            b64 = ""
    try:
        if not b64:
            return ""
        return (f"<img src='data:image/jpeg;base64,{b64}' alt='作者' "
                "style='height:5.8rem;width:auto;border-radius:12px;"
                "vertical-align:middle;margin-left:0.5rem'/>")
    except Exception:
        return ""


st.markdown(
    "<div style='display:flex;align-items:center;gap:3.5rem;flex-wrap:wrap'>"
    "<span style='font-size:2.75rem;font-weight:700;line-height:1.2;"
    "color:rgb(49,51,63);white-space:nowrap'>工程图纸 / 文件翻译工具</span>"
    "<span style='display:inline-flex;align-items:center;white-space:nowrap'>"
    "<span style='font-size:2.75rem;font-weight:700;line-height:1.2;"
    "color:rgb(49,51,63)'>作者：DavidWei</span>"
    f"{_author_img_tag()}</span></div>",
    unsafe_allow_html=True,
)
st.caption("图纸：PDF / DXF / DWG 双向翻译（英→中 / 中→英）· 译文独立图层 · 视觉审核小 Agent　|　"
           "文件：Word / Excel / PDF / 图片保版式翻译")

# 全页面拖放：把文件拖到页面任意位置都直接交给上传框
components.html(
    """
<script>
(function () {
  try {
    var doc = window.parent.document;
    if (doc.__dwgDropBound) return;
    doc.__dwgDropBound = true;
    var overlay = doc.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;z-index:99999;display:none;'
      + 'background:rgba(49,102,246,.12);border:3px dashed #3166f6;'
      + 'align-items:center;justify-content:center;font-size:26px;color:#1d4ed8;'
      + 'font-weight:700;pointer-events:none';
    overlay.textContent = '松开鼠标即可上传文件';
    doc.body.appendChild(overlay);
    function show(e) { e.preventDefault(); overlay.style.display = 'flex'; }
    function hide() { overlay.style.display = 'none'; }
    doc.addEventListener('dragenter', show);
    doc.addEventListener('dragover', show);
    doc.addEventListener('dragleave', function (e) {
      if (!e.relatedTarget) hide();
    });
    doc.addEventListener('drop', function (e) {
      hide();
      try {
        var files = e.dataTransfer && e.dataTransfer.files;
        if (!files || !files.length) return;
        var inputs = doc.querySelectorAll('[data-testid="stMain"] input[type=file], .main input[type=file]');
        if (!inputs.length) inputs = doc.querySelectorAll('input[type=file]');
        if (!inputs.length) return;
        var input = inputs[inputs.length - 1];
        var dt = new DataTransfer();
        for (var i = 0; i < files.length; i++) dt.items.add(files[i]);
        input.files = dt.files;
        input.dispatchEvent(new Event('change', {bubbles: true}));
      } catch (err) {}
    });

    // 上传框界面文字改成中文
    var zhMap = [
      ['Drag and drop files here', '将文件拖到此处'],
      ['Drag and drop file here', '将文件拖到此处'],
      ['Drag and drop', '拖放文件到此处'],
      ['Browse files', '选择文件'],
      ['Upload', '上传文件'],
      ['Reset', '重置'],
      ['Remove', '移除'],
      ['Limit 200MB per file', '单个文件最大 200MB']
    ];
    function zhFix() {
      try {
        var w = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT, null, false);
        var n;
        while ((n = w.nextNode())) {
          var t = n.nodeValue;
          if (!t || !t.trim()) continue;
          var s = t.indexOf('200MB per file');
          if (s >= 0) {
            n.nodeValue = t.replace(/Limit\s+/i, '').replace('200MB per file', '单个文件最大 200MB')
              .replace(/[•·]\s*PDF,\s*DXF,\s*DWG/i, ' • 支持 PDF / DXF / DWG')
              .replace(/[•·]\s*DOCX,\s*XLSX,\s*PDF,\s*PNG,\s*JPG,\s*JPEG,\s*WEBP,\s*BMP/i,
                       ' • 支持 DOCX / XLSX / PDF / 图片');
            continue;
          }
          for (var i = 0; i < zhMap.length; i++) {
            if (t.trim() === zhMap[i][0]) {
              n.nodeValue = t.replace(zhMap[i][0], zhMap[i][1]);
              break;
            }
          }
        }
      } catch (err) {}
    }
    zhFix();
    var timer = null;
    var mo = new MutationObserver(function () {
      clearTimeout(timer);
      timer = setTimeout(zhFix, 80);
    });
    mo.observe(doc.body, {childList: true, subtree: true, characterData: true});
  } catch (err) {}
})();
</script>
""",
    height=0,
)


def _secret(key: str) -> str:
    try:
        return str(st.secrets.get(key, ""))  # type: ignore[attr-defined]
    except Exception:
        return ""


def _load_json_dict(path: str) -> dict:
    try:
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _save_shared_glossary_locally(data: dict) -> None:
    try:
        with open(SHARED_GLOSS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _push_shared_glossary_to_github(data: dict, token: str, repo: str) -> bool:
    if not token:
        return False
    try:
        import base64
        import requests
        repo = (repo or GH_GLOSS_REPO_DEFAULT).strip().strip("/")
        url = f"https://api.github.com/repos/{repo}/contents/glossary_shared.json"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        sha = None
        r = requests.get(url, headers=headers, timeout=15, params={"ref": "main"})
        if r.status_code == 200:
            sha = r.json().get("sha")
        body = {
            "message": "Update shared glossary",
            "content": base64.b64encode(
                json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii"),
            "branch": "main",
        }
        if sha:
            body["sha"] = sha
        r2 = requests.put(url, headers=headers, json=body, timeout=20)
        return r2.status_code in (200, 201)
    except Exception:
        return False


cfg_default = validate_config(DEFAULT_CONFIG)

IS_LOCAL_PC = os.name == "nt" and os.path.isdir(DEFAULT_FOLDER)
RUN_DIR = OUTPUT_DIR if IS_LOCAL_PC else os.path.join(tempfile.gettempdir(), "dwg_translator_run")
os.makedirs(RUN_DIR, exist_ok=True)
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "dwg_translator_uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
try:
    _now = time.time()
    for _fn in os.listdir(UPLOAD_DIR):
        _fp = os.path.join(UPLOAD_DIR, _fn)
        if os.path.isfile(_fp) and _now - os.path.getmtime(_fp) > 86400:
            os.remove(_fp)
except Exception:
    pass

CACHE_PATH = (os.path.join(ROOT, "translate_cache.json") if IS_LOCAL_PC
              else os.path.join(RUN_DIR, "translate_cache.json"))
FILE_CACHE_PATH = (os.path.join(ROOT, "file_translate_cache.json") if IS_LOCAL_PC
                   else os.path.join(RUN_DIR, "file_translate_cache.json"))
GLOSS_AUTO_PATH = os.path.join(ROOT if IS_LOCAL_PC else RUN_DIR, "glossary_auto.json")
shared_gloss = _load_json_dict(SHARED_GLOSS_PATH)
auto_gloss = _load_json_dict(GLOSS_AUTO_PATH)


def _get_state(key: str, defaults: dict) -> dict:
    if key not in st.session_state or not isinstance(st.session_state[key], dict):
        st.session_state[key] = dict(defaults)
    for k, v in defaults.items():
        st.session_state[key].setdefault(k, v)
    return st.session_state[key]


DW_DEFAULTS = {
    "direction": "en2zh",
    "profession": "",
    "mode": "auto",
    "batch_size": int(cfg_default["max_texts_per_request"]),
    "concurrency": int(cfg_default["concurrency"]),
    "height_ratio": float(cfg_default["font_height_ratio"]),
    "text_gap": float(cfg_default["text_gap"]),
    "make_compare": False,
    "out_formats": ["DXF"],
    "cad_title_block": "skip",
    "cad_right_ratio": 0.30,
    "visual_review": False,
    "visual_auto_fix": False,
    "cover_ratio": 1.0,
    "title_block_only": True,
    "ocr_mode": "auto",
    "ai_review": True,
    "ai_plan": True,
    "dedupe_repeated_text": True,
    "skip_text": "\n".join(sorted(cfg_default["skip_layers"])),
    "glossary_text": ("SAFETY VALVE=安全阀\nMAN HOLE=人孔\nDUCT=管道\nSTIFFENER RING=加强环\n"
                      "ADJUST RING=调整环\nEXPANSION JOINT=膨胀节\nFLANGE=法兰"),
}
FILE_DEFAULTS = {
    "target_lang": "zh",
    "batch_size": 8,
    "concurrency": 4,
    "make_compare": False,
    "glossary_text": "",
}
# 内置页面背景图（默认蜡笔小新；图片来自用户提供的素材，已上传为稳定链接）
BUILTIN_BACKGROUNDS = [
    ("蜡笔小新（默认）", "https://aka.doubaocdn.com/s/iZjMWCEVRF"),
    ("追梦·励志红", "https://aka.doubaocdn.com/s/bRVgCJjQGR"),
    ("蓝发眼罩少女", "https://aka.doubaocdn.com/s/RPxPPMaAA1"),
    ("黑发红瞳少女", "https://aka.doubaocdn.com/s/U5HmpVSdaE"),
    ("粉发·零二", "https://aka.doubaocdn.com/s/VhKZCAurxj"),
]
BG_WHITE_LABEL = "纯白（无背景）"
BG_CUSTOM_LABEL = "自定义上传"
if "bg_choice" not in st.session_state:
    st.session_state["bg_choice"] = BUILTIN_BACKGROUNDS[0][0]
dw_state = _get_state("dw_state_v2", DW_DEFAULTS)
file_state = _get_state("file_state_v2", FILE_DEFAULTS)
# 示例图纸一键载入时预置专业：必须在侧边栏控件创建前应用
_pending_prof = st.session_state.pop("dw_pending_profession", None)
if _pending_prof:
    dw_state["profession"] = _pending_prof
    st.session_state["dw_prof_w"] = _pending_prof
# CAD 专用变量提前初始化，避免切到文件翻译时未定义（NameError: cad_tb_mode）
cad_tb_mode = dw_state.get("cad_title_block", "skip")
cad_right_ratio = float(dw_state.get("cad_right_ratio", 0.30))

if "dw_uploader_nonce" not in st.session_state:
    st.session_state["dw_uploader_nonce"] = 0
if "file_uploader_nonce" not in st.session_state:
    st.session_state["file_uploader_nonce"] = 0
DW_UPLOADER_KEY = f"dw_uploader_{st.session_state['dw_uploader_nonce']}"
FILE_UPLOADER_KEY = f"file_uploader_{st.session_state['file_uploader_nonce']}"


def _bump_uploader(nonce_key: str, widget_prefix: str) -> None:
    """换一个上传框 key，使旧上传列表彻底清空（Streamlit 上传框会保留历史文件）。"""
    old = int(st.session_state.get(nonce_key, 0))
    st.session_state[nonce_key] = old + 1
    try:
        st.session_state.pop(f"{widget_prefix}_{old}", None)
    except Exception:
        pass


def _uploaded_names(key: str):
    try:
        ups = st.session_state.get(key) or []
        if not isinstance(ups, (list, tuple)):
            ups = [ups]
        return [str(getattr(u, "name", "") or "") for u in ups]
    except Exception:
        return []


def _cad_file_sig(path: str) -> str:
    """按文件名 + 大小 + 修改时间生成签名，用于缓存预览图和区分同名新文件。"""
    try:
        stt = os.stat(path)
        raw = f"{os.path.basename(path)}|{stt.st_size}|{stt.st_mtime_ns}".encode("utf-8", "ignore")
    except OSError:
        raw = str(path).encode("utf-8", "ignore")
    return hashlib.md5(raw).hexdigest()[:14]


def _build_cad_preview(q: dict, sig: str) -> dict:
    """生成 CAD 预览图并保存缓存（DWG 会先转 DXF，与正式翻译用同一套转换器）。"""
    base_dir = os.path.join(RUN_DIR, "_cad_box_preview", sig)
    os.makedirs(base_dir, exist_ok=True)
    src = q["path"]
    dxf_path = src
    if src.lower().endswith(".dwg"):
        conv_dir = os.path.join(base_dir, "conv")
        os.makedirs(conv_dir, exist_ok=True)
        dxf_path = convert_dwg_to_dxf(src, out_dir=conv_dir)
    png = os.path.join(base_dir, "preview.png")
    meta = render_dxf_selection_preview(dxf_path, png, width_px=1200)
    meta["sig"] = sig
    meta["src_name"] = q["name"]
    with open(os.path.join(base_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return meta


def _norm_boxes_clean(raw) -> list:
    """整理组件回传的归一化框列表（0~1，左上原点）。"""
    out = []
    if not isinstance(raw, (list, tuple)):
        return out
    for b in raw:
        if not isinstance(b, dict):
            continue
        try:
            x0 = max(0.0, min(1.0, float(b.get("x0"))))
            y0 = max(0.0, min(1.0, float(b.get("y0"))))
            x1 = max(0.0, min(1.0, float(b.get("x1"))))
            y1 = max(0.0, min(1.0, float(b.get("y1"))))
        except (TypeError, ValueError):
            continue
        if x1 - x0 > 0.005 and y1 - y0 > 0.005:
            out.append({"x0": round(min(x0, x1), 4), "y0": round(min(y0, y1), 4),
                        "x1": round(max(x0, x1), 4), "y1": round(max(y0, y1), 4)})
    return out


def _boxes_key(boxes) -> tuple:
    return tuple(sorted((round(float(b.get("x0", 0)), 4), round(float(b.get("y0", 0)), 4),
                         round(float(b.get("x1", 0)), 4), round(float(b.get("y1", 0)), 4))
                        for b in (boxes or []) if isinstance(b, dict)))


def _norm_boxes_to_rects(boxes, meta: dict) -> list:
    """把归一化框换算成 DXF 图纸坐标矩形（y 轴要翻转）。"""
    xl, yl = meta["xlim"], meta["ylim"]
    rects = []
    for b in _norm_boxes_clean(boxes):
        dx0 = xl[0] + b["x0"] * (xl[1] - xl[0])
        dx1 = xl[0] + b["x1"] * (xl[1] - xl[0])
        dy_top = yl[1] - b["y0"] * (yl[1] - yl[0])
        dy_bot = yl[1] - b["y1"] * (yl[1] - yl[0])
        rects.append([min(dx0, dx1), min(dy_top, dy_bot),
                      max(dx0, dx1), max(dy_top, dy_bot)])
    return rects


def _build_pdf_preview(q: dict, sig: str) -> dict:
    """渲染 PDF 第一页作为手动框选预览图（不翻译区域按归一化坐标应用到所有页）。"""
    import pymupdf as fitz
    base_dir = os.path.join(RUN_DIR, "_pdf_box_preview", sig)
    os.makedirs(base_dir, exist_ok=True)
    doc = fitz.open(q["path"])
    try:
        page = doc[0]
        try:
            if page.rotation:
                page.remove_rotation()
        except Exception:
            pass
        w_pt, h_pt = float(page.rect.width), float(page.rect.height)
        zoom = max(0.2, min(4.0, 1400.0 / max(w_pt, 1.0)))
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        png = os.path.join(base_dir, "preview.png")
        pix.save(png)
        meta = {
            "png_path": png, "sig": sig, "src_name": q["name"],
            "width_px": int(pix.width), "height_px": int(pix.height),
            "page_w": w_pt, "page_h": h_pt, "pages": int(len(doc)),
        }
    finally:
        try:
            doc.close()
        except Exception:
            pass
    with open(os.path.join(base_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return meta


_dw_names_now = _uploaded_names(DW_UPLOADER_KEY)
_has_cad_now = any(n.lower().endswith((".dxf", ".dwg")) for n in _dw_names_now)
_has_pdf_now = any(n.lower().endswith(".pdf") for n in _dw_names_now)

# ======================================================================
# 侧边栏：项目切换 + 公共 API 配置 + 各项目独立配置
# ======================================================================
with st.sidebar:
    project = st.radio(
        "选择项目", ["📐 图纸翻译", "📄 文件翻译"],
        key="project_mode", horizontal=True, label_visibility="collapsed",
    )
    if project == "📐 图纸翻译":
        st.caption("当前：工程图纸翻译（PDF / DXF / DWG）")
    else:
        st.caption("当前：通用文件翻译（Word / Excel / PDF / 图片）")
    st.divider()

    st.subheader("API 配置")
    api_key = st.text_input("火山方舟 API Key（每人填自己的）", type="password",
                            value=_secret("VOLC_API_KEY"), placeholder="ark-xxxxxxxx-xxxx-...")
    endpoint = st.text_input("接入点 ID", value=_secret("VOLC_ENDPOINT_ID") or cfg_default["volc_endpoint_id"],
                             placeholder="ep-2026xxxxxxxx-xxxxx",
                             help="在火山方舟控制台「在线推理-接入点」里复制")
    if not api_key or not endpoint:
        st.warning("请先填写 API Key 和接入点 ID，否则无法翻译")
    if endpoint.strip().endswith("cmn5d"):
        st.warning("这个接入点返回慢、还爱带多余格式，容易一直重试卡住。"
                   "建议换成 ep-m-20260807105048-mbckx")
    with st.expander("🔑 没有 Key？获取指南 + 🔒 隐私与数据说明",
                     expanded=not (api_key and endpoint)):
        st.markdown(KEY_GUIDE_MD)
        st.markdown(PRIVACY_MD)
    share_glossary = st.checkbox(
        "把新术语加入共享词库（全公司复用，省 token）", value=True, key="share_glossary_w",
        help="默认开：只收短的通用工程术语（如 FIRE DAMPER=防火阀）供全公司复用；"
             "设备位号、尺寸、合同/项目/图纸编号、路径、长句、客户专名会自动过滤，"
             "不入库、不外泄。取消勾选则本次不共享、不同步 GitHub",
    )
    st.divider()

    _bg_uploaded = None
    with st.expander("🎨 页面背景（可选图 / 上传自己的图）", expanded=False):
        _bg_labels = [x[0] for x in BUILTIN_BACKGROUNDS] + [BG_WHITE_LABEL, BG_CUSTOM_LABEL]
        st.selectbox("选择网页背景", _bg_labels, key="bg_choice",
                     help="默认蜡笔小新；可切换内置图片、纯白，或上传自己喜欢的图片")
        if st.session_state.get("bg_choice") == BG_CUSTOM_LABEL:
            _bg_uploaded = st.file_uploader(
                "上传自定义背景图（JPG / PNG / WEBP）",
                type=["jpg", "jpeg", "png", "webp", "bmp"],
                key="bg_custom_upload",
            )
            st.caption("上传后自动生成壁纸效果：模糊铺满全屏打底 + 居中完整显示原图（不裁剪、不留白边）。")
        st.caption("默认：蜡笔小新；切换后立即生效。")

    # 术语词典可视化数据（共享+自动）
    glossary_text = dw_state["glossary_text"]
    skip_text = dw_state["skip_text"]
    profession = dw_state["profession"]
    direction = dw_state["direction"]
    mode = dw_state["mode"]
    batch_size = dw_state["batch_size"]
    concurrency = dw_state["concurrency"]
    height_ratio = dw_state["height_ratio"]
    text_gap = dw_state["text_gap"]
    make_compare = dw_state["make_compare"]
    out_formats = dw_state["out_formats"]
    visual_review_on = dw_state["visual_review"]
    visual_auto_fix = dw_state["visual_auto_fix"]
    cover_ratio = dw_state["cover_ratio"]
    title_block_only = dw_state["title_block_only"]
    ocr_mode = dw_state["ocr_mode"]
    ai_review = dw_state["ai_review"]
    ai_plan = dw_state["ai_plan"]
    dedupe_repeated = bool(dw_state.get("dedupe_repeated_text", True))
    target_lang = file_state["target_lang"]
    file_batch = file_state["batch_size"]
    file_conc = file_state["concurrency"]
    file_make_compare = file_state["make_compare"]
    file_glossary_text = file_state["glossary_text"]

    if project == "📐 图纸翻译":
        cad_tb_mode = dw_state.get("cad_title_block", "skip")
        cad_right_ratio = float(dw_state.get("cad_right_ratio", 0.30))
        with st.expander("📐 图纸翻译通用设置（点击展开/收起）", expanded=True):
            direction = st.selectbox(
                "翻译方向", ["en2zh", "zh2en"], index=0 if dw_state["direction"] == "en2zh" else 1,
                format_func=lambda x: {"en2zh": "英文 → 中文（图纸汉化）",
                                       "zh2en": "中文 → 英文（图纸英文化）"}[x],
                key="dw_direction_w", help="中译英会生成英文译文（红色 EN_TRANSLATION 图层）",
            )
            profession = st.text_input(
                "图纸所属专业（必填）",
                value=dw_state["profession"], placeholder="例如：给排水专业 / 电气专业 / 暖通空调专业 / 结构专业",
                help="AI 会按该专业规范术语翻译", key="dw_prof_w",
            )
            if not profession.strip():
                st.warning("请先填写图纸专业（如给排水专业、电气专业等），AI 会按该专业术语精准翻译")
            mode = st.selectbox(
                "译文位置", ["auto", "right", "above", "replace"],
                index=["auto", "right", "above", "replace"].index(dw_state["mode"])
                if dw_state["mode"] in ("auto", "right", "above", "replace") else 0,
                format_func=lambda x: {
                    "auto": "自动识别（推荐：AI 在原文附近找空位，放不下自动缩小）",
                    "right": "原文右侧（保留原文，双语对照）",
                    "above": "原文上方（保留原文，双语对照）",
                    "replace": "直接替换原文（原位覆盖，版式最干净）",
                }[x],
                key="dw_mode_w2",
                help="CAD 图纸空间大：自动模式会在原文右侧/下方/上方/左侧附近找不压线、不压字的空位，放不下自动缩小字号",
            )
            batch_size = st.slider("单批翻译数量", 1, 15, int(dw_state["batch_size"]),
                                   help="一次请求翻多少条，越大请求数越少", key="dw_batch_w")
            concurrency = st.slider("同时并发批次数", 1, 8, int(dw_state["concurrency"]),
                                    help="多批同时发 API，速度约成倍加快；报错多就调小", key="dw_conc_w")
            height_ratio = st.slider("译文字号比例", 0.5, 1.2, float(dw_state["height_ratio"]), 0.05,
                                     key="dw_hr_w")
            text_gap = st.slider("译文与原文间距", 0.5, 10.0, float(dw_state["text_gap"]), 0.5,
                                 key="dw_gap_w")
            make_compare = st.checkbox("生成原图 vs 译文对比图（渲染较慢，想用再开）",
                                       value=bool(dw_state["make_compare"]), key="dw_cmp_w",
                                       help="默认关闭以缩短处理时间；勾选后额外渲染一张对比图")
            dedupe_repeated = st.checkbox(
                "相同原文只调用一次翻译（每处出现都落图）",
                value=bool(dw_state.get("dedupe_repeated_text", True)), key="dw_dedupe_w",
                help="完全相同的文字只送一次 API 翻译省费用，但译文会应用到每一处出现位置并分别落图，不再只有第一处有中文")
            out_formats = st.multiselect(
                "翻译后输出格式（可多选）", ["DXF", "DWG", "PDF"],
                default=dw_state["out_formats"],
                format_func=lambda x: {"DXF": "DXF（CAD 可编辑）", "DWG": "DWG（AutoCAD 原生格式）",
                                       "PDF": "PDF（看图 / 打印）"}[x],
                key="dw_out_w",
                help="上传 DXF / DWG 时按所选格式生成对应译文文件；上传 PDF 固定输出 PDF",
            )
            if not out_formats:
                st.caption("未选择输出格式时默认输出 DXF")

            st.markdown("**👁 译文预览 / 视觉审核小 Agent**")
            visual_review_on = st.checkbox("生成译文预览（含视觉审核，约多花 20~40 秒；不需要就关闭）",
                                           value=bool(dw_state["visual_review"]), key="dw_vr_w2",
                                           help="关闭后翻译完直接出文件，不再渲染译文预览图，出图更快")
            visual_auto_fix = st.checkbox("发现问题自动微调修复（仅重叠/越界，几何检测确认才修）",
                                          value=bool(dw_state["visual_auto_fix"]), key="dw_vf_w2",
                                          disabled=not visual_review_on)
            st.caption("审核不调用本机 CAD：用内置渲染器生成预览图 + DXF 几何检测 + 视觉模型，只看译文版面。"
                       "预览字体与 CAD 可能有差异，CAD 里显示是否正常以 CAD 软件为准。")

        # CAD（DXF/DWG）专用设置：上传 CAD 才显示
        if _has_cad_now:
            with st.expander("📐 CAD 图纸专用设置（DXF / DWG）", expanded=True):
                cad_tb_mode = st.radio(
                    "右侧图框 / 标题栏 / 说明区",
                    ["skip", "translate"],
                    index=0 if dw_state.get("cad_title_block", "skip") == "skip" else 1,
                    format_func=lambda x: {
                        "skip": "不翻译右侧图框（只翻左侧图面）",
                        "translate": "翻译右侧图框（整张图都翻）",
                    }[x],
                    key="dw_tb_mode_w",
                    help="设计说明、Logo、版权声明、图签栏通常都在右侧图框里；不翻译时保持原样",
                )
                cad_right_ratio = st.slider(
                    "右侧图框宽度占比", 0.10, 0.60,
                    float(dw_state.get("cad_right_ratio", 0.30)), 0.05,
                    key="dw_tb_ratio_w", disabled=(cad_tb_mode != "skip"),
                    help="未手动框选时，从图纸最右边界往左按该宽度比例自动识别图框区域；例如图框占右侧 40% 就调到 0.40。页面下方可手动框选精确区域（优先手动框选）",
                )
        elif not _has_pdf_now:
            st.info("上传图纸后，这里会自动出现对应类型的专用设置：CAD（DXF/DWG）只显示 CAD 设置，PDF 只显示 PDF 设置，不混用。")

        # PDF 专用设置：上传 PDF 才显示
        if _has_pdf_now:
            with st.expander("📄 PDF 图纸专用设置", expanded=True):
                cover_ratio = st.slider(
                    "识别宽度范围（1 = 整页，0.95 = 左侧 95%，依次往下）", 0.40, 1.0,
                    float(dw_state["cover_ratio"]), 0.05,
                    help="1 = 整页都翻译；0.95 = 只处理页面左侧 95% 宽度", key="dw_cover_w")
                title_block_only = st.checkbox(
                    "右侧图签区仅翻译图名", value=bool(dw_state["title_block_only"]), key="dw_tb_w",
                    help="AI 判断右侧图签：只翻译图名/图纸说明；公司名、地址、签名、日期、比例、版本、图号等不翻译")
                ocr_mode = st.selectbox(
                    "PDF 文字识别方式", ["auto", "force", "off"],
                    index=["auto", "force", "off"].index(dw_state["ocr_mode"]),
                    format_func=lambda x: {
                        "auto": "自动（文字层缺失时才 OCR）",
                        "force": "强制整页 OCR（CAD 导出/扫描件抓不到字时选这个）",
                        "off": "关闭 OCR",
                    }[x], key="dw_ocr_w")
                ai_review = st.checkbox("翻译完 AI 复核修补漏翻条目", value=bool(dw_state["ai_review"]),
                                        key="dw_ar_w", disabled=(direction == "zh2en"))
                ai_plan = st.checkbox("AI 整图规划（先看整张图，决定哪些该翻）",
                                      value=bool(dw_state["ai_plan"]) and direction == "en2zh",
                                      key="dw_ap_w", disabled=(direction == "zh2en"))
                if direction == "zh2en":
                    st.caption("中译英方向不启用 AI 整图规划/复核，按中文文字特征自动筛选待翻条目")

        with st.expander("DXF 图层过滤（不翻译的图层）", expanded=False):
            skip_text = st.text_area("每行一个图层名", height=110,
                                     value=dw_state["skip_text"], key="dw_skip_w")

        with st.expander("术语表（可选）", expanded=False):
            glossary_text = st.text_area(
                "每行：原文=译文（英译中填 英文=中文；中译英填 中文=英文，或仍填 英文=中文会自动反转）",
                height=130, value=dw_state["glossary_text"], key="dw_gl_w",
            )

        # 术语词典可视化（仅绘图项目展开，不占文件翻译空间）
        try:
            _manual = {}
            for _ln in (glossary_text or "").splitlines():
                if "=" in _ln:
                    _k, _v = _ln.split("=", 1)
                    if _k.strip():
                        _manual[_k.strip()] = _v.strip()
            _all_gl = dict(shared_gloss or {})
            _all_gl.update(auto_gloss or {})
            _all_gl.update(_manual)
            with st.expander(f"📖 术语词典：共 {len(_all_gl)} 条（搜索 / 翻页）", expanded=False):
                _q = st.text_input("搜索术语", key="gloss_search", placeholder="如 JOINT / 施工缝")
                _items = sorted(_all_gl.items())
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
        except Exception:
            pass

        # 保存状态（供切换项目后恢复）
        dw_state.update({
            "direction": direction, "profession": profession, "mode": mode,
            "batch_size": batch_size, "concurrency": concurrency,
            "height_ratio": height_ratio, "text_gap": text_gap,
            "make_compare": make_compare, "out_formats": out_formats,
            "visual_review": visual_review_on, "visual_auto_fix": visual_auto_fix,
            "cover_ratio": cover_ratio, "title_block_only": title_block_only,
            "ocr_mode": ocr_mode, "ai_review": ai_review, "ai_plan": ai_plan,
            "dedupe_repeated_text": dedupe_repeated,
            "skip_text": skip_text, "glossary_text": glossary_text,
            "cad_title_block": cad_tb_mode, "cad_right_ratio": cad_right_ratio,
        })
    else:
        with st.expander("📄 文件翻译配置（点击展开/收起）", expanded=True):
            target_lang = st.selectbox(
                "翻译成", ["zh", "en"], index=0 if file_state["target_lang"] == "zh" else 1,
                format_func=lambda x: {"zh": "中文（英文 → 中文）", "en": "英文（中文 → 英文）"}[x],
                key="file_target_w_v2",
            )
            file_batch = st.slider("单批翻译数量", 1, 15, int(file_state["batch_size"]),
                                   key="file_batch_w")
            file_conc = st.slider("同时并发批次数", 1, 8, int(file_state["concurrency"]),
                                  key="file_conc_w")
            file_make_compare = st.checkbox("生成前后对比预览（PDF / 图片）",
                                            value=bool(file_state["make_compare"]), key="file_cmp_w")
            file_glossary_text = st.text_area(
                "术语表（可选，每行：原文=译文）", height=110,
                value=file_state["glossary_text"], key="file_gl_w",
                placeholder="例如：家庭娱乐中心=Family Entertainment Center",
            )
            st.caption("支持格式：Word (.docx) / Excel (.xlsx) / PDF / 图片 (.png .jpg .jpeg .webp .bmp)")
            st.caption("输出与输入同格式：保留段落样式、表格、公式、图片；PDF / 图片按原位置覆盖重排译文。")
            file_state.update({
                "target_lang": target_lang, "batch_size": file_batch,
                "concurrency": file_conc, "make_compare": file_make_compare,
                "glossary_text": file_glossary_text,
            })

# ======================================================================
# 页面背景（默认蜡笔小新；可切换内置图 / 纯白 / 自定义上传）
# ======================================================================
_bg_choice = st.session_state.get("bg_choice", BUILTIN_BACKGROUNDS[0][0])
_bg_url = ""
for _bg_name, _bg_link in BUILTIN_BACKGROUNDS:
    if _bg_choice == _bg_name:
        _bg_url = _bg_link
        break
if _bg_choice == BG_CUSTOM_LABEL and _bg_uploaded is not None:
    try:
        _raw = _bg_uploaded.getvalue()
        _sig = f"{len(_raw)}|{hashlib.md5(_raw).hexdigest()}"
        _cache = st.session_state.get("bg_custom_cache") or {}
        if _cache.get("sig") != _sig:
            _data, _mime = _raw, "image/jpeg"
            try:
                from PIL import Image
                _im = Image.open(io.BytesIO(_raw)).convert("RGB")
                if _im.width > 1600:
                    _im = _im.resize((1600, max(1, int(_im.height * 1600 / _im.width))))
                _buf = io.BytesIO()
                _im.save(_buf, format="JPEG", quality=80, optimize=True)
                _data, _mime = _buf.getvalue(), "image/jpeg"
            except Exception:
                _ext = os.path.splitext(str(getattr(_bg_uploaded, "name", "")).lower())[1]
                _mime = {".png": "image/png", ".webp": "image/webp", ".bmp": "image/bmp",
                         ".gif": "image/gif"}.get(_ext, "image/jpeg")
            _cache = {"sig": _sig,
                      "uri": f"data:{_mime};base64," + base64.b64encode(_data).decode("ascii")}
            st.session_state["bg_custom_cache"] = _cache
        _bg_url = _cache["uri"]
    except Exception:
        _bg_url = ""
if _bg_choice == BG_CUSTOM_LABEL and not _bg_url:
    st.caption("已选择自定义背景：请在左侧「🎨 页面背景」里上传一张图片，或切回内置背景。")

if _bg_url:
    # 壁纸效果：底层用同一张图放大模糊铺满全屏（消灭白边），上层居中 contain 完整显示原图（不裁剪）
    st.markdown(
        "<style>\n"
        "html, body { background-color: #eef0f4 !important; }\n"
        ".stApp { background: transparent !important; }\n"
        ".stApp::before {\n"
        "  content: \"\"; position: fixed; inset: -60px; z-index: -2; pointer-events: none;\n"
        f'  background-image: url("{_bg_url}") !important;\n'
        "  background-size: cover !important;\n"
        "  background-position: center center !important;\n"
        "  background-repeat: no-repeat !important;\n"
        "  filter: blur(24px) brightness(1.05) !important;\n"
        "  transform: scale(1.12);\n"
        "}\n"
        ".stApp::after {\n"
        "  content: \"\"; position: fixed; inset: 0; z-index: -1; pointer-events: none;\n"
        f'  background-image: linear-gradient(rgba(255,255,255,0.32), rgba(255,255,255,0.32)), url("{_bg_url}") !important;\n'
        "  background-size: cover, contain !important;\n"
        "  background-position: center center, center center !important;\n"
        "  background-repeat: no-repeat, no-repeat !important;\n"
        "}\n"
        '[data-testid="stAppViewContainer"] { background: transparent !important; }\n'
        '[data-testid="stHeader"] { background: transparent !important; }\n'
        '[data-testid="stSidebar"] { background: rgba(255,255,255,0.92) !important; }\n'
        "</style>",
        unsafe_allow_html=True,
    )

# ======================================================================
# 构造图纸 / 文件各自的运行配置
# ======================================================================
glossary = {}
for line in (glossary_text or "").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        if k.strip():
            glossary[k.strip()] = v.strip()
for k, v in (auto_gloss or {}).items():
    glossary.setdefault(k, v)
for k, v in (shared_gloss or {}).items():
    glossary.setdefault(k, v)

_prof_text = (profession or "").strip() or "建筑工程"
if title_block_only:
    _prof_text += ("；右侧图签/标题栏只翻译图名（TITLE / DRAWING TITLE）与图纸说明，"
                   "公司名、地址、签名、日期、比例、版本、图号、项目名一律不翻译")

run_config = {
    "volc_api_key": api_key,
    "volc_endpoint_id": endpoint,
    "profession": _prof_text,
    "direction": direction,
    "domain": "drawing",
    "translate_mode": mode,
    "cad_title_block": cad_tb_mode,
    "cad_right_ratio": cad_right_ratio,
    "max_texts_per_request": batch_size,
    "concurrency": concurrency,
    "font_height_ratio": height_ratio,
    "text_gap": text_gap,
    "include_block_text": True,
    "use_ocr_fallback": ocr_mode != "off",
    "ocr_mode": ocr_mode,
    "exclude_right_ratio": round(1.0 - cover_ratio, 2),
    "ai_review": ai_review and direction == "en2zh",
    "ai_plan": ai_plan and direction == "en2zh",
    "dedupe_repeated_text": dedupe_repeated,
    "visual_review": visual_review_on,
    "visual_auto_fix": visual_auto_fix,
    "output_formats": out_formats or ["DXF"],
    "price_input_per_m": cfg_default["price_input_per_m"],
    "price_output_per_m": cfg_default["price_output_per_m"],
    "price_cached_input_per_m": cfg_default.get("price_cached_input_per_m", 0),
    "skip_layers": {x.strip().upper() for x in (skip_text or "").splitlines() if x.strip()},
    "glossary": glossary,
    "cache_path": CACHE_PATH,
}

file_glossary = {}
for line in (file_glossary_text or "").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        if k.strip():
            file_glossary[k.strip()] = v.strip()

file_cfg = {
    "volc_api_key": api_key,
    "volc_endpoint_id": endpoint,
    "profession": "通用文档",
    "direction": "zh2en" if target_lang == "en" else "en2zh",
    "domain": "document",
    "max_texts_per_request": file_batch,
    "concurrency": file_conc,
    "price_input_per_m": cfg_default["price_input_per_m"],
    "price_output_per_m": cfg_default["price_output_per_m"],
    "price_cached_input_per_m": cfg_default.get("price_cached_input_per_m", 0),
    "glossary": file_glossary,
    "cache_path": FILE_CACHE_PATH,
    "output_suffix": "_译文",
}


class _StopTranslation(Exception):
    """用户点击「停止翻译」时抛出，用于中断当前任务。"""


def _finalize_batch(job: dict, cfg: dict, zip_prefix: str) -> None:
    """一单收尾：生成每单成本报告，并打包 ZIP（译文+对照表+报告 CSV）。

    单张失败不拖垮整批：失败明细进报告行。只要有结果或失败记录就生成
    报告；有译文文件就打包（不再要求凑满 ZIP_MIN_FILES 个）。
    """
    try:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        report = build_batch_report(
            job.get("results") or [], job.get("failures") or [], cfg,
            batch_name=f"{zip_prefix}_{stamp}", stopped=bool(job.get("stopped")))
        job["batch_report"] = report
        job["report_csv_name"] = f"每单成本报告_{stamp}.csv"
        has_outputs = any(
            os.path.isfile(o.get("path", ""))
            for r in (job.get("results") or []) for o in (r.get("outputs") or []))
        if has_outputs and not job.get("stop"):
            os.makedirs(RUN_DIR, exist_ok=True)
            zip_path = os.path.join(RUN_DIR, f"{zip_prefix}_{stamp}.zip")
            build_batch_zip(zip_path, job.get("results") or [], report,
                            report_name=job["report_csv_name"])
            job["zip_path"] = zip_path
    except Exception as e:  # noqa: BLE001
        job["error"] += f"生成成本报告/打包失败：{e}\n"


def _render_batch_report(job: dict, key_prefix: str) -> None:
    """结果页顶部：每单成本报告汇总 + 逐张表 + CSV 下载。"""
    report = job.get("batch_report")
    if not report or not report.get("rows"):
        return
    s = report["summary"]
    prices = report.get("prices") or {}
    st.subheader("🧾 每单成本报告（估算）")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("总张数", f"{s['总张数']}（成功 {s['成功张数']} / 部分成功 {s.get('部分成功张数', 0)} / 失败 {s['失败张数']}）")
    c2.metric("总 tokens", f"{s['合计tokens']:,}")
    c3.metric("总费用估算", f"¥{s['总费用(元)']:.4f}")
    c4.metric("平均每张费用", f"¥{s['平均每张费用(元)']:.4f}")
    c5.metric("总耗时", f"{s['总耗时(秒)']} 秒")
    st.caption(
        f"单价（元/百万 tokens）：输入 {prices.get('price_input_per_m', 0)} / "
        f"缓存命中 {prices.get('price_cached_input_per_m', 0)} / "
        f"输出 {prices.get('price_output_per_m', 0)}；"
        "费用为估算，不含免费额度与优惠，以火山方舟账单为准。")
    st.dataframe(report["rows"], width='stretch')
    st.download_button(
        "⬇️ 下载每单成本报告 CSV",
        report_to_csv(report).encode("utf-8-sig"),
        file_name=job.get("report_csv_name") or "每单成本报告.csv",
        mime="text/csv", key=f"{key_prefix}_report_csv_dl",
    )


# ======================================================================
# 图纸翻译后台任务
# ======================================================================
def _worker(job: dict, cfg: dict, gh_token: str, gh_repo: str) -> None:
    new_terms_all = {}
    glossary_filtered_all = []
    shared = dict(job.get("shared_gloss") or {})
    total_n = max(1, len(job["queue"]))
    job.setdefault("failures", [])
    for i, item in enumerate(job["queue"]):
        fname = item["name"]
        src_path = item["path"]
        _file_t0 = time.time()
        base = i / total_n
        span = 1.0 / total_n
        _dwg_tmp_dir = None
        try:
            if job.get("stop"):
                raise _StopTranslation()
            job["msg"] = f"正在处理 {fname} …（{i + 1}/{len(job['queue'])}）"
            job["progress"] = base
            suffix = validate_config(cfg)["output_suffix"]
            stem, ext = os.path.splitext(fname)
            orig_ext = ext.lower()

            if ext.lower() == ".dwg":
                job["msg"] = f"正在把 {fname} 从 DWG 转成 DXF …"

                def _conv_cb(msg, frac=None):
                    if job.get("stop"):
                        raise _StopTranslation()
                    job["msg"] = msg
                    if frac is not None:
                        job["progress"] = min(
                            1.0, base + span * 0.15 * max(0.0, min(1.0, float(frac))))

                src_path = convert_dwg_to_dxf(src_path, progress=_conv_cb)
                _dwg_tmp_dir = os.path.dirname(src_path)
                ext = ".dxf"

            os.makedirs(RUN_DIR, exist_ok=True)
            out_path = os.path.join(RUN_DIR, f"{stem}{suffix}{ext}")

            cache_file = cfg["cache_path"]
            old_cache = {}
            if os.path.isfile(cache_file):
                try:
                    with open(cache_file, encoding="utf-8") as f:
                        old_cache = json.load(f)
                except Exception:
                    old_cache = {}

            def _cb(msg, frac=None):
                if job.get("stop"):
                    raise _StopTranslation()
                job["msg"] = msg
                if frac is not None:
                    job["progress"] = min(1.0, base + span * max(0.0, min(1.0, float(frac))))

            t0 = time.time()
            qa_cfg = dict(cfg)
            _mb = (cfg.get("cad_manual_boxes") or {}).get(fname)
            _rects_mb = _mb.get("rects") if isinstance(_mb, dict) else None
            if isinstance(_mb, dict) and isinstance(_rects_mb, (list, tuple)) and len(_rects_mb) > 0:
                qa_cfg["cad_manual_box"] = {"layout": _mb.get("layout"), "rects": list(_rects_mb)}
            elif isinstance(_mb, dict) and _mb.get("rect"):
                qa_cfg["cad_manual_box"] = {"layout": _mb.get("layout"), "rects": [_mb.get("rect")]}
            else:
                qa_cfg.pop("cad_manual_box", None)
            _pb = (cfg.get("pdf_manual_boxes") or {}).get(fname)
            if isinstance(_pb, dict) and isinstance(_pb.get("norm"), (list, tuple)) and len(_pb.get("norm")) > 0:
                qa_cfg["pdf_manual_boxes"] = list(_pb["norm"])
            elif isinstance(_pb, (list, tuple)) and len(_pb) > 0:
                qa_cfg["pdf_manual_boxes"] = list(_pb)
            else:
                qa_cfg.pop("pdf_manual_boxes", None)
            qa, logs = process_file(src_path, out_path, qa_cfg, progress_cb=_cb)
            if job.get("stop"):
                raise _StopTranslation()
            job["progress"] = min(1.0, base + span)

            # 自动把这次新翻出的短术语并入共享术语表（仅英译中，用户可取消共享）
            # 入库前经 glossary_filter 过滤：只收通用术语，位号/尺寸/编号/
            # 路径/长句/专名等客户专属词条不入库，并记录过滤统计
            new_terms = {}
            glossary_filtered = []
            if cfg.get("direction", "en2zh") == "en2zh" and job.get("share_glossary", True):
                try:
                    with open(cache_file, encoding="utf-8") as f:
                        new_cache = json.load(f)
                    diff = {k: v for k, v in new_cache.items() if v and old_cache.get(k) != v}
                    new_terms, glossary_filtered = auto_add_glossary_with_report(
                        diff, GLOSS_AUTO_PATH)
                    for k, v in new_terms.items():
                        if k not in shared:
                            shared[k] = v
                    if new_terms:
                        new_terms_all.update(new_terms)
                    if glossary_filtered:
                        glossary_filtered_all.extend(glossary_filtered)
                except Exception:
                    pass

            # 视觉审核小 Agent（翻译完成后自动审核 + 微调修复）
            review = None
            if cfg.get("visual_review", True):
                def _review_cb(msg, frac=None):
                    if job.get("stop"):
                        raise _StopTranslation()
                    job["msg"] = f"{fname} {msg}"
                    if frac is not None:
                        job["progress"] = min(1.0, base + span * 0.95 * max(0.0, min(1.0, float(frac))))

                try:
                    job["msg"] = f"{fname} 翻译完成，视觉审核小 Agent 正在检查版面…"
                    review = run_visual_review(
                        out_path, "", cfg, progress_cb=_review_cb,
                        fallback_render=export_dxf_to_pdf if ext.lower() == ".dxf" else None,
                    )
                except _StopTranslation:
                    raise
                except Exception as e:  # noqa: BLE001
                    review = {"score": None, "issues": [], "logs": [f"视觉审核异常：{e}"]}
            if job.get("stop"):
                raise _StopTranslation()

            elapsed = round(time.time() - t0, 1)

            compare_png = None
            chart_png = None
            if job.get("make_compare", True):
                job["msg"] = f"{fname} 翻译完成，正在生成对比图…"
                png_dir = os.path.join(RUN_DIR, f"{stem}_对比图")
                os.makedirs(png_dir, exist_ok=True)
                try:
                    if ext.lower() == ".dxf":
                        compare_png = os.path.join(png_dir, "原图vs译文.png")
                        render_dxf_compare(src_path, out_path, compare_png, width_px=1600)
                    elif ext.lower() == ".pdf":
                        compare_png = os.path.join(png_dir, "原图vs译文.png")
                        render_pdf_compare(src_path, out_path, compare_png)
                except Exception:
                    compare_png = None

                chart_png = os.path.join(png_dir, "数据对比.png")
                labels = ["待翻译", "去重唯一", "已翻译", "已落图", "无空位", "问题数"]
                values = [qa.total, qa.unique, qa.translated, qa.placed, qa.no_slot, len(qa.problems)]
                try:
                    bar_chart(labels, values, chart_png, title=f"{fname} 翻译结果统计")
                except Exception:
                    chart_png = None

            # 输出格式：CAD 文件（DXF/DWG 输入）按所选生成 DXF / DWG / PDF；PDF 输入固定输出 PDF
            outputs = []
            format_errors = []
            want = [str(x).upper() for x in (cfg.get("output_formats") or ["DXF"])]
            if orig_ext == ".pdf":
                outputs.append({"fmt": "PDF", "path": out_path})
            else:
                if "DXF" in want:
                    outputs.append({"fmt": "DXF", "path": out_path})
                if "DWG" in want:
                    job["msg"] = f"{fname} 翻译完成，正在转换成 DWG …"
                    try:
                        dwg_tmp_dir = os.path.join(RUN_DIR, "_dwg_tmp")
                        os.makedirs(dwg_tmp_dir, exist_ok=True)
                        tmp_dwg = convert_dxf_to_dwg(out_path, out_dir=dwg_tmp_dir)
                        dwg_out = os.path.join(RUN_DIR, f"{stem}{suffix}.dwg")
                        shutil.move(tmp_dwg, dwg_out)
                        outputs.append({"fmt": "DWG", "path": dwg_out})
                    except Exception as e:  # noqa: BLE001
                        format_errors.append(f"{fname} 转 DWG 失败：{e}")
                if "PDF" in want:
                    job["msg"] = f"{fname} 翻译完成，正在导出 PDF（大图约需 30~60 秒）…"
                    try:
                        pdf_out = os.path.join(RUN_DIR, f"{stem}{suffix}.pdf")
                        export_dxf_to_pdf(out_path, pdf_out)
                        outputs.append({"fmt": "PDF", "path": pdf_out})
                    except Exception as e:  # noqa: BLE001
                        format_errors.append(f"{fname} 导出 PDF 失败：{e}")
                if not outputs:
                    outputs.append({"fmt": "DXF", "path": out_path})
                    format_errors.append(f"{fname} 所选格式都转换失败，已保留 DXF 译文")

            job["results"].append({
                "name": fname, "out_path": out_path, "outputs": outputs,
                "format_errors": format_errors, "qa": qa, "logs": logs,
                "elapsed": elapsed, "compare_png": compare_png, "chart_png": chart_png,
                "new_terms": new_terms, "glossary_filtered": glossary_filtered,
                "review": review,
            })
            job["shared_gloss"] = shared
            job["new_terms_total"] = new_terms_all
            job["glossary_filtered_total"] = glossary_filtered_all
        except _StopTranslation:
            job["stopped"] = True
            break
        except Exception as e:  # noqa: BLE001
            job["error"] += f"{fname} 处理失败：{e}\n"
            job["failures"].append({"name": fname, "error": str(e),
                                    "elapsed": round(time.time() - _file_t0, 1)})
        finally:
            if _dwg_tmp_dir:
                try:
                    shutil.rmtree(_dwg_tmp_dir, ignore_errors=True)
                except Exception:
                    pass
        job["done_n"] = i + 1

    _finalize_batch(job, cfg, "翻译结果")

    if new_terms_all and not job.get("stop") and job.get("share_glossary", True):
        _save_shared_glossary_locally(shared)
        job["shared_gloss"] = shared
        if _push_shared_glossary_to_github(shared, gh_token, gh_repo):
            job["gh_synced"] = True
    job["done"] = True


# ======================================================================
# 文件翻译后台任务
# ======================================================================
def _file_worker(job: dict, cfg: dict, target_lang: str) -> None:
    total_n = max(1, len(job["queue"]))
    suffix = cfg.get("output_suffix", "_译文")
    job.setdefault("failures", [])
    for i, item in enumerate(job["queue"]):
        fname = item["name"]
        src_path = item["path"]
        _file_t0 = time.time()
        base, span = i / total_n, 1.0 / total_n
        try:
            if job.get("stop"):
                raise _StopTranslation()
            stem, ext = os.path.splitext(fname)
            out_path = os.path.join(RUN_DIR, f"{stem}{suffix}{ext.lower()}")
            job["msg"] = f"正在翻译 {fname} …（{i + 1}/{len(job['queue'])}）"
            job["progress"] = base

            def _cb(msg, frac=None):
                if job.get("stop"):
                    raise _StopTranslation()
                job["msg"] = f"{fname}：{msg}"
                if frac is not None:
                    job["progress"] = min(1.0, base + span * max(0.0, min(1.0, float(frac))))

            t0 = time.time()
            qa, logs = translate_document_file(src_path, out_path, cfg, target_lang, progress_cb=_cb)
            if job.get("stop"):
                raise _StopTranslation()
            elapsed = round(time.time() - t0, 1)
            job["progress"] = min(1.0, base + span)

            before_png = after_png = None
            if job.get("make_compare", True):
                png_dir = os.path.join(RUN_DIR, f"{stem}_文件对比图")
                os.makedirs(png_dir, exist_ok=True)
                try:
                    lx = ext.lower()
                    if lx == ".pdf":
                        import pymupdf as fitz
                        from PIL import Image
                        for tag, pth in (("before", src_path), ("after", out_path)):
                            d = fitz.open(pth)
                            if len(d):
                                pix = d[0].get_pixmap(dpi=100)
                                im = Image.frombytes("RGB" if pix.n < 4 else "RGBA",
                                                     (pix.width, pix.height), pix.samples).convert("RGB")
                                outp = os.path.join(png_dir, f"{tag}.png")
                                im.save(outp)
                                if tag == "before":
                                    before_png = outp
                                else:
                                    after_png = outp
                            d.close()
                    elif lx in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                        from PIL import Image
                        for tag, pth in (("before", src_path), ("after", out_path)):
                            im = Image.open(pth).convert("RGB")
                            im.thumbnail((1400, 1400))
                            outp = os.path.join(png_dir, f"{tag}.png")
                            im.save(outp)
                            if tag == "before":
                                before_png = outp
                            else:
                                after_png = outp
                except Exception:
                    pass

            job["results"].append({
                "name": fname, "out_path": out_path,
                "fmt": ext.lstrip(".").upper(),
                "qa": qa, "logs": logs, "elapsed": elapsed,
                "before_png": before_png, "after_png": after_png,
                "outputs": [{"fmt": ext.lstrip(".").upper(), "path": out_path}],
                "format_errors": [],
            })
        except _StopTranslation:
            job["stopped"] = True
            break
        except Exception as e:  # noqa: BLE001
            job["error"] += f"{fname} 处理失败：{e}\n"
            job["failures"].append({"name": fname, "error": str(e),
                                    "elapsed": round(time.time() - _file_t0, 1)})
        job["done_n"] = i + 1

    _finalize_batch(job, cfg, "文件翻译结果")
    job["done"] = True


# ======================================================================
# 页面主体
# ======================================================================
if project == "📐 图纸翻译":
    tab_run, tab_evidence = st.tabs(["📐 图纸翻译", "📊 实证对比"])
else:
    tab_run = st.tabs(["📄 文件翻译"])[0]
    tab_evidence = None

with tab_run:
    if project == "📐 图纸翻译":
        st.subheader("选择图纸")
        uploaded = st.file_uploader(
            "上传图纸文件（PDF / DXF / DWG，可一次选多个，也可直接拖到页面任意位置）",
            type=["pdf", "dxf", "dwg"], accept_multiple_files=True, key=DW_UPLOADER_KEY,
        )
        queue = []
        folder_path = ""
        if uploaded:
            for u in uploaded:
                safe_name = os.path.basename(u.name)
                data = u.getvalue()
                p = os.path.join(UPLOAD_DIR, safe_name)
                if not (os.path.isfile(p) and os.path.getsize(p) == len(data)):
                    with open(p, "wb") as f:
                        f.write(data)
                queue.append({"name": safe_name, "path": p})
            if st.button("🗑 清空已选文件", key="dw_clear_btn"):
                _bump_uploader("dw_uploader_nonce", "dw_uploader")
                st.rerun()
        if not queue:
            # 示例图纸 / 上次文件重跑：文件已在服务器临时目录，无需重新上传
            _preset = existing_queue(st.session_state.get("dw_preset_queue") or [])
            if _preset:
                queue = _preset
                st.info("已载入：" + "、".join(q["name"] for q in queue)
                        + "（改设置后可直接点「开始翻译」，无需重新上传）")
                if st.button("🗑 清除已载入文件", key="dw_preset_clear"):
                    st.session_state.pop("dw_preset_queue", None)
                    st.rerun()
            else:
                _c1, _c2 = st.columns(2)
                if _c1.button("🧪 试试示例图纸（暖通小图，无需自己的图纸）",
                              key="dw_sample_btn"):
                    _src = os.path.join(ROOT, "assets", SAMPLE_NAME)
                    _dst = os.path.join(UPLOAD_DIR, SAMPLE_NAME)
                    if os.path.isfile(_src):
                        shutil.copyfile(_src, _dst)
                    else:  # 资产缺失时运行时生成合成示例图兜底
                        try:
                            build_sample_drawing(_dst)
                        except Exception:
                            pass
                    if os.path.isfile(_dst):
                        st.session_state["dw_preset_queue"] = [
                            {"name": SAMPLE_NAME, "path": _dst}]
                        st.session_state["dw_pending_profession"] = SAMPLE_PROFESSION
                        st.rerun()
                    else:
                        st.warning("示例图纸文件缺失，请直接上传自己的图纸")
                _last = existing_queue(st.session_state.get("dw_last_queue") or [])
                if _last and _c2.button(
                        f"🔁 用上次文件再翻一次（{len(_last)} 个）",
                        key="dw_rerun_btn"):
                    st.session_state["dw_preset_queue"] = _last
                    st.rerun()
        if not queue and IS_LOCAL_PC:
            folder_path = st.text_input("或者读取本机文件夹", DEFAULT_FOLDER)
            if os.path.isdir(folder_path):
                suffix = validate_config(run_config)["output_suffix"]
                names = sorted(
                    f for f in os.listdir(folder_path)
                    if f.lower().endswith((".pdf", ".dxf", ".dwg"))
                    and not f.lower().endswith((f"{suffix.lower()}.pdf", f"{suffix.lower()}.dxf"))
                )
                if names:
                    chosen = st.multiselect("选择要翻译的文件", names, default=names[:1])
                    queue = [{"name": n, "path": os.path.join(folder_path, n)} for n in chosen]
                else:
                    st.warning("文件夹里没有待处理的 PDF / DXF / DWG 文件")
            else:
                st.warning(f"文件夹不存在：{folder_path}（可直接上传文件）")
        elif not queue:
            st.info("请先上传图纸文件（.dxf / .pdf / .dwg），或点上方「试试示例图纸」，"
                    "然后点「开始翻译」")

# ---------- 手动框选不翻译区域（CAD / PDF 各自独立，支持多次框选 + 手动确认） ----------
        _cad_queue = [q for q in queue if q["name"].lower().endswith((".dxf", ".dwg"))]
        _pdf_queue = [q for q in queue if q["name"].lower().endswith(".pdf")]
        _manual_boxes = st.session_state.setdefault("cad_manual_boxes", {})
        _cad_drafts = st.session_state.setdefault("cad_box_drafts", {})
        _pdf_manual_boxes = st.session_state.setdefault("pdf_manual_boxes", {})
        _pdf_drafts = st.session_state.setdefault("pdf_box_drafts", {})
        _cad_unconfirmed = False
        _pdf_unconfirmed = False

        if _cad_queue and cad_tb_mode == "skip":
            with st.expander("✏️ 手动框选不翻译区域（CAD，可多次框选 + 手动确认）", expanded=True):
                st.caption("在预览图上每拖一次就新增一个「不翻译区域」，可框多个（例如右侧图签 + 底部说明各框一个）。"
                           "框完后必须点「✅ 确认框选」才生效，未确认不会应用；不框选时按左侧「右侧图框宽度占比」自动识别。"
                           "手动框选优先，且只对当前选中的这张图纸生效。")
                if len(_cad_queue) > 1:
                    _box_target = st.selectbox("选择要框选的图纸", [q["name"] for q in _cad_queue],
                                               key="cad_box_target_w2")
                    _box_q = next(q for q in _cad_queue if q["name"] == _box_target)
                else:
                    _box_q = _cad_queue[0]
                _fname = _box_q["name"]
                _sig = _cad_file_sig(_box_q["path"])
                if _cad_drafts.get(_fname) and _cad_drafts[_fname].get("sig") != _sig:
                    _cad_drafts.pop(_fname, None)
                if _manual_boxes.get(_fname) and _manual_boxes[_fname].get("sig") != _sig:
                    _manual_boxes.pop(_fname, None)
                _meta = None
                _meta_path = os.path.join(RUN_DIR, "_cad_box_preview", _sig, "meta.json")
                if os.path.isfile(_meta_path):
                    try:
                        with open(_meta_path, encoding="utf-8") as f:
                            _meta = json.load(f)
                        if not (_meta and os.path.isfile(_meta.get("png_path", ""))):
                            _meta = None
                    except Exception:
                        _meta = None
                if _meta is None:
                    st.caption("想要精确框选就先生成预览图；不想框选可以直接点「开始翻译」，系统会按自动识别处理。")
                    if st.button("🖼 生成预览图并手动框选（仅首次需要渲染，约 20~60 秒）",
                                 key=f"cad_box_gen_{_sig}"):
                        try:
                            with st.spinner("正在生成图纸预览图（首次需要渲染整张图，约 20~60 秒）…"):
                                _meta = _build_cad_preview(_box_q, _sig)
                        except Exception as _pe:
                            _meta = None
                            st.warning(f"预览图生成失败：{_pe}。也可以不框选，直接按自动识别翻译。")
                        if _meta:
                            st.rerun()
                _draft_obj = _cad_drafts.get(_fname)
                _draft_norm = _norm_boxes_clean(_draft_obj.get("norm")) if (_draft_obj and _draft_obj.get("sig") == _sig) else []
                _draft_exists = bool(_draft_obj and _draft_obj.get("sig") == _sig)
                _conf_obj = _manual_boxes.get(_fname)
                _confirmed_norm = _norm_boxes_clean(_conf_obj.get("norm")) if _conf_obj else []
                _show_boxes = _draft_norm if _draft_exists else _confirmed_norm
                if _meta and cad_bbox_component is not None:
                    try:
                        with open(_meta["png_path"], "rb") as _pf:
                            _b64 = base64.b64encode(_pf.read()).decode("ascii")
                        _comp_key = f"cad_box_comp_{_sig}"
                        _val = cad_bbox_component(
                            image="data:image/png;base64," + _b64,
                            boxes=_show_boxes,
                            key=_comp_key, default=None,
                        )
                        if isinstance(_val, dict) and _val.get("action") in ("draft", "confirm"):
                            _arr = _norm_boxes_clean(_val.get("boxes"))
                            _cad_drafts[_fname] = {"sig": _sig, "norm": _arr}
                            _draft_norm = _arr
                            _draft_exists = True
                            if _val.get("action") == "confirm":
                                if _arr:
                                    _rects = _norm_boxes_to_rects(_arr, _meta)
                                    _manual_boxes[_fname] = {
                                        "sig": _sig, "layout": _meta["layout"],
                                        "rects": _rects, "norm": _arr,
                                    }
                                    _confirmed_norm = _arr
                                else:
                                    _manual_boxes.pop(_fname, None)
                                    _confirmed_norm = []
                        _draft_now = (_norm_boxes_clean(_cad_drafts.get(_fname, {}).get("norm"))
                                      if (_fname in _cad_drafts and _cad_drafts[_fname].get("sig") == _sig)
                                      else _confirmed_norm)
                        _confirmed_now = (_norm_boxes_clean(_manual_boxes.get(_fname, {}).get("norm"))
                                          if _manual_boxes.get(_fname) else [])
                        _cad_unconfirmed = (_fname in _cad_drafts
                                            and _boxes_key(_draft_now) != _boxes_key(_confirmed_now))
                        if _confirmed_now and not _cad_unconfirmed:
                            st.success(f"✅ 已确认 {len(_confirmed_now)} 个不翻译区域（布局：{_manual_boxes[_fname].get('layout', '')}），"
                                       f"框内文字不翻译；仅对「{_fname}」生效。")
                        elif _cad_unconfirmed:
                            st.warning(f"⚠️ 已画 {len(_draft_now)} 个区域但尚未确认：请点预览图下方绿色「✅ 确认框选」后才生效"
                                       "（未确认时「开始翻译」按钮暂不可点）。")
                        elif _fname in _cad_drafts and not _confirmed_now:
                            st.caption("当前没有已确认的框选区域：不框选时按左侧比例自动识别右侧图框。")
                    except Exception as _ce:
                        st.caption(f"框选组件加载失败（不影响翻译，将使用自动识别）：{_ce}")
                elif cad_bbox_component is None:
                    st.caption("框选组件不可用，将使用自动识别。")
        elif _cad_queue and cad_tb_mode == "translate":
            st.caption("当前设置为「翻译右侧图框（整张图都翻）」，手动框选不生效；如需框选请先在左侧选择「不翻译右侧图框」。")

        # ---------- PDF 手动框选不翻译区域（可多次框选 + 手动确认） ----------
        if _pdf_queue:
            with st.expander("✏️ 手动框选不翻译区域（PDF，可多次框选 + 手动确认）", expanded=True):
                st.caption("在 PDF 第一页预览图上每拖一次就新增一个「不翻译区域」，可框多个；框完后必须点「✅ 确认框选」才生效。"
                           "框选位置会按相同比例应用到这份 PDF 的每一页（适合每页版式一致的图纸）。"
                           "不框选时仍按左侧 PDF 设置（识别宽度范围 / 图签规则）自动处理。")
                if len(_pdf_queue) > 1:
                    _pdf_target = st.selectbox("选择要框选的 PDF", [q["name"] for q in _pdf_queue],
                                               key="pdf_box_target_w")
                    _pdf_q = next(q for q in _pdf_queue if q["name"] == _pdf_target)
                else:
                    _pdf_q = _pdf_queue[0]
                _pfname = _pdf_q["name"]
                _psig = _cad_file_sig(_pdf_q["path"])
                if _pdf_drafts.get(_pfname) and _pdf_drafts[_pfname].get("sig") != _psig:
                    _pdf_drafts.pop(_pfname, None)
                if _pdf_manual_boxes.get(_pfname) and _pdf_manual_boxes[_pfname].get("sig") != _psig:
                    _pdf_manual_boxes.pop(_pfname, None)
                _pmeta = None
                _pmeta_path = os.path.join(RUN_DIR, "_pdf_box_preview", _psig, "meta.json")
                if os.path.isfile(_pmeta_path):
                    try:
                        with open(_pmeta_path, encoding="utf-8") as f:
                            _pmeta = json.load(f)
                        if not (_pmeta and os.path.isfile(_pmeta.get("png_path", ""))):
                            _pmeta = None
                    except Exception:
                        _pmeta = None
                if _pmeta is None:
                    st.caption("想要精确框选就先生成第一页预览图（只需几秒）；不想框选可以直接点「开始翻译」。")
                    if st.button("🖼 生成 PDF 第一页预览并手动框选", key=f"pdf_box_gen_{_psig}"):
                        try:
                            with st.spinner("正在渲染 PDF 第一页预览…"):
                                _pmeta = _build_pdf_preview(_pdf_q, _psig)
                        except Exception as _pe:
                            _pmeta = None
                            st.warning(f"PDF 预览图生成失败：{_pe}。也可以不框选，直接按自动处理翻译。")
                        if _pmeta:
                            st.rerun()
                _pdraft_obj = _pdf_drafts.get(_pfname)
                _pdraft_norm = _norm_boxes_clean(_pdraft_obj.get("norm")) if (_pdraft_obj and _pdraft_obj.get("sig") == _psig) else []
                _pdraft_exists = bool(_pdraft_obj and _pdraft_obj.get("sig") == _psig)
                _pconf_obj = _pdf_manual_boxes.get(_pfname)
                _pconfirmed_norm = _norm_boxes_clean(_pconf_obj.get("norm")) if _pconf_obj else []
                _pshow_boxes = _pdraft_norm if _pdraft_exists else _pconfirmed_norm
                if _pmeta and cad_bbox_component is not None:
                    try:
                        with open(_pmeta["png_path"], "rb") as _pf:
                            _pb64 = base64.b64encode(_pf.read()).decode("ascii")
                        _pcomp_key = f"pdf_box_comp_{_psig}"
                        _pval = cad_bbox_component(
                            image="data:image/png;base64," + _pb64,
                            boxes=_pshow_boxes,
                            key=_pcomp_key, default=None,
                        )
                        if isinstance(_pval, dict) and _pval.get("action") in ("draft", "confirm"):
                            _parr = _norm_boxes_clean(_pval.get("boxes"))
                            _pdf_drafts[_pfname] = {"sig": _psig, "norm": _parr}
                            _pdraft_norm = _parr
                            _pdraft_exists = True
                            if _pval.get("action") == "confirm":
                                if _parr:
                                    _pdf_manual_boxes[_pfname] = {"sig": _psig, "norm": _parr}
                                    _pconfirmed_norm = _parr
                                else:
                                    _pdf_manual_boxes.pop(_pfname, None)
                                    _pconfirmed_norm = []
                        _pdraft_now = (_norm_boxes_clean(_pdf_drafts.get(_pfname, {}).get("norm"))
                                       if (_pfname in _pdf_drafts and _pdf_drafts[_pfname].get("sig") == _psig)
                                       else _pconfirmed_norm)
                        _pconfirmed_now = (_norm_boxes_clean(_pdf_manual_boxes.get(_pfname, {}).get("norm"))
                                           if _pdf_manual_boxes.get(_pfname) else [])
                        _pdf_unconfirmed = (_pfname in _pdf_drafts
                                            and _boxes_key(_pdraft_now) != _boxes_key(_pconfirmed_now))
                        if _pconfirmed_now and not _pdf_unconfirmed:
                            st.success(f"✅ 已确认 {len(_pconfirmed_now)} 个不翻译区域，将应用到「{_pfname}」的每一页"
                                       f"（共 {_pmeta.get('pages', '?')} 页）。")
                        elif _pdf_unconfirmed:
                            st.warning(f"⚠️ 已画 {len(_pdraft_now)} 个区域但尚未确认：请点预览图下方绿色「✅ 确认框选」后才生效"
                                       "（未确认时「开始翻译」按钮暂不可点）。")
                        elif _pfname in _pdf_drafts and not _pconfirmed_now:
                            st.caption("当前没有已确认的框选区域：不框选时按左侧 PDF 设置自动处理。")
                    except Exception as _pce:
                        st.caption(f"PDF 框选组件加载失败（不影响翻译，将使用自动处理）：{_pce}")
                elif cad_bbox_component is None:
                    st.caption("框选组件不可用，将使用自动处理。")

        if any(q["name"].lower().endswith(".dwg") for q in queue):
            _eng, _exe = dwg_converter_status()
            if _eng:
                st.caption(f"检测到 DWG 转换引擎：{_eng}（DWG 会先自动转 DXF 再翻译）")
            else:
                st.info(
                    "已检测到 DWG 文件：点「开始翻译」后会自动准备 DWG→DXF 转换组件（仅首次）；"
                    "转换完成后自动接着翻译，不需要手动操作。")

        job = st.session_state.get("job")
        job_running = bool(job and not job.get("done"))
        if job_running:
            if st.button("🛑 停止翻译", type="secondary"):
                job["stop"] = True
            st.info(f"批量翻译进行中：{job.get('msg', '')}")
            _qn = len(job.get("queue") or [])
            st.caption(
                f"本单共 {_qn} 张，已处理 {job.get('done_n', 0)}/{_qn}，"
                f"成功 {len(job.get('results') or [])}，"
                f"失败 {len(job.get('failures') or [])}（单张失败不影响其余图纸）")
            st.progress(min(1.0, max(0.0, float(job.get("progress", 0.0)))))
            with st.expander("实时日志", expanded=True):
                st.code(job.get("msg", ""))
            time.sleep(0.4)
            st.rerun()

        _missing_prof = not profession.strip()
        _box_pending = bool(_cad_unconfirmed or _pdf_unconfirmed)
        if _box_pending:
            st.warning("⚠️ 检测到已画框但尚未点「✅ 确认框选」的区域，请先到上方框选预览图下点确认（或清空框选）后再开始翻译。")
        if st.button("开始翻译", type="primary",
                     disabled=(not queue) or _missing_prof or job_running or _box_pending):
            if _missing_prof:
                st.warning("请先在左侧填写图纸专业（如给排水专业、电气专业等）")
            else:
                new_job = {
                    "queue": queue, "msg": "", "progress": 0.0, "done": False, "stop": False,
                    "stopped": False, "error": "", "results": [], "done_n": 0,
                    "shared_gloss": dict(shared_gloss or {}),
                    "new_terms_total": {}, "glossary_filtered_total": [],
                    "gh_synced": False,
                    "make_compare": make_compare, "zip_path": None,
                    "share_glossary": bool(share_glossary),
                }
                st.session_state["job"] = new_job
                # 保留本次文件，改设置后可「用上次文件再翻一次」免重传
                st.session_state["dw_last_queue"] = list(queue)
                st.session_state.pop("dw_preset_queue", None)
                gh_token = _secret("GITHUB_TOKEN")
                gh_repo = _secret("GITHUB_REPO") or GH_GLOSS_REPO_DEFAULT
                _send_cfg = dict(run_config)
                _boxes_to_send = {}
                for _q in queue:
                    _b = (st.session_state.get("cad_manual_boxes") or {}).get(_q["name"])
                    if isinstance(_b, dict) and _b.get("layout"):
                        if _b.get("rects"):
                            _boxes_to_send[_q["name"]] = {
                                "layout": _b["layout"], "rects": list(_b.get("rects")),
                                "norm": list(_b.get("norm") or []), "sig": _b.get("sig", ""),
                            }
                        elif _b.get("rect"):
                            _boxes_to_send[_q["name"]] = {
                                "layout": _b["layout"], "rects": [list(_b["rect"])],
                                "norm": list(_b.get("norm") or []), "sig": _b.get("sig", ""),
                            }
                _send_cfg["cad_manual_boxes"] = _boxes_to_send
                _pdf_boxes_to_send = {}
                for _q in queue:
                    _pbx = (st.session_state.get("pdf_manual_boxes") or {}).get(_q["name"])
                    if isinstance(_pbx, dict) and _pbx.get("norm"):
                        _pdf_boxes_to_send[_q["name"]] = {
                            "norm": list(_pbx["norm"]), "sig": _pbx.get("sig", ""),
                        }
                _send_cfg["pdf_manual_boxes"] = _pdf_boxes_to_send
                t = threading.Thread(target=_worker, args=(new_job, _send_cfg, gh_token, gh_repo),
                                     daemon=True)
                t.start()
                time.sleep(0.2)
                st.rerun()

        # ---------- 图纸结果展示 ----------
        job = st.session_state.get("job")
        if job:
            # 翻译结束后自动清空上传框，方便直接上传下一批新文件
            if job.get("done") and not job.get("uploader_cleared"):
                job["uploader_cleared"] = True
                _bump_uploader("dw_uploader_nonce", "dw_uploader")
                st.rerun()
            if job.get("error"):
                st.error(job["error"])
            if job.get("stopped"):
                st.warning("已停止翻译（已完成的文件结果仍可下载）")
            results = job.get("results") or []
            if job.get("done") and (results or job.get("failures")):
                _render_batch_report(job, "dw")
                if job.get("zip_path") and os.path.isfile(job["zip_path"]):
                    with open(job["zip_path"], "rb") as f:
                        st.download_button(
                            f"📦 下载全部（压缩包，共 {len(results)} 个文件）", f.read(),
                            file_name=os.path.basename(job["zip_path"]),
                            mime="application/zip", type="primary",
                        )

                if not results:
                    st.error("本批全部失败，失败原因见上方成本报告表")
                if results:
                    names = [f"{i + 1}. {r['name']}" for i, r in enumerate(results)]
                    pick = st.radio("选择要查看/下载的文件", names, index=0, horizontal=True,
                                    key=f"pick_{len(results)}")
                    idx = names.index(pick) if pick in names else 0
                    res = results[idx]
                    qa = res["qa"]
                    st.subheader(f"结果：{res['name']}（耗时 {res['elapsed']} 秒）")
                    c1, c2, c3, c4, c5, c6 = st.columns(6)
                    c1.metric("待翻译", qa.total)
                    c2.metric("去重唯一文本", qa.unique)
                    c3.metric("已翻译", qa.translated)
                    c4.metric("已落图", qa.placed)
                    c5.metric("无空位", qa.no_slot)
                    c6.metric("问题条数", len(qa.problems))

                    _usg = qa.extra.get("usage") or {}
                    if _usg:
                        st.info(
                            f"本次消耗 tokens：输入 {_usg.get('prompt_tokens', 0):,} / "
                            f"输出 {_usg.get('completion_tokens', 0):,} / "
                            f"合计 {_usg.get('total_tokens', 0):,}（API 调用 {_usg.get('api_calls', 0)} 次）；"
                            f"估算费用约 ¥{_usg.get('cost_rmb', 0):.4f}"
                        )

                    # 视觉审核小 Agent 结果
                    rv = res.get("review")
                    if rv:
                        st.markdown("### 👁 视觉审核小 Agent")
                        st.caption("说明：不调用本机 CAD。审核流程 = 程序内置渲染器生成预览图 + DXF 几何检测（重叠/越界/真乱码）+ 视觉模型看版面；"
                                   "预览用程序字体，和 AutoCAD 字体显示可能有差异，CAD 里显示正常就说明翻译没问题。"
                                   "自动微调只修几何检测确认的译文重叠/越界，不会因为预览字体外观去改译文。")
                        rc1, rc2, rc3 = st.columns(3)
                        if rv.get("score") is not None:
                            rc1.metric("版面评分", f"{rv['score']} / 100")
                        else:
                            rc1.metric("版面评分", "—")
                        rc2.metric("发现问题", len(rv.get("issues") or []))
                        rc3.metric("自动微调修复", f"{rv.get('fixed', 0)} 处")
                        if rv.get("summary"):
                            st.success(f"审核总评：{rv['summary']}")
                        _r_issues = rv.get("issues") or []
                        if _r_issues:
                            sev_cn = {"high": "🔴 严重", "medium": "🟠 中等", "low": "🟡 轻微"}
                            lines = []
                            for k, it in enumerate(_r_issues[:15], 1):
                                sev = sev_cn.get(it.get("severity", "low"), "🟡 轻微")
                                loc = f"（{it.get('location')}）" if it.get("location") else ""
                                sug = f" → 建议：{it['suggestion']}" if it.get("suggestion") else ""
                                lines.append(f"{k}. {sev}{loc} {it.get('description', '')}{sug}")
                            st.markdown("**审核问题清单**")
                            st.write("\n".join(lines))
                        else:
                            st.info("视觉审核未发现明显版面问题。")
                        if rv.get("fixed"):
                            with st.expander(f"自动微调详情（{rv['fixed']} 处）"):
                                st.write("\n".join(f"- {x}" for x in (rv.get("fix_log") or [])[:50]))
                        img_cols = []
                        if rv.get("after_png") and os.path.isfile(rv["after_png"]):
                            st.markdown("**自动修复后的译文预览**")
                            st.image(rv["after_png"], width='stretch')
                        elif rv.get("before_png") and os.path.isfile(rv["before_png"]):
                            st.markdown("**审核预览**")
                            st.image(rv["before_png"], width='stretch')
                        if rv.get("annotated_png") and os.path.isfile(rv["annotated_png"]):
                            st.markdown("**问题位置标注图（红框编号对应问题清单）**")
                            st.image(rv["annotated_png"], width='stretch')
                        with st.expander("视觉审核日志"):
                            st.code("\n".join(rv.get("logs") or []))

                    if res.get("compare_png") and os.path.isfile(res["compare_png"]):
                        st.markdown("**原图 vs 译文图（左侧原文，右侧红色为新增译文）**")
                        st.image(res["compare_png"], width='stretch')
                    if res.get("chart_png") and os.path.isfile(res["chart_png"]):
                        st.markdown("**本次翻译数据统计**")
                        st.image(res["chart_png"], width=800)
                    if qa.problems:
                        st.markdown("**问题清单（待人工复核）**")
                        st.write("\n".join(f"- {p}" for p in qa.problems))
                    if qa.extra.get("missed_total"):
                        st.warning(f"有 {qa.extra['missed_total']} 处没落译文（下面红框就是漏翻位置，方便人工复核）")
                        for _mp in qa.extra.get("missed_overview", []):
                            if os.path.isfile(_mp):
                                st.image(_mp, width='stretch')
                        for _c in qa.extra.get("missed_crops", [])[:6]:
                            if os.path.isfile(_c.get("path", "")):
                                st.image(_c["path"], caption=_c.get("text", ""), width=600)
                    _filtered = res.get("glossary_filtered") or []
                    if res.get("new_terms") or _filtered:
                        _ftxt = format_rejection_summary(_filtered)
                        with st.expander(
                                f"共享词库：入库 {len(res.get('new_terms') or {})} 条通用术语"
                                + (f"，防外泄{_ftxt}" if _ftxt else "")
                                + "（下一次翻译自动生效）"):
                            if res.get("new_terms"):
                                st.write("\n".join(
                                    f"- {k} = {v}" for k, v in res["new_terms"].items()))
                            if _filtered:
                                st.caption("以下词条像客户专属信息，已自动过滤、未入库：")
                                st.write("\n".join(
                                    f"- {r['src']}（{r['reason']}）" for r in _filtered[:30]))
                        if job.get("gh_synced"):
                            st.caption("本次新增通用术语已写回 GitHub 共享词库，全公司下次打开都能复用省 token")
                        elif res.get("new_terms"):
                            st.caption("想让全公司共享新增术语：在 Streamlit Secrets 里配置 GITHUB_TOKEN 即可自动写回仓库")
                    with st.expander("处理日志"):
                        st.code("\n".join(res["logs"]))

                    _table = qa.extra.get("translation_table") or []
                    if _table:
                        _stats = qa.extra.get("stats") or {}
                        with st.expander(f"原文 → 译文对照表（含跳过清单，共 {len(_table)} 处）"):
                            if _stats:
                                st.caption("统计对齐：" + " + ".join(
                                    f"{k} {v}" for k, v in sorted(
                                        _stats.items(), key=lambda kv: -kv[1])))
                            st.dataframe(_table, width='stretch', height=360)
                            st.download_button(
                                "⬇️ 下载对照表 CSV（含跳过原因）",
                                rows_to_csv(_table).encode("utf-8-sig"),
                                file_name=f"{os.path.splitext(res['name'])[0]}_对照表.csv",
                                mime="text/csv", key=f"dl_table_{idx}_{len(results)}",
                            )

                    st.markdown("**下载译文**")
                    for i, r in enumerate(results):
                        outs = r.get("outputs") or []
                        if not outs and r.get("out_path"):
                            outs = [{"fmt": os.path.splitext(r["out_path"])[1].lstrip(".").upper(),
                                     "path": r["out_path"]}]
                        for j, o in enumerate(outs):
                            p = o.get("path", "")
                            if not p or not os.path.isfile(p):
                                continue
                            fmt = str(o.get("fmt") or "").upper()
                            mime = {"PDF": "application/pdf", "DWG": "application/acad",
                                    "DXF": "application/dxf"}.get(fmt, "application/octet-stream")
                            with open(p, "rb") as f:
                                st.download_button(
                                    f"⬇️ 下载：{r['name']}（{fmt} 翻译版）", f.read(),
                                    file_name=os.path.basename(p), mime=mime,
                                    key=f"dl_{i}_{j}_{len(results)}",
                                )
                        for _fe in (r.get("format_errors") or []):
                            st.warning(_fe)

    else:
        # ==============================================================
        # 文件翻译页面
        # ==============================================================
        st.subheader("选择文件")
        uploaded_files = st.file_uploader(
            "上传 Word / Excel / PDF / 图片（可一次选多个，也可直接拖到页面任意位置）",
            type=["docx", "xlsx", "pdf", "png", "jpg", "jpeg", "webp", "bmp"],
            accept_multiple_files=True, key=FILE_UPLOADER_KEY,
        )
        fqueue = []
        if uploaded_files:
            for u in uploaded_files:
                safe_name = os.path.basename(u.name)
                data = u.getvalue()
                p = os.path.join(UPLOAD_DIR, "files_" + safe_name)
                os.makedirs(UPLOAD_DIR, exist_ok=True)
                if not (os.path.isfile(p) and os.path.getsize(p) == len(data)):
                    with open(p, "wb") as f:
                        f.write(data)
                fqueue.append({"name": safe_name, "path": p})
            if st.button("🗑 清空已选文件", key="file_clear_btn"):
                _bump_uploader("file_uploader_nonce", "file_uploader")
                st.rerun()
        else:
            st.info("请先上传文件（.docx / .xlsx / .pdf / 图片），上传后点「开始翻译文件」")

        fjob = st.session_state.get("file_job")
        fjob_running = bool(fjob and not fjob.get("done"))
        if fjob_running:
            if st.button("🛑 停止翻译", type="secondary", key="file_stop_btn"):
                fjob["stop"] = True
            st.info(f"文件翻译进行中：{fjob.get('msg', '')}")
            st.progress(min(1.0, max(0.0, float(fjob.get("progress", 0.0)))))
            with st.expander("实时日志", expanded=True):
                st.code(fjob.get("msg", ""))
            time.sleep(0.4)
            st.rerun()

        if st.button("开始翻译文件", type="primary",
                     disabled=(not fqueue) or fjob_running, key="file_start_btn"):
            new_fjob = {
                "queue": fqueue, "msg": "", "progress": 0.0, "done": False, "stop": False,
                "stopped": False, "error": "", "results": [], "done_n": 0,
                "make_compare": file_make_compare, "zip_path": None,
            }
            st.session_state["file_job"] = new_fjob
            t = threading.Thread(target=_file_worker, args=(new_fjob, dict(file_cfg), target_lang),
                                 daemon=True)
            t.start()
            time.sleep(0.2)
            st.rerun()

        fjob = st.session_state.get("file_job")
        if fjob:
            if fjob.get("done") and not fjob.get("uploader_cleared"):
                fjob["uploader_cleared"] = True
                _bump_uploader("file_uploader_nonce", "file_uploader")
                st.rerun()
            if fjob.get("error"):
                st.error(fjob["error"])
            if fjob.get("stopped"):
                st.warning("已停止翻译（已完成的文件结果仍可下载）")
            fres = fjob.get("results") or []
            if fjob.get("done") and (fres or fjob.get("failures")):
                _render_batch_report(fjob, "file")
                if fjob.get("zip_path") and os.path.isfile(fjob["zip_path"]):
                    with open(fjob["zip_path"], "rb") as f:
                        st.download_button(
                            f"📦 下载全部（压缩包，共 {len(fres)} 个文件）", f.read(),
                            file_name=os.path.basename(fjob["zip_path"]),
                            mime="application/zip", type="primary", key="file_zip_dl",
                        )
                if not fres:
                    st.error("本批全部失败，失败原因见上方成本报告表")
                if fres:
                    fnames = [f"{i + 1}. {r['name']}" for i, r in enumerate(fres)]
                    fpick = st.radio("选择要查看/下载的文件", fnames, index=0, horizontal=True,
                                     key=f"file_pick_{len(fres)}")
                    fidx = fnames.index(fpick) if fpick in fnames else 0
                    r = fres[fidx]
                    qa = r["qa"]
                    st.subheader(f"结果：{r['name']}（耗时 {r['elapsed']} 秒）")
                    c1, c2, c3, c4 = st.columns(4)
                    c1.metric("待翻译片段", qa.total)
                    c2.metric("去重唯一文本", qa.unique)
                    c3.metric("已翻译", qa.translated)
                    c4.metric("问题条数", len(qa.problems))
                    _usg = qa.extra.get("usage") or {}
                    if _usg:
                        st.info(
                            f"本次消耗 tokens：输入 {_usg.get('prompt_tokens', 0):,} / "
                            f"输出 {_usg.get('completion_tokens', 0):,} / "
                            f"合计 {_usg.get('total_tokens', 0):,}（API 调用 {_usg.get('api_calls', 0)} 次）；"
                            f"估算费用约 ¥{_usg.get('cost_rmb', 0):.4f}"
                        )
                    if r.get("before_png") and r.get("after_png") and \
                            os.path.isfile(r["before_png"]) and os.path.isfile(r["after_png"]):
                        st.markdown("**原文 vs 译文（左：原文，右：译文）**")
                        pc1, pc2 = st.columns(2)
                        with pc1:
                            st.image(r["before_png"], caption="原文", width='stretch')
                        with pc2:
                            st.image(r["after_png"], caption="译文", width='stretch')
                    elif os.path.splitext(r["name"])[1].lower() in (".docx", ".xlsx"):
                        st.caption("Word / Excel 已保留原格式直接输出，下载后用 Office 打开查看；"
                                   "字体、表格、图片、公式均保持原样。")
                    if qa.problems:
                        st.markdown("**问题清单（待人工复核）**")
                        st.write("\n".join(f"- {p}" for p in qa.problems[:30]))
                    with st.expander("处理日志"):
                        st.code("\n".join(r["logs"]))

                    st.markdown("**下载译文**")
                    for i, rr in enumerate(fres):
                        for j, o in enumerate(rr.get("outputs") or []):
                            p = o.get("path", "")
                            if not p or not os.path.isfile(p):
                                continue
                            ext = os.path.splitext(p)[1].lower()
                            mime = {
                                ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
                                ".jpeg": "image/jpeg", ".webp": "image/webp", ".bmp": "image/bmp",
                            }.get(ext, "application/octet-stream")
                            with open(p, "rb") as f:
                                st.download_button(
                                    f"⬇️ 下载：{rr['name']}（{rr.get('fmt', '')} 译文）", f.read(),
                                    file_name=os.path.basename(p), mime=mime,
                                    key=f"file_dl_{i}_{j}_{len(fres)}",
                                )

# ======================================================================
# 图纸项目：实证对比
# ======================================================================
if tab_evidence is not None:
    with tab_evidence:
        st.subheader("真实图纸实证对比（Drawing1.dxf）")
        report_path = os.path.join(EVIDENCE_DIR, "report.json")

        def _ev(p: str) -> str:
            if p and os.path.isfile(p):
                return p
            if p:
                alt = os.path.join(EVIDENCE_DIR, os.path.basename(p.replace("\\", "/")))
                if os.path.isfile(alt):
                    return alt
            return ""

        if not os.path.isfile(report_path):
            st.info("还没有实证数据。运行 python run_real_bench.py 后会生成对比图和报告。")
        else:
            with open(report_path, encoding="utf-8") as f:
                report = json.load(f)
            old, new = report.get("old", {}), report.get("new", {})
            a, b, c, d = st.columns(4)
            a.metric("旧脚本待翻译", old.get("待翻译条数", "-"))
            b.metric("新代码待翻译", new.get("待翻译条数", "-"))
            c.metric("旧脚本送 API", old.get("实际送API条数", "-"))
            d.metric("新代码送 API（去重）", new.get("实际送API条数", "-"))
            images = report.get("images", {})
            chart_p = _ev(images.get("chart", ""))
            if chart_p:
                st.markdown("**优化前后数据对比**")
                st.image(chart_p, width=900)
            qa = report.get("qa", {})
            st.markdown("**本次翻译 QA 结果**")
            st.json({k: v for k, v in qa.items() if k != "问题清单"})
            if qa.get("问题清单"):
                st.markdown("**问题清单**")
                st.write("\n".join(f"- {p}" for p in qa["问题清单"]))
            full_p = _ev(images.get("full", ""))
            if full_p:
                st.markdown("**全图对比（左：原文，右：译文，红色为新增中文）**")
                st.image(full_p, width='stretch')
            crops = images.get("crops", {})
            titles = {
                "crop_table": "局部放大：管口尺寸表",
                "crop_notes": "局部放大：制造/运输/安装说明",
                "crop_tolerance": "局部放大：公差表",
            }
            for key, png in crops.items():
                p = _ev(png)
                if p:
                    st.markdown(f"**{titles.get(key, key)}**")
                    st.image(p, width='stretch')
