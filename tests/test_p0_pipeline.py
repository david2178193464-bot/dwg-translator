# -*- coding: utf-8 -*-
"""P0 离线测试：预过滤/缩略语/聚合/去重落图/统计对齐/样本回归（mock 翻译，不调 API）。"""
import os
import shutil

import ezdxf
import pytest

from dwg_translator import dxf_backend as db
from dwg_translator import dxf_patch
from dwg_translator.core import Box, auto_add_glossary, find_slot
from dwg_translator.text_pipeline import (
    aggregate_items, classify_skip, deterministic_translation, rows_to_csv,
    sanitize_glossary,
)

PROF = "暖通通风专业"
SAMPLE = "/home/hatch/workspace/tools/autocad-mcp/workspace/ventilation-translated.dxf"


# ---------------------------------------------------------------- 单元
@pytest.mark.parametrize("text,reason", [
    ("AHU-RF-01", "设备编号/图纸代码"),
    ("FCU-FF-01", "设备编号/图纸代码"),
    ("ED-01", "设备编号/图纸代码"),
    ("Autodesk Docs://Seven FEC - Saudi Arabia_Revit 2022/a.rvt", "文件路径/URL/邮箱"),
    ("26-Nov-24", "日期"),
    ("16000 L/s", "尺寸/数值标注"),
    ("1 Nos", "尺寸/数值标注"),
    ("710", "尺寸/数值标注"),
    ("MWA", "缩写/人名缩写（未收录）"),
    ("PROJECT TITLE:", "图签固定字段"),
])
def test_classify_skip_reasons(text, reason):
    assert classify_skip(text, "en2zh", PROF) == reason


@pytest.mark.parametrize("text", ["STORAGE", "MALE", "ROOM", "TOP ROOF LEVEL",
                                  "100x100 EAD", "MSFD", "J.C"])
def test_classify_keep(text):
    assert classify_skip(text, "en2zh", PROF) is None


def test_abbreviation_deterministic_consistent():
    assert deterministic_translation("100x100 EAD", PROF) == "100×100 排风管"
    assert deterministic_translation("900x600 EAD", PROF) == "900×600 排风管"
    assert "风阀" not in deterministic_translation("900x600 EAD", PROF)
    assert deterministic_translation("200x150 FAD", PROF) == "200×150 新风管"
    assert deterministic_translation("1500x1500 SED", PROF) == "1500×1500 排烟管"
    assert deterministic_translation("VCD (TYP)", PROF) == "风量调节阀（典型）"
    assert deterministic_translation("MSFD", PROF) == "MSFD（电动防烟防火阀）"
    assert deterministic_translation("MFSD (NC)", PROF) == "MFSD（电动防火阀，常闭）"
    assert deterministic_translation("J.C", PROF) == "清洁间"
    assert deterministic_translation("MALE LOCKER", PROF) == "男更衣室"


def test_sanitize_glossary_removes_polluted():
    g = sanitize_glossary({"900X600 EAD": "900×600 排风风阀", "MSFD": "MSFD",
                           "DUCT": "管道"}, PROF)
    assert "900X600 EAD" not in g
    assert g["MSFD"] == "电动防烟防火阀"  # 强制表覆盖污染条目
    assert g["EAD"] == "排风管"
    assert g["DUCT"] == "管道"


def _item(text, x, y, h=4.0, layer="G-ANNO-TEXT", layout="Model"):
    return {"text": text, "tr_text": text, "x": x, "y": y, "height": h,
            "rotation": 0.0, "layer": layer, "layout_name": layout,
            "box": Box(x, y - h, x + len(text) * h * 0.6, y)}


def test_aggregate_vertical_fragments():
    items = [_item("MALE", 0, 80), _item("LOCKER", 0, 73.5),
             _item("STORAGE", 200, 80), _item("OFFICE", 400, 80),
             _item("SPACE", 400, 73.5)]
    units = aggregate_items(items)
    texts = sorted(u["text"] for u in units)
    assert texts == ["MALE LOCKER", "OFFICE SPACE", "STORAGE"]
    assert sorted(u["agg_n"] for u in units) == [1, 2, 2]


def test_aggregate_notes_paragraph_breaks():
    items = [
        _item("1. THIS DRAWING SHALL BE READ IN CONJUNCTION WITH", 0, 300, 25),
        _item("ALL RELEVANT ARCHITECTURAL AND ENGINEERING", 0, 260, 25),
        _item("SERVICES DRAWINGS AND SPECIFICATIONS.", 0, 220, 25),
        _item("2. ALL PLANT AND EQUIPMENT IS TO BE INSTALLED", 0, 140, 25),
        _item("TO MANUFACTURER RECOMMENDATIONS.", 0, 100, 25),
    ]
    units = aggregate_items(items)
    assert len(units) == 2
    assert units[0]["agg_n"] == 3 and units[1]["agg_n"] == 2


