# -*- coding: utf-8 -*-
"""本地术语上传补丁：在「📖 术语词典」折叠区顶部加入上传入口，上传后并入共享术语词典。

特点：
- 公司员工打开网页上传本地术语，通用术语合并进共享词库 glossary_shared.json 并推送到 GitHub
  （入库前经 glossary_filter 过滤，位号/尺寸/编号/路径/长句/专名不入库防外泄）；
- 其他用户刷新/重新打开网页即可在「术语词典」看到并使用；
- 支持 txt / csv / tsv / xlsx / json / docx，每行或每两列：原文=译文（或原文,译文）；
- 重复自动过滤：与共享词库、自动词库、当前术语表及文件内重复项自动去重（按术语原文，兼容中英顺序颠倒）；
- 配置 GITHUB_TOKEN 后持久同步到 GitHub；未配置则写入本机共享词库文件（服务重启后可能丢失）。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import os.path as _osp
import re
import sys
import tempfile

import streamlit as st

_UPLOADER_KEY = "gloss_upload_files"
_SEEN_KEY = "gloss_upload_seen"
_MSG_KEY = "gloss_upload_msg"
_LEVEL_KEY = "gloss_upload_level"
_PATCHED = False
_ORIG_EXPANDER = None
_ROOT = _osp.dirname(_osp.dirname(_osp.abspath(__file__)))
_SHARED_PATH = _osp.join(_ROOT, "glossary_shared.json")
_GH_REPO_DEFAULT = "david2178193464-bot/dwg-translator"

SUPPORTED_EXTS = ("txt", "csv", "tsv", "xlsx", "json", "docx")

_HEADER_KEYS = {
    "原文", "译文", "原词", "译词", "术语", "英文", "中文", "英文术语", "中文术语",
    "source", "target", "source term", "target term", "term", "translation",
    "english", "chinese", "en", "zh", "src", "dst", "术语原文", "术语译文",
}
_HEADER_SRC = {
    "原文", "原词", "英文", "英文术语", "术语", "术语原文",
    "source", "source term", "term", "english", "en", "src",
}
_HEADER_DST = {
    "译文", "译词", "中文", "中文术语", "术语译文",
    "target", "target term", "translation", "chinese", "zh", "dst",
}
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


# ----------------------------------------------------------------------
# 纯解析 / 去重逻辑（便于单测）
# ----------------------------------------------------------------------
def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).casefold()


def _canonical_key(key: str, val: str) -> str:
    """同一对术语无论写成 英文=中文 还是 中文=英文，都归一到同一个去重键。"""
    nk, nv = _norm(key), _norm(val)
    k_cn = bool(_CJK_RE.search(str(key or "")))
    v_cn = bool(_CJK_RE.search(str(val or "")))
    if k_cn and not v_cn:
        return nv
    return nk


def _is_header(k: str, v: str) -> bool:
    nk, nv = _norm(k), _norm(v)
    if nk in _HEADER_KEYS and nv in _HEADER_KEYS:
        return True
    return nk in _HEADER_SRC and nv in _HEADER_DST


def _clean_pair(k, v):
    if isinstance(k, bytes):
        k = k.decode("utf-8", "ignore")
    if isinstance(v, bytes):
        v = v.decode("utf-8", "ignore")
    k = str(k if k is not None else "").replace("\ufeff", "").strip()
    v = str(v if v is not None else "").replace("\ufeff", "").strip()
    # 去掉 Excel 里常见的纯空白/公式等
    if not k or not v:
        return None
    if len(k) > 300 or len(v) > 500:
        return None
    return k, v


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", errors="ignore")


def _pair_from_cells(cells):
    vals = [c for c in cells if c is not None and str(c).strip() != ""]
    if len(vals) >= 2:
        return _clean_pair(vals[0], vals[1])
    if len(vals) == 1:
        txt = str(vals[0]).strip()
        for sep in ("＝", "="):
            if sep in txt:
                a, b = txt.split(sep, 1)
                return _clean_pair(a, b)
    return None


def _parse_text_lines(text: str, delimiter=None):
    pairs, bad = [], 0
    if delimiter:
        rows = csv.reader(io.StringIO(text), delimiter=delimiter)
    else:
        rows = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "＝" in line or "=" in line:
                line = line.replace("＝", "=", 1)
                a, b = line.split("=", 1)
                rows.append([a, b])
            elif "\t" in line:
                rows.append(line.split("\t"))
            else:
                rows.extend(csv.reader([line]))
    for row in rows:
        if not row or all(str(c).strip() == "" for c in row):
            continue
        pair = _pair_from_cells(row)
        if pair is None:
            # 表头行跳过但不计无效；纯说明性短句计无效
            joined = " ".join(str(c).strip() for c in row if str(c).strip())
            if len(row) >= 2 and _is_header(str(row[0]), str(row[1])):
                continue
            if joined and (seen_sep := any(s in joined for s in ("=", "＝", "\t"))):
                bad += 1
            elif len(row) >= 2:
                bad += 1
            continue
        k, v = pair
        if _is_header(k, v):
            continue
        pairs.append((k, v))
    return pairs, bad


def _parse_xlsx(data: bytes):
    try:
        from openpyxl import load_workbook
    except Exception:
        return [], 1
    pairs, bad = [], 0
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        return [], 1
    try:
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                if not row:
                    continue
                vals = [c for c in row if c is not None and str(c).strip() != ""]
                if not vals:
                    continue
                if len(vals) >= 2:
                    k, v = vals[0], vals[1]
                    if _is_header(str(k), str(v)):
                        continue
                    pair = _clean_pair(k, v)
                    if pair:
                        pairs.append(pair)
                    else:
                        bad += 1
                else:
                    txt = str(vals[0]).strip()
                    pair = None
                    for sep in ("＝", "="):
                        if sep in txt:
                            pair = _clean_pair(*txt.split(sep, 1))
                            break
                    if pair:
                        pairs.append(pair)
                    elif txt:
                        bad += 1
    except Exception:
        pass
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return pairs, bad


def _parse_docx(data: bytes):
    try:
        from docx import Document
    except Exception:
        return [], 1
    pairs, bad = [], 0
    try:
        doc = Document(io.BytesIO(data))
    except Exception:
        return [], 1
    try:
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                if not cells:
                    continue
                if len(cells) >= 2:
                    if _is_header(cells[0], cells[1]):
                        continue
                    pair = _clean_pair(cells[0], cells[1])
                    if pair:
                        pairs.append(pair)
                    else:
                        bad += 1
            # 合并单元格会产生重复文本，去重交给 merge 逻辑
        for p in doc.paragraphs:
            line = (p.text or "").strip()
            if not line or line.startswith("#"):
                continue
            for sep in ("＝", "="):
                if sep in line:
                    pair = _clean_pair(*line.split(sep, 1))
                    if pair:
                        pairs.append(pair)
                    else:
                        bad += 1
                    break
    except Exception:
        pass
    return pairs, bad


def _parse_json(data: bytes):
    pairs, bad = [], 0
    try:
        obj = json.loads(_decode_text(data))
    except Exception:
        return [], 1
    items = []
    if isinstance(obj, dict):
        items = list(obj.items())
    elif isinstance(obj, list):
        for it in obj:
            if isinstance(it, dict):
                vals = list(it.values())
                if len(vals) >= 2:
                    items.append((vals[0], vals[1]))
                else:
                    bad += 1
            elif isinstance(it, (list, tuple)) and len(it) >= 2:
                items.append((it[0], it[1]))
            else:
                bad += 1
    else:
        return [], 1
    for k, v in items:
        pair = _clean_pair(k, v)
        if pair:
            pairs.append(pair)
        else:
            bad += 1
    return pairs, bad


def parse_glossary_upload(filename: str, data: bytes):
    """解析上传的术语文件，返回 (pairs, invalid_count)。"""
    ext = os.path.splitext(str(filename or ""))[1].lower().lstrip(".")
    if ext == "xlsx":
        return _parse_xlsx(data)
    if ext == "docx":
        return _parse_docx(data)
    if ext == "json":
        return _parse_json(data)
    text = _decode_text(data or b"")
    if ext == "tsv":
        return _parse_text_lines(text, delimiter="\t")
    if ext == "csv":
        return _parse_text_lines(text, delimiter=",")
    if ext == "txt":
        return _parse_text_lines(text, delimiter=None)
    # 未知扩展名按纯文本尝试
    return _parse_text_lines(text, delimiter=None)


def _existing_pairs_from_text(text: str):
    pairs = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sep = "=" if "=" in line else ("＝" if "＝" in line else "")
        if sep:
            a, b = line.split(sep, 1)
            pair = _clean_pair(a, b)
            if pair:
                pairs.append(pair)
    return pairs


def merge_glossary_pairs(existing_text: str, new_pairs, extra_existing=None):
    """把新术语并入已有术语表文本；重复项自动过滤。

    返回 (new_text, added_pairs, duplicate_count)。
    重复判定：按术语主词（英文/原文，兼容中文=英文反向写法）比较，大小写与空白不敏感。
    """
    existing_keys = set()
    for k, v in _existing_pairs_from_text(existing_text):
        existing_keys.add(_canonical_key(k, v))
    for d in (extra_existing or []):
        if isinstance(d, dict):
            for k, v in d.items():
                pair = _clean_pair(k, v)
                if pair:
                    existing_keys.add(_canonical_key(*pair))
    added, dup = [], 0
    for k, v in (new_pairs or []):
        pair = _clean_pair(k, v)
        if not pair:
            continue
        ck = _canonical_key(*pair)
        if ck in existing_keys:
            dup += 1
            continue
        existing_keys.add(ck)
        added.append(pair)
    base = (existing_text or "").rstrip()
    if added:
        add_txt = "\n".join(f"{k}={v}" for k, v in added)
        new_text = f"{base}\n{add_txt}" if base else add_txt
    else:
        new_text = existing_text or ""
    return new_text, added, dup


def _load_json_dict(path: str) -> dict:
    try:
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _get_secret(key: str) -> str:
    try:
        val = st.secrets.get(key, "")  # type: ignore[attr-defined]
        if val:
            return str(val)
    except Exception:
        pass
    return str(os.environ.get(key, "") or "")


def _default_glossary_pairs():
    """app.py 里内置的默认术语表（供共享导入去重使用）。"""
    try:
        main = sys.modules.get("__main__")
        defaults = getattr(main, "DW_DEFAULTS", None)
        if isinstance(defaults, dict):
            return _existing_pairs_from_text(defaults.get("glossary_text", ""))
    except Exception:
        pass
    return []


def _extra_existing_dicts(extra_pairs=None, remote_dict=None):
    """共享词库 + 自动词库 + 页面全局词库 + 当前术语表 + 内置默认术语，用于跨来源去重。"""
    dicts = []
    dicts.append(_load_json_dict(_SHARED_PATH))
    dicts.append(_load_json_dict(_osp.join(_ROOT, "glossary_auto.json")))
    dicts.append(_load_json_dict(_osp.join(tempfile.gettempdir(), "dwg_translator_run", "glossary_auto.json")))
    try:
        main = sys.modules.get("__main__")
        for attr in ("shared_gloss", "auto_gloss"):
            d = getattr(main, attr, None)
            if isinstance(d, dict):
                dicts.append(d)
    except Exception:
        pass
    defaults = _default_glossary_pairs()
    if defaults:
        dicts.append(dict(defaults))
    if extra_pairs:
        dicts.append(dict(extra_pairs))
    if isinstance(remote_dict, dict) and remote_dict:
        dicts.append(remote_dict)
    return dicts


def _merge_shared_dicts(*dicts):
    """把多个术语字典按主词去重合并（靠前的字典优先）。"""
    out, seen = {}, set()
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            pair = _clean_pair(k, v)
            if not pair:
                continue
            ck = _canonical_key(*pair)
            if ck in seen:
                continue
            seen.add(ck)
            out[pair[0]] = pair[1]
    return out


def _main_shared_dict():
    try:
        main = sys.modules.get("__main__")
        d = getattr(main, "shared_gloss", None)
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return None


def _update_main_shared(data: dict) -> None:
    sg = _main_shared_dict()
    if isinstance(sg, dict):
        try:
            sg.clear()
            sg.update(data)
        except Exception:
            pass


def _save_shared_local(data: dict) -> bool:
    tmp = None
    try:
        parent = _osp.dirname(_osp.abspath(_SHARED_PATH))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{_SHARED_PATH}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _SHARED_PATH)
        return True
    except Exception:
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass
        return False


def _github_get_shared(token: str, repo: str):
    """读取 GitHub 上当前的共享词库，返回 (dict, sha)；失败返回 ({}, None)。"""
    if not token:
        return {}, None
    try:
        import base64
        import requests
        repo = (repo or _GH_REPO_DEFAULT).strip().strip("/")
        url = f"https://api.github.com/repos/{repo}/contents/glossary_shared.json"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        r = requests.get(url, headers=headers, timeout=15, params={"ref": "main"})
        if r.status_code == 200:
            js = r.json()
            raw = base64.b64decode(js.get("content", "") or "").decode("utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}, js.get("sha")
    except Exception:
        pass
    return {}, None


def _github_put_shared(data: dict, token: str, repo: str, sha=None) -> bool:
    if not token:
        return False
    try:
        import base64
        import requests
        repo = (repo or _GH_REPO_DEFAULT).strip().strip("/")
        url = f"https://api.github.com/repos/{repo}/contents/glossary_shared.json"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        body = {
            "message": "Update shared glossary (web upload)",
            "content": base64.b64encode(
                json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii"),
            "branch": "main",
        }
        if sha:
            body["sha"] = sha
        r = requests.put(url, headers=headers, json=body, timeout=20)
        return r.status_code in (200, 201)
    except Exception:
        return False


def sync_shared_upload(new_pairs, own_text: str = ""):
    """把上传术语过滤、去重后并入共享词库：先写本机，再推 GitHub。

    入库前统一走 glossary_filter（manual=True）：员工主动上传的通用工程
    术语/缩略语正常入库；设备位号、尺寸、合同/项目/图纸编号、路径、长句、
    专名等客户专属词条被拦，不进共享词库、不外泄。
    返回 dict：added / dup / filtered（被拦清单）/ local_ok / pushed /
    has_token / shared。
    """
    from .glossary_filter import filter_glossary_pairs
    new_pairs, filtered = filter_glossary_pairs(list(new_pairs or []), manual=True)
    token = _get_secret("GITHUB_TOKEN")
    repo = _get_secret("GITHUB_REPO") or _GH_REPO_DEFAULT
    main_shared = _main_shared_dict() or {}
    local_shared = _merge_shared_dicts(dict(main_shared), _load_json_dict(_SHARED_PATH))
    remote_shared, sha = _github_get_shared(token, repo) if token else ({}, None)

    own_pairs = _existing_pairs_from_text(own_text or "")
    extra = _extra_existing_dicts(extra_pairs=own_pairs, remote_dict=remote_shared)
    _, added, dup = merge_glossary_pairs("", new_pairs, extra_existing=extra)
    if not added:
        return {"added": [], "dup": dup, "filtered": filtered, "local_ok": True,
                "pushed": False, "has_token": bool(token), "shared": local_shared}

    merged = _merge_shared_dicts(local_shared, remote_shared)
    seen = {_canonical_key(k, v) for k, v in merged.items()}
    for k, v in added:
        pair = _clean_pair(k, v)
        if not pair:
            continue
        ck = _canonical_key(*pair)
        if ck not in seen:
            seen.add(ck)
            merged[pair[0]] = pair[1]

    local_ok = _save_shared_local(merged)
    _update_main_shared(merged)

    pushed = False
    if token:
        pushed = _github_put_shared(merged, token, repo, sha)
        if not pushed:
            # 可能被别人的提交抢先导致 sha 过期：拉取最新远端合并后再试一次
            remote2, sha2 = _github_get_shared(token, repo)
            if remote2:
                merged2 = _merge_shared_dicts(merged, remote2)
                if merged2 != merged:
                    merged = merged2
                    local_ok = _save_shared_local(merged) or local_ok
                    _update_main_shared(merged)
            pushed = _github_put_shared(merged, token, repo, sha2)

    return {"added": added, "dup": dup, "filtered": filtered, "local_ok": local_ok,
            "pushed": pushed, "has_token": bool(token), "shared": merged}


# ----------------------------------------------------------------------
# 上传回调与 UI
# ----------------------------------------------------------------------
def _on_upload_change():
    try:
        ups = st.session_state.get(_UPLOADER_KEY) or []
        if not isinstance(ups, (list, tuple)):
            ups = [ups]
        files = []
        for f in ups:
            try:
                data = f.getvalue()
                name = str(getattr(f, "name", "") or "")
                sig = hashlib.md5(data + name.encode("utf-8", "ignore")).hexdigest()
                files.append((f, name, data, sig))
            except Exception:
                continue
        if not files:
            return
        seen = set(st.session_state.get(_SEEN_KEY) or [])
        current_sigs = [x[3] for x in files]
        new_files = [x for x in files if x[3] not in seen]
        st.session_state[_SEEN_KEY] = current_sigs
        if not new_files:
            return

        own_text = st.session_state.get("dw_gl_w")
        if not isinstance(own_text, str):
            dw_state = st.session_state.get("dw_state_v2")
            own_text = dw_state.get("glossary_text", "") if isinstance(dw_state, dict) else ""

        all_pairs = []
        invalid = 0
        for _f, name, data, _sig in new_files:
            try:
                pairs, bad = parse_glossary_upload(name, data)
            except Exception:
                pairs, bad = [], 1
            all_pairs.extend(pairs)
            invalid += bad

        if not all_pairs:
            st.session_state[_MSG_KEY] = (
                f"未从上传文件中识别到术语（忽略 {invalid} 行无效内容），请检查格式：每行/每两列 原文=译文")
            st.session_state[_LEVEL_KEY] = "info"
            return

        res = sync_shared_upload(all_pairs, own_text=own_text)
        added = res["added"]
        dup = res["dup"]
        from .glossary_filter import format_rejection_summary
        filtered_txt = format_rejection_summary(res.get("filtered") or [])
        if added:
            msg = f"已共享导入 {len(added)} 条通用术语"
            if dup:
                msg += f"，自动过滤重复 {dup} 条"
            if filtered_txt:
                msg += f"，防外泄{filtered_txt}（位号/尺寸/编号/专名等不入库）"
            if invalid:
                msg += f"，忽略无效行 {invalid} 行"
            msg += "。"
            if res["pushed"]:
                msg += "已同步到 GitHub 共享词库，其他用户刷新/重新打开网页即可看到。"
                level = "ok"
            elif res["has_token"]:
                msg += "已写入本页共享词库，但 GitHub 同步失败，服务重启后可能丢失；可检查 GITHUB_TOKEN 权限后重试。"
                level = "warn"
            else:
                msg += "已写入本机共享词库；未配置 GITHUB_TOKEN，服务重启后可能丢失。"
                level = "warn"
            if not res["local_ok"]:
                msg += "（本机共享词库文件写入失败）"
                level = "warn"
        else:
            msg = f"没有新增术语（自动过滤重复 {dup} 条"
            if filtered_txt:
                msg += f"，防外泄{filtered_txt}"
            if invalid:
                msg += f"，忽略无效行 {invalid} 行"
            msg += "），共享词库无变化。"
            level = "info"
        st.session_state[_MSG_KEY] = msg
        st.session_state[_LEVEL_KEY] = level
    except Exception as e:  # noqa: BLE001
        st.session_state[_MSG_KEY] = f"上传术语失败：{e}"
        st.session_state[_LEVEL_KEY] = "warn"


def _render_glossary_uploader():
    st.file_uploader(
        "上传本地术语到共享词典（txt / csv / tsv / xlsx / json / docx，可多选）",
        type=list(SUPPORTED_EXTS),
        accept_multiple_files=True,
        key=_UPLOADER_KEY,
        on_change=_on_upload_change,
        help="每行或每两列：原文=译文（或原文,译文 / 制表符分隔）；表头行会自动忽略。"
             "通用工程术语并入共享词典供全公司复用省 token；设备位号、尺寸、"
             "合同/项目/图纸编号、路径、长句、客户专名会自动过滤，不入库、不外泄。",
    )
    st.caption("共享默认开：通用术语自动去重入库并同步 GitHub；位号/尺寸/编号/专名等客户专属词条自动过滤。")
    msg = st.session_state.get(_MSG_KEY)
    if msg:
        level = st.session_state.get(_LEVEL_KEY, "info")
        if level == "ok":
            st.success(msg)
        elif level == "warn":
            st.warning(msg)
        else:
            st.info(msg)


class _GlossaryExpanderProxy:
    """拦截「📖 术语词典」expander，在进入折叠区后先渲染本地上传控件。"""

    def __init__(self, dg):
        self._dg = dg

    def __enter__(self):
        entered = self._dg.__enter__()
        try:
            _render_glossary_uploader()
        except Exception:
            pass
        return entered

    def __exit__(self, exc_type, exc, tb):
        return self._dg.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._dg, name)


def install() -> None:
    """挂载 st.expander 拦截（幂等，由 pdf_patch.apply() 每次 rerun 开头调用）。"""
    global _PATCHED, _ORIG_EXPANDER
    if _PATCHED:
        return
    _PATCHED = True
    _ORIG_EXPANDER = st.expander

    def _patched_expander(label, expanded=False, *args, **kwargs):
        dg = _ORIG_EXPANDER(label, expanded=expanded, *args, **kwargs)
        try:
            if isinstance(label, str) and label.startswith("📖 术语词典"):
                return _GlossaryExpanderProxy(dg)
        except Exception:
            pass
        return dg

    st.expander = _patched_expander
