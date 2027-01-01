# -*- coding: utf-8 -*-
"""质检报告离线测试：第一期验收 A/B 用例、QC-017 日期 D/E 用例、金标准集回归。"""
import csv
import io
import json
import os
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
    assert s["交付建议"] == "未达成：修复确定性问题后交付"
    assert s["未处置确定性数"] == s["确定性问题数"] >= 1
    assert "未处置确定性" in s["交付结论"] and "应译总数2条" in s["交付结论"]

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


# --- QC-017 日期核对（D1-D10 正例 / E1-E10 反例）---------------------------

def _date(src, tgt, **kw):
    return build_qc_report([{"name": "图纸.dwg", "rows": [_row(src, tgt)]}],
                           **kw)


def test_qc017_ambiguous_slash_date_suspected_not_p0():
    rep = _date("03/04/2026", "04/03/2026")
    hits = [i for i in rep["issues"] if i["规则"] == "QC-017"]
    assert len(hits) == 1
    assert hits[0]["严重程度"] == "P1" and hits[0]["确定性"] == "疑似"
    assert "歧义" in hits[0]["证据"]
    assert "QC-003" not in _rules(rep)       # 日期不与数字规则重复报


def test_qc017_with_format_convention_is_deterministic_p0():
    rep = _date("03/04/2026", "04/03/2026",
                source_date_format="MM/DD/YYYY",
                target_date_format="MM/DD/YYYY")
    hits = [i for i in rep["issues"] if i["规则"] == "QC-017"]
    assert len(hits) == 1
    assert hits[0]["严重程度"] == "P0" and hits[0]["确定性"] == "确定性"
    assert "2026-03-04" in hits[0]["证据"] and "2026-04-03" in hits[0]["证据"]


def test_qc017_equivalent_formats_not_reported():
    for src, tgt in [("2026-12-30", "30 Dec 2026"),
                     ("2026年12月", "Dec 2026"),
                     ("30-Dec-26", "2026-12-30"),
                     ("12月30日", "Dec 30"),
                     ("A-2026-03", "A-2026-03"),
                     ("SCALE 1:30", "比例 1:30"),
                     ("30 days", "30天")]:
        assert _date(src, tgt)["issues"] == [], (src, tgt)


# --- 金标准集回归 ----------------------------------------------------------

def test_golden_cases_all_pass():
    path = os.path.join(os.path.dirname(__file__), "golden",
                        "qc_golden_cases.json")
    doc = json.load(open(path, encoding="utf-8"))
    cases = [c for c in doc["cases"] if c["status"] == "active"]
    assert len(cases) >= 30
    # 正反例配平、case_id 不复用
    verdicts = [c["expected_verdict"] for c in cases]
    assert verdicts.count("no_report") >= verdicts.count("report") // 2
    assert len({c["case_id"] for c in doc["cases"]}) == len(doc["cases"])
    cert_map = {"deterministic": "确定性", "suspected": "疑似"}
    for case in cases:
        ctx = case.get("context") or {}
        if ctx.get("rows"):
            rows = [_row(s, t, status=st, agg=agg)
                    for s, t, st, agg in ctx["rows"]]
        else:
            rows = [_row(case["source_text_redacted"],
                         case["target_text_redacted"],
                         status=ctx.get("status", "已落图"),
                         reason=ctx.get("reason", ""))]
        rep = build_qc_report(
            [{"name": "金标准.dwg", "rows": rows}],
            source_date_format=ctx.get("source_date_format"),
            target_date_format=ctx.get("target_date_format"))
        hits = [i for i in rep["issues"] if i["规则"] == case["rule_id"]]
        if case["expected_verdict"] == "no_report":
            assert not hits, (case["case_id"], hits)
        else:
            assert hits, (case["case_id"], rep["issues"])
            assert hits[0]["严重程度"] == case["expected_severity"], case["case_id"]
            assert hits[0]["确定性"] == cert_map[case["expected_certainty"]], \
                case["case_id"]