def test_rows_to_csv():
    csv_text = rows_to_csv([{"原文": "AHU-RF-01", "译文": "", "状态": "跳过（预过滤）",
                             "原因": "设备编号/图纸代码", "布局": "Model",
                             "图层": "G", "聚合行数": 1}])
    assert "原文,译文,状态,原因" in csv_text
    assert "AHU-RF-01" in csv_text and "设备编号/图纸代码" in csv_text


# ---------------------------------------------------------- 落图位置
def _slot(block, tw, obstacles=(), placed=()):
    return find_slot(block, tw, 3.2, 4000.0, 3000.0, list(obstacles),
                     list(placed), gap=1.5, margin=0.0, prefer="auto")


def test_room_label_translation_below_centered():
    # 房间标签（样本 MECHANICAL PLANT 聚合包围盒）：译文应落正下方居中，
    # 而不是右移跨墙进相邻房间（旧版右移 71）
    block = Box(2930.6, 694.0, 3000.1, 710.3)
    x, baseline, box = _slot(block, 19.2)
    assert abs((x + 19.2 / 2) - (block.x0 + block.x1) / 2) < 1e-6
    assert baseline < block.y_bottom
    assert box.x1 <= block.x1 + 3.2


def test_below_horizontal_displacement_capped():
    # 下方居中/左/右对齐全被占时，滑动候选也不得把译文中心
    # 滑出原文水平范围外扩一个字高（右侧兜底除外，它在下方/上方之后）
    block = Box(100.0, 100.0, 140.0, 105.0)
    tw = 24.0
    # 占满下方一整行（原文正下方横向大范围）与上方，迫使走右侧兜底
    obstacles = [Box(40.0, 90.0, 200.0, 99.0), Box(40.0, 106.0, 200.0, 115.0)]
    x, baseline, box = _slot(block, tw, obstacles)
    # 右侧兜底：紧贴原文右边缘，而不是远距离滑动
    assert abs(x - (block.x1 + 1.5)) < 1e-6


def test_below_blocked_falls_back_above_then_right():
    # 风管标注：下方有风量行占住居中位置时先试下方其他对齐，
    # 下方全占则落正上方居中，仍不跨到相邻标注
    block = Box(100.0, 100.0, 142.8, 105.2)
    tw = 23.9
    airflow = Box(100.0, 90.0, 115.0, 99.0)  # 下方左侧风量行
    x, baseline, box = _slot(block, tw, [airflow])
    assert baseline < block.y_bottom           # 仍在下方
    assert not box.overlaps(airflow)
    assert box.x1 <= block.x1 + 3.2            # 不越过原文右界太多

    below_full = Box(80.0, 90.0, 170.0, 99.0)
    x, baseline, box = _slot(block, tw, [below_full])
    assert baseline > block.y_top              # 回退正上方
    assert abs((x + tw / 2) - (block.x0 + block.x1) / 2) < 1e-6


def test_auto_add_glossary_rejects_pollution(tmp_path):
    path = str(tmp_path / "auto.json")
    added = auto_add_glossary(
        {"900X600 EAD": "900×600 排风风阀", "MSFD": "MSFD",
         "AHU-RF-01": "空调机组", "SAFETY VALVE": "安全阀"}, path)
    assert "900X600 EAD" not in added
    assert "MSFD" not in added
    assert "AHU-RF-01" not in added
    assert added.get("SAFETY VALVE") == "安全阀"


# ---------------------------------------------------------------- 集成
def _mock_translate(mapping=None):
    def fake(items, cfg, memory, logs, progress_cb=None):
        out, seen = {}, set()
        for it in items:
            key = (it.get("tr_text") or it["text"]).strip()
            if key.upper() in seen:
                continue
            seen.add(key.upper())
            out[key.upper()] = (mapping or {}).get(key, "中文译文")
        return out, [], len(seen)
    return fake


