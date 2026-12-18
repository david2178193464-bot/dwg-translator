# -*- coding: utf-8 -*-
"""Streamlit 界面美化补丁：高级侧边栏样式 + 页面背景图在主内容区居中显示。

由 pdf_patch.apply() 在每次脚本运行时调用 render()；
app.py 无需改动，重启 Streamlit 后自动生效。
"""

from __future__ import annotations

import streamlit as st
import streamlit.components.v1 as components


def _runtime_ok() -> bool:
    try:
        from streamlit import runtime
        return bool(runtime.exists())
    except Exception:
        return False


_CSS = """<style>
:root { --dw-sidebar-w: 336px; }

/* ---------- 侧边栏：毛玻璃 + 高级卡片风 ---------- */
html body section[data-testid="stSidebar"] {
  background: linear-gradient(180deg, rgba(252, 253, 255, 0.90) 0%, rgba(244, 248, 255, 0.82) 55%, rgba(239, 245, 255, 0.86) 100%) !important;
  backdrop-filter: blur(28px) saturate(165%) !important;
  -webkit-backdrop-filter: blur(28px) saturate(165%) !important;
  border-right: 1px solid rgba(255, 255, 255, 0.72) !important;
  box-shadow: 10px 0 36px rgba(15, 23, 42, 0.09), inset -1px 0 0 rgba(148, 163, 184, 0.10) !important;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif !important;
}
html body section[data-testid="stSidebar"] > div:first-child,
html body section[data-testid="stSidebar"] [data-testid="stSidebarContent"] {
  background: transparent !important;
}
html body section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
  padding: 1.05rem 1.05rem 2.4rem 1.05rem !important;
}
html body section[data-testid="stSidebar"] *::-webkit-scrollbar { width: 6px; height: 6px; }
html body section[data-testid="stSidebar"] *::-webkit-scrollbar-thumb {
  background: rgba(148, 163, 184, 0.32); border-radius: 999px;
}
html body section[data-testid="stSidebar"] *::-webkit-scrollbar-track { background: transparent; }
html body section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] button {
  border-radius: 10px !important; color: #64748b !important;
}
html body section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] button:hover {
  background: rgba(37, 99, 235, 0.08) !important; color: #1d4ed8 !important;
}

/* 品牌头部 */
.dw-brand {
  display: flex; align-items: center; gap: 0.72rem;
  padding: 0.12rem 0.12rem 0.95rem 0.12rem;
  margin-bottom: 0.35rem;
  border-bottom: 1px solid rgba(148, 163, 184, 0.20);
}
.dw-brand-logo {
  width: 40px; height: 40px; flex: 0 0 40px; border-radius: 13px;
  display: flex; align-items: center; justify-content: center;
  font-size: 1.12rem; font-weight: 800; color: #ffffff;
  background: linear-gradient(135deg, #2563eb 0%, #4f46e5 55%, #7c3aed 100%);
  box-shadow: 0 7px 18px rgba(37, 99, 235, 0.30), inset 0 1px 0 rgba(255, 255, 255, 0.28);
  letter-spacing: 0;
}
.dw-brand-text { min-width: 0; }
.dw-brand-title {
  font-size: 1.03rem; font-weight: 750; line-height: 1.25;
  color: #0f172a; letter-spacing: 0.02em; white-space: nowrap;
}
.dw-brand-sub {
  margin-top: 3px; font-size: 0.58rem; font-weight: 650;
  letter-spacing: 0.15em; color: #94a3b8; white-space: nowrap;
}
.dw-brand-dot {
  width: 8px; height: 8px; flex: 0 0 8px; margin-left: auto; border-radius: 50%;
  background: #22c55e; box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.16);
}

/* 项目切换：分段胶囊（兼容 Streamlit 1.68 Radio DOM） */
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioGroup"] {
  display: flex !important; width: 100% !important; gap: 4px !important;
  padding: 4px !important; margin: 0 0 0.35rem 0 !important;
  background: rgba(226, 232, 240, 0.62) !important;
  border: 1px solid rgba(255, 255, 255, 0.72) !important;
  border-radius: 14px !important;
  box-shadow: inset 0 1px 2px rgba(15, 23, 42, 0.07) !important;
}
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioGroup"] > div {
  flex: 1 1 0 !important; min-width: 0 !important; margin: 0 !important;
  display: flex !important;
}
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioOption"] {
  flex: 1 1 0 !important; width: 100% !important; min-width: 0 !important; margin: 0 !important;
  padding: 8px 6px !important; display: flex !important;
  align-items: center !important; justify-content: center !important; gap: 0 !important;
  border-radius: 10px !important; cursor: pointer !important;
  transition: background 0.18s ease, box-shadow 0.18s ease, color 0.18s ease !important;
}
/* 隐藏原生单选圆点，只保留胶囊按钮文字 */
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioOption"] > div > div:first-child {
  display: none !important;
}
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioOption"] p {
  margin: 0 !important; font-size: 0.82rem !important; font-weight: 600 !important;
  color: #64748b !important; white-space: nowrap !important;
}
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioOption"][data-selected="true"] {
  background: #ffffff !important;
  box-shadow: 0 4px 12px rgba(37, 99, 235, 0.14), 0 1px 2px rgba(15, 23, 42, 0.08) !important;
}
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioOption"][data-selected="true"] p {
  color: #1d4ed8 !important; font-weight: 750 !important;
}
html body [data-testid="stSidebar"] .dw-project-seg [data-testid="stRadioOption"]:hover:not([data-selected="true"]) {
  background: rgba(255, 255, 255, 0.46) !important;
}

/* 标题、说明、分隔线 */
html body [data-testid="stSidebar"] h3 {
  display: flex !important; align-items: center !important; gap: 0.5rem !important;
  margin: 0.15rem 0 0.55rem 0 !important;
  font-size: 0.93rem !important; font-weight: 750 !important;
  color: #0f172a !important; letter-spacing: 0.01em !important;
}
html body [data-testid="stSidebar"] h3::before {
  content: ""; display: inline-block; width: 4px; height: 15px; border-radius: 99px;
  background: linear-gradient(180deg, #3b82f6, #8b5cf6);
}
html body [data-testid="stSidebar"] hr {
  height: 1px !important; border: none !important; margin: 0.85rem 0 !important;
  background: linear-gradient(90deg, transparent, rgba(148, 163, 184, 0.28), transparent) !important;
}
html body [data-testid="stSidebar"] [data-testid="stCaptionContainer"] p,
html body [data-testid="stSidebar"] .stCaption p {
  font-size: 0.72rem !important; line-height: 1.5 !important; color: #7889a2 !important;
}

/* 折叠卡片 */
html body [data-testid="stSidebar"] [data-testid="stExpander"] {
  border: 1px solid rgba(148, 163, 184, 0.20) !important;
  border-radius: 14px !important;
  background: rgba(255, 255, 255, 0.56) !important;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03), 0 8px 22px rgba(15, 23, 42, 0.035) !important;
  overflow: hidden !important; margin-bottom: 0.55rem !important;
  transition: border-color 0.2s ease, box-shadow 0.2s ease, background 0.2s ease;
}
html body [data-testid="stSidebar"] [data-testid="stExpander"]:hover {
  border-color: rgba(147, 197, 253, 0.55) !important;
  background: rgba(255, 255, 255, 0.68) !important;
}
html body [data-testid="stSidebar"] [data-testid="stExpander"] details {
  border: none !important; background: transparent !important;
}
html body [data-testid="stSidebar"] [data-testid="stExpander"] summary {
  padding: 0.64rem 0.8rem !important; font-size: 0.82rem !important;
  font-weight: 650 !important; color: #334155 !important;
}
html body [data-testid="stSidebar"] [data-testid="stExpander"] summary:hover {
  background: rgba(37, 99, 235, 0.055) !important;
}
html body [data-testid="stSidebar"] [data-testid="stExpander"] summary svg { color: #64748b !important; }
html body [data-testid="stSidebar"] [data-testid="stExpanderDetails"] {
  padding: 0.3rem 0.78rem 0.82rem 0.78rem !important;
  border-top: 1px solid rgba(148, 163, 184, 0.14) !important;
}

/* 表单控件 */
html body [data-testid="stSidebar"] label p {
  font-size: 0.80rem !important; font-weight: 600 !important; color: #475569 !important;
}
html body [data-testid="stSidebar"] [data-baseweb="input"],
html body [data-testid="stSidebar"] [data-baseweb="base-input"],
html body [data-testid="stSidebar"] [data-baseweb="textarea"],
html body [data-testid="stSidebar"] [data-baseweb="select"] > div {
  border-radius: 12px !important;
  border-color: #dbe4f2 !important;
  background: rgba(255, 255, 255, 0.84) !important;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03) !important;
  transition: border-color 0.18s ease, box-shadow 0.18s ease, background 0.18s ease !important;
}
html body [data-testid="stSidebar"] [data-baseweb="input"]:focus-within,
html body [data-testid="stSidebar"] [data-baseweb="textarea"]:focus-within,
html body [data-testid="stSidebar"] [data-baseweb="select"] > div:focus-within {
  border-color: #60a5fa !important;
  background: #ffffff !important;
  box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12) !important;
}
html body [data-testid="stSidebar"] input,
html body [data-testid="stSidebar"] textarea {
  background: transparent !important; color: #0f172a !important;
  font-size: 0.84rem !important;
}
html body [data-testid="stSidebar"] textarea { line-height: 1.55 !important; }
html body [data-testid="stSidebar"] [data-testid="stCheckbox"] label p,
html body [data-testid="stSidebar"] [data-testid="stCheckbox"] span p {
  font-size: 0.79rem !important; font-weight: 500 !important;
  color: #475569 !important; line-height: 1.45 !important;
}
html body [data-testid="stSidebar"] [data-testid="stWidgetLabel"] p {
  color: #475569 !important;
}
html body [data-testid="stSidebar"] [data-testid="stSlider"] { padding: 0.05rem 0 0.1rem 0; }
html body [data-testid="stSidebar"] [data-testid="stAlert"] {
  border-radius: 12px !important; padding: 0.55rem 0.7rem !important;
  font-size: 0.76rem !important; backdrop-filter: blur(8px);
}
html body [data-testid="stSidebar"] [data-testid="stAlert"] p { font-size: 0.76rem !important; }
html body [data-testid="stSidebar"] .stButton > button {
  border-radius: 10px !important; border: 1px solid rgba(148, 163, 184, 0.25) !important;
  background: rgba(255, 255, 255, 0.72) !important; color: #334155 !important;
  font-size: 0.78rem !important; font-weight: 600 !important;
  transition: all 0.18s ease !important;
}
html body [data-testid="stSidebar"] .stButton > button:hover {
  border-color: #93c5fd !important; color: #1d4ed8 !important;
  background: #ffffff !important; box-shadow: 0 4px 12px rgba(37, 99, 235, 0.10) !important;
}
html body [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p strong {
  color: #334155 !important; font-weight: 700 !important;
}

/* 隐藏 0 高度的辅助 iframe 占位 */
html body [data-testid="stIFrame"] iframe[height="0"] {
  display: block !important; height: 0 !important; border: 0 !important;
}

/* ---------- 背景壁纸：原图在侧边栏右侧的主内容区居中完整显示 ---------- */
html body .stApp::after {
  left: var(--dw-sidebar-w, 336px) !important;
  right: 0 !important;
  top: 0 !important;
  bottom: 0 !important;
  transition: left 0.22s ease !important;
}
</style>"""

