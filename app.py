# -*- coding: utf-8 -*-
"""Streamlit 网页界面：工程图纸翻译（PDF / DXF），带前后对比图与数据对比。

启动：双击「启动翻译工具.bat」，或命令行：
    streamlit run app.py
"""

import json
import os
import tempfile
import time

import streamlit as st

from dwg_translator import (
    DEFAULT_CONFIG, auto_add_glossary, compare_bar_chart, convert_dwg_to_dxf,
    process_file, render_dxf_compare, render_pdf_compare, validate_config,
)
from dwg_translator.preview import bar_chart

ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(ROOT, "output")
EVIDENCE_DIR = os.path.join(OUTPUT_DIR, "evidence")
DEFAULT_FOLDER = r"D:\沙特项目\奇迪亚\cad"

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

cfg_default = validate_config(DEFAULT_CONFIG)

# 云端（Streamlit Community Cloud）没有本地 D 盘：输出写临时目录；本机仍写 output/
IS_LOCAL_PC = os.name == "nt" and os.path.isdir(DEFAULT_FOLDER)
RUN_DIR = OUTPUT_DIR if IS_LOCAL_PC else tempfile.mkdtemp(prefix="dwg_translate_")
os.makedirs(RUN_DIR, exist_ok=True)


def _secret(key: str) -> str:
    """从 Streamlit Cloud 的 Secrets 读取配置（本地没有 secrets 时返回空）。"""
    try:
        return str(st.secrets.get(key, ""))  # type: ignore[attr-defined]
    except Exception:
        return ""


with st.sidebar:
    st.subheader("API 配置")
    api_key = st.text_input("火山方舟 API Key（每人填自己的）", type="password",
                            value=_secret("VOLC_API_KEY"),
                            placeholder="ark-xxxxxxxx-xxxx-...")
    endpoint = st.text_input("接入点 ID", value=_secret("VOLC_ENDPOINT_ID") or cfg_default["volc_endpoint_id"],
                             placeholder="ep-2026xxxxxxxx-xxxxx",
                             help="在火山方舟控制台「在线推理-接入点」里复制")
    profession = st.text_input("图纸专业", value=cfg_default["profession"])
    if not api_key or not endpoint:
        st.warning("请先填写 API Key 和接入点 ID，否则无法翻译")
    if endpoint.strip().endswith("cmn5d"):
        st.warning("这个接入点返回慢、还爱带多余格式，容易一直重试卡住。"
                   "建议换成 ep-m-20260807105048-mbckx")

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
    include_blocks = st.checkbox("提取块内文字 / 属性文字", value=True)
    st.markdown("**费用估算单价（元 / 百万 tokens）**")
    _pc1, _pc2 = st.columns(2)
    price_in = _pc1.number_input("输入单价", 0.0, 1000.0, 3.2, 0.1, key="price_in")
    price_out = _pc2.number_input("输出单价", 0.0, 1000.0, 16.0, 0.5, key="price_out")
    st.caption("默认按 Doubao-Seed-2.0-pro 输入 3.2 / 输出 16 计，可对照你接入点的实际价格修改")

    st.subheader("PDF 识别区域 / OCR")
    exclude_right = st.slider(
        "右侧忽略区域比例", 0.0, 0.6, float(cfg_default["exclude_right_ratio"]), 0.05,
        help="页面最右边这么多比例不识别（比如想跳过图签/标题栏可以调大）；0 = 整页都翻")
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

    # 自动术语表（之前翻过的新术语自动累积在这里）
    GLOSS_AUTO_PATH = os.path.join(ROOT if IS_LOCAL_PC else RUN_DIR, "glossary_auto.json")
    auto_gloss = {}
    if os.path.isfile(GLOSS_AUTO_PATH):
        try:
            with open(GLOSS_AUTO_PATH, encoding="utf-8") as f:
                auto_gloss = json.load(f)
        except Exception:
            auto_gloss = {}

    st.subheader("术语表（可选）")
    glossary_text = st.text_area(
        "每行：英文=中文", height=130,
        value="SAFETY VALVE=安全阀\nMAN HOLE=人孔\nDUCT=管道\nSTIFFENER RING=加强环\n"
              "ADJUST RING=调整环\nEXPANSION JOINT=膨胀节\nFLANGE=法兰",
    )

    # 术语词典可视化：搜索 + 翻页浏览（手动术语 + 自动累积术语）
    try:
        _manual = {}
        for _ln in glossary_text.splitlines():
            if "=" in _ln:
                _k, _v = _ln.split("=", 1)
                if _k.strip():
                    _manual[_k.strip()] = _v.strip()
        _all_gl = dict(auto_gloss or {})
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
# 手动术语优先，自动术语表补缺
for k, v in (auto_gloss or {}).items():
    glossary.setdefault(k, v)

