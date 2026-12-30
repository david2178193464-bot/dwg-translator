# -*- coding: utf-8 -*-
"""批量翻译「每单成本报告」：批次=一单，逐张对账 + 汇总 + CSV + ZIP 打包。

纯函数模块，不依赖 Streamlit，可离线测试。数据来源复用现有统计：
- QAReport（total/unique/translated/skipped/placed/no_slot、extra.all_text/
  extra.sent_unique/extra.usage/extra.translation_table）；
- usage.cost_rmb 已由 cost_patch 按侧边栏可调单价算好，本模块优先采用，
  缺失时才按传入单价（输入/缓存命中/输出，元/百万 tokens）复算；
- 报告明确标注「估算」与所用单价，不编造价格。
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from typing import Dict, List, Optional

from .qc_report import build_qc_report, qc_report_to_csv
from .text_pipeline import rows_to_csv

REPORT_COLUMNS = [
    "文件名", "状态", "失败原因", "文本总数", "待翻译", "已落图",
    "跳过/预过滤", "无空位", "唯一送模型", "API调用次数",
    "输入tokens", "缓存命中tokens", "输出tokens", "合计tokens",
    "估算费用(元)", "耗时(秒)",
]

_SUM_KEYS = [
    "文本总数", "待翻译", "已落图", "跳过/预过滤", "无空位", "唯一送模型",
    "API调用次数", "输入tokens", "缓存命中tokens", "输出tokens", "合计tokens",
]


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _float(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def estimate_cost_rmb(usage: dict, prices: dict) -> float:
    """三档单价复算（与 cost_patch.estimate_cost 同口径）。"""
    prompt = max(0, _int(usage.get("prompt_tokens")))
    cached = min(max(0, _int(usage.get("cached_tokens"))), prompt)
    completion = max(0, _int(usage.get("completion_tokens")))
    return ((prompt - cached) / 1e6 * _float(prices.get("price_input_per_m"))
            + cached / 1e6 * _float(prices.get("price_cached_input_per_m"))
            + completion / 1e6 * _float(prices.get("price_output_per_m")))


def _prices_from_cfg(cfg: Optional[dict]) -> dict:
    cfg = cfg or {}
    return {
        "price_input_per_m": _float(cfg.get("price_input_per_m")),
        "price_cached_input_per_m": _float(cfg.get("price_cached_input_per_m")),
        "price_output_per_m": _float(cfg.get("price_output_per_m")),
    }


def file_row(result: dict, prices: dict) -> dict:
    """一张成功图纸的结果 dict（app._worker 的 results 元素）→ 报告行。"""
    qa = result.get("qa")
    extra = getattr(qa, "extra", None) or {}
    usage = extra.get("usage") or {}
    total_text = _int(extra.get("all_text")) or _int(getattr(qa, "total", 0))
    to_translate = _int(getattr(qa, "total", 0))
    # 跳过/预过滤 = 全部文字中未进入待翻译的（预过滤/图框/编号等）
    #               + 待翻译中翻译失败跳过的（qa.skipped）
    skipped = max(0, total_text - to_translate) + _int(getattr(qa, "skipped", 0))
    sent_unique = extra.get("sent_unique")
    if sent_unique is None:
        sent_unique = _int(getattr(qa, "unique", 0))
    cost = usage.get("cost_rmb")
    cost = _float(cost) if cost is not None else estimate_cost_rmb(usage, prices)
    placed = _int(getattr(qa, "placed", 0))
    reasons = list(result.get("format_errors") or [])
    # 状态如实反映落图完整度：待翻译未全部落图不能记“成功”
    # （曾出现 74 条只落图 17 条仍记成功的误报，报价/交付对账会被误导）。
    if to_translate > 0 and placed <= 0:
        status = "失败"
        reasons.append(f"待翻译 {to_translate} 条，0 条落图")
    elif placed < to_translate:
        status = "部分成功"
        reasons.append(f"待翻译 {to_translate} 条，仅落图 {placed} 条，"
                       f"缺 {to_translate - placed} 条")
    elif reasons:
        status = "部分成功"
    else:
        status = "成功"
    return {
        "文件名": result.get("name", ""),
        "状态": status,
        "失败原因": "；".join(reasons),
        "文本总数": total_text,
        "待翻译": to_translate,
        "已落图": placed,
        "跳过/预过滤": skipped,
        "无空位": _int(getattr(qa, "no_slot", 0)),
        "唯一送模型": _int(sent_unique),
        "API调用次数": _int(usage.get("api_calls")),
        "输入tokens": _int(usage.get("prompt_tokens")),
        "缓存命中tokens": _int(usage.get("cached_tokens")),
        "输出tokens": _int(usage.get("completion_tokens")),
        "合计tokens": _int(usage.get("total_tokens"))
                      or _int(usage.get("prompt_tokens")) + _int(usage.get("completion_tokens")),
        "估算费用(元)": round(cost, 4),
        "耗时(秒)": round(_float(result.get("elapsed")), 1),
    }


def failure_row(failure: dict) -> dict:
    row = {k: 0 for k in _SUM_KEYS}
    row.update({
        "文件名": failure.get("name", ""),
        "状态": "失败",
        "失败原因": str(failure.get("error", "") or ""),
        "估算费用(元)": 0.0,
        "耗时(秒)": round(_float(failure.get("elapsed")), 1),
    })
    return row


def build_batch_report(results: List[dict], failures: List[dict],
                       cfg: Optional[dict] = None,
                       batch_name: str = "", stopped: bool = False) -> dict:
    """汇总一单：rows 逐张（含失败），summary 对账=各行之和。"""
    prices = _prices_from_cfg(cfg)
    rows = [file_row(r, prices) for r in (results or [])]
    rows += [failure_row(f) for f in (failures or [])]
    summary = {k: sum(_int(r[k]) for r in rows) for k in _SUM_KEYS}
    total_cost = round(sum(_float(r["估算费用(元)"]) for r in rows), 4)
    total_elapsed = round(sum(_float(r["耗时(秒)"]) for r in rows), 1)
    n = len(rows)
    ok = sum(1 for r in rows if r["状态"] == "成功")
    partial = sum(1 for r in rows if r["状态"] == "部分成功")
    summary.update({
        "总张数": n,
        "成功张数": ok,
        "部分成功张数": partial,
        "失败张数": n - ok - partial,
        "总费用(元)": total_cost,
        "总耗时(秒)": total_elapsed,
        "平均每张费用(元)": round(total_cost / n, 4) if n else 0.0,
        "平均每张耗时(秒)": round(total_elapsed / n, 1) if n else 0.0,
    })
    return {
        "batch_name": batch_name,
        "stopped": bool(stopped),
        "prices": prices,
        "rows": rows,
        "summary": summary,
    }


def report_to_csv(report: dict) -> str:
    """报告 CSV 文本（调用方以 utf-8-sig 编码写出，Excel 不乱码）。

    结构：标题/单价说明行 → 逐张表 → 汇总行。数字与 summary 对账一致。
    """
    prices = report.get("prices") or {}
    s = report.get("summary") or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["每单成本报告（估算）", report.get("batch_name", "")])
    w.writerow([
        "单价(元/百万tokens)",
        f"输入 {prices.get('price_input_per_m', 0)}",
        f"缓存命中 {prices.get('price_cached_input_per_m', 0)}",
        f"输出 {prices.get('price_output_per_m', 0)}",
        "费用为按单价估算，不含免费额度与优惠；以火山方舟账单为准",
    ])
    if report.get("stopped"):
        w.writerow(["注意", "本单被手动停止，以下仅为已处理文件"])
    w.writerow([])
    w.writerow(REPORT_COLUMNS)
    for r in report.get("rows") or []:
        w.writerow([r.get(k, "") for k in REPORT_COLUMNS])
    w.writerow([])
    w.writerow(["汇总", f"共 {s.get('总张数', 0)} 张（成功 {s.get('成功张数', 0)} / "
                         f"部分成功 {s.get('部分成功张数', 0)} / "
                         f"失败 {s.get('失败张数', 0)}）"])
    for k in _SUM_KEYS:
        w.writerow([k, s.get(k, 0)])
    w.writerow(["总费用(元)", s.get("总费用(元)", 0)])
    w.writerow(["总耗时(秒)", s.get("总耗时(秒)", 0)])
    w.writerow(["平均每张费用(元)", s.get("平均每张费用(元)", 0)])
    w.writerow(["平均每张耗时(秒)", s.get("平均每张耗时(秒)", 0)])
    return buf.getvalue()


_ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_arcname(name: str, used: set) -> str:
    """ZIP 内文件名：保留中文原名，只去掉路径分隔/非法字符，重名加序号。"""
    base = os.path.basename(str(name or "")).strip()
    base = _ILLEGAL.sub("_", base).strip(". ") or "未命名"
    stem, ext = os.path.splitext(base)
    cand, i = base, 2
    while cand in used:
        cand = f"{stem}({i}){ext}"
        i += 1
    used.add(cand)
    return cand


def build_batch_zip(zip_path: str, results: List[dict], report: dict,
                    report_name: str = "每单成本报告.csv") -> List[str]:
    """打包一单：译文 + 对照表 + 质检问题清单 + 成本报告。返回包内清单。"""
    used: set = set()
    manifest: List[str] = []
    qc_files: List[dict] = []
    qc_stats: Dict[str, int] = {}
    prices = report.get("prices") or {}
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for r in results or []:
            outs = r.get("outputs") or (
                [{"path": r["out_path"]}] if r.get("out_path") else [])
            for o in outs:
                p = o.get("path", "")
                if p and os.path.isfile(p):
                    arc = safe_arcname(os.path.basename(p), used)
                    zf.write(p, arcname=arc)
                    manifest.append(arc)
            table = (getattr(r.get("qa"), "extra", None) or {}).get(
                "translation_table") or []
            if table:
                stem = os.path.splitext(os.path.basename(r.get("name", "图纸")))[0]
                arc = safe_arcname(f"{stem}_对照表.csv", used)
                zf.writestr(arc, rows_to_csv(table).encode("utf-8-sig"))
                manifest.append(arc)
                qc_files.append({"name": r.get("name", "图纸"), "rows": table})
                # 只用有对照表的文件做质检对账，避免无表文件造成假差异
                row = file_row(r, prices)
                for key in ["文本总数", "待翻译", "已落图", "跳过/预过滤",
                            "无空位", "唯一送模型"]:
                    qc_stats[key] = qc_stats.get(key, 0) + _int(row.get(key))
        if qc_files:
            qc = build_qc_report(qc_files, qc_stats)
            arc = safe_arcname("质检问题清单.csv", used)
            zf.writestr(arc, qc_report_to_csv(qc).encode("utf-8-sig"))
            manifest.append(arc)
        arc = safe_arcname(report_name, used)
        zf.writestr(arc, report_to_csv(report).encode("utf-8-sig"))
        manifest.append(arc)
    return manifest