def _run(doc, tmp_path, monkeypatch, mapping=None):
    src = str(tmp_path / "in.dxf")
    out = str(tmp_path / "out.dxf")
    doc.saveas(src)
    monkeypatch.setattr(db, "_translate_unique", _mock_translate(mapping))
    cfg = {"profession": PROF, "direction": "en2zh", "translate_mode": "auto",
           "cad_title_block": "skip", "cad_right_ratio": 0.30,
           "dedupe_repeated_text": True,
           "glossary": {"900X600 EAD": "900×600 排风风阀", "MSFD": "MSFD"}}
    qa, logs = dxf_patch.process_dxf(src, out, cfg)
    return qa, logs, ezdxf.readfile(out)


def test_synthetic_dxf_p0(tmp_path, monkeypatch):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    doc.layers.add("G-ANNO-TEXT")
    def add(text, x, y, h=4.0):
        t = msp.add_text(text, dxfattribs={"height": h, "layer": "G-ANNO-TEXT"})
        t.dxf.insert = (x, y)
    for x in (0, 200, 400):
        add("STORAGE", x, 100)
    add("MALE", 0, 80)
    add("LOCKER", 0, 73.5)
    add("AHU-RF-01", 200, 80)
    add("Autodesk Docs://Seven FEC/x.rvt", 200, 60)
    add("26-Nov-24", 400, 80)
    add("100x100 EAD", 0, 40)
    add("100x100 EAD", 200, 40)
    add("MSFD", 400, 40)
    add("1. THIS DRAWING SHALL BE READ IN CONJUNCTION WITH", 0, 300, 25)
    add("ALL RELEVANT ARCHITECTURAL AND ENGINEERING", 0, 260, 25)
    add("SERVICES DRAWINGS AND SPECIFICATIONS.", 0, 220, 25)

    qa, logs, out = _run(doc, tmp_path, monkeypatch,
                         {"STORAGE": "储藏间", "MALE LOCKER": "男更衣室"})
    table = qa.extra["translation_table"]
    stats = qa.extra["stats"]
    assert len(table) == 14
    assert sum(stats.values()) == 14
    # 去重只省调用：STORAGE 三处都落图
    cn = [e.dxf.text for e in out.modelspace().query("TEXT")
          if e.dxf.layer == "CN_TRANSLATION"]
    assert cn.count("储藏间") == 3
    assert cn.count("100×100 排风管") == 2
    assert any("电动防烟防火阀" in t for t in cn)
    # 聚合：男更衣室一处，不是碎片
    assert cn.count("男更衣室") == 1
    rows = {r["原文"]: r for r in table}
    assert rows["AHU-RF-01"]["原因"] == "设备编号/图纸代码"
    assert "文件路径" in rows["Autodesk Docs://Seven FEC/x.rvt"]["原因"]
    assert rows["26-Nov-24"]["原因"] == "日期"
    # 说明段落原位整段：原文移备份层，中文 MTEXT 落图
    backup = [e for e in out.modelspace() if e.dxf.layer == "EN_ORIGINAL_BACKUP"]
    assert len(backup) == 3
    cn_mtext = [e for e in out.modelspace().query("MTEXT")
                if e.dxf.layer == "CN_TRANSLATION"]
    assert len(cn_mtext) >= 1


@pytest.mark.skipif(not os.path.isfile(SAMPLE), reason="样本 DXF 不在本地")
def test_sample_regression(tmp_path, monkeypatch):
    doc = ezdxf.readfile(SAMPLE)
    for layout in doc.layouts:
        for e in list(layout.query("TEXT MTEXT")):
            if e.dxf.layer == "CN_TRANSLATION":
                layout.delete_entity(e)
    qa, logs, out = _run(doc, tmp_path, monkeypatch)
    table = qa.extra["translation_table"]
    stats = qa.extra["stats"]
    print("\n样本统计:", stats)
    print("跳过原因:", qa.extra["skip_reasons"])
    print(f"待翻译 {qa.total} 唯一 {qa.unique} 已落图 {qa.placed} "
          f"无空位 {qa.no_slot} 空译文 {qa.skipped}")
    assert len(table) == 359
    assert sum(stats.values()) == 359
    # 旧版：117 条送翻译、74 处落图；新版逐处落图 + 预过滤/聚合
    # 2026-12-30 真实图纸平面练习：SCHD 表格层豁免右侧图框跳过，多翻 2 处
    assert qa.placed == 162
    assert qa.unique == 65
    assert stats.get("跳过（右侧图框）") == 40
    # 重复标注逐处落图：STORAGE 两处都已落图
    storage = [r for r in table if r["原文"] == "STORAGE"]
    assert len(storage) == 2 and all(r["状态"] == "已落图" for r in storage)
    # 文件路径被预过滤
    path_rows = [r for r in table if "Autodesk Docs" in r["原文"]]
    assert path_rows and "文件路径" in path_rows[0]["原因"]
    # 说明段落原位：备份层应有说明原文行
    backup = [e for e in out.modelspace() if e.dxf.layer == "EN_ORIGINAL_BACKUP"]
    assert len(backup) >= 8  # 说明第 1、2 段共 8 行原位替换
    # 房间标签译文落正下方居中，不跨墙进相邻房间（旧版右移 45~81）
    cn = [e.dxf.insert for e in out.modelspace().query("TEXT")
          if e.dxf.layer == "CN_TRANSLATION"]
    # mock 译文均为「中文译文」，按落点 x 区间核对三处房间标签下方有译文
    below_room = [p for p in cn if 2940 < p.x < 3150 and 685 < p.y < 702]
    assert len(below_room) >= 3


