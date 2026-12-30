# -*- coding: utf-8 -*-
"""共享词库入库过滤离线测试：默认开共享、只收通用术语、防客户词条外泄。"""
import json
import os

import pytest

from dwg_translator.core import auto_add_glossary, auto_add_glossary_with_report
from dwg_translator.glossary_filter import (
    REASON_CODE, REASON_DIMENSION, REASON_DOC_NO, REASON_PATH, REASON_PROPER,
    REASON_SENTENCE, REASON_TAG, classify_term, filter_glossary_dict,
    filter_glossary_pairs, format_rejection_summary, rejection_summary,
)
from dwg_translator.ux_helpers import PRIVACY_MD

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("src,dst", [
    ("FIRE DAMPER", "防火阀"),
    ("MALE LOCKER", "男更衣室"),
    ("VAV BOX", "变风量箱"),
    ("GENERAL NOTES", "总说明"),
    ("MECHANICAL PLANT ROOM", "机电设备机房"),
    ("PENDENT SPRINKLER HEAD INSTALLATION", "下垂型洒水喷头安装"),
    ("DOCUMENT NO", "文件编号"),          # 通用图签词，不带具体编号不拦
    ("FIRE-RATED DOOR", "防火门"),
])
def test_generic_terms_pass(src, dst):
    assert classify_term(src, dst) is None


@pytest.mark.parametrize("src,dst", [
    ("AHU", "空调机组"), ("EAD", "排风口"), ("FAD", "新风口"),
    ("IP65", "防护等级"), ("M&E", "机电"), ("RE-SUBMIT", "重新报审"),
    ("防火阀", "FIRE DAMPER"),            # 中英颠倒写法
    ("SUPPLY/RETURN AIR", "送回风"),
])
def test_manual_upload_common_terms_not_killed(src, dst):
    assert classify_term(src, dst, manual=True) is None


@pytest.mark.parametrize("src,dst,reason", [
    ("AHU-01", "空调机组", REASON_TAG),
    ("P-101", "水泵", REASON_TAG),
    ("FIRE DAMPER FD-01", "防火阀", REASON_TAG),
    ("AHU01", "空调机组", REASON_TAG),
    ("ROOM 101", "房间", REASON_TAG),
    ("CORRIDOR 1", "走廊", REASON_TAG),
    ("900X600 EAD", "排风风阀", REASON_DIMENSION),
    ("SUPPLY AIR DUCT 500x400", "送风管", REASON_DIMENSION),
    ("DN100", "公称直径", REASON_DIMENSION),
    ("12MM", "12毫米", REASON_DIMENSION),
    ("CONTRACT NO. ABC-2026-001", "合同号", REASON_DOC_NO),
    ("3HASA13-82003-DWG", "图纸编号", REASON_DOC_NO),
    (r"D:\client\drawings\a.dwg", "图纸", REASON_PATH),
    ("/home/user/secret.pdf", "文件", REASON_PATH),
    ("ALL DUCTWORK SHALL BE GALVANIZED STEEL", "所有风管应为镀锌钢板", REASON_SENTENCE),
    ("ACME ENGINEERING LTD", "公司", REASON_PROPER),
    ("PROJECT: QIDDIYA STADIUM", "项目", REASON_PROPER),
    ("12345", "12345", REASON_CODE),
    ("300MM", "300mm", REASON_DIMENSION),
])
def test_client_specific_terms_blocked_with_reason(src, dst, reason):
    assert classify_term(src, dst) == reason
    # 员工手动上传同样拦（manual 只放宽长度/缩略语，不放行专属词条）
    assert classify_term(src, dst, manual=True) == reason


def test_filter_dict_and_summary():
    kept, rejected = filter_glossary_dict({
        "FIRE DAMPER": "防火阀", "AHU-01": "空调机组",
        "900X600": "尺寸", "P-102": "水泵",
    })
    assert kept == {"FIRE DAMPER": "防火阀"}
    assert rejection_summary(rejected) == {REASON_TAG: 2, REASON_DIMENSION: 1}
    txt = format_rejection_summary(rejected)
    assert "过滤 3 条" in txt and REASON_TAG in txt
    assert format_rejection_summary([]) == ""


