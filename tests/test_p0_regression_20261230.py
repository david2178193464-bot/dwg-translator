# -*- coding: utf-8 -*-
"""P0 回归（2026-12-30 工作群审查轮）：缓存方向隔离/原子合并保存/100次重复落图。
全部离线 mock，不调 API。"""
import json
import threading

import ezdxf

from dwg_translator import dxf_backend as db
from dwg_translator import dxf_patch
from dwg_translator.core import TranslationMemory

PROF = "暖通通风专业"


def test_memory_direction_isolation(tmp_path):
    path = str(tmp_path / "cache.json")
    en = TranslationMemory(path, {}, "en2zh")
    en.remember("EXIT", "出口")
    en.save()
    # 同一缓存文件、相反方向不得命中英译中译文
    zh = TranslationMemory(path, {}, "zh2en")
    assert zh.lookup("EXIT") is None
    zh.remember("出口", "EXIT")
    zh.save()
    en2 = TranslationMemory(path, {}, "en2zh")
    zh2 = TranslationMemory(path, {}, "zh2en")
    assert en2.lookup("exit") == "出口"
    assert zh2.lookup("出口") == "EXIT"


def test_memory_legacy_cache_only_en2zh(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({"STORAGE": "储藏间"}), encoding="utf-8")
    assert TranslationMemory(str(path), {}, "en2zh").lookup("STORAGE") == "储藏间"
    assert TranslationMemory(str(path), {}, "zh2en").lookup("STORAGE") is None


def test_memory_concurrent_save_merges(tmp_path):
    path = str(tmp_path / "cache.json")
    mems = [TranslationMemory(path, {}, "en2zh") for _ in range(4)]
    for i, m in enumerate(mems):
        m.remember(f"ROOM {i}", f"房间{i}")
    threads = [threading.Thread(target=m.save) for m in mems]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    data = json.loads(open(path, encoding="utf-8").read())
    # 并发保存不得互相覆盖丢失，也不得写坏 JSON
    assert len(data) == 4


def test_dxf_same_text_100_times_translated_once_placed_everywhere(tmp_path, monkeypatch):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    doc.layers.add("G-ANNO-TEXT")
    for row in range(10):
        for col in range(10):
            t = msp.add_text("STORAGE", dxfattribs={"height": 4.0, "layer": "G-ANNO-TEXT"})
            t.dxf.insert = (col * 200, row * 80)
    src = str(tmp_path / "in.dxf")
    out = str(tmp_path / "out.dxf")
    doc.saveas(src)

    sent = []

    def fake(items, cfg, memory, logs, progress_cb=None):
        out_map, seen = {}, set()
        for it in items:
            key = (it.get("tr_text") or it["text"]).strip()
            if key.upper() in seen:
                continue
            seen.add(key.upper())
            sent.append(key)
            out_map[key.upper()] = "储藏间"
        return out_map, [], len(seen)

    monkeypatch.setattr(db, "_translate_unique", fake)
    cfg = {"profession": PROF, "direction": "en2zh", "translate_mode": "auto",
           "cad_title_block": "skip", "cad_right_ratio": 0,
           "dedupe_repeated_text": True, "glossary": {}}
    qa, _logs = dxf_patch.process_dxf(src, out, cfg)
    assert sent == ["STORAGE"]          # 只调用翻译一次
    assert qa.unique == 1
    assert qa.placed == 100             # 每处都落图
    out_doc = ezdxf.readfile(out)
    cn = [e.dxf.text for e in out_doc.modelspace().query("TEXT")
          if e.dxf.layer == "CN_TRANSLATION"]
    assert cn.count("储藏间") == 100


def test_legacy_key_migrates_on_lookup(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({"STORAGE": "储藏间"}), encoding="utf-8")
    m = TranslationMemory(str(path), {}, "en2zh")
    assert m.lookup("STORAGE") == "储藏间"
    m.save()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "STORAGE" not in data
    assert list(data.values()) == ["储藏间"]


def test_three_tasks_same_text_cache_isolated_by_direction(tmp_path):
    # 3 个任务同原文、不同方向/同方向并发写同一缓存文件，条目互不丢失不串向
    path = str(tmp_path / "cache.json")
    tasks = [TranslationMemory(path, {}, "en2zh"),
             TranslationMemory(path, {}, "en2zh"),
             TranslationMemory(path, {}, "zh2en")]
    tasks[0].remember("EXIT", "出口")
    tasks[1].remember("STAIR", "楼梯")
    tasks[2].remember("出口", "EXIT")
    threads = [threading.Thread(target=t.save) for t in tasks]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    en = TranslationMemory(path, {}, "en2zh")
    zh = TranslationMemory(path, {}, "zh2en")
    assert en.lookup("EXIT") == "出口" and en.lookup("STAIR") == "楼梯"
    assert zh.lookup("出口") == "EXIT" and zh.lookup("EXIT") is None