# ------------------------------------------------- 编号断段 / QA 兜底 / 建筑缩略语
def test_aggregate_numbering_marker_breaks():
    # 建筑详图册形态：编号是行首左侧独立实体，正文逐行排列
    items = [
        _item("2.", -60, 300, 25),
        _item("ARCHITECTURAL DRAWINGS SHALL BE READ WITH", 0, 300, 25),
        _item("ALL OTHER DISCIPLINE DRAWINGS.", 0, 260, 25),
        _item("3.", -60, 220, 25),
        _item("FOR COORDINATION ALL PARTIES MUST CHECK", 0, 220, 25),
        _item("THIS INFORMATION PRIOR TO IMPLEMENTATION", 0, 180, 25),
        _item("4.", -60, 140, 25),
        _item("ALL LEVELS ARE IN METERS UNLESS NOTED", 0, 140, 25),
    ]
    from dwg_translator.text_pipeline import find_numbering_markers
    markers = find_numbering_markers(items)
    assert [m["text"] for m in markers] == ["2.", "3.", "4."]
    pool = [it for it in items if it not in markers]
    units = aggregate_items(pool, markers=markers)
    assert [u["agg_n"] for u in units] == [2, 2, 1]
    assert units[0]["text"].startswith("ARCHITECTURAL")
    assert units[1]["text"].startswith("FOR COORDINATION")
    assert units[2]["text"].startswith("ALL LEVELS")


def test_aggregate_inline_numbering_breaks_without_period():
    # 通风图形态：编号在行首文本内，上一条无句号结尾也必须断段
    items = [
        _item("1. DO NOT SCALE THIS DRAWING", 0, 300, 25),
        _item("2. ALL PLANT AND EQUIPMENT IS TO BE INSTALLED", 0, 260, 25),
        _item("TO MANUFACTURER RECOMMENDATIONS", 0, 220, 25),
    ]
    units = aggregate_items(items)
    assert [u["agg_n"] for u in units] == [1, 2]


def test_architecture_abbreviations_and_fec():
    arch = "建筑专业"
    assert deterministic_translation("CFL", arch) == "吊顶完成面标高"
    assert classify_skip("CFL", "en2zh", arch) is None
    assert deterministic_translation("FOH", arch) == "前场"
    assert deterministic_translation("FEC FOH", arch) == "FEC 前场"
    assert deterministic_translation("FOH ACCESS", arch) == "前场通道"
    assert deterministic_translation("Do not scale this drawing", arch) \
        == "不得按本图比例量取尺寸"
    # AAR/AFE 是图签人名缩写、BOS 含义未确认：不收录，仍预过滤
    assert deterministic_translation("AAR", arch) is None
    assert deterministic_translation("BOS", arch) is None
    g = sanitize_glossary({"FEC FOH": "家庭娱乐中心前场", "FOH": "前厅"}, arch)
    assert "FEC FOH" not in g
    assert g["FOH"] == "前场"


def test_extra_numbers_month_name_allowed():
    from dwg_translator.core import extra_numbers
    assert extra_numbers("2022年6月版 Rev.5",
                         "Conditions of Premise - June 2022 - Rev.5") == []
    assert extra_numbers("2022年9月版", "June 2022") == ["9"]


class _FakeResp:
    def __init__(self, content):
        self._content = content

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": self._content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15}}


def _qa_cfg():
    return {"volc_api_key": "test", "volc_endpoint_id": "ep-test",
            "profession": "建筑专业", "direction": "en2zh",
            "api_max_retries": 0, "glossary": {}}


