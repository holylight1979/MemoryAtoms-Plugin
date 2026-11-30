"""
wg_atoms_vector.py — 向量搜尋：確保向量服務可用（含冷卻重踢）、語意搜尋、觀測 log、觸發增量建索引。

誰叫它：ups_search、memory_search、vcs 同步後的增量索引、開場（local_vector_on）。
本機向量開不開看 vector_search.client_vector（判法在 lib/server_proxy.ServerProxy.local_vector_on；"auto"＝設了記憶伺服器就關）：
開著走今天的本機向量服務；關著不叫起動器、每句改問記憶伺服器 /vector/search（_remote_semantic_search），失敗退 BM25＋觸發詞。
hooks/wg_atoms.py 仍 re-export 這裡的名稱。
"""

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from wg_core import CLAUDE_DIR, CODE_DIR, WORKFLOW_DIR, _atom_debug_error, vector_service_port
from pathlib import Path


# ─── Vector Observation Log + Semantic Search (was wg_intent) ───────────────

_VECTOR_OBS_LOG = CLAUDE_DIR / "Logs" / "vector-observation.log"


_vector_obs_logger: Optional[Any] = None    # logging.Logger；logging 約 30 ms，用到才載（HOOK_IMPORT_ON_USE）


_vector_obs_logger_failed: bool = False


def _get_vector_obs_logger() -> Optional[Any]:
    global _vector_obs_logger, _vector_obs_logger_failed
    if _vector_obs_logger is not None:
        return _vector_obs_logger
    if _vector_obs_logger_failed:
        return None
    try:
        import logging
        import logging.handlers

        _VECTOR_OBS_LOG.parent.mkdir(parents=True, exist_ok=True)
        lg = logging.getLogger("wg.vector_obs")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        if not lg.handlers:
            h = logging.handlers.RotatingFileHandler(
                str(_VECTOR_OBS_LOG),
                maxBytes=2_000_000,
                backupCount=3,
                encoding="utf-8",
                delay=True,
            )
            h.setFormatter(logging.Formatter("%(message)s"))
            lg.addHandler(h)
        _vector_obs_logger = lg
        return lg
    except Exception as e:
        _atom_debug_error("vector_obs:logger_init", e)
        _vector_obs_logger_failed = True
        return None


