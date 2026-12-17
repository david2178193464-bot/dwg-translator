# -*- coding: utf-8 -*-
"""Streamlit 网页界面：工程图纸翻译（PDF / DXF），带前后对比图与数据对比。

启动：双击「启动翻译工具.bat」，或命令行：
    streamlit run app.py
"""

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
    DEFAULT_CONFIG, auto_add_glossary, compare_bar_chart, convert_dwg_to_dxf,
    convert_dxf_to_dwg, dwg_converter_status, export_dxf_to_pdf, process_file,
    render_dxf_compare, render_pdf_compare, validate_config,
)
from dwg_translator.preview import bar_chart

ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(ROOT, "output")
EVIDENCE_DIR = os.path.join(OUTPUT_DIR, "evidence")
DEFAULT_FOLDER = r"D:\沙特项目\奇迪亚\cad"
SHARED_GLOSS_PATH = os.path.join(ROOT, "glossary_shared.json")
GH_GLOSS_REPO_DEFAULT = "david2178193464-bot/dwg-translator"
ZIP_MIN_FILES = 5

st.set_page_config(page_title="工程图纸翻译工具", layout="wide")


def _author_img_tag() -> str:
    """作者名后的小图（转成 base64 内联，本地/云端都能显示）。"""
    import base64
    p = os.path.join(ROOT, "assets", "author.jpg")
    b64 = ""
    try:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
    except Exception:
        # 云端仓库里二进制图片改用文本 base64 存放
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
    "color:rgb(49,51,63);white-space:nowrap'>工程图纸翻译工具（PDF / DXF）</span>"
    "<span style='display:inline-flex;align-items:center;white-space:nowrap'>"
    "<span style='font-size:2.75rem;font-weight:700;line-height:1.2;"
    "color:rgb(49,51,63)'>作者：DavidWei</span>"
    f"{_author_img_tag()}</span></div>",
    unsafe_allow_html=True,
)
st.caption("本地运行 · 原文不改 · 译文叠加独立图层 · 自动 QA 校验")