run_config = {
    "volc_api_key": api_key,
    "volc_endpoint_id": endpoint,
    "profession": profession,
    "translate_mode": mode,
    "max_texts_per_request": batch_size,
    "concurrency": concurrency,
    "font_height_ratio": height_ratio,
    "text_gap": text_gap,
    "include_block_text": include_blocks,
    "use_ocr_fallback": use_ocr,
    "ocr_mode": ocr_mode,
    "exclude_right_ratio": exclude_right,
    "ai_review": ai_review,
    "ai_plan": ai_plan,
    "price_input_per_m": price_in,
    "price_output_per_m": price_out,
    "skip_layers": {x.strip().upper() for x in skip_text.splitlines() if x.strip()},
    "glossary": glossary,
    # 本机：复用项目根目录的翻译缓存（之前翻过的直接命中，秒出）；云端：写临时目录
    "cache_path": (os.path.join(ROOT, "translate_cache.json") if IS_LOCAL_PC
                   else os.path.join(RUN_DIR, "translate_cache.json")),
}

tab_run, tab_evidence = st.tabs(["📐 图纸翻译", "📊 实证对比"])

# ======================================================================
# Tab 1：图纸翻译
# ======================================================================
with tab_run:
    st.subheader("选择图纸")
    uploaded = st.file_uploader("上传图纸文件（PDF / DXF / DWG，可一次选多个）",
                                 type=["pdf", "dxf", "dwg"], accept_multiple_files=True)

    files_to_run = []
    folder_path = ""
    if uploaded:
        files_to_run = [("upload", u) for u in uploaded]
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
                files_to_run = [("folder", n) for n in chosen]
            else:
                st.warning("文件夹里没有待处理的 PDF / DXF / DWG 文件")
        else:
            st.warning(f"文件夹不存在：{folder_path}（可直接上传文件）")
    else:
        st.info("请先上传图纸文件（.dxf / .pdf / .dwg），上传后点「开始翻译」")

    status = st.empty()
    progress = st.progress(0)

    if st.button("开始翻译", type="primary", disabled=not files_to_run):
        st.session_state.pop("result", None)
        total = len(files_to_run)
        for i, (source, obj) in enumerate(files_to_run):
            if source == "upload":
                fname = obj.name
                src_path = os.path.join(tempfile.mkdtemp(), fname)
                with open(src_path, "wb") as f:
                    f.write(obj.getvalue())
            else:
                fname = obj
                src_path = os.path.join(folder_path, fname)

            suffix = validate_config(run_config)["output_suffix"]
            stem, ext = os.path.splitext(fname)

            # DWG：先转 DXF 再翻译
            if ext.lower() == ".dwg":
                status.info(f"正在把 {fname} 从 DWG 转成 DXF …")
                try:
                    src_path = convert_dwg_to_dxf(src_path)
                    ext = ".dxf"
                except Exception as e:  # noqa: BLE001
                    st.error(f"{fname} 转换失败：{e}")
                    continue

            os.makedirs(RUN_DIR, exist_ok=True)
            out_path = os.path.join(RUN_DIR, f"{stem}{suffix}{ext}")

            base = i / total
            span = 1.0 / total
            status.info(f"正在处理 {fname} …（{i + 1}/{total}）")
            progress.progress(base)

            logs_holder = st.empty()

            def _cb(msg, frac=None):
                logs_holder.code(msg)
                if frac is not None:
                    pct = int(max(0, min(100, frac * 100)))
                    progress.progress(min(1.0, base + span * max(0.0, min(1.0, frac))))
                    status.info(f"正在处理 {fname} …（{i + 1}/{total}）进度 {pct}%\n\n{msg.strip()}")
                else:
                    status.info(f"正在处理 {fname} …（{i + 1}/{total}）\n\n{msg.strip()}")

            t0 = time.time()
            cache_file = run_config["cache_path"]
            old_cache = {}
            if os.path.isfile(cache_file):
                try:
                    with open(cache_file, encoding="utf-8") as f:
                        old_cache = json.load(f)
                except Exception:
                    old_cache = {}
            try:
                qa, logs = process_file(src_path, out_path, run_config, progress_cb=_cb)
            except Exception as e:  # noqa: BLE001
                st.error(f"{fname} 处理失败：{e}")
                continue

            elapsed = round(time.time() - t0, 1)
            progress.progress(min(1.0, base + span * 1.0))

            # 自动把这次新翻出的短术语并入自动术语表（下次翻译自带）
            new_terms = {}
            try:
                with open(cache_file, encoding="utf-8") as f:
                    new_cache = json.load(f)
                diff = {k: v for k, v in new_cache.items()
                        if v and old_cache.get(k) != v}
                new_terms = auto_add_glossary(diff, GLOSS_AUTO_PATH)
                if new_terms:
                    st.info(f"自动新增术语 {len(new_terms)} 条（已存入术语表，下次翻译自动带上）："
                            + "、".join(f"{k}={v}" for k, v in list(new_terms.items())[:8]))
            except Exception:
                pass

            status.info(f"{fname} 翻译完成，正在生成对比图…")

            # 渲染对比图
            png_dir = os.path.join(RUN_DIR, f"{stem}_对比图")
            os.makedirs(png_dir, exist_ok=True)
            compare_png = None
            try:
                if ext.lower() == ".dxf":
                    compare_png = os.path.join(png_dir, "原图vs译文.png")
                    render_dxf_compare(src_path, out_path, compare_png, width_px=1600)
                elif ext.lower() == ".pdf":
                    compare_png = os.path.join(png_dir, "原图vs译文.png")
                    render_pdf_compare(src_path, out_path, compare_png)
            except Exception as e:  # noqa: BLE001
                st.warning(f"对比图渲染失败：{e}")

            chart_png = os.path.join(png_dir, "数据对比.png")
            labels = ["待翻译", "去重唯一", "已翻译", "已落图", "无空位", "问题数"]
            values = [qa.total, qa.unique, qa.translated, qa.placed, qa.no_slot, len(qa.problems)]
            try:
                bar_chart(labels, values, chart_png, title=f"{fname} 翻译结果统计")
            except Exception:
                chart_png = None

            st.session_state["result"] = {
                "name": fname, "out_path": out_path, "qa": qa, "logs": logs,
                "elapsed": elapsed, "compare_png": compare_png, "chart_png": chart_png,
                "new_terms": new_terms,
            }

        status.success("全部完成")

    # ---------- 结果展示 ----------
    res = st.session_state.get("result")
    if res:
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
                f"（单价：输入 ¥{price_in}/百万、输出 ¥{price_out}/百万 tokens）"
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

        with st.expander("处理日志"):
            st.code("\n".join(res["logs"]))

        if os.path.isfile(res["out_path"]):
            with open(res["out_path"], "rb") as f:
                st.download_button(
                    "下载译文文件", f.read(), file_name=os.path.basename(res["out_path"]),
                    mime="application/octet-stream",
                )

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
