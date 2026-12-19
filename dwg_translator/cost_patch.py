# -*- coding: utf-8 -*-
"""费用估算补丁：按 Doubao-Seed-2.0-lite 真实计费口径估算，并在侧边栏提供可调单价。

由 pdf_patch.apply() 在每次 rerun 开头调用 render()：
1. 首次调用 install() 时以运行时补丁方式增强 core（不改 core.py / __init__.py / file_translate.py）：
   - record_usage 额外记录 usage.prompt_tokens_details.cached_tokens（缓存命中输入）；
   - reset_usage / get_usage 同步维护 cached_tokens；
   - 新增三档计价 estimate_cost：普通输入、缓存命中输入、输出分别计价；
   - 包装 process_file / translate_document_file，用新口径重写 cost_rmb 与最后一行用量日志；
   - 把补丁同步到已 `from .core import ...` / `from dwg_translator import process_file` 的模块绑定。
2. 每次 rerun 在侧边栏渲染输入 / 缓存命中 / 输出单价（元/百万 tokens）输入框，
   并写入 core.DEFAULT_CONFIG（dict 原地修改，app.py 随后 validate_config 会读到），
   因此 run_config / file_cfg 自动带上最新单价。

默认单价：Doubao-Seed-2.0-lite 单次输入≤32K、常规基础模型在线推理：
  输入 0.6、缓存命中 0.12、输出 3.6 元/百万 tokens。
"""

from __future__ import annotations

import functools
import sys

import streamlit as st

from . import core
from . import file_translate as ft
from .ui_theme import _runtime_ok

_DEFAULT_PRICES = {
    "dw_price_input_per_m": 0.6,
    "dw_price_cached_input_per_m": 0.12,
    "dw_price_output_per_m": 3.6,
}

_INSTALLED = False
_ORIG_RESET = None
_ORIG_RECORD = None
_ORIG_GET = None
_ORIG_PROCESS_FILE = None
_ORIG_TRANSLATE_DOC = None


def _cached_tokens_from_usage(usage: dict) -> int:
    """从方舟返回的 usage 提取缓存命中 token（兼容 Chat Completions / Responses）。"""
    for key in ("prompt_tokens_details", "input_tokens_details"):
        detail = usage.get(key)
        if isinstance(detail, dict):
            try:
                val = int(detail.get("cached_tokens") or 0)
            except (TypeError, ValueError):
                val = 0
            if val > 0:
                return val
    for key in ("cached_tokens", "prompt_cache_hit_tokens"):
        try:
            val = int(usage.get(key) or 0)
        except (TypeError, ValueError):
            val = 0
        if val > 0:
            return val
    return 0


def reset_usage() -> None:
    """每次处理文件前清零 token 统计（含缓存命中）。"""
    with core._USAGE_LOCK:
        core._USAGE.update({
            "api_calls": 0, "prompt_tokens": 0, "cached_tokens": 0,
            "completion_tokens": 0, "total_tokens": 0,
        })


def record_usage(usage) -> None:
    """累加一次 API 调用的 token 用量；prompt_tokens 包含缓存命中部分。"""
    if not isinstance(usage, dict):
        return
    try:
        prompt = int(usage.get("prompt_tokens") if usage.get("prompt_tokens") is not None
                     else (usage.get("input_tokens") or 0))
        completion = int(usage.get("completion_tokens") if usage.get("completion_tokens") is not None
                         else (usage.get("output_tokens") or 0))
        total = int(usage.get("total_tokens") or (prompt + completion))
        cached = min(max(0, _cached_tokens_from_usage(usage)), max(0, prompt))
    except (TypeError, ValueError):
        return
    with core._USAGE_LOCK:
        core._USAGE["api_calls"] = int(core._USAGE.get("api_calls") or 0) + 1
        core._USAGE["prompt_tokens"] = int(core._USAGE.get("prompt_tokens") or 0) + prompt
        core._USAGE["cached_tokens"] = int(core._USAGE.get("cached_tokens") or 0) + cached
        core._USAGE["completion_tokens"] = int(core._USAGE.get("completion_tokens") or 0) + completion
        core._USAGE["total_tokens"] = int(core._USAGE.get("total_tokens") or 0) + total