def _log_vector_obs(
    session_id: Optional[str],
    fn: str,
    flag_state: str,
    result_count: int,
    fallback_used: bool,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    lg = _get_vector_obs_logger()
    if lg is None:
        return
    rec: Dict[str, Any] = {
        "ts": time.time(),
        "session_id": session_id or "",
        "fn": fn,
        "flag_state": flag_state,
        "result_count": result_count,
        "fallback_used": fallback_used,
    }
    if extra:
        rec.update(extra)
    try:
        lg.info(json.dumps(rec, ensure_ascii=False))
    except Exception as e:
        _atom_debug_error("vector_obs:write", e)


# ─── 嵌入數字（記憶伺服器 health/report 用）────────────────────────────────────

_EMBED_SAMPLES_MAX = 200   # embed-stats.json 的 samples 只留最近這麼多筆


def _record_embed_stat(sample_ms: Optional[int] = None, remote_fallback: bool = False) -> None:
    """本機數字檔 workflow/memory-server/embed-stats.json 記一次語意查詢（含嵌入）：給 sample_ms＝成功、記延遲；
    不給＝逾時或失敗、這句退 BM25。remote_fallback＝這次是問記憶伺服器（本機向量關著）失敗退 BM25。

    欄位（同 lib/memory_server_protocol 的 health/report）：samples（成功的那幾句，每筆 {at: 秒級時間戳, ms: 延遲毫秒}，
    最近 _EMBED_SAMPLES_MAX 筆；lib/server_proxy 只拿最近 24 小時的算 p95）、calls（呼叫總次數）、
    fallbacks（逾時或失敗退 BM25 的次數）、breaker_trips（tools/ollama_client.py 記，這裡原樣保留；
    MIRROR：兩個寫者都只改自己的欄）、remote_fallback（fallbacks 裡問伺服器失敗的那幾次；第一次問伺服器失敗才出現這欄，
    沒伺服器的安裝檔案形狀跟今天一樣）。舊版的 samples_ms（沒有時間、不知道多舊）下次寫入時丟掉。
    只累計、不阻塞：寫不進去吞掉並 stderr 一行。只在設了記憶伺服器時寫（_server_configured）：沒設伺服器的安裝不產這個檔。
    """
    path = WORKFLOW_DIR / "memory-server" / "embed-stats.json"
    try:
        try:
            stats = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            stats = {}
        except ValueError as e:   # 壞檔：只是累計數字，從空的重來，不讓它每句都寫不進去
            print(f"[wg_atoms_vector] embed-stats 壞檔、從空的重來（{path}）：{e}", file=sys.stderr)
            stats = {}
        if not isinstance(stats, dict):
            stats = {}
        stats.pop("samples_ms", None)
        samples = list(stats.get("samples") or [])
        if sample_ms is not None:
            samples.append({"at": int(time.time()), "ms": sample_ms})
        stats["samples"] = samples[-_EMBED_SAMPLES_MAX:]
        stats["calls"] = int(stats.get("calls", 0)) + 1
        stats["fallbacks"] = int(stats.get("fallbacks", 0)) + (1 if sample_ms is None else 0)
        stats["breaker_trips"] = int(stats.get("breaker_trips", 0))
        if remote_fallback:
            stats["remote_fallback"] = int(stats.get("remote_fallback", 0)) + 1
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(stats, ensure_ascii=False), encoding="utf-8", newline="\n")
        tmp.replace(path)
    except (OSError, ValueError, TypeError) as e:
        print(f"[wg_atoms_vector] embed-stats 寫不進 {path}：{type(e).__name__}: {e}", file=sys.stderr)


_REKICK_MARKER = WORKFLOW_DIR / "vector_rekick.marker"


_REKICK_COOLDOWN_S = 120.0



def _vector_opted_in() -> bool:
    """插件版沒跑 setup-vector（venv 裡沒有 lancedb）→ 不起 starter（D3：向量點頭才裝、才起服務）；安裝版一律 True。"""
    try:
        import vector_venv   # lib/
        return not vector_venv.plugin_edition() or vector_venv.lancedb_available()
    except Exception as e:   # 判不了照舊起（starter 自己會再判一次），留帳
        _atom_debug_error("vector:opted_in", e)
        return True


def local_vector_on(config: Dict[str, Any], cwd: Optional[str] = None) -> bool:
    """本機向量（本機向量服務＋本機向量庫）這台開不開：vector_search.client_vector，判法在
    lib/server_proxy.ServerProxy.local_vector_on（"auto"＝設了記憶伺服器就關、沒設才開；true／false 強制）。
    關著＝開場不叫起動器、不 ping 本機服務、每句改問記憶伺服器。現建一個 ServerProxy（不進 get_proxy 的快取，
    不讓這裡的 cwd 決定這個行程送事件用的那一個）；判不出（載不到、炸掉）照今天開著並留帳。
    沒設伺服器（lib/server_config）＝LocalServer 的答案，同一支開關判法、不載 lib/server_proxy。"""
    try:
        if _no_server():
            from lib.server_config import client_vector_on
            return client_vector_on(config.get("vector_search") or {}, True)
        from lib.server_proxy import ServerProxy
        return ServerProxy.from_config(cwd=cwd).local_vector_on(config.get("vector_search") or {})
    except Exception as e:
        _atom_debug_error("vector:client_vector", e)
        return True


def _no_server() -> bool:
    """一定沒設記憶伺服器（lib/server_config.server_configured：只讀設定檔，不載 lib/server_proxy）＝ServerProxy 必是 LocalServer。
    判法本身出錯當「可能有」（交給 ServerProxy 判）並留帳。"""
    try:
        from lib.server_config import server_configured as _configured
        return not _configured()
    except Exception as e:
        _atom_debug_error("vector:server_config", e)
        return False


