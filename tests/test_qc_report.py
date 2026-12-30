# -*- coding: utf-8 -*-
"""质检报告第一期离线测试：设计稿验收用例 A1/A3/A4/A5/A8/A9、B1/B2/B3/B5/B6/B7。"""
import csv
import io
import zipfile
from types import SimpleNamespace

from dwg_translator.batch_report import build_batch_report, build_batch_zip
from dwg_translator.qc_report import (
    build_qc_report, qc_issues_to_csv, qc_report_to_csv,
)


def _row(src, tgt="", status="已落图", reason="", layout="Model",
         layer="A-TEXT", agg=1):
    return {"原文": src, "译文": tgt, "状态": status, "原因": reason,
            "布局": layout, "图层": layer, "聚合行数": agg}


def _rules(report):
    return [i["规则"] for i in report["issues"]]


def _one(rows, name="图纸.dwg", stats=None):
    return build_qc_report([{"name": name, "rows": rows}], stats)


# --- 正例 ---------------------------------------------------------------

def test_a1_same_source_only_one_translated():
    rows = [_row("FIRE DAMPER", "防火阀")]
    rows += [_row("FIRE DAMPER", "", status="翻译失败（保留原文）")
             for _ in range(4)]
    rep = _one(rows)
    hits = [i for i in rep["issues"] if i["规则"] == "QC-002"]
    assert len(hits) == 1
    assert hits[0]["发生次数"] == 5
    assert hits[0]["位置"].count("第") == 5       # 全部 5 个位置都列出
    assert hits[0]["严重程度"] in ("P0", "P1")
    assert hits[0]["确定性"] == "确定性"


def test_a3_abbreviation_two_translations_suspected():
    rows = [_row("EAD", "排风阀"), _row("EAD", "排风口"),
            _row("EAD", "排风阀")]
    rep = _one(rows)
    hits = [i for i in rep["issues"] if i["规则"] == "QC-007"]
    assert len(hits) == 1
    assert hits[0]["确定性"] == "疑似" and hits[0]["置信度"] < 1
    assert "排风阀" in hits[0]["译文"] and "排风口" in hits[0]["译文"]
    assert "QC-002" not in _rules(rep)            # 缩写不重复报


def test_a4_decimal_point_lost_is_p0():
    rep = _one([_row("LEVEL .90", "标高 90")])
    hits = [i for i in rep["issues"] if i["规则"] == "QC-003"]
    assert len(hits) == 1 and hits[0]["严重程度"] == "P0"
    assert "0.9" in hits[0]["证据"] and "90" in hits[0]["证据"]


def test_a5_reference_drawing_number_lost():
    rep = _one([_row("REFER TO SHEET A-101", "参见图纸")])
    hits = [i for i in rep["issues"] if i["规则"] == "QC-004"]
    assert len(hits) == 1 and hits[0]["严重程度"] == "P0"
    assert "A-101" in hits[0]["证据"]


def test_a8_notes_skipped_in_right_frame():
    rows = [_row("ALL EMERGENCY LIGHTS SHALL BE TESTED MONTHLY", "",
                 status="跳过（右侧图框）", reason="右侧图框/标题栏不翻译")]
    rep = _one(rows)
    hits = [i for i in rep["issues"] if i["规则"] == "QC-012"]
    assert len(hits) == 1 and hits[0]["严重程度"] == "P0"
    assert hits[0]["确定性"] == "疑似"


def test_a9_aggregate_members_not_placed():
    rows = [
        _row("GENERAL NOTES", "总说明", agg=3),
        _row("ALL WORK SHALL COMPLY", "同上（聚合）", status="无空位", agg=3),
        _row("WITH LOCAL CODES", "同上（聚合）", status="落图失败", agg=3),
    ]
    rep = _one(rows)
    hits = [i for i in rep["issues"] if i["规则"] == "QC-015"]
    assert len(hits) == 1
    assert "2 行未落图" in hits[0]["证据"]
    assert hits[0]["位置"].count("第") == 3


# --- 反例 ---------------------------------------------------------------

def test_b1_decimal_equivalent_not_reported():
    rep = _one([_row("LEVEL .90", "标高 0.90")])
    assert "QC-003" not in _rules(rep)


def test_b2_thousands_separator_not_reported():
    rep = _one([_row("WIDTH 1,000 mm", "宽度 1000 mm")])
    assert "QC-003" not in _rules(rep)