def test_qa_retry_strict_recovers(monkeypatch):
    from dwg_translator import core
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        prompt = json["messages"][0]["content"]
        calls.append(prompt)
        if "【重试要求】" in prompt:
            return _FakeResp("1. 报告 ⟨1⟩年6月 Rev.⟨2⟩")
        return _FakeResp("1. 报告 ⟨1⟩年9月 Rev.⟨2⟩")  # 多出数字 9

    monkeypatch.setattr(core.requests, "post", fake_post)
    out, problems = core.translate_batch(
        ["Report June 2022 Rev.5"], _qa_cfg())
    assert out == ["报告 2022年6月 Rev.5"]
    assert problems == []
    assert len(calls) == 2


def test_qa_split_group_recovers(monkeypatch):
    from dwg_translator import core

    def fake_post(url, headers=None, json=None, timeout=None):
        prompt = json["messages"][0]["content"]
        body = prompt.split("待翻译内容：")[-1]
        if "* Alpha" in body and "* Beta" in body:
            return _FakeResp("1. 甲 ⟨1⟩ 乙 ⟨2⟩ 丙 9")  # 整组多出 9
        if "Alpha" in body:
            return _FakeResp("1. * 甲报告 ⟨1⟩%")
        return _FakeResp("1. * 乙清单 ⟨1⟩")

    monkeypatch.setattr(core.requests, "post", fake_post)
    out, problems = core.translate_batch(
        ["* Alpha 100% report * Beta 200 items"], _qa_cfg())
    assert out == ["* 甲报告 100% * 乙清单 200"]
    assert problems == []


def test_qa_accept_with_warning_not_dropped(monkeypatch):
    from dwg_translator import core

    def fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResp("1. 报告 ⟨1⟩年9月 Rev.⟨2⟩")

    monkeypatch.setattr(core.requests, "post", fake_post)
    out, problems = core.translate_batch(
        ["Report June 2022 Rev.5"], _qa_cfg())
    assert out == ["报告 2022年9月 Rev.5"]  # 接受译文，不整组丢弃
    assert len(problems) == 1 and problems[0].startswith("QA警告")


def test_numbered_notes_synthetic_dxf(tmp_path, monkeypatch):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    doc.layers.add("G-ANNO-TEXT")

    def add(text, x, y, h=25.0):
        t = msp.add_text(text, dxfattribs={"height": h, "layer": "G-ANNO-TEXT"})
        t.dxf.insert = (x, y)

    add("1.", -60, 300)
    add("Do not scale this drawing", 0, 300)
    add("2.", -60, 260)
    add("ARCHITECTURAL DRAWINGS SHALL BE READ IN CONJUNCTION WITH ALL", 0, 260)
    add("OTHER DISCIPLINE DRAWINGS AND CONTRACT DOCUMENTS.", 0, 220)
    add("3.", -60, 180)
    add("ALL LEVELS ON DRAWINGS ARE SHOWN IN METERS UNLESS OTHERWISE", 0, 180)
    add("INDICATED ON THE DRAWINGS.", 0, 140)

    qa, logs, out = _run(doc, tmp_path, monkeypatch, {
        "ARCHITECTURAL DRAWINGS SHALL BE READ IN CONJUNCTION WITH ALL "
        "OTHER DISCIPLINE DRAWINGS AND CONTRACT DOCUMENTS.": "建筑图纸应与各专业图纸配合查阅。",
        "ALL LEVELS ON DRAWINGS ARE SHOWN IN METERS UNLESS OTHERWISE "
        "INDICATED ON THE DRAWINGS.": "图纸标高单位为米，另有注明除外。",
    })
    table = qa.extra["translation_table"]
    assert sum(qa.extra["stats"].values()) == len(table) == 8
    # 编号原位保留、原因标注，译文逐条落图（2 段 MTEXT + 1 条确定性）
    num_rows = [r for r in table if r["原文"] in ("1.", "2.", "3.")]
    assert all("说明编号" in r["原因"] for r in num_rows)
    nums = [e for e in out.modelspace().query("TEXT")
            if e.dxf.text in ("1.", "2.", "3.")]
    assert len(nums) == 3
    assert all(e.dxf.layer == "G-ANNO-TEXT" for e in nums)
    # 编号条目原位整段落图：3 条说明各一个 MTEXT，与编号同行对应
    cn_mtext = [e for e in out.modelspace().query("MTEXT")
                if e.dxf.layer == "CN_TRANSLATION"]
    assert len(cn_mtext) == 3
    assert any("不得按本图比例量取尺寸" in e.plain_text() for e in cn_mtext)
    assert qa.placed == 5  # 说明正文 4 行 + Do not scale 1 行