def get_usage() -> dict:
    with core._USAGE_LOCK:
        return dict(core._USAGE)


def estimate_cost(usage, config=None) -> float:
    """按 普通输入 / 缓存命中输入 / 输出 三档单价估算费用（元）。"""
    u = usage if isinstance(usage, dict) else {}
    cfg = config if isinstance(config, dict) else {}
    prompt = max(0, int(u.get("prompt_tokens") or 0))
    cached = min(max(0, int(u.get("cached_tokens") or 0)), prompt)
    uncached = prompt - cached
    completion = max(0, int(u.get("completion_tokens") or 0))
    p_in = float(cfg.get("price_input_per_m", core.DEFAULT_CONFIG["price_input_per_m"]))
    p_cached = float(cfg.get("price_cached_input_per_m", core.DEFAULT_CONFIG["price_cached_input_per_m"]))
    p_out = float(cfg.get("price_output_per_m", core.DEFAULT_CONFIG["price_output_per_m"]))
    return uncached / 1e6 * p_in + cached / 1e6 * p_cached + completion / 1e6 * p_out


def _usage_log(usage: dict, cfg: dict, cost: float) -> str:
    cache_note = (f"，其中缓存命中 {usage.get('cached_tokens', 0):,}"
                  if usage.get("cached_tokens") else "")
    return (
        f"本次 API 调用 {usage.get('api_calls', 0)} 次；消耗 tokens：输入 {usage.get('prompt_tokens', 0):,}"
        f"{cache_note} / 输出 {usage.get('completion_tokens', 0):,} / 合计 {usage.get('total_tokens', 0):,}；"
        f"估算费用约 ¥{cost:.4f}（按输入 ¥{cfg['price_input_per_m']}/百万、"
        f"缓存命中 ¥{cfg['price_cached_input_per_m']}/百万、"
        f"输出 ¥{cfg['price_output_per_m']}/百万 tokens 计，不含免费额度与优惠）"
    )


def _rewrite_result(qa, logs, config):
    """按新口径重写 QA 中的 usage.cost_rmb 与最后一行日志。"""
    try:
        usage = (qa.extra.get("usage") if isinstance(getattr(qa, "extra", None), dict) else None) or get_usage()
        usage.setdefault("cached_tokens", 0)
        cfg = core.validate_config(config if isinstance(config, dict) else {})
        cost = estimate_cost(usage, cfg)
        usage["cost_rmb"] = round(cost, 4)
        if isinstance(getattr(qa, "extra", None), dict):
            qa.extra["usage"] = usage
        line = _usage_log(usage, cfg, cost)
        if logs:
            logs[-1] = line
        else:
            logs = [line]
    except Exception:
        pass
    return qa, logs


def _replace_attr_in_modules(old, new):
    """把各模块里 `from ... import old` 形成的旧函数引用替换为补丁函数（跳过本模块）。"""
    this_mod = sys.modules.get(__name__)
    for mod in list(sys.modules.values()):
        if mod is None or mod is this_mod:
            continue
        try:
            d = getattr(mod, "__dict__", None)
            if not isinstance(d, dict):
                continue
            for name, val in list(d.items()):
                if val is old:
                    d[name] = new
        except Exception:
            pass


