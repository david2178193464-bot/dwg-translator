# -*- coding: utf-8 -*-
"""多人并发隔离补丁（不改 app.py，运行时挂载）：

解决的问题：
1. 每个浏览器会话使用独立的临时目录（RUN_DIR / UPLOAD_DIR / 缓存 / 对比图 / 输出），
   避免多个用户同时上传、翻译同名文件时互相覆盖；
2. token / 费用统计按任务隔离（使用 ContextVar），并发翻译互不串数；
3. TranslationMemory.save 改为加锁 + 原子替换，避免并发写坏缓存；
4. 共享词库 / 自动术语写入加锁、合并磁盘与 GitHub 远端内容，避免互相覆盖词条；
5. 侧边栏单价按会话生效，避免一个用户改单价影响其他人；
6. 并发批处理线程池继承当前任务的用量统计上下文。
"""

from __future__ import annotations

import contextvars
import functools
import json
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import streamlit as st

from . import core
from . import file_translate as ft
from . import glossary_patch as gp

_INSTALLED = False
_SHARED_LOCK = threading.RLock()
_USAGE_CTX = contextvars.ContextVar("dwg_usage_sink", default=None)

_ORIG_GETTEMPDIR = None
_TEMP_PATCHED = False
_BASE_EXPANDER = None
_EXPANDER_PATCHED = False
_ORIG_RESET = None
_ORIG_RECORD = None
_ORIG_GET = None
_ORIG_VALIDATE = None
_ORIG_MEMORY_SAVE = None


class _UsageSink:
    """单个翻译任务独立的 token / 费用统计。"""

    __slots__ = ("_lock", "data")

    def __init__(self):
        self._lock = threading.Lock()
        self.data = {"api_calls": 0, "prompt_tokens": 0, "cached_tokens": 0,
                     "completion_tokens": 0, "total_tokens": 0}

    def reset(self):
        with self._lock:
            self.data.update({"api_calls": 0, "prompt_tokens": 0, "cached_tokens": 0,
                              "completion_tokens": 0, "total_tokens": 0})

    def add(self, usage):
        if not isinstance(usage, dict):
            return
        try:
            prompt = int(usage.get("prompt_tokens") if usage.get("prompt_tokens") is not None
                         else (usage.get("input_tokens") or 0))
            completion = int(usage.get("completion_tokens")
                             if usage.get("completion_tokens") is not None
                             else (usage.get("output_tokens") or 0))
            total = int(usage.get("total_tokens") or (prompt + completion))
            cached = min(max(0, _cached_tokens_from_usage(usage)), max(0, prompt))
        except Exception:
            return
        with self._lock:
            self.data["api_calls"] += 1
            self.data["prompt_tokens"] += prompt
            self.data["cached_tokens"] += cached
            self.data["completion_tokens"] += completion
            self.data["total_tokens"] += total

    def snapshot(self):
        with self._lock:
            return dict(self.data)


def _cached_tokens_from_usage(usage):
    if not isinstance(usage, dict):
        return 0
    for key in ("prompt_tokens_details", "input_tokens_details"):
        detail = usage.get(key)
        if isinstance(detail, dict):
            try:
                val = int(detail.get("cached_tokens") or 0)
            except Exception:
                val = 0
            if val > 0:
                return val
    for key in ("cached_tokens", "prompt_cache_hit_tokens"):
        try:
            val = int(usage.get(key) or 0)
        except Exception:
            val = 0
        if val > 0:
            return val
    return 0


def _has_script_ctx() -> bool:
    try:
        try:
            from streamlit.runtime.scriptrunner import get_script_run_ctx
        except Exception:
            from streamlit.runtime.scriptrunner.script_run_context import get_script_run_ctx
        return get_script_run_ctx() is not None
    except Exception:
        return False