def _session_proxy(cwd: Optional[str]) -> Optional[Any]:
    """這個行程的 ServerProxy（lib/server_proxy.get_proxy）；沒設伺服器（_no_server）回 None、不載 lib/server_proxy
    （呼叫端照 LocalServer 走本機向量）；載不到回 None（照今天走本機向量）並留帳。"""
    if _no_server():
        return None
    try:
        from lib.server_proxy import get_proxy
        return get_proxy(cwd)
    except Exception as e:
        _atom_debug_error("vector:proxy", e)
        return None


def _server_configured(proxy: Optional[Any]) -> bool:
    """這場的 ServerProxy 是設了記憶伺服器的那幾種（不是 LocalServer）：本機路的嵌入數字才有人讀（health/report）。
    載不到 ServerProxy（proxy 是 None）當沒設。"""
    if proxy is None:
        return False
    try:
        from lib.server_proxy import LocalServer
    except Exception as e:
        _atom_debug_error("vector:proxy_kind", e)
        return False
    return not isinstance(proxy, LocalServer)


def server_configured(cwd: Optional[str] = None) -> bool:
    """這場設了記憶伺服器沒（這個行程的 ServerProxy 不是 LocalServer）：只給伺服器看的記帳（嵌入數字、vector_only）用這支判，
    沒設伺服器就不做（跟沒有本機制時一樣）；沒設時不載 lib/server_proxy（_session_proxy 回 None）。"""
    return _server_configured(_session_proxy(cwd))


def _remote_semantic_search(
    proxy: Any, prompt: str, vs_config: Dict[str, Any], intent: str, session_id: Optional[str],
    layers: Optional[List[str]], pool: Optional[Any],
) -> List[Tuple[str, str, List[str], List[Dict]]]:
    """本機向量關著：這句問記憶伺服器 /vector/search（客端等 lib/server_proxy.VECTOR_SEARCH_TIMEOUT_S＝3.0 秒）。
    要 2×search_top_k 張（上限 VECTOR_TOP_K_MAX），用（候選池的組, 卡名）在本機可見池 pool（{(global|project|org, 卡名)}）找，
    找不到的略過、只計數 remote_missing（伺服器有、這台還沒 pull），再截回 search_top_k；分數門檻 search_min_score 客端套。
    伺服器的 score＝這張卡最像這句那一段的語意分數，包成一段沒有標題的 sections（[{section: "", score}]），
    讓「向量很有把握就給全文」（ups_inject._vector_confident）照舊接得上；沒有段落標題，大卡按段節錄會落空、照一般裁切。
    沒問（沒設伺服器、這場不連伺服器）→ 空、不記嵌入數字；問了失敗（連不上、逾時、回錯）或熔斷中 → 空、嵌入數字記一次退路
    並加 remote_fallback。兩種都由呼叫端照今天沒有向量結果那樣退 BM25＋觸發詞。"""
    import lib.server_proxy as sp
    top_k = int(vs_config.get("search_top_k", 5))
    min_score = float(vs_config.get("search_min_score", 0.65))
    t0 = time.time()
    answer = proxy.vector_search(prompt, layers=layers or ["global"], top_k=min(2 * top_k, sp.VECTOR_TOP_K_MAX),
                                 timeout_s=sp.VECTOR_SEARCH_TIMEOUT_S)
    if answer.reason in sp.VECTOR_NOT_ASKED:
        _log_vector_obs(session_id, "_semantic_search", "remote_off", 0, True, extra={"intent": intent, "reason": answer.reason})
        return []
    if answer.reason:
        _record_embed_stat(remote_fallback=True)
        _log_vector_obs(session_id, "_semantic_search", "remote_error", 0, True,
                        extra={"intent": intent, "err": answer.reason[:120]})
        return []
    _record_embed_stat(sample_ms=int(round((time.time() - t0) * 1000)))
    entries: List[Tuple[str, str, List[str], List[Dict]]] = []
    seen = set()
    missing = 0
    for hit in answer.hits:
        name = hit["atom_name"]
        if hit["score"] < min_score or name in seen:
            continue
        if pool is not None and (sp.server_layer_group(hit["server_layer"]), name) not in pool:
            missing += 1
            continue
        entries.append((name, "", [], [{"section": "", "score": hit["score"]}]))
        seen.add(name)
    extra: Dict[str, Any] = {"intent": intent, "remote_missing": missing}
    if answer.unindexed:
        extra["unindexed_layers"] = answer.unindexed
    _log_vector_obs(session_id, "_semantic_search", "remote", len(entries[:top_k]), False, extra=extra)
    return entries[:top_k]