def test_b3_reference_number_kept_not_reported():
    rep = _one([_row("REFER TO SHEET A-101", "参见图纸 A-101")])
    assert "QC-004" not in _rules(rep)
    assert "QC-003" not in _rules(rep)


def test_b5_aggregate_all_placed_not_reported():
    rows = [
        _row("GENERAL NOTES", "总说明", agg=3),
        _row("ALL WORK SHALL COMPLY", "同上（聚合）", agg=3),
        _row("WITH LOCAL CODES", "同上（聚合）", agg=3),
    ]
    rep = _one(rows)
    assert "QC-015" not in _rules(rep)
    assert rep["summary"]["覆盖率"] == 1.0


def test_b6_title_block_fields_skipped_not_reported():
    rows = [
        _row("ACME ENGINEERING LTD", "", status="跳过（右侧图框）",
             reason="右侧图框/标题栏不翻译"),
        _row("DRAWING NO A-101", "", status="跳过（预过滤）",
             reason="图签固定字段"),
        _row("2026-12-30", "", status="跳过（预过滤）", reason="日期"),
        _row("Copyright reserved. This document may not be reproduced "
             "in whole or in part", "", status="跳过（右侧图框）",
             reason="右侧图框/标题栏不翻译"),
    ]
    rep = _one(rows)
    assert "QC-012" not in _rules(rep)
    assert rep["summary"]["合法跳过数"] == 4


def test_b7_code_dimension_standard_kept_not_reported():
    rows = [
        _row("1000 mm", "1000 mm"),
        _row("GB 50016-2014", "GB 50016-2014"),
        _row("AHU-RF-01", "AHU-RF-01"),
        _row("DN100", "DN100"),
    ]
    rep = _one(rows)
    assert "QC-001" not in _rules(rep)


# --- 汇总、对账、CSV、ZIP ------------------------------------------------

def test_summary_counts_and_reconciliation():
    rows = [
        _row("FIRE DAMPER", "防火阀"),
        _row("SMOKE DAMPER", "", status="翻译失败（保留原文）"),
        _row("A-101", "", status="跳过（预过滤）", reason="设备编号/图纸代码"),
    ]
    stats = {"文本总数": 3, "待翻译": 2, "已落图": 1, "无空位": 0,
             "跳过/预过滤": 2, "唯一送模型": 2}
    rep = _one(rows, stats=stats)
    s = rep["summary"]
    assert (s["文本总数"], s["应译数"], s["已放置数"]) == (3, 2, 1)
    assert s["覆盖率"] == 0.5
    assert s["对账状态"] == "对账一致" and s["对账差异"] == []
    assert s["确定性问题数"] >= 1
    assert s["交付建议"] in ("修复 P0 后交付", "需人工抽查")

    bad = _one(rows, stats={**stats, "已落图": 2})
    assert bad["summary"]["对账状态"] == "对账不一致"
    assert any("已落图" in d for d in bad["summary"]["对账差异"])


def test_qc_csv_structure():
    rep = _one([_row("LEVEL .90", "标高 90")])
    text = qc_report_to_csv(rep)
    assert "批量交付质检报告" in text and "覆盖率" in text
    assert "QC-003" in text and "P0" in text
    rows = list(csv.reader(io.StringIO(qc_issues_to_csv(rep["issues"]))))
    assert rows[0][1] == "规则" and rows[1][1] == "QC-003"


def test_batch_zip_includes_qc_csv(tmp_path):
    out = tmp_path / "图纸_译文.dxf"
    out.write_bytes(b"DXF")
    table = [_row("LEVEL .90", "标高 90"), _row("FIRE DAMPER", "防火阀")]
    qa = SimpleNamespace(
        total=2, unique=2, translated=2, skipped=0, placed=2, no_slot=0,
        problems=[], extra={"all_text": 2, "sent_unique": 2, "usage": {},
                            "translation_table": table})
    results = [{"name": "图纸.dwg", "out_path": str(out),
                "outputs": [{"fmt": "DXF", "path": str(out)}],
                "format_errors": [], "qa": qa, "elapsed": 1.0}]
    rep = build_batch_report(results, [], {})
    zp = tmp_path / "结果.zip"
    manifest = build_batch_zip(str(zp), results, rep)
    assert "质检问题清单.csv" in manifest
    with zipfile.ZipFile(zp) as zf:
        qc = zf.read("质检问题清单.csv").decode("utf-8-sig")
    assert "QC-003" in qc and "对账一致" in qc
