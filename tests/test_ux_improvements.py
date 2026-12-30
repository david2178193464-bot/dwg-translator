# -*- coding: utf-8 -*-
"""竞品调研后 UX 改进离线测试：隐私/Key 指南、示例图纸、重跑队列、PDF 重复落图。"""
import os

import ezdxf
import pymupdf as fitz

from dwg_translator import pdf_backend as pb
from dwg_translator.ux_helpers import (
    KEY_GUIDE_MD, PRIVACY_MD, build_sample_drawing, existing_queue,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_guide_covers_key_steps_and_privacy_facts():
    for kw in ["火山方舟控制台", "开通管理", "接入点", "API Key 管理", "安全体验模式"]:
        assert kw in KEY_GUIDE_MD
    # 隐私说明必须明示真实数据流：临时目录/24h、发方舟、共享词库可取消、涉密提醒
    for kw in ["24 小时", "火山方舟", "共享词库", "取消勾选", "涉密图纸"]:
        assert kw in PRIVACY_MD


def test_existing_queue_filters_missing_files(tmp_path):
    keep = tmp_path / "a.dxf"
    keep.write_bytes(b"x")
    q = existing_queue([
        {"name": "a.dxf", "path": str(keep)},
        {"name": "gone.dxf", "path": str(tmp_path / "gone.dxf")},
        {"name": "", "path": ""},
    ])
    assert q == [{"name": "a.dxf", "path": str(keep)}]


def test_sample_drawing_asset_and_builder(tmp_path):
    asset = os.path.join(ROOT, "assets", "sample_ventilation.dxf")
    assert os.path.isfile(asset)
    out = build_sample_drawing(str(tmp_path / "sample.dxf"))
    doc = ezdxf.readfile(out)
    texts = [e.dxf.text for e in doc.modelspace().query("TEXT")]
    assert "MECHANICAL PLANT ROOM" in texts
    assert "MALE LOCKER" in texts and "EAD" in texts and "FAD" in texts
    assert len(list(doc.modelspace().query("MTEXT"))) == 1


def test_pdf_repeated_text_placed_everywhere_api_once(tmp_path, monkeypatch):
    doc = fitz.open()
    page = doc.new_page(width=842, height=595)
    for y in (100, 200, 300):
        page.insert_text((80, y), "FIRE DAMPER", fontsize=14)
    page.insert_text((80, 400), "SUPPLY DUCT", fontsize=14)
    src = str(tmp_path / "in.pdf")
    doc.save(src)
    doc.close()

    calls = []

    def fake_translate(batches, cfg, memory, on_done=None):
        calls.append([list(b) for b in batches])
        mapping = {"FIRE DAMPER": "防火阀", "SUPPLY DUCT": "送风管"}
        return [[mapping.get(t, t) for t in b] for b in batches], []

    monkeypatch.setattr(pb, "translate_batches_parallel", fake_translate)
    cfg = {
        "ai_plan": False, "ai_review": False, "ocr_mode": "off",
        "exclude_right_ratio": 0, "cache_path": str(tmp_path / "c.json"),
        "glossary": {}, "profession": "暖通通风专业",
        "direction": "en2zh", "dedupe_repeated_text": True,
    }
    out = str(tmp_path / "out.pdf")
    qa, _logs = pb.process_pdf(src, out, cfg)
    assert qa.total == 4 and qa.unique == 2
    assert qa.placed == 4 and qa.no_slot == 0
    assert qa.extra.get("repeated_placed") == 2
    # API 只收到唯一文本各一次
    sent = [t for batch_group in calls for batch in batch_group for t in batch]
    assert sorted(sent) == ["FIRE DAMPER", "SUPPLY DUCT"]
    text = fitz.open(out)[0].get_text()
    assert text.count("防火阀") == 3 and text.count("送风管") == 1