def _ensure_vector_ready(
    session_id: Optional[str],
    *,
    flag_path: Optional[Path] = None,
    marker_path: Optional[Path] = None,
    spawn: bool = True,
    wait_s: float = 0.3,
) -> Tuple[bool, bool]:
    """flag 缺失時的 UPS 端自癒。回 (ready, kicked)。

    fire-and-forget spawn starter.py（cooldown 防同 session 連環 spawn），再短等
    ≤wait_s 一次性補救「服務活著只是 flag 遺失」類（starter 首次 health 成功即回寫
    flag，毫秒級）；真冷啟動秒級以上，本輪照舊 fallback、下一 prompt 收割。
    """
    flag = flag_path or (WORKFLOW_DIR / "vector_ready.flag")
    if flag.exists():
        return True, False
    marker = marker_path or _REKICK_MARKER
    kicked = False
    try:
        stale = (
            not marker.exists()
            or time.time() - marker.stat().st_mtime > _REKICK_COOLDOWN_S
        )
        if stale and spawn and _vector_opted_in():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(str(time.time()), encoding="utf-8", newline="\n")
            import subprocess
            starter = CODE_DIR / "tools" / "memory-vector-service" / "starter.py"
            kw: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
            else:
                kw["start_new_session"] = True
            subprocess.Popen(
                [sys.executable, str(starter),
                 "--phase", "ups_rekick", "--session-id", session_id or ""],
                **kw,
            )
            kicked = True
    except Exception as e:
        _atom_debug_error("vector:rekick", e)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(0.1)
        if flag.exists():
            return True, kicked
    return False, kicked