def install() -> None:
    """挂载运行时补丁（幂等，只需执行一次）。"""
    global _INSTALLED, _ORIG_RESET, _ORIG_RECORD, _ORIG_GET
    global _ORIG_PROCESS_FILE, _ORIG_TRANSLATE_DOC
    if _INSTALLED:
        return
    _INSTALLED = True

    # 1) 配置白名单与默认单价（Doubao-Seed-2.0-lite 0–32K 基础模型：0.6 / 0.12 / 3.6）
    core._USAGE.setdefault("cached_tokens", 0)
    core.DEFAULT_CONFIG["price_input_per_m"] = 0.6
    core.DEFAULT_CONFIG["price_cached_input_per_m"] = 0.12
    core.DEFAULT_CONFIG["price_output_per_m"] = 3.6
    core._NUM_RANGES["price_cached_input_per_m"] = (0.0, 1000.0)

    # 2) token 统计函数：记录 old 引用后替换 core，并同步所有已导入绑定
    _ORIG_RESET, _ORIG_RECORD, _ORIG_GET = core.reset_usage, core.record_usage, core.get_usage
    core.reset_usage = reset_usage
    core.record_usage = record_usage
    core.get_usage = get_usage
    _replace_attr_in_modules(_ORIG_RESET, reset_usage)
    _replace_attr_in_modules(_ORIG_RECORD, record_usage)
    _replace_attr_in_modules(_ORIG_GET, get_usage)

    # 3) process_file（图纸/文件统一入口）包装：原函数算完旧口径后重写费用与日志
    pkg = sys.modules.get("dwg_translator")
    if pkg is not None and hasattr(pkg, "process_file"):
        _ORIG_PROCESS_FILE = pkg.process_file

        @functools.wraps(_ORIG_PROCESS_FILE)
        def process_file(input_path, output_path, config, progress_cb=None):
            qa, logs = _ORIG_PROCESS_FILE(input_path, output_path, config, progress_cb=progress_cb)
            return _rewrite_result(qa, logs, config)

        pkg.process_file = process_file
        _replace_attr_in_modules(_ORIG_PROCESS_FILE, process_file)

    # 4) 通用文件翻译入口包装
    _ORIG_TRANSLATE_DOC = ft.translate_document_file

    @functools.wraps(_ORIG_TRANSLATE_DOC)
    def translate_document_file(input_path, output_path, config, target_lang="en", progress_cb=None):
        qa, logs = _ORIG_TRANSLATE_DOC(input_path, output_path, config, target_lang, progress_cb=progress_cb)
        return _rewrite_result(qa, logs, config)

    ft.translate_document_file = translate_document_file
    _replace_attr_in_modules(_ORIG_TRANSLATE_DOC, translate_document_file)


def render() -> None:
    """每次 rerun 调用：渲染侧边栏单价设置并同步到 DEFAULT_CONFIG。"""
    install()
    if not _runtime_ok():
        return
    for key, val in _DEFAULT_PRICES.items():
        if key not in st.session_state:
            st.session_state[key] = val
    with st.sidebar.expander("费用估算单价（元/百万 tokens）", expanded=False):
        st.caption("按接入点模型实际单价填写；估算不含免费额度、代金券与低优折扣。")
        price_in = st.number_input(
            "输入单价（未命中缓存）", min_value=0.0, max_value=1000.0,
            step=0.1, format="%.2f", key="dw_price_input_per_m",
        )
        price_cached = st.number_input(
            "缓存命中输入单价", min_value=0.0, max_value=1000.0,
            step=0.05, format="%.2f", key="dw_price_cached_input_per_m",
        )
        price_out = st.number_input(
            "输出单价", min_value=0.0, max_value=1000.0,
            step=0.5, format="%.2f", key="dw_price_output_per_m",
        )
        st.caption("参考 Doubao-Seed-2.0-lite（单次输入≤32K、常规基础模型）：0.6 / 0.12 / 3.6；"
                   "低延迟（Fast）翻倍、低优（Flex）减半，单次输入超 32K 会涨档，请按账单改。"
                   "估算不含免费额度与优惠。")
    core.DEFAULT_CONFIG["price_input_per_m"] = float(price_in)
    core.DEFAULT_CONFIG["price_cached_input_per_m"] = float(price_cached)
    core.DEFAULT_CONFIG["price_output_per_m"] = float(price_out)