def _current_session_id():
    try:
        try:
            from streamlit.runtime.scriptrunner import get_script_run_ctx
        except Exception:
            from streamlit.runtime.scriptrunner.script_run_context import get_script_run_ctx
        ctx = get_script_run_ctx()
        if ctx is None:
            return None
        sid = getattr(ctx, "session_id", None)
        sid = str(sid) if sid else ""
        # AppTest 所有实例共用固定 session_id（"test session id"/"test_session_id"），用 session_state 的 uid 区分
        if sid not in ("test session id", "test_session_id"):
            return sid or None
        try:
            ss = getattr(st, "session_state", None)
            if ss is not None:
                uid = ss.get("_dw_client_uid")
                if not isinstance(uid, str) or not uid:
                    uid = "c" + os.urandom(6).hex()
                    ss["_dw_client_uid"] = uid
                return "s_" + uid
        except Exception:
            pass
        return None
    except Exception:
        return None


def _safe_sid(sid: str) -> str:
    out = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(sid))
    return out[:64] or "default"


def _app_globals_from_stack():
    """找到当前会话 app.py 的全局字典（避免并发 session 下 sys.modules['__main__'] 串会话）。"""
    try:
        f = sys._getframe(1)
        for _ in range(40):
            if f is None:
                break
            g = f.f_globals
            if isinstance(g, dict):
                fp = str(g.get("__file__") or "").replace("\\", "/")
                if fp.endswith("/app.py") and ("SHARED_GLOSS_PATH" in g or "shared_gloss" in g):
                    return g
            f = f.f_back
    except Exception:
        pass
    try:
        m = sys.modules.get("__main__")
        if m is not None:
            g = getattr(m, "__dict__", None)
            if isinstance(g, dict):
                return g
    except Exception:
        pass
    return None


def _replace_attr_in_modules(old, new):
    this_mod = sys.modules.get(__name__)
    for mod in list(sys.modules.values()):
        if mod is None or mod is this_mod:
            continue
        try:
            d = getattr(mod, "__dict__", None)
            if not isinstance(d, dict):
                continue
            for name, val in list(d.items()):
                if val is old:
                    d[name] = new
        except Exception:
            pass


# ----------------------------------------------------------------------
# 1) 会话级临时目录：让 app.py 里的 RUN_DIR / UPLOAD_DIR / 缓存按会话隔离
# ----------------------------------------------------------------------
def _patch_tempdir():
    global _ORIG_GETTEMPDIR, _TEMP_PATCHED
    if _TEMP_PATCHED:
        return
    _ORIG_GETTEMPDIR = tempfile.gettempdir
    _TEMP_PATCHED = True

    def _session_tempdir():
        sid = _current_session_id()
        if not sid:
            return _ORIG_GETTEMPDIR()
        base = os.path.join(_ORIG_GETTEMPDIR(), "dwg_translator_sessions", _safe_sid(sid))
        try:
            os.makedirs(base, exist_ok=True)
        except Exception:
            return _ORIG_GETTEMPDIR()
        return base

    tempfile.gettempdir = _session_tempdir


# ----------------------------------------------------------------------
# 2) 用量 / 费用统计按任务隔离（ContextVar + 线程池上下文复制）
# ----------------------------------------------------------------------
def _wrap_usage_entry(fn):
    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        sink = _UsageSink()
        tok = _USAGE_CTX.set(sink)
        try:
            return fn(*args, **kwargs)
        finally:
            _USAGE_CTX.reset(tok)
    try:
        _wrapped._dw_usage_wrapped = True
    except Exception:
        pass
    return _wrapped


def reset_usage():
    sink = _USAGE_CTX.get()
    if sink is not None:
        sink.reset()
        return
    if _ORIG_RESET is not None:
        return _ORIG_RESET()


def record_usage(usage):
    sink = _USAGE_CTX.get()
    if sink is not None:
        sink.add(usage)
        return
    if _ORIG_RECORD is not None:
        return _ORIG_RECORD(usage)


def get_usage():
    sink = _USAGE_CTX.get()
    if sink is not None:
        return sink.snapshot()
    if _ORIG_GET is not None:
        return _ORIG_GET()
    return {"api_calls": 0, "prompt_tokens": 0, "cached_tokens": 0,
            "completion_tokens": 0, "total_tokens": 0}


