# -*- coding: utf-8 -*-
"""批量翻译 + 每单成本报告离线测试（mock，零 API）。"""
import csv
import io
import zipfile
from types import SimpleNamespace

from dwg_translator.batch_report import (
    build_batch_report, build_batch_zip, report_to_csv, safe_arcname,
)

CFG = {"price_input_per_m": 0.6, "price_cached_input_per_m": 0.12,
       "price_output_per_m": 3.6}


def _result(name, out_path, *, all_text, total, placed, skipped, sent,
            usage, elapsed, table=None):
    qa = SimpleNamespace(
        total=total, unique=sent + 5, translated=placed, skipped=skipped,
        placed=placed, no_slot=0, problems=[],
        extra={"all_text": all_text, "sent_unique": sent, "usage": usage,
               "translation_table": table or []},
    )
    return {"name": name, "out_path": str(out_path),
            "outputs": [{"fmt": "DXF", "path": str(out_path)}],
            "format_errors": [], "qa": qa, "elapsed": elapsed}


def _mock_batch(tmp_path):
    a = tmp_path / "通风系统图_译文.dxf"
    a.write_bytes(b"DXF-A")
    b = tmp_path / "电气平面图_译文.dxf"
    b.write_bytes(b"DXF-B")
    results = [
        _result("通风系统图.dwg", a, all_text=359, total=160, placed=160,
                skipped=0, sent=32, elapsed=35.3,
                usage={"api_calls": 4, "prompt_tokens": 30000,
                       "cached_tokens": 10000, "completion_tokens": 9339,
                       "total_tokens": 39339, "cost_rmb": 0.0295},
                table=[{"原文": "FIRE DAMPER", "译文": "防火阀", "状态": "已落图",
                        "原因": "", "布局": "Model", "图层": "0", "聚合行数": 1}]),
        _result("电气平面图.pdf", b, all_text=100, total=80, placed=78,
                skipped=2, sent=50, elapsed=20.0,
                usage={"api_calls": 3, "prompt_tokens": 20000,
                       "cached_tokens": 0, "completion_tokens": 5000,
                       "total_tokens": 25000}),  # 无 cost_rmb，走单价复算
    ]
    failures = [{"name": "损坏的图纸.dwg", "error": "DWG 转换失败：文件损坏",
                 "elapsed": 2.5}]
    return results, failures


def test_batch_report_rows_and_reconciliation(tmp_path):
    results, failures = _mock_batch(tmp_path)
    rep = build_batch_report(results, failures, CFG, batch_name="测试单")
    rows, s = rep["rows"], rep["summary"]
    assert [r["状态"] for r in rows] == ["成功", "部分成功", "失败"]  # 78/80 落图不算成功
    assert "缺 2 条" in rows[1]["失败原因"]
    # 跳过/预过滤 = 全部-待翻译 + 翻译失败跳过
    assert rows[0]["跳过/预过滤"] == 359 - 160
    assert rows[1]["跳过/预过滤"] == 20 + 2
    assert rows[2]["失败原因"] == "DWG 转换失败：文件损坏"
    assert rows[0]["唯一送模型"] == 32  # sent_unique，不含确定性译法
    # 第二张费用按单价复算：20000/1e6*0.6 + 5000/1e6*3.6 = 0.03
    assert rows[1]["估算费用(元)"] == 0.03
    # 汇总 = 各行之和（对账）
    for k in ["文本总数", "待翻译", "已落图", "跳过/预过滤", "唯一送模型",
              "API调用次数", "输入tokens", "输出tokens", "合计tokens"]:
        assert s[k] == sum(r[k] for r in rows), k
    assert s["总张数"] == 3 and s["成功张数"] == 1 and s["部分成功张数"] == 1 and s["失败张数"] == 1
    assert s["总费用(元)"] == round(0.0295 + 0.03, 4)
    assert s["总耗时(秒)"] == 57.8
    assert s["平均每张费用(元)"] == round(s["总费用(元)"] / 3, 4)


def test_report_csv_bom_and_content(tmp_path):
    results, failures = _mock_batch(tmp_path)
    rep = build_batch_report(results, failures, CFG, batch_name="客户A单")
    raw = report_to_csv(rep).encode("utf-8-sig")
    assert raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM，Excel 不乱码
    text = raw.decode("utf-8-sig")
    assert "每单成本报告（估算）" in text and "客户A单" in text
    assert "输入 0.6" in text and "缓存命中 0.12" in text and "输出 3.6" in text
    assert "通风系统图.dwg" in text and "损坏的图纸.dwg" in text
    assert "DWG 转换失败：文件损坏" in text
    rows = list(csv.reader(io.StringIO(text)))
    total_row = [r for r in rows if r and r[0] == "总费用(元)"][0]
    assert float(total_row[1]) == rep["summary"]["总费用(元)"]


def test_batch_zip_manifest_chinese_names_and_report(tmp_path):
    results, failures = _mock_batch(tmp_path)
    rep = build_batch_report(results, failures, CFG)
    zp = tmp_path / "翻译结果.zip"
    manifest = build_batch_zip(str(zp), results, rep,
                               report_name="每单成本报告_20261230.csv")
    with zipfile.ZipFile(zp) as zf:
        names = zf.namelist()
        assert names == manifest
        # 中文文件名保留，不剥成下划线；含译文+对照表+报告
        assert "通风系统图_译文.dxf" in names
        assert "电气平面图_译文.dxf" in names
        assert "通风系统图_对照表.csv" in names
        assert "每单成本报告_20261230.csv" in names
        assert zf.read("每单成本报告_20261230.csv").startswith(b"\xef\xbb\xbf")
        assert "防火阀" in zf.read("通风系统图_对照表.csv").decode("utf-8-sig")


def test_safe_arcname_dedupe_and_illegal():
    used = set()
    assert safe_arcname("图纸/一.dxf", used) == "一.dxf"
    assert safe_arcname("一.dxf", used) == "一(2).dxf"
    assert safe_arcname("a:b*c?.dxf", used) == "a_b_c_.dxf"
    assert safe_arcname("", used) == "未命名"


def test_empty_and_all_failed_batch():
    rep = build_batch_report([], [{"name": "x.dwg", "error": "坏了",
                                   "elapsed": 1}], CFG)
    assert rep["summary"]["总张数"] == 1
    assert rep["summary"]["失败张数"] == 1
    assert rep["summary"]["总费用(元)"] == 0
    assert build_batch_report([], [], CFG)["summary"]["平均每张费用(元)"] == 0


def test_partial_and_zero_placed_not_reported_as_success(tmp_path):
    # 回归：74 条只落图 17 条曾被成本报告记为“成功”
    out = tmp_path / "x.pdf"; out.write_bytes(b"PDF")
    partial = _result("半成品.pdf", out, all_text=74, total=74, placed=17,
                      skipped=57, sent=57, elapsed=5.0, usage={})
    zero = _result("全军覆没.pdf", out, all_text=10, total=10, placed=0,
                   skipped=10, sent=10, elapsed=5.0, usage={})
    rep = build_batch_report([partial, zero], [], CFG)
    assert [r["状态"] for r in rep["rows"]] == ["部分成功", "失败"]
    assert "缺 57 条" in rep["rows"][0]["失败原因"]
    s = rep["summary"]
    assert (s["成功张数"], s["部分成功张数"], s["失败张数"]) == (0, 1, 1)
    assert "部分成功 1" in report_to_csv(rep)
