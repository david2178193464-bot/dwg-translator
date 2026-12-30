# -*- coding: utf-8 -*-
"""真实图纸建筑平面实测缺陷修复的离线测试（2026-12-30 练习，零 API）。"""
from dwg_translator.core import Box, extra_numbers, protect_numbers, restore_numbers
from dwg_translator.text_pipeline import (
    aggregate_items, classify_skip, deterministic_translation,
    is_right_zone_content, is_schedule_layer,
)

PROF = "建筑专业"


def _item(text, x, y, h=4.0, layer="G-ANNO-TEXT", layout="Layout1"):
    return {"text": text, "tr_text": text, "x": x, "y": y, "height": h,
            "rotation": 0.0, "layer": layer, "layout_name": layout,
            "box": Box(x, y - h, x + len(text) * h * 0.6, y)}


def test_schedule_layer_not_aggregated():
    # 面积表逐格翻译：整列不得聚合成一段
    items = [_item("BOH", 0, 100, layer="G-ANNO-SCHD"),
             _item("BOH", 0, 93.5, layer="G-ANNO-SCHD"),
             _item("FOH ACCESS", 0, 87, layer="G-ANNO-SCHD"),
             _item("MANAGEMENT OFFICE", 0, 80.5, layer="G-ANNO-SCHD")]
    units = aggregate_items(items)
    assert [u["text"] for u in units] == [
        "BOH", "BOH", "FOH ACCESS", "MANAGEMENT OFFICE"]
    assert all(u["agg_n"] == 1 for u in units)


def test_identical_adjacent_lines_not_aggregated():
    items = [_item("STORAGE", 0, 100), _item("STORAGE", 0, 93.5)]
    assert len(aggregate_items(items)) == 2


def test_level_rows_not_aggregated():
    items = [_item("00 GROUND LEVEL", 0, 100),
             _item("01 FIRST LEVEL", 0, 93.5),
             _item("04 ROOF", 0, 87)]
    assert len(aggregate_items(items)) == 3


def test_equipment_spec_line_breaks_before_next_item():
    items = [_item("SKILL SHOOTER W860xD1930 xH2390", 0, 100),
             _item("POP THE LOCK W1130xD1130xH2460", 0, 93.5)]
    units = aggregate_items(items)
    assert len(units) == 2


def test_room_label_fragments_still_aggregate():
    # 正常房间名上下行仍须聚合（防回归）
    items = [_item("MALE", 0, 100), _item("LOCKER", 0, 93.5),
             _item("EXIT DOOR", 300, 100),
             _item("1.85 x 2.50m (PART OF", 300, 93.5),
             _item("COMPLEX DESIGN)", 300, 87)]
    texts = sorted(u["text"] for u in aggregate_items(items))
    assert texts == ["EXIT DOOR 1.85 x 2.50m (PART OF COMPLEX DESIGN)",
                     "MALE LOCKER"]


def test_refer_to_sheet_keeps_drawing_number():
    assert deterministic_translation(
        "REFER TO SHEET-XX-DWG-00000", PROF) == "参见 XX-DWG-00000"
    assert deterministic_translation(
        "REFER TO AR-DWG-11000", PROF) == "参见 AR-DWG-11000"
    assert classify_skip("REFER TO SHEET-XX-DWG-00000", "en2zh", PROF) is None


def test_stair_direction_and_jc_dot():
    assert deterministic_translation("UP", PROF) == "上行"
    assert deterministic_translation("DN", PROF) == "下行"
    assert deterministic_translation("J.C.", PROF) == "清洁间"
    assert classify_skip("DN", "en2zh", PROF) is None


def test_mcc_idf_wording():
    assert deterministic_translation("MCC", PROF) == "MCC（电动机控制中心）"
    assert deterministic_translation("IDF", PROF) == "IDF（弱电配线间）"


def test_sched_layer_is_schedule():
    # SCHED 不含 SCHD 子串：饰面图 ISSUED FOR CONSTRUCTION 曾被右侧误跳
    assert is_schedule_layer("Z-000-P_SCHED")
    assert is_schedule_layer("G-ANNO-SCHD")
    items = [_item("CERAMIC TILES", 0, 100, layer="Z-000-P_SCHED"),
             _item("300MM X 300MM", 0, 93.5, layer="Z-000-P_SCHED")]
    assert len(aggregate_items(items)) == 2


def test_right_zone_notes_not_title_block():
    # 电气图整块总说明在右侧：成句说明行/说明标题豁免，图签长版权句不豁免
    assert is_right_zone_content(
        "ENSURE THAT EMERGENCY LIGHTING FACILITIES ARE", "G-ANNO-TEXT")
    assert is_right_zone_content("NOTES:", "G-ANNO-TEXT")
    assert is_right_zone_content("ISSUED FOR CONSTRUCTION", "Z-000-P_SCHED")
    assert not is_right_zone_content(
        "reserved. This document may not, in whole or in part, be reproduced, stored,",
        "G-ANNO-TTLB")
    assert not is_right_zone_content("DESIGN CONSULTANT:", "G-ANNO-TTLB")
    assert not is_right_zone_content("Example City, Example Country", "G-ANNO-TEXT")


def test_leading_decimal_protected():
    protected, nums = protect_numbers("EXIT DOOR .90 x 2.50m")
    assert nums == [".90", "2.50"]
    assert restore_numbers("出口门 ⟨1⟩×⟨2⟩m", nums) == "出口门 .90×2.50m"
    assert extra_numbers("0.90m", ".90m") == []
    assert extra_numbers("90m", ".90m") == ["90"]


def test_exit_legend_deterministic():
    assert deterministic_translation("EXIT", "电气专业") == "安全出口"
    assert deterministic_translation("LEGEND", "电气专业") == "图例"
    assert deterministic_translation("NOTES:", "电气专业") == "说明"


def test_copy_verified(tmp_path):
    from dwg_translator import _copy_verified
    src = tmp_path / "a.dxf"
    src.write_bytes(b"x" * 100000)
    dst = tmp_path / "b.dxf"
    assert _copy_verified(str(src), str(dst)) == str(dst)
    assert dst.read_bytes() == src.read_bytes()


def test_pdf_layout_prompt_wrapper_accepts_strict_numbers():
    # 线上回归：core 新增 strict_numbers 参数后，pdf_layout_fix 的
    # _build_prompt 包装层未透传，导致 PDF 分批翻译全部报
    # "got an unexpected keyword argument 'strict_numbers'"。
    from dwg_translator import core, pdf_layout_fix
    pdf_layout_fix.apply()
    p = core._build_prompt(["EXIT DOOR 900"], PROF, {},
                           direction="en2zh", domain="drawing",
                           strict_numbers=True)
    assert "EXIT DOOR 900" in p