_BRAND = """
<div class="dw-brand">
  <div class="dw-brand-logo">译</div>
  <div class="dw-brand-text">
    <div class="dw-brand-title">图纸翻译工作台</div>
    <div class="dw-brand-sub">DRAWING &amp; DOCUMENT AI</div>
  </div>
  <span class="dw-brand-dot" title="在线"></span>
</div>
"""

_JS = """
<script>
(function () {
  try {
    var doc = window.parent.document;
    var win = window.parent;
    if (!doc) return;
    function applyDecor() {
      try {
        var sb = doc.querySelector('[data-testid="stSidebar"]');
        if (!sb) return;
        var rg = sb.querySelector('div[role="radiogroup"]');
        if (rg) {
          var root = rg.closest('[data-testid="stRadio"]') || rg.parentElement;
          if (root) root.classList.add('dw-project-seg');
        }
        var r = sb.getBoundingClientRect();
        var w = 0;
        if (r.width > 1 && r.right > 1 && r.left > -40) {
          w = Math.min(r.right, win.innerWidth);
        }
        doc.documentElement.style.setProperty('--dw-sidebar-w', Math.round(w) + 'px');
      } catch (e) {}
    }
    function schedule() {
      applyDecor();
      [60, 180, 360, 600, 900].forEach(function (t) { setTimeout(applyDecor, t); });
    }
    if (!win.__dwUiBound) {
      win.__dwUiBound = true;
      win.addEventListener('resize', schedule);
      doc.addEventListener('transitionend', schedule, true);
      doc.addEventListener('click', function () {
        setTimeout(schedule, 30);
        setTimeout(schedule, 420);
      }, true);
      try {
        var mo = new MutationObserver(function () {
          clearTimeout(win.__dwUiTimer);
          win.__dwUiTimer = setTimeout(schedule, 80);
        });
        mo.observe(doc.body, {
          childList: true, subtree: true,
          attributes: true, attributeFilter: ['style', 'class', 'aria-expanded']
        });
      } catch (e) {}
      try {
        var sb0 = doc.querySelector('[data-testid="stSidebar"]');
        if (sb0 && win.ResizeObserver) {
          new ResizeObserver(schedule).observe(sb0);
        }
      } catch (e) {}
    }
    schedule();
  } catch (e) {}
})();
</script>
"""


def render() -> None:
    """每次 Streamlit rerun 都重新挂载样式与品牌头（页面元素需随 rerun 重建）。"""
    if not _runtime_ok():
        return
    try:
        st.markdown(_CSS, unsafe_allow_html=True)
    except Exception:
        pass
    try:
        st.sidebar.markdown(_BRAND, unsafe_allow_html=True)
    except Exception:
        pass
    try:
        components.html(_JS, height=0)
    except Exception:
        pass