def test_auto_add_glossary_filters_and_reports(tmp_path):
    path = str(tmp_path / "auto.json")
    fresh, rejected = auto_add_glossary_with_report({
        "SAFETY VALVE": "安全阀",
        "AHU-01": "空调机组",
        "900X600 EAD": "排风风阀",
        "CONTRACT NO. X-2026-9": "合同",
        "MSFD": "MSFD",                    # 已有缩略语表覆盖，静默跳过
    }, path)
    assert fresh == {"SAFETY VALVE": "安全阀"}
    reasons = {r["src"]: r["reason"] for r in rejected}
    assert reasons["AHU-01"] == REASON_TAG
    assert reasons["900X600 EAD"] == REASON_DIMENSION
    # 落盘的自动词库同样不含被拦词条
    saved = json.loads(open(path, encoding="utf-8").read())
    assert "AHU-01" not in saved and "SAFETY VALVE" in saved
    # 旧接口兼容
    assert auto_add_glossary({"FIRE DAMPER": "防火阀"}, str(tmp_path / "b.json")) == {
        "FIRE DAMPER": "防火阀"}


def test_manual_upload_sync_filters_and_reports(tmp_path, monkeypatch):
    """网页手动上传路径：通用术语入库，专属词条被拦并在返回中报告。"""
    import sys
    import types
    if "streamlit" not in sys.modules:  # 离线 venv 无 streamlit，打桩即可导入
        stub = types.ModuleType("streamlit")
        stub.session_state = {}
        stub.secrets = {}
        sys.modules["streamlit"] = stub
    from dwg_translator import glossary_patch as gp

    shared_path = tmp_path / "glossary_shared.json"
    shared_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(gp, "_SHARED_PATH", str(shared_path))
    monkeypatch.setattr(gp, "_get_secret", lambda key: "")  # 无 token，不推 GitHub
    monkeypatch.setattr(gp, "_main_shared_dict", lambda: {})
    monkeypatch.setattr(gp, "_extra_existing_dicts", lambda **kw: [])

    res = gp.sync_shared_upload([
        ("FIRE DAMPER", "防火阀"),
        ("AHU", "空调机组"),
        ("AHU-01", "空调机组"),
        ("DN100", "公称直径"),
        (r"C:\client\a.dwg", "图纸"),
    ])
    added = dict(res["added"])
    assert added == {"FIRE DAMPER": "防火阀", "AHU": "空调机组"}
    assert res["pushed"] is False
    reasons = {r["src"]: r["reason"] for r in res["filtered"]}
    assert reasons["AHU-01"] == REASON_TAG
    assert reasons["DN100"] == REASON_DIMENSION
    assert list(reasons.values()).count(REASON_PATH) == 1
    saved = json.loads(shared_path.read_text(encoding="utf-8"))
    assert "AHU-01" not in saved and "FIRE DAMPER" in saved


def test_filter_pairs_manual_keeps_abbreviations():
    kept, rejected = filter_glossary_pairs(
        [("EAD", "排风口"), ("FCU-03", "风机盘管")], manual=True)
    assert kept == [("EAD", "排风口")]
    assert rejected[0]["reason"] == REASON_TAG


def test_ui_copy_says_default_on_and_filtered():
    # 隐私说明：默认开、只收通用、自动过滤
    for kw in ["共享术语库（默认开）", "只收短的通用工程术语", "自动拦截", "省 token"]:
        assert kw in PRIVACY_MD
    app_src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    # 开关保持默认勾选（value=True），文案说明过滤
    assert '"把新术语加入共享词库（全公司复用，省 token）", value=True' in app_src
    assert "自动过滤" in app_src and "防外泄" in app_src