def test_golden_cases_schema_and_governance():
    """金标准集治理：必填齐全、枚举合法、ID 唯一、正反配平、P0 确认状态。"""
    path = os.path.join(os.path.dirname(__file__), "golden",
                        "qc_golden_cases.json")
    doc = json.load(open(path, encoding="utf-8"))
    cases = doc["cases"]
    required = {"case_id", "case_source", "issue_type", "rule_id",
                "direction", "profession", "source_text_redacted",
                "target_text_redacted", "context", "expected_verdict",
                "expected_severity", "expected_certainty", "rationale",
                "regression_purpose", "false_positive_guard", "created_at",
                "status", "reviewer_status", "redaction_note"}
    enums = {
        "case_source": {"real", "synthetic", "false_positive"},
        "expected_verdict": {"report", "suspected", "no_report"},
        "expected_severity": {"P0", "P1", "P2", "P3", "none"},
        "expected_certainty": {"deterministic", "suspected", "none"},
        "status": {"active", "deprecated"},
        "reviewer_status": {"human_confirmed", "pending"},
        "confirmed_by": {"owner", "pending_owner_confirmation",
                         "not_required"},
    }
    assert len({c["case_id"] for c in cases}) == len(cases)   # ID 永不复用
    for c in cases:
        assert required <= set(c), (c.get("case_id"), required - set(c))
        for field, allowed in enums.items():
            if field in c:
                assert c[field] in allowed, (c["case_id"], field, c[field])
        if c["expected_severity"] == "P0":
            assert c.get("confirmed_by"), c["case_id"]        # P0 确认状态
        if c["status"] == "deprecated":
            assert c.get("deprecation_reason"), c["case_id"]  # 只废弃不删除
        if c["expected_verdict"] == "no_report":
            assert c["expected_severity"] == "none"
            assert c["expected_certainty"] == "none"
    active = [c for c in cases if c["status"] == "active"]
    verdicts = [c["expected_verdict"] for c in active]
    positives = verdicts.count("report") + verdicts.count("suspected")
    assert verdicts.count("no_report") >= positives // 2      # 正反配平


def test_qc017_inference_threshold_and_side_separation():
    """推断门槛：单样本/重复样本不消歧；两侧分别推断不跨侧套用。"""
    main = _row("03/04/2026", "04/03/2026")
    ev = _row("27/08/2026", "27/08/2026")
    # 同一样本重复出现只算一个 -> 疑似，证据写明样本数与范围
    rep = build_qc_report([{"name": "t.dwg", "rows": [main, ev, dict(ev)]}])
    hits = [i for i in rep["issues"] if i["规则"] == "QC-017"]
    assert len(hits) == 1 and hits[0]["确定性"] == "疑似"
    assert "仅 1 个独立无歧义样本" in hits[0]["证据"]
    assert "原文侧" in hits[0]["证据"] and "译文侧" in hits[0]["证据"]
    # 只有原文侧双样本、译文侧无证据 -> 不跨侧套用，仍疑似
    rows = [main, _row("27/08/2026", "2026年8月27日"),
            _row("28/09/2026", "2026年9月28日")]
    rep = build_qc_report([{"name": "t.dwg", "rows": rows}])
    hits = [i for i in rep["issues"] if i["规则"] == "QC-017"]
    assert len(hits) == 1 and hits[0]["确定性"] == "疑似"
    assert "原文侧文件级推断" in hits[0]["证据"]


# --- 备注不等于判定：结论现算、三数同句（2027-01-01）-------------------

def test_conclusion_clean_is_deliverable_with_zero_counts():
    rep = _one([_row("FIRE DAMPER", "防火阀")])
    s = rep["summary"]
    assert s["交付建议"] == "可交付"
    assert (s["未处置确定性数"], s["未处置疑似数"], s["没查文本数"]) == (0, 0, 0)
    assert s["交付结论"].startswith("可交付（未处置确定性0条")


def test_conclusion_suspected_only_needs_human_check():
    rep = _date("03/04/2026", "04/03/2026")
    s = rep["summary"]
    if s["未处置确定性数"] == 0 and s["未处置疑似数"] > 0:
        assert s["交付建议"] == "需人工抽查后交付"


def test_conclusion_deterministic_blocks_deliverable():
    rep = _one([_row("LEVEL .90", "标高 90"), _row("FIRE DAMPER", "防火阀")])
    s = rep["summary"]
    assert s["未处置确定性数"] >= 1
    assert s["交付建议"].startswith("未达成")
    assert "可交付" not in s["交付结论"].split("（")[0]
    text = qc_report_to_csv(rep)
    assert "交付结论" in text and "未处置确定性" in text