def _semantic_search(
    prompt: str, config: Dict[str, Any], intent: str = "general",
    user: Optional[str] = None,
    roles: Optional[List[str]] = None,
    session_id: Optional[str] = None,
    layers: Optional[List[str]] = None,
    cwd: Optional[str] = None,
    pool: Optional[Any] = None,
) -> List[Tuple[str, str, List[str], List[Dict]]]:
    """Query Memory Vector Service with intent-aware ranked search.

    layers：可見 layer 白名單（visible_vector_layers），服務端只在這幾層查；
    user/roles 仍一併送，給尚未支援 layers 的舊服務退回 role clause。
    cwd：這場的工作目錄（判 ServerProxy）；pool：本機可見池 {(global|project|org, 卡名)}，本機向量關著時拿伺服器命中來對。
    本機向量關著（local_vector_on）→ _remote_semantic_search，不叫起動器、不碰本機服務。"""
    import urllib.error
    import urllib.parse
    import urllib.request

    vs_config = config.get("vector_search", {})
    if not vs_config.get("enabled", True):
        _log_vector_obs(session_id, "_semantic_search", "disabled", 0, True,
                        extra={"intent": intent})
        return []
    proxy = _session_proxy(cwd)
    if proxy is not None and not proxy.local_vector_on(vs_config):
        return _remote_semantic_search(proxy, prompt, vs_config, intent, session_id, layers, pool)
    if proxy is None and _no_server() and not local_vector_on(config, cwd):
        # 沒設伺服器又強制關本機向量（client_vector=false）：同 LocalServer 那條，沒有地方可問、不叫起動器
        from lib.server_config import VECTOR_NO_SERVER
        _log_vector_obs(session_id, "_semantic_search", "remote_off", 0, True, extra={"intent": intent, "reason": VECTOR_NO_SERVER})
        return []
    record_stats = _server_configured(proxy)   # 本機路的嵌入數字只給記憶伺服器的 health/report：沒設伺服器不寫檔（同今天）
    _ready, _kicked = _ensure_vector_ready(session_id, spawn=vs_config.get("auto_start_service", True))   # 關了自動起：只看旗標、不叫起動器（開場同一個鍵）
    if not _ready:
        _log_vector_obs(session_id, "_semantic_search", "no_flag", 0, True,
                        extra={"intent": intent, "rekicked": _kicked})
        return []
    port = vector_service_port(config)
    top_k = vs_config.get("search_top_k", 5)
    min_score = vs_config.get("search_min_score", 0.65)
    timeout_s = vs_config.get("search_timeout_ms", 3500) / 1000.0

    try:
        def _add_identity(p: Dict[str, Any]) -> Dict[str, Any]:
            if user:
                p["user"] = user
            if roles:
                p["roles"] = ",".join(roles)
            if layers:
                p["layers"] = ",".join(layers)
            return p

        use_sections = True
        params_dict = _add_identity({
            "q": prompt, "top_k": top_k,
            "min_score": min_score,
            "intent": intent,
            "max_sections": 3,
        })
        params = urllib.parse.urlencode(params_dict)
        url = f"http://127.0.0.1:{port}/search/ranked-sections?{params}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                results = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                use_sections = False
                params_dict = _add_identity({
                    "q": prompt, "top_k": top_k,
                    "min_score": min_score,
                    "intent": intent,
                })
                params = urllib.parse.urlencode(params_dict)
                url = f"http://127.0.0.1:{port}/search/ranked?{params}"
                req = urllib.request.Request(url, headers={"Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    results = json.loads(resp.read())
            else:
                raise
        if record_stats:
            _record_embed_stat(sample_ms=int(round((time.time() - t0) * 1000)))

        entries: List[Tuple[str, str, List[str], List[Dict]]] = []
        seen = set()
        for r in results:
            name = r.get("atom_name", "")
            if name and name not in seen:
                sections = r.get("sections", []) if use_sections else []
                entries.append((name, r.get("file_path", ""), [], sections))
                seen.add(name)
        _log_vector_obs(
            session_id, "_semantic_search", "ready", len(entries), False,
            extra={"intent": intent, "use_sections": use_sections},
        )
        return entries
    except Exception as e:
        if record_stats:
            _record_embed_stat()   # 逾時或失敗，這句退 BM25：記進本機數字
        # 服務在、但沒有嵌入後端（503）＝沒就緒，不是錯誤：開場紅字已經講過，這裡安靜退回 BM25，
        # 只在觀測 log 記一筆、不進 atom-debug 錯誤紀錄；旗標留著（服務活著），裝好後端後下一句就照常查
        if isinstance(e, urllib.error.HTTPError) and e.code == 503:
            _log_vector_obs(session_id, "_semantic_search", "no_embedder", 0, True, extra={"intent": intent})
            return []
        # 連不上＝服務掛了：拿掉就緒旗標，下一句走 _ensure_vector_ready 自癒（重踢＋最多等 0.3 秒），不再每句白等連線失敗
        if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
            try:
                (WORKFLOW_DIR / "vector_ready.flag").unlink(missing_ok=True)
            except OSError as flag_err:
                _atom_debug_error("注入:_semantic_search:flag", flag_err)
        _atom_debug_error("注入:_semantic_search", e)
        _log_vector_obs(
            session_id, "_semantic_search", "error", 0, True,
            extra={"intent": intent, "err": str(e)[:120]},
        )
        return []


def _trigger_incremental_index(config: Dict[str, Any]) -> None:
    """Non-blocking request to re-index changed atoms."""
    import urllib.request

    vs_config = config.get("vector_search", {})
    if not vs_config.get("auto_index_on_change", True) or not local_vector_on(config):
        return   # 本機向量關著：沒有本機庫要補索引（伺服器自己定時索引）
    port = vector_service_port(config)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/index/incremental",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=1)
    except Exception as e:
        _atom_debug_error("注入:_trigger_incremental_index", e)