# 全页面拖放：把文件拖到页面任意位置都直接交给上传框（Streamlit 原生只支持拖到上传框上）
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
    overlay.textContent = '松开鼠标即可上传图纸';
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
        var inputs = doc.querySelectorAll('input[type=file]');
        if (!inputs.length) return;
        var input = inputs[0];
        var dt = new DataTransfer();
        for (var i = 0; i < files.length; i++) dt.items.add(files[i]);
        input.files = dt.files;
        input.dispatchEvent(new Event('change', {bubbles: true}));
      } catch (err) {}
    });

    // 上传框界面文字改成中文（Streamlit 自带英文文案：Upload / Browse files / 200MB per file）
    var zhMap = [
      ['Drag and drop files here', '将文件拖到此处'],
      ['Drag and drop file here', '将文件拖到此处'],
      ['Drag and drop', '拖放文件到此处'],
      ['Browse files', '选择文件'],
      ['Upload', '上传图纸'],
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
            n.nodeValue = t.replace(/Limit\s+/i, '').replace('200MB per file',
              '单个文件最大 200MB').replace(/[•·]\s*PDF,\s*DXF,\s*DWG/i,
              ' • 支持 PDF / DXF / DWG');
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
    """从 Streamlit Cloud 的 Secrets 读取配置（本地没有 secrets 时返回空）。"""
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
    """把共享术语表写回 GitHub 仓库 glossary_shared.json，让所有用户下次打开都能用到。
    需要在 Streamlit Secrets 配置 GITHUB_TOKEN（有该仓库 contents 写权限的 PAT）。"""
    if not token:
        return False
    try:
        import base64
        import requests
        repo = (repo or GH_GLOSS_REPO_DEFAULT).strip().strip("/")
        url = f"https://api.github.com/repos/{repo}/contents/glossary_shared.json"
        headers = {"Authorization": f"Bearer {token}",
                   "Accept": "application/vnd.github+json"}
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

# 云端（Streamlit Community Cloud）没有本地 D 盘：输出写固定临时目录；本机仍写 output/
IS_LOCAL_PC = os.name == "nt" and os.path.isdir(DEFAULT_FOLDER)
RUN_DIR = OUTPUT_DIR if IS_LOCAL_PC else os.path.join(tempfile.gettempdir(), "dwg_translator_run")
os.makedirs(RUN_DIR, exist_ok=True)
# 上传副本放系统临时目录，同名覆盖不累积；启动时清掉 24 小时前的旧副本。
# （之前放项目 output/uploads 且带时间戳，页面每刷新一次就复制一份，会把 C 盘塞满）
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


with st.sidebar:
    st.subheader("API 配置")
    api_key = st.text_input("火山方舟 API Key（每人填自己的）", type="password",
                            value=_secret("VOLC_API_KEY"),
                            placeholder="ark-xxxxxxxx-xxxx-...")
    endpoint = st.text_input("接入点 ID", value=_secret("VOLC_ENDPOINT_ID") or cfg_default["volc_endpoint_id"],
                             placeholder="ep-2026xxxxxxxx-xxxxx",
                             help="在火山方舟控制台「在线推理-接入点」里复制")
    if not api_key or not endpoint:
        st.warning("请先填写 API Key 和接入点 ID，否则无法翻译")
    if endpoint.strip().endswith("cmn5d"):
        st.warning("这个接入点返回慢、还爱带多余格式，容易一直重试卡住。"
                   "建议换成 ep-m-20260807105048-mbckx")

    st.subheader("图纸专业（必填）")
    profession = st.text_input(
        "这份图纸属于什么专业？", value="",
        placeholder="例如：给排水专业 / 电气专业 / 暖通空调专业 / 结构专业",
        help="填写图纸所属专业后，AI 会按该专业的规范术语翻译，译文更准确",
    )
    if not profession.strip():
        st.warning("请先填写图纸专业（如给排水专业、电气专业等），AI 会按该专业术语精准翻译")

    st.subheader("翻译设置")
    mode = st.selectbox(
        "译文位置", ["right", "above", "replace"],
        format_func=lambda x: {"right": "原文右侧（保留英文）", "above": "原文上方",
                               "replace": "直接替换原文（PDF 原位覆盖，版式最干净）"}[x],
    )
    batch_size = st.slider("单批翻译数量", 1, 15, int(cfg_default["max_texts_per_request"]),
                           help="一次请求翻多少条，越大请求数越少")
    concurrency = st.slider("同时并发批次数", 1, 8, int(cfg_default["concurrency"]),
                            help="多批同时发 API，速度约成倍加快；报错多就调小")
    height_ratio = st.slider("译文字号比例", 0.5, 1.2, cfg_default["font_height_ratio"], 0.05)
    text_gap = st.slider("译文与原文间距", 0.5, 10.0, float(cfg_default["text_gap"]), 0.5)
    make_compare = st.checkbox("生成对比预览图", value=True,
                               help="关闭后不渲染对比图，多文件批量翻译更快、页面更流畅")
    out_formats = st.multiselect(
        "翻译后输出格式（可多选）", ["DXF", "DWG", "PDF"], default=["DXF"],
        format_func=lambda x: {"DXF": "DXF（CAD 可编辑）", "DWG": "DWG（AutoCAD 原生格式）",
                               "PDF": "PDF（看图 / 打印）"}[x],
        help="上传 DXF / DWG 时按所选格式生成对应译文文件；上传 PDF 固定输出 PDF",
    )
    if not out_formats:
        st.caption("未选择输出格式时默认输出 DXF")

    st.subheader("PDF 识别区域 / OCR")
    cover_ratio = st.slider(
        "识别宽度范围（1 = 整页，0.95 = 左侧 95%，依次往下）", 0.40, 1.0, 1.0, 0.05,
        help="1 = 整页都翻译；0.95 = 只处理页面左侧 95% 宽度（右边 5% 不识别）")
    exclude_right = round(1.0 - cover_ratio, 2)
    title_block_only = st.checkbox(
        "右侧图签区仅翻译图名", value=True,
        help="勾选后由 AI 判断右侧图签/标题栏：只翻译图名（TITLE）、图纸说明；"
             "公司名、地址、签名、日期、比例、版本、图号、项目名等一律不翻译")
    ocr_mode = st.selectbox(
        "PDF 文字识别方式", ["auto", "force", "off"],
        format_func=lambda x: {
            "auto": "自动（文字层缺失时才 OCR）",
            "force": "强制整页 OCR（CAD 导出/扫描件抓不到字时选这个）",
            "off": "关闭 OCR",
        }[x],
        help="第二类图纸内容全是矢量线、PDF 里没有可读文字层时，选「强制整页 OCR」",
    )
    use_ocr = ocr_mode != "off"
    ai_review = st.checkbox("翻译完 AI 复核修补漏翻条目", value=True,
                            help="对译文缺失/未通过质检的条目让 AI 重翻一遍")
    ai_plan = st.checkbox("AI 整图规划（先看整张图，决定哪些该翻）", value=True,
                          help="把整页缩略图+文字清单发给 AI：设备标注/说明/表头照常翻；"
                               "图签栏只翻图名，公司名/签名/日期/比例/纯代号跳过")

    st.subheader("DXF 图层过滤（不翻译的图层）")
    skip_text = st.text_area("每行一个图层名", height=110,
                             value="\n".join(sorted(cfg_default["skip_layers"])))

    # 共享术语表（仓库里的 glossary_shared.json，所有人共用） + 本次新增的自动术语
    shared_gloss = _load_json_dict(SHARED_GLOSS_PATH)
    GLOSS_AUTO_PATH = os.path.join(ROOT if IS_LOCAL_PC else RUN_DIR, "glossary_auto.json")
    auto_gloss = _load_json_dict(GLOSS_AUTO_PATH)

    st.subheader("术语表（可选）")
    glossary_text = st.text_area(
        "每行：英文=中文", height=130,
        value="SAFETY VALVE=安全阀\nMAN HOLE=人孔\nDUCT=管道\nSTIFFENER RING=加强环\n"
              "ADJUST RING=调整环\nEXPANSION JOINT=膨胀节\nFLANGE=法兰",
    )

    # 术语词典可视化：搜索 + 翻页浏览（手动术语 + 共享术语 + 自动累积术语）
    try:
        _manual = {}
        for _ln in glossary_text.splitlines():
            if "=" in _ln:
                _k, _v = _ln.split("=", 1)
                if _k.strip():
                    _manual[_k.strip()] = _v.strip()
        _all_gl = dict(shared_gloss or {})
        _all_gl.update(auto_gloss or {})
        _all_gl.update(_manual)
        with st.expander(f"📖 术语词典：共 {len(_all_gl)} 条（搜索 / 翻页）"):
            _q = st.text_input("搜索英文或中文", key="gloss_search",
                               placeholder="如 JOINT / 施工缝")
            _items = sorted(_all_gl.items())
            if _q.strip():
                _qq = _q.strip().lower()
                _items = [(k, v) for k, v in _items
                          if _qq in k.lower() or _qq in v.lower()]
            _per = 10
            _total_p = max(1, (len(_items) + _per - 1) // _per)
            _page = int(st.session_state.get("gloss_page", 0))
            _page = max(0, min(_page, _total_p - 1))
            _b1, _b2, _b3 = st.columns([1, 2, 1])
            if _b1.button("◀ 上一页", key="gloss_prev", disabled=_page <= 0):
                _page -= 1
                st.session_state["gloss_page"] = _page
            _b2.markdown(
                f"<div style='text-align:center;padding-top:0.4rem'>第 {_page + 1} / {_total_p} 页"
                f"（{len(_items)} 条）</div>", unsafe_allow_html=True)
            if _b3.button("下一页 ▶", key="gloss_next", disabled=_page >= _total_p - 1):
                _page += 1
                st.session_state["gloss_page"] = _page
            _chunk = _items[_page * _per:(_page + 1) * _per]
            if _chunk:
                st.markdown("\n".join(f"- **{k}** → {v}" for k, v in _chunk))
            else:
                st.write("没有匹配的术语")
    except Exception:
        pass

glossary = {}
for line in glossary_text.splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        if k.strip():
            glossary[k.strip()] = v.strip()
# 手动术语优先；共享术语、自动术语补缺
for k, v in (auto_gloss or {}).items():
    glossary.setdefault(k, v)
for k, v in (shared_gloss or {}).items():
    glossary.setdefault(k, v)

# 专业 + 图签规则一起写进给 AI 的角色说明里
_prof_text = profession.strip() or "建筑工程"
if title_block_only:
    _prof_text += ("；右侧图签/标题栏只翻译图名（TITLE / DRAWING TITLE）与图纸说明，"
                   "公司名、地址、签名、日期、比例、版本、图号、项目名一律不翻译")

# 费用单价固定在代码里，不在界面上暴露
run_config = {
    "volc_api_key": api_key,
    "volc_endpoint_id": endpoint,
    "profession": _prof_text,
    "translate_mode": mode,
    "max_texts_per_request": batch_size,
    "concurrency": concurrency,
    "font_height_ratio": height_ratio,
    "text_gap": text_gap,
    "include_block_text": True,
    "use_ocr_fallback": use_ocr,
    "ocr_mode": ocr_mode,
    "exclude_right_ratio": exclude_right,
    "ai_review": ai_review,
    "ai_plan": ai_plan,
    "output_formats": out_formats or ["DXF"],
    "price_input_per_m": cfg_default["price_input_per_m"],
    "price_output_per_m": cfg_default["price_output_per_m"],
    "skip_layers": {x.strip().upper() for x in skip_text.splitlines() if x.strip()},
    "glossary": glossary,
    # 本机：复用项目根目录的翻译缓存；云端：写固定临时目录（多次 rerun 不丢）
    "cache_path": (os.path.join(ROOT, "translate_cache.json") if IS_LOCAL_PC
                   else os.path.join(RUN_DIR, "translate_cache.json")),
}

tab_run, tab_evidence = st.tabs(["📐 图纸翻译", "📊 实证对比"])


class _StopTranslation(Exception):
    """用户点击「停止翻译」时抛出，用于中断当前任务。"""


def _worker(job: dict, cfg: dict, gh_token: str, gh_repo: str) -> None:
    """后台线程里跑翻译任务：rerun / 误触左侧选项不会打断它，只有「停止翻译」才会停。"""
    new_terms_all = {}
    shared = dict(job.get("shared_gloss") or {})
    total_n = max(1, len(job["queue"]))
    for i, item in enumerate(job["queue"]):
        fname = item["name"]
        src_path = item["path"]
        base = i / total_n
        span = 1.0 / total_n
        try:
            if job.get("stop"):
                raise _StopTranslation()
            job["msg"] = f"正在处理 {fname} …（{i + 1}/{len(job['queue'])}）"
            job["progress"] = base
            suffix = validate_config(cfg)["output_suffix"]
            stem, ext = os.path.splitext(fname)
            orig_ext = ext.lower()

            _dwg_tmp_dir = None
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
                    job["progress"] = min(1.0, base + span * max(0.0, min(1.0, frac)))

            t0 = time.time()
            qa, logs = process_file(src_path, out_path, cfg, progress_cb=_cb)
            if job.get("stop"):
                raise _StopTranslation()
            elapsed = round(time.time() - t0, 1)
            job["progress"] = min(1.0, base + span)

            # 自动把这次新翻出的短术语并入共享术语表（所有用户共用）
            new_terms = {}
            try:
                with open(cache_file, encoding="utf-8") as f:
                    new_cache = json.load(f)
                diff = {k: v for k, v in new_cache.items()
                        if v and old_cache.get(k) != v}
                new_terms = auto_add_glossary(diff, GLOSS_AUTO_PATH)
                for k, v in new_terms.items():
                    if k not in shared:
                        shared[k] = v
                if new_terms:
                    new_terms_all.update(new_terms)
            except Exception:
                pass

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
                "new_terms": new_terms,
            })
            job["shared_gloss"] = shared
            job["new_terms_total"] = new_terms_all
            if _dwg_tmp_dir:
                try:
                    shutil.rmtree(_dwg_tmp_dir, ignore_errors=True)
                except Exception:
                    pass
        except _StopTranslation:
            job["stopped"] = True
            break
        except Exception as e:  # noqa: BLE001
            job["error"] += f"{fname} 处理失败：{e}\n"
            if locals().get("_dwg_tmp_dir"):
                try:
                    shutil.rmtree(_dwg_tmp_dir, ignore_errors=True)
                except Exception:
                    pass
        job["done_n"] = i + 1

    # 任务结束：打包 ZIP（文件数 ≥ ZIP_MIN_FILES）
    res_paths = []
    for _r in job["results"]:
        for _o in (_r.get("outputs") or []):
            _p = _o.get("path", "")
            if _p and os.path.isfile(_p):
                res_paths.append(_p)
    if len(res_paths) >= ZIP_MIN_FILES and not job.get("stop"):
        try:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            zip_path = os.path.join(RUN_DIR, f"翻译结果_{stamp}.zip")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in res_paths:
                    zf.write(p, arcname=os.path.basename(p))
            job["zip_path"] = zip_path
        except Exception:
            job["zip_path"] = None

    # 任务结束：把共享术语写回本地 / GitHub 仓库（配置了 GITHUB_TOKEN 才推送）
    if new_terms_all and not job.get("stop"):
        _save_shared_glossary_locally(shared)
        job["shared_gloss"] = shared
        if _push_shared_glossary_to_github(shared, gh_token, gh_repo):
            job["gh_synced"] = True
    job["done"] = True