def _translate_batches_parallel(batches, config, memory=None, on_done=None):
    cfg = core.validate_config(config)
    results = [[] for _ in batches]
    problems = []
    if not batches:
        return results, problems
    workers = max(1, min(cfg["concurrency"], len(batches)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {}
        for i, b in enumerate(batches):
            ctx = contextvars.copy_context()
            fut = ex.submit(ctx.run, core.translate_batch, list(b), cfg, memory)
            fut_map[fut] = i
        for done_n, fut in enumerate(as_completed(fut_map), 1):
            i = fut_map[fut]
            try:
                tr, prob = fut.result()
            except Exception as e:  # noqa: BLE001
                tr, prob = [""] * len(batches[i]), [f"批次异常：{e}"]
            results[i] = tr
            problems.extend(prob)
            if on_done:
                try:
                    on_done(done_n, len(batches), len(batches[i]))
                except Exception:
                    pass
    return results, problems


def _install_usage():
    global _ORIG_RESET, _ORIG_RECORD, _ORIG_GET
    _ORIG_RESET, _ORIG_RECORD, _ORIG_GET = core.reset_usage, core.record_usage, core.get_usage
    core.reset_usage = reset_usage
    core.record_usage = record_usage
    core.get_usage = get_usage
    _replace_attr_in_modules(_ORIG_RESET, reset_usage)
    _replace_attr_in_modules(_ORIG_RECORD, record_usage)
    _replace_attr_in_modules(_ORIG_GET, get_usage)

    old_tbp = core.translate_batches_parallel
    if not getattr(old_tbp, "_dw_ctx_wrapped", False):
        try:
            _translate_batches_parallel._dw_ctx_wrapped = True
        except Exception:
            pass
        core.translate_batches_parallel = _translate_batches_parallel
        _replace_attr_in_modules(old_tbp, _translate_batches_parallel)

    pkg = sys.modules.get("dwg_translator")
    if pkg is not None and hasattr(pkg, "process_file"):
        old_pf = pkg.process_file
        if not getattr(old_pf, "_dw_usage_wrapped", False):
            new_pf = _wrap_usage_entry(old_pf)
            pkg.process_file = new_pf
            _replace_attr_in_modules(old_pf, new_pf)

    old_td = ft.translate_document_file
    if not getattr(old_td, "_dw_usage_wrapped", False):
        new_td = _wrap_usage_entry(old_td)
        ft.translate_document_file = new_td
        _replace_attr_in_modules(old_td, new_td)


# ----------------------------------------------------------------------
# 3) 翻译缓存原子写入
# ----------------------------------------------------------------------
def _safe_memory_save(self):
    path = getattr(self, "path", "")
    if not path:
        return
    tmp = None
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self._lock:
            snapshot = json.dumps(self.data, ensure_ascii=False, indent=1)
            tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(snapshot)
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    tmp = None
                    break
                except PermissionError:
                    if attempt >= 4:
                        raise
                    time.sleep(0.02)
    except Exception:
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass


# ----------------------------------------------------------------------
# 4) 单价按会话隔离：侧边栏输入写全局 DEFAULT_CONFIG 后，用会话值覆盖回来
# ----------------------------------------------------------------------
def _current_session_prices():
    if not _has_script_ctx():
        return None
    mapping = {
        "dw_price_input_per_m": "price_input_per_m",
        "dw_price_cached_input_per_m": "price_cached_input_per_m",
        "dw_price_output_per_m": "price_output_per_m",
    }
    try:
        ss = st.session_state
        out = {}
        for src, dst in mapping.items():
            if src not in ss:
                return None
            out[dst] = float(ss[src])
        return out
    except Exception:
        return None


def _validate_with_session_prices(config):
    cfg = _ORIG_VALIDATE(config)
    try:
        prices = _current_session_prices()
    except Exception:
        prices = None
    if prices:
        cfg.update(prices)
    return cfg


# ----------------------------------------------------------------------
# 5) 共享词库写入：加锁 + 合并磁盘 / 远端，避免并发覆盖词条
# ----------------------------------------------------------------------
def _safe_save_shared(data):
    try:
        with _SHARED_LOCK:
            disk = gp._load_json_dict(gp._SHARED_PATH)
            merged = gp._merge_shared_dicts(disk, data if isinstance(data, dict) else {})
            gp._save_shared_local(merged)
    except Exception:
        pass


def _safe_push_shared(data, token, repo):
    try:
        with _SHARED_LOCK:
            disk = gp._load_json_dict(gp._SHARED_PATH)
            merged = gp._merge_shared_dicts(disk, data if isinstance(data, dict) else {})
            if not token:
                gp._save_shared_local(merged)
                return False
            remote, sha = gp._github_get_shared(token, repo)
            if isinstance(remote, dict) and remote:
                merged = gp._merge_shared_dicts(merged, remote)
            gp._save_shared_local(merged)
            ok = gp._github_put_shared(merged, token, repo, sha)
            if not ok:
                remote2, sha2 = gp._github_get_shared(token, repo)
                if isinstance(remote2, dict) and remote2:
                    merged2 = gp._merge_shared_dicts(merged, remote2)
                    if merged2 != merged:
                        merged = merged2
                        gp._save_shared_local(merged)
                ok = gp._github_put_shared(merged, token, repo, sha2)
            return bool(ok)
    except Exception:
        return False


def _patch_shared_upload_lock():
    try:
        orig = gp.sync_shared_upload
        if getattr(orig, "_dw_shared_lock_wrapped", False):
            return

        @functools.wraps(orig)
        def _locked_sync(*args, **kwargs):
            with _SHARED_LOCK:
                return orig(*args, **kwargs)

        _locked_sync._dw_shared_lock_wrapped = True
        gp.sync_shared_upload = _locked_sync
    except Exception:
        pass


def _patch_app_shared_functions():
    """把当前会话 app.py 里的共享词库保存/推送函数替换为合并安全的版本。"""
    try:
        g = _app_globals_from_stack()
        if not isinstance(g, dict):
            return
        if "_save_shared_glossary_locally" in g:
            g["_save_shared_glossary_locally"] = _safe_save_shared
        if "_push_shared_glossary_to_github" in g:
            g["_push_shared_glossary_to_github"] = _safe_push_shared
    except Exception:
        pass


# ----------------------------------------------------------------------
# 6) 在每次渲染 expander 时重新补丁当前会话 app.py 新定义的函数
# ----------------------------------------------------------------------
class _AppHookExpanderProxy:
    def __init__(self, dg):
        self._dg = dg

    def __enter__(self):
        try:
            _patch_app_shared_functions()
        except Exception:
            pass
        return self._dg.__enter__()

    def __exit__(self, exc_type, exc, tb):
        return self._dg.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._dg, name)


def _patch_expander_hook():
    global _BASE_EXPANDER, _EXPANDER_PATCHED
    if _EXPANDER_PATCHED:
        return
    _EXPANDER_PATCHED = True
    _BASE_EXPANDER = st.expander

    def _patched_expander(label, expanded=False, *args, **kwargs):
        dg = _BASE_EXPANDER(label, expanded=expanded, *args, **kwargs)
        return _AppHookExpanderProxy(dg)

    st.expander = _patched_expander


# ----------------------------------------------------------------------
# 7) 安装
# ----------------------------------------------------------------------
def install() -> None:
    """幂等安装：每次 rerun 调用安全（实际只在首次执行安装逻辑）。"""
    global _INSTALLED, _ORIG_MEMORY_SAVE, _ORIG_VALIDATE
    if _INSTALLED:
        return
    _INSTALLED = True
    try:
        _patch_tempdir()
    except Exception:
        pass
    try:
        _install_usage()
    except Exception:
        pass
    try:
        _ORIG_MEMORY_SAVE = core.TranslationMemory.save
        core.TranslationMemory.save = _safe_memory_save
    except Exception:
        pass
    try:
        _ORIG_VALIDATE = core.validate_config
        core.validate_config = _validate_with_session_prices
        _replace_attr_in_modules(_ORIG_VALIDATE, _validate_with_session_prices)
    except Exception:
        pass
    try:
        _patch_shared_upload_lock()
    except Exception:
        pass
    try:
        _patch_expander_hook()
    except Exception:
        pass