# ======================================================================
# Tab 1：图纸翻译
# ======================================================================
with tab_run:
    st.subheader("选择图纸")
    uploaded = st.file_uploader("上传图纸文件（PDF / DXF / DWG，可一次选多个，也可直接拖到页面任意位置）",
                                 type=["pdf", "dxf", "dwg"], accept_multiple_files=True)

    queue = []
    folder_path = ""
    if uploaded:
        for u in uploaded:
            safe_name = os.path.basename(u.name)
            data = u.getvalue()
            p = os.path.join(UPLOAD_DIR, safe_name)
            # 同名同大小已存在就复用，不再每次 rerun 都写一份新副本
            if not (os.path.isfile(p) and os.path.getsize(p) == len(data)):
                with open(p, "wb") as f:
                    f.write(data)
            queue.append({"name": safe_name, "path": p})
    elif IS_LOCAL_PC:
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
    else:
        st.info("请先上传图纸文件（.dxf / .pdf / .dwg），上传后点「开始翻译」")

    # DWG 自动转换引擎体检：转换组件会在第一次翻译 DWG 时自动准备，这里提前告知
    if any(q["name"].lower().endswith(".dwg") for q in queue):
        _eng, _exe = dwg_converter_status()
        if _eng:
            st.caption(f"检测到 DWG 转换引擎：{_eng}（DWG 会先自动转 DXF 再翻译）")
        else:
            st.info(
                "已检测到 DWG 文件：点「开始翻译」后会自动准备 DWG→DXF 转换组件（仅首次），"
                "上方进度条会显示下载/准备进度；转换完成后自动接着翻译，不需要手动操作。\n\n"
                "如果自动准备失败，可以：安装免费的 ODA File Converter"
                "（opendesign.com → Downloads），或在 CAD 里另存为 DXF / 导出 PDF 再上传。"
            )

    job = st.session_state.get("job")
    job_running = bool(job and not job.get("done"))

    if job_running:
        if st.button("🛑 停止翻译", type="secondary"):
            job["stop"] = True
        st.info(f"翻译进行中：{job.get('msg', '')}")
        st.progress(min(1.0, max(0.0, float(job.get("progress", 0.0)))))
        with st.expander("实时日志", expanded=True):
            st.code(job.get("msg", ""))
        time.sleep(0.4)
        st.rerun()

    _missing_prof = not profession.strip()
    if st.button("开始翻译", type="primary",
                 disabled=(not queue) or _missing_prof or job_running):
        if _missing_prof:
            st.warning("请先在左侧填写图纸专业（如给排水专业、电气专业等）")
        else:
            new_job = {
                "queue": queue, "msg": "", "progress": 0.0, "done": False, "stop": False,
                "stopped": False, "error": "", "results": [], "done_n": 0,
                "shared_gloss": dict(shared_gloss or {}),
                "new_terms_total": {}, "gh_synced": False,
                "make_compare": make_compare, "zip_path": None,
            }
            st.session_state["job"] = new_job
            gh_token = _secret("GITHUB_TOKEN")
            gh_repo = _secret("GITHUB_REPO") or GH_GLOSS_REPO_DEFAULT
            t = threading.Thread(target=_worker, args=(new_job, dict(run_config), gh_token, gh_repo),
                                 daemon=True)
            t.start()
            time.sleep(0.2)
            st.rerun()

    # ---------- 结果展示 ----------
    job = st.session_state.get("job")
    if job:
        if job.get("error"):
            st.error(job["error"])
        if job.get("stopped"):
            st.warning("已停止翻译（已完成的文件结果仍可下载）")
        results = job.get("results") or []
        if job.get("done") and results:
            if job.get("zip_path") and os.path.isfile(job["zip_path"]):
                with open(job["zip_path"], "rb") as f:
                    st.download_button(
                        f"📦 下载全部（压缩包，共 {len(results)} 个文件）", f.read(),
                        file_name=os.path.basename(job["zip_path"]),
                        mime="application/zip", type="primary",
                    )

            # 每个文件独立展示：先列表选文件（默认第一个），只渲染所选文件的对比图，避免一次加载多图卡顿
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
                    f"（单价：输入 ¥{cfg_default['price_input_per_m']}/百万、"
                    f"输出 ¥{cfg_default['price_output_per_m']}/百万 tokens）"
                )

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
                st.warning(f"有 {qa.extra['missed_total']} 处没落中文（下面红框就是漏翻位置，方便人工复核）")
                for _mp in qa.extra.get("missed_overview", []):
                    if os.path.isfile(_mp):
                        st.image(_mp, width='stretch')
                for _c in qa.extra.get("missed_crops", [])[:6]:
                    if os.path.isfile(_c.get("path", "")):
                        st.image(_c["path"], caption=_c.get("text", ""), width=600)

            if res.get("new_terms"):
                with st.expander(f"自动新增术语 {len(res['new_terms'])} 条（下一次翻译自动生效）"):
                    st.write("\n".join(f"- {k} = {v}" for k, v in res["new_terms"].items()))
                if job.get("gh_synced"):
                    st.caption("本次新增术语已写回 GitHub 共享术语表，所有用户下次打开都能用到")
                else:
                    st.caption("想让大家共享新增术语：在 Streamlit Secrets 里配置 GITHUB_TOKEN 即可自动写回仓库")

            with st.expander("处理日志"):
                st.code("\n".join(res["logs"]))

            # 下载区：每个文件的每种输出格式各一个下载按钮（DXF / DWG / PDF 按所选生成）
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
                            file_name=os.path.basename(p),
                            mime=mime,
                            key=f"dl_{i}_{j}_{len(results)}",
                        )
                for _fe in (r.get("format_errors") or []):
                    st.warning(_fe)

# ======================================================================
# Tab 2：实证对比（预生成结果）
# ======================================================================
with tab_evidence:
    st.subheader("真实图纸实证对比（Drawing1.dxf）")
    report_path = os.path.join(EVIDENCE_DIR, "report.json")

    def _ev(p: str) -> str:
        """实证图片路径：云端仓库里没有 Windows 绝对路径，按文件名回落查找。"""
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
