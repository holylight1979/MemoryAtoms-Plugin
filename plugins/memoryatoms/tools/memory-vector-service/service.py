"""
service.py — Memory Vector Service HTTP Daemon

stdlib http.server 實作；埠由 starter 傳入，單獨跑時走 lib.project_root.vector_service_port（config 有寫用 config，
沒寫用內建預設：VECTOR_PORT_BASE 起、由資料根路徑推的固定埠，出廠設定不寫埠）。
埠被別的程式佔住（或被系統保留）就在 stderr 印一行白話原因、結束碼 PORT_BUSY_EXIT，不印 traceback；
Windows 上改用獨佔綁定（SO_EXCLUSIVEADDRUSE）：預設的 SO_REUSEADDR 會讓第二支服務綁上同一個埠、靜靜分走請求。
載進來的程式檔在硬碟上改了（git pull、部署）：/health 的 code_stale 變 true，背景每 CODE_WATCH_INTERVAL_S 秒比一次，
改了就以 CODE_CHANGED_EXIT 結束、讓啟動器起新的（見下面〈程式版本〉）。
提供語意搜尋、索引、健康檢查等 API。

啟動: pythonw service.py  (Windows 背景)
      python service.py   (前景, 看 log)
"""

import ctypes
import json
import os
import signal
import socket
import sys
import threading
import time
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

# Add parent dir to path for imports
SERVICE_DIR = Path(__file__).resolve().parent
CODE_ROOT = Path(__file__).resolve().parents[2]   # 程式碼根（本檔所在的樹）
sys.path.insert(0, str(SERVICE_DIR))
# import wg_core for centralized path resolution
sys.path.insert(0, str(CODE_ROOT / "hooks"))   # 程式碼：本檔所在樹的 hooks/

from config import CLAUDE_DIR, load_config, VECTORDB_DIR  # config.py 已把程式碼根放進 sys.path
from lib.project_root import vector_service_port
from indexer import (NoEmbedderError, build_index, create_embedder, ensure_ann_index, get_index_status, index_view,
                     undeclared_repos)
from searcher import _build_layers_clause, search, search_raw, ranked_search, ranked_search_sections, vector_pairs

# ─── 記憶體歸還（Linux glibc）──────────────────────────────────────────────────
# LanceDB 的向量掃描是多執行緒原生碼：每次查詢在 glibc 的多個 malloc arena（預設最多 8×核心數個）各留一塊已 free、
# 但沒還給系統的記憶體，RSS 跟著查詢次數一路漲（實測 20 核機、1.4 萬段：30 次查詢 0.25→1.9 GB）。
# 開機先把 arena 上限壓到 2 個、每個請求做完 malloc_trim(0) 把空的頁還回去（同一台實測 30 次查詢停在 0.18～0.23 GB）。
# 只在 glibc 上做；Windows、macOS、musl 沒有這兩支函式，兩個都是什麼都不做。
M_ARENA_MAX = -8          # glibc malloc.h 的 mallopt 參數號
MALLOC_ARENAS = 2


def _glibc():
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None)
        libc.malloc_trim, libc.mallopt   # noqa: B018  musl 沒有 → AttributeError
        return libc
    except (OSError, AttributeError):
        return None


_LIBC = _glibc()
if _LIBC is not None:
    _LIBC.mallopt(M_ARENA_MAX, MALLOC_ARENAS)   # 要在 LanceDB 起執行緒之前（第一次開表之前）


TRIM_INTERVAL_S = 5       # LanceDB 有些緩衝在回應送出後才由它自己的執行緒放掉：每 5 秒再還一次，接住請求結束後才 free 的


def release_freed_memory() -> None:
    """把已 free 的記憶體還給系統（glibc 的 malloc_trim）；其他平台不做事。"""
    if _LIBC is not None:
        _LIBC.malloc_trim(0)


def _trim_forever(interval_s: float = TRIM_INTERVAL_S) -> None:
    while True:
        time.sleep(interval_s)
        release_freed_memory()


# ─── Globals ─────────────────────────────────────────────────────────────────

_config: Dict[str, Any] = {}
_embedder = None
_start_time = 0.0
_port = 0
_request_count = 0
_index_lock = threading.Lock()
_index_status: Optional[Dict[str, Any]] = None  # None=idle, {"running":True,...} or result
_exit_code = 0   # serve_forever 結束後的結束碼：程式改了是 CODE_CHANGED_EXIT，其餘（SIGTERM、Ctrl+C）0
# 向量庫概況（indexer.index_view）：/health 的 layers（層名→卡數）與 index（有無、種類）；開機與每次寫完索引後更新，
# /health 本身不開 LanceDB
_index_view: Dict[str, Any] = {"layers": {}, "index": {"exists": False, "kind": None, "unindexed_rows": None}}


def refresh_index_view() -> None:
    """重讀一次向量庫概況；讀不到（表壞了、LanceDB 起不來）stderr 一行、留舊值。"""
    global _index_view
    try:
        _index_view = index_view()
    except Exception as e:  # noqa: BLE001  概況只是給人看的，讀不到不影響查詢
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] index overview not refreshed: {type(e).__name__}: {e}",
              file=sys.stderr, flush=True)


# ─── 程式版本：載進來的程式在硬碟上改了就重起 ───────────────────────────────────
# 跑著的行程不會自己換新碼：git pull、部署只換硬碟上的檔，沒人重起的話舊碼會一直跑下去、改了什麼都不生效。
# 開機後記下載進來的每個程式檔的 (mtime_ns, 大小)；/health 的 code_stale 當下比對，背景每 CODE_WATCH_INTERVAL_S 秒比一次，
# 改了（或檔不見了）就以 CODE_CHANGED_EXIT 結束：systemd（Restart=on-failure）幾秒後起新的；
# starter 起的，下一句的自癒（連不上就拆旗標、重踢 starter）或下一場開場起新的，starter 看到 code_stale 也會先請它結束再起。
# 索引正在跑就等它做完再退（不砍到一半）。比 mtime 不比內容：檔被重寫就重起一次，誤判的代價只是重載一次 embedder。

CODE_WATCH_INTERVAL_S = 60
CODE_CHANGED_EXIT = 3   # 非 0：systemd 的 Restart=on-failure 只在非 0 時重起
_program_stamps: Dict[str, Optional[Tuple[int, int]]] = {}   # 程式檔（normcase 後的絕對路徑）→ 載進來時的 (mtime_ns, 大小)
_modules_seen = 0   # 上次掃 sys.modules 時的模組數：數目沒變就不重掃


def _program_files() -> Set[str]:
    """這支服務載進記憶體的程式檔：程式碼根底下的模組檔，加上本檔。直譯器與 venv 的套件不算：
    venv 可能就在資料根（＝程式碼根）底下，但它不隨 repo 更新。"""
    root = os.path.normcase(str(CODE_ROOT)) + os.sep
    installed = tuple({os.path.normcase(os.path.abspath(p)) + os.sep for p in (sys.prefix, sys.base_prefix)})
    files = {os.path.normcase(str(Path(__file__).resolve()))}
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not isinstance(path, str):
            continue
        path = os.path.normcase(os.path.abspath(path))
        if path.startswith(root) and not path.startswith(installed):
            files.add(path)
    return files


def _stamp(path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None   # 檔不見了（改名、刪掉）：跟載進來時不同，也算改了
    return st.st_mtime_ns, st.st_size


def note_program_files() -> None:
    """把還沒記的程式檔記下它現在的樣子：開機一次；之後模組數變了才重掃（例：/rerank 才 import 的 reranker）。"""
    global _modules_seen
    if len(sys.modules) == _modules_seen:
        return
    _modules_seen = len(sys.modules)
    for path in _program_files():
        _program_stamps.setdefault(path, _stamp(path))


def changed_program_file() -> Optional[str]:
    """載進來之後在硬碟上改過（或不見了）的第一個程式檔；都沒改回 None。"""
    for path, stamp in list(_program_stamps.items()):
        if _stamp(path) != stamp:
            return path
    return None


INDEX_STUCK_S = 3 * 3600   # 索引標記 running 超過這麼久就視為過期（索引執行緒炸掉沒收尾），不再擋重起


def _indexing() -> bool:
    status = _index_status or {}
    if status.get("running") and time.time() - float(status.get("started_at") or 0) > INDEX_STUCK_S:
        return False
    return _index_lock.locked() or bool(status.get("running"))


def _watch_program(on_change: Callable[[str], None], interval_s: float = CODE_WATCH_INTERVAL_S) -> None:
    """每 interval_s 秒比一次程式檔；改了、而且索引沒在跑，就叫 on_change(那個檔) 後結束這條執行緒。"""
    while True:
        time.sleep(interval_s)
        note_program_files()
        changed = changed_program_file()
        if changed and not _indexing():
            on_change(changed)
            return


def _ensure_ollama_running(config: Dict[str, Any]) -> None:
    """本機的 Ollama daemon 沒在跑（開機後沒人叫起來）就試著叫起來，最多等 15 秒；叫不起來照舊走降級（開場紅字）。
    只處理預設的本機位址；設了遠端或多後端（ollama_backends）就不碰。"""
    import urllib.request
    if os.environ.get("WG_NO_OLLAMA_AUTOSTART"):
        return
    base = str(config.get("ollama_base_url") or "").rstrip("/")
    if config.get("ollama_backends") or not base.startswith(("http://127.0.0.1", "http://localhost")):
        return

    def alive() -> bool:
        try:
            urllib.request.urlopen(base + "/api/tags", timeout=1.5).close()
            return True
        except Exception:
            return False

    if alive():
        return
    from lib.wg_platform import start_ollama_daemon
    result = start_ollama_daemon()
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] Ollama not running at {base}: start attempt -> {result}",
          file=sys.stderr, flush=True)
    if result != "started":
        return
    for _ in range(15):
        time.sleep(1.0)
        if alive():
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] Ollama is up", file=sys.stderr, flush=True)
            return


def _init_service():
    """Initialize service: load config and embedder."""
    global _config, _embedder, _start_time
    _config = load_config()
    _start_time = time.time()
    _ensure_ollama_running(_config)

    try:
        _t = time.time()
        _embedder = create_embedder(_config)
        print(
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] Embedder loaded: "
            f"{_embedder.__class__.__name__} ({time.time() - _t:.1f}s)",
            file=sys.stderr, flush=True,
        )
    except Exception as e:
        print(
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] WARNING: "
            f"No embedder available: {e}",
            file=sys.stderr, flush=True,
        )
        _embedder = None


def _current_embedder():
    """這次搜尋用的 embedder。開機時沒有嵌入後端（Ollama 還沒裝、還沒起）就現在再建一次，建得起來就存回 _embedder：
    /health、/status 跟著報真實狀態，後面的請求也不必每次重建。建不起來照舊丟 NoEmbedderError（呼叫端回 503）。"""
    global _embedder
    if _embedder is None:
        _embedder = create_embedder(_config)
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] Embedder loaded after startup: {_embedder.__class__.__name__}",
              file=sys.stderr, flush=True)
    return _embedder


# ─── Request Handler ─────────────────────────────────────────────────────────

CLIENT_GONE = (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)   # 呼叫端先斷線（多半是它自己逾時）
EMBED_TIMEOUT_MAX_S = 15.0   # POST /search 的 embed_timeout_s 上限（記憶伺服器萃取查重的期限 14 秒）


SEARCH_ERROR_TEXT_MAX = 120
SEARCH_ERROR_REPEAT_S = 3600
_search_error_lock = threading.Lock()
_last_search_error = {"text": None, "at": 0.0, "suppressed": 0}


def _search_error_text(e: BaseException, query: str) -> str:
    """查詢失敗要記的那段字。儲存層錯誤（OSError、LanceDB 的錯，訊息是檔案路徑與 IO 原因）記型別＋訊息前 SEARCH_ERROR_TEXT_MAX 字，
    查詢句換成 <query>；其他例外的訊息可能帶查詢句或卡內文，只記型別。"""
    msg = str(e)
    if not (isinstance(e, OSError) or "lance" in msg.lower()):
        return type(e).__name__
    if query.strip():
        msg = msg.replace(query, "<query>")
    return f"{type(e).__name__}: {msg[:SEARCH_ERROR_TEXT_MAX]}"


def _log_search_failure(e: BaseException, query: str) -> None:
    """POST /search 失敗記 stderr 一行；跟上一行同一段字、又在 SEARCH_ERROR_REPEAT_S 秒內就不重印（呼叫端每幾十秒打一次，
    同一個錯不洗版），只累計次數，下次印的那行帶上這段期間略過幾次。"""
    text = _search_error_text(e, query)
    now = time.time()
    with _search_error_lock:
        last = _last_search_error
        if text == last["text"] and now - last["at"] < SEARCH_ERROR_REPEAT_S:
            last["suppressed"] += 1
            return
        extra = f" ({last['suppressed']} more failures not logged since the previous line)" if last["suppressed"] else ""
        last.update(text=text, at=now, suppressed=0)
    print(f"{_iso_now()} [service] POST /search failed: {text}{extra}", file=sys.stderr, flush=True)


def _iso_now() -> str:
    """log 行開頭的 ISO 本地時間（含時區偏移，秒）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S") + time.strftime("%z")[:3] + ":" + time.strftime("%z")[3:]


class VectorServiceHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Memory Vector Service."""

    def log_message(self, format, *args):
        """Sanitized: strip query string from request line (議題 #6, 2026-04-28).

        log_request 路徑會以 format='"%s" %s %s', args=(request_line, code, size)
        呼叫；request_line 形如 'GET /search?q=<sensitive> HTTP/1.1'。此處將
        path 的 query string 截掉，其他 log 路徑（log_error / 直呼 log_message）
        不變。Parse 失敗 fail-open 保留原行為。
        """
        sanitized_args = args
        if format == '"%s" %s %s' and args:
            try:
                request_line = args[0]
                if isinstance(request_line, str):
                    parts = request_line.split(' ', 2)
                    if len(parts) >= 2:
                        method = parts[0]
                        path_clean = parts[1].split('?', 1)[0]
                        http_ver = parts[2] if len(parts) > 2 else 'HTTP/1.1'
                        sanitized_args = (f'{method} {path_clean} {http_ver}',) + tuple(args[1:])
            except Exception:
                sanitized_args = args  # fail-open
        try:
            msg = format % sanitized_args
        except Exception:
            msg = format  # fail-open: even formatting failure must not crash
        print(f"{_iso_now()} [service] {self.client_address[0]} - {msg}", file=sys.stderr)

    def handle_one_request(self):
        """呼叫端先斷線（回應寫到一半）：沒有人收得到回覆，不印 traceback、不再試回 500，只記一行（不帶查詢字串）。"""
        try:
            super().handle_one_request()
        except CLIENT_GONE as e:
            path = urlparse(getattr(self, "path", "") or "").path
            print(f"{_iso_now()} [service] client gone before the reply was sent ({type(e).__name__}): {path}", file=sys.stderr)
        finally:
            release_freed_memory()

    def _send_json(self, data: Any, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, message: str):
        self._send_json({"error": message}, status)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length > 0 else b""

    def _parse_json_body(self) -> Optional[Dict]:
        try:
            body = self._read_body()
            return json.loads(body) if body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    # ── Route dispatcher ──

    def do_GET(self):
        global _request_count
        _request_count += 1

        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        params = parse_qs(parsed.query)

        routes = {
            "/search": self._handle_search,
            "/search/ranked": self._handle_search_ranked,
            "/search/ranked-sections": self._handle_search_ranked_sections,
            "/pairs": self._handle_pairs,
            "/health": self._handle_health,
            "/status": self._handle_status,
        }

        handler = routes.get(path)
        if handler:
            try:
                handler(params)
            except CLIENT_GONE:            # 呼叫端已斷線：交給 handle_one_request 記一行，不當程式錯誤
                raise
            except NoEmbedderError as e:   # 沒有嵌入後端＝服務沒就緒、不是程式壞了：回 503 不印 traceback，呼叫端照沒就緒安靜退回
                self._send_error(503, str(e))
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                self._send_error(500, str(e))
        else:
            self._send_error(404, f"Not found: {path}")

    def do_POST(self):
        global _request_count
        _request_count += 1

        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        routes = {
            "/search": self._handle_search_post,
            "/index": self._handle_index,
            "/index/incremental": self._handle_index_incremental,
            "/reload": self._handle_reload,
            "/shutdown": self._handle_shutdown,
            # enhanced search / rerank / extract endpoints
            "/search/enhanced": self._handle_search_enhanced,
            "/rerank": self._handle_rerank,
            "/extract": self._handle_extract,
        }

        handler = routes.get(path)
        if handler:
            try:
                handler()
            except CLIENT_GONE:
                raise
            except Exception as e:
                traceback.print_exc(file=sys.stderr)
                self._send_error(500, str(e))
        else:
            self._send_error(404, f"Not found: {path}")

    def do_OPTIONS(self):
        """CORS preflight."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # ── GET handlers ──

    def _handle_search(self, params: Dict):
        q = params.get("q", [""])[0]
        if not q:
            self._send_error(400, "Missing query parameter 'q'")
            return

        top_k = int(params.get("top_k", [str(_config.get("search_top_k", 5))])[0])
        min_score = float(params.get("min_score", [str(_config.get("search_min_score", 0.65))])[0])
        layer = params.get("layer", ["all"])[0]
        user = params.get("user", [""])[0] or None
        roles_raw = params.get("roles", [""])[0]
        roles = [r.strip() for r in roles_raw.split(",") if r.strip()] or None
        # layers=global,shared:c--proj,...：只搜這幾層（write-gate 去重用）
        layers_raw = params.get("layers", [""])[0]
        layers = [l.strip() for l in layers_raw.split(",") if l.strip()] or None

        results = search(
            query=q,
            config=_config,
            top_k=top_k,
            min_score=min_score,
            layer_filter=layer if layer != "all" else None,
            embedder=_current_embedder(),
            user=user,
            roles=roles,
            layers=layers,
        )
        self._send_json(results)

    def _handle_search_ranked(self, params: Dict):
        """GET /search/ranked?q=...&intent=general&top_k=5&min_score=0.50&user=&roles="""
        q = params.get("q", [""])[0]
        if not q:
            self._send_error(400, "Missing query parameter 'q'")
            return

        intent = params.get("intent", ["general"])[0]
        top_k = int(params.get("top_k", [str(_config.get("search_top_k", 5))])[0])
        min_score = float(params.get("min_score", ["0.50"])[0])
        layer = params.get("layer", ["all"])[0]
        user = params.get("user", [""])[0] or None
        roles_raw = params.get("roles", [""])[0]
        roles = [r.strip() for r in roles_raw.split(",") if r.strip()] or None
        layers_raw = params.get("layers", [""])[0]
        layers = [l.strip() for l in layers_raw.split(",") if l.strip()] or None

        results = ranked_search(
            query=q,
            config=_config,
            intent=intent,
            top_k=top_k,
            min_score=min_score,
            layer_filter=layer if layer != "all" else None,
            embedder=_current_embedder(),
            user=user,
            roles=roles,
            layers=layers,
        )
        self._send_json(results)

    def _handle_search_ranked_sections(self, params: Dict):
        """GET /search/ranked-sections?q=...&intent=general&top_k=5&max_sections=3&user=&roles="""
        q = params.get("q", [""])[0]
        if not q:
            self._send_error(400, "Missing query parameter 'q'")
            return

        intent = params.get("intent", ["general"])[0]
        top_k = int(params.get("top_k", [str(_config.get("search_top_k", 5))])[0])
        max_sections = int(params.get("max_sections", ["3"])[0])
        min_score = float(params.get("min_score", ["0.50"])[0])
        layer = params.get("layer", ["all"])[0]
        user = params.get("user", [""])[0] or None
        roles_raw = params.get("roles", [""])[0]
        roles = [r.strip() for r in roles_raw.split(",") if r.strip()] or None
        layers_raw = params.get("layers", [""])[0]
        layers = [l.strip() for l in layers_raw.split(",") if l.strip()] or None

        results = ranked_search_sections(
            query=q,
            config=_config,
            intent=intent,
            top_k=top_k,
            max_sections=max_sections,
            min_score=min_score,
            layer_filter=layer if layer != "all" else None,
            embedder=_current_embedder(),
            user=user,
            roles=roles,
            layers=layers,
        )
        self._send_json(results)

    def _handle_pairs(self, params: Dict):
        """GET /pairs?top_k=2&min_score=0.75&max_score=0.95：用表裡已存的向量兩兩比對（不算查詢向量、不打 Ollama），
        給衝突偵測找候選對。回 {pairs: [{a, b, score}], rows, elapsed_ms}；a、b 各 {atom_name, layer, text, confidence}。"""
        try:
            top_k = int(params.get("top_k", ["2"])[0])
            min_score = float(params.get("min_score", ["0.75"])[0])
            max_score = float(params.get("max_score", ["0.95"])[0])
        except ValueError as e:
            self._send_error(400, f"bad parameter: {e}")
            return
        self._send_json(vector_pairs(top_k=top_k, min_score=min_score, max_score=max_score))

    def _handle_health(self, params: Dict):
        """只回記憶體裡的狀態（不開 LanceDB）：開場用它判沒有嵌入後端、是不是別的資料根的服務，不必等 /status。
        code_stale：載進來的程式檔在硬碟上改過了（這支跑的是舊碼）；starter 看到 true（或舊服務沒這欄）就請它結束、起新的。
        layers／index：開機與上次寫完索引時讀的向量庫概況（層名→卡數；向量索引有無、種類、還沒進索引的列數）；
        undeclared_repos：設定裡沒有範圍宣告檔的 repo 複本（專案的層名用遠端網址雜湊前 8 碼、沒遠端用 repo 名小寫當專案代碼）。"""
        self._send_json({
            "status": "ok",
            "embedder": _embedder.__class__.__name__ if _embedder else "none",
            "data_root": str(CLAUDE_DIR),
            "uptime_seconds": round(time.time() - _start_time, 1),
            "code_stale": changed_program_file() is not None,
            "indexing": bool((_index_status or {}).get("running")),
            "layers": _index_view["layers"],
            "index": _index_view["index"],
            "undeclared_repos": undeclared_repos(_config.get("additional_atom_dirs")),
        })

    def _handle_status(self, params: Dict):
        index_status = get_index_status(_config)
        result = {
            "service": {
                "uptime_seconds": round(time.time() - _start_time, 1),
                "requests_served": _request_count,
                "embedder": _embedder.__class__.__name__ if _embedder else "none",
                "port": _port,
                "data_root": str(CLAUDE_DIR),
            },
            "index": index_status,
            "config": {
                "embedding_backend": _config.get("embedding_backend"),
                "embedding_model": _config.get("embedding_model"),
                "search_top_k": _config.get("search_top_k"),
                "search_min_score": _config.get("search_min_score"),
            },
        }
        if _index_status:
            result["index_job"] = _index_status
        self._send_json(result)

    # ── POST handlers ──

    def _handle_search_post(self):
        """POST /search {query, layers, top_k?, min_score?, embed_timeout_s?}：記憶伺服器 /vector/search、/vector/similar 打這條
        （查詢句走 body，不進網址與日誌）。只在 layers 內搜：layers 是空清單、或沒有一個合法層名 → 回 []，不退成全庫搜。
        embed_timeout_s：這次算查詢句向量的逾時（記憶伺服器照它自己的期限給，查重的長段落要比每句搜尋久；上限 EMBED_TIMEOUT_MAX_S），
        沒給用設定的 query_embed_timeout_s。回應同 GET /search（含內文；只聽 127.0.0.1，記憶伺服器只轉卡名、層、分數出去）。
        出錯記法見 _log_search_failure：沒嵌入後端 503、其他 500。"""
        body = self._parse_json_body()
        if not isinstance(body, dict) or not isinstance(body.get("query"), str) or not isinstance(body.get("layers"), list):
            self._send_error(400, "body needs query (string) and layers (list)")
            return
        layers = [layer for layer in body["layers"] if isinstance(layer, str)]
        try:
            top_k = int(body.get("top_k", 8))
            min_score = float(body.get("min_score", 0.0))
            embed_timeout = float(body.get("embed_timeout_s", _config.get("query_embed_timeout_s", 3.0)))
        except (TypeError, ValueError):
            self._send_error(400, "top_k / min_score / embed_timeout_s must be numbers")
            return
        if not body["query"].strip() or _build_layers_clause(layers) is None:
            self._send_json([])
            return
        config = {**_config, "query_embed_timeout_s": min(max(embed_timeout, 0.1), EMBED_TIMEOUT_MAX_S)}
        try:
            results = search(query=body["query"], config=config, top_k=top_k, min_score=min_score,
                             embedder=_current_embedder(), layers=layers, strict=True)
        except NoEmbedderError:
            self._send_error(503, "no embedding backend")
            return
        except Exception as e:  # noqa: BLE001
            _log_search_failure(e, body["query"])
            self._send_error(500, type(e).__name__)
            return
        self._send_json(results)

    def _handle_index(self):
        self._start_index_background(incremental=False)

    def _handle_index_incremental(self):
        self._start_index_background(incremental=True)

    def _start_index_background(self, incremental: bool):
        global _index_status
        if _index_lock.locked():
            self._send_json({"status": "already_running", "current": _index_status})
            return
        _index_status = {"running": True, "incremental": incremental, "started_at": time.time()}

        def _run():
            global _index_status
            with _index_lock:
                try:
                    stats = build_index(_config, incremental=incremental, verbose=True)
                    ann = ensure_ann_index(_config.get("ann_index"))   # 設定沒寫 ann_index＝None、不建；失敗只記一行
                    if ann is not None:
                        stats["ann_index"] = ann
                    outcome = {"result": stats}
                except Exception as e:
                    outcome = {"error": str(e)}
                try:
                    release_freed_memory()   # 索引期的嵌入向量與寫表緩衝不留在常駐
                finally:
                    refresh_index_view()     # 先重讀概況，再標「做完」：看到做完的人讀到的 /health 一定是新的
                _index_status = {"running": False, **outcome, "finished_at": time.time()}

        threading.Thread(target=_run, daemon=True).start()
        self._send_json({"status": "started", "incremental": incremental})

    def _handle_reload(self):
        global _config, _embedder
        _config = load_config()
        # Clear ollama_client singleton so new config (e.g. a remote backend) takes effect
        try:
            TOOLS_DIR = SERVICE_DIR.parent
            if str(TOOLS_DIR) not in sys.path:
                sys.path.insert(0, str(TOOLS_DIR))
            import ollama_client
            ollama_client._client_instance = None
        except Exception:
            pass
        try:
            _embedder = create_embedder(_config)
        except Exception as e:
            self._send_error(500, f"Failed to reload embedder: {e}")
            return
        self._send_json({"status": "reloaded", "embedder": _embedder.__class__.__name__})

    def _handle_shutdown(self):
        self._send_json({"status": "shutting_down"})
        threading.Timer(0.5, lambda: os._exit(0)).start()

    # ── enhanced search / rerank / extract handlers ──

    def _handle_search_enhanced(self):
        body = self._parse_json_body()
        if not body or "q" not in body:
            self._send_error(400, "Missing 'q' in body")
            return
        try:
            from reranker import enhanced_search
            results = enhanced_search(body["q"], _config, _embedder, top_k=body.get("top_k", 5))
            self._send_json(results)
        except ImportError:
            self._send_error(501, "reranker module not available")
        except Exception as e:
            self._send_error(500, str(e))

    def _handle_rerank(self):
        body = self._parse_json_body()
        if not body or "q" not in body:
            self._send_error(400, "Missing 'q' in body")
            return
        try:
            from reranker import rerank
            results = rerank(body["q"], _config, _embedder, candidates=body.get("candidates"))
            self._send_json(results)
        except ImportError:
            self._send_error(501, "reranker module not available")
        except Exception as e:
            self._send_error(500, str(e))

    def _handle_extract(self):
        body = self._parse_json_body()
        if not body or "text" not in body:
            self._send_error(400, "Missing 'text' in body")
            return
        try:
            from reranker import extract_knowledge
            results = extract_knowledge(body["text"], _config, _embedder)
            self._send_json(results)
        except ImportError:
            self._send_error(501, "reranker module not available")
        except Exception as e:
            self._send_error(500, str(e))


# ─── Server Startup ──────────────────────────────────────────────────────────


PID_WATCH_INTERVAL_S = 30


def _watch_pid_file(pid_file: Path, interval_s: float = PID_WATCH_INTERVAL_S, exit_fn=os._exit) -> None:
    """pid 檔不見了就結束：每個資料根一支服務，資料根被清掉（測試的暫存根、搬走的安裝）後不留孤兒行程。"""
    while pid_file.exists():
        time.sleep(interval_s)
    exit_fn(0)


PORT_BUSY_EXIT = 2   # 埠被佔：結束碼（starter／安裝器看 log 那行白話原因）
PORT_BUSY_TEXT = ("[service] port {port} is taken by another program (or reserved by the system), so the vector service "
                  "cannot start: {why}. Close that program, or set a free port in workflow/config.local.json "
                  "(vector_search.service_port).")


def bind_server(port: int) -> ThreadingHTTPServer:
    """綁 127.0.0.1:<port> 並開始聽；綁不到（被佔、被系統保留）印一行白話原因、以 PORT_BUSY_EXIT 結束。
    Windows 用獨佔綁定：SO_REUSEADDR 在 Windows 准兩支服務綁同一個埠，後起的那支不會報錯。"""
    server = ThreadingHTTPServer(("127.0.0.1", port), VectorServiceHandler, bind_and_activate=False)
    if os.name == "nt":
        server.allow_reuse_address = False
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        server.server_bind()
        server.server_activate()
    except OSError as e:
        server.server_close()
        print(PORT_BUSY_TEXT.format(port=port, why=e), file=sys.stderr, flush=True)
        sys.exit(PORT_BUSY_EXIT)
    return server


def run_server(port: int):
    """Start the HTTP daemon.

    ThreadingHTTPServer：每請求獨立執行緒，長請求（/rerank、/search/enhanced 等
    走 LLM 的路徑）不會 block /health，starter 才不會把忙碌中的健康服務誤判 hang 死。
    執行緒安全依據：LanceDB 每請求各自 connect/open_table（讀走版本快照）；
    索引寫入已由 _index_lock 序列化在單一背景執行緒；OllamaClient 每呼叫獨立
    HTTP request；_request_count 為 best-effort 計數（競態僅影響統計值）。
    """
    global _port
    _port = port
    note_program_files()   # 先記一次：_init_service 可能等 Ollama 很久，期間被拉進新碼的話，要拿載入前的樣子比
    _init_service()
    note_program_files()   # 補記 init 期間才 import 的模組（setdefault：已記的保留最早那次）

    server = bind_server(port)
    server.daemon_threads = True
    print(f"[service] Memory Vector Service listening on http://127.0.0.1:{port}", file=sys.stderr)

    # Write PID file for management
    pid_file = VECTORDB_DIR / "service.pid"
    VECTORDB_DIR.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), newline="\n")
    threading.Thread(target=_watch_pid_file, args=(pid_file,), daemon=True).start()
    threading.Thread(target=refresh_index_view, daemon=True).start()   # /health 的層名表與索引狀態（不擋開始收請求）
    if _LIBC is not None:
        threading.Thread(target=_trim_forever, daemon=True).start()

    def cleanup(signum=None, frame=None):
        print(f"\n[service] Shutting down...", file=sys.stderr)
        try:
            pid_file.unlink(missing_ok=True)
        except Exception:
            pass
        # server.shutdown() 會阻塞等 serve_forever 迴圈退出；signal handler 跑在
        # 主執行緒（= serve_forever 所在執行緒），同執行緒同步呼叫會互等死鎖
        # （POSIX 面；Windows SIGTERM 面亦同理）→ 改由獨立 thread 觸發。
        threading.Thread(target=server.shutdown, daemon=True).start()

    def restart_for_new_code(changed: str) -> None:
        """程式改了：停止收請求、結束碼 CODE_CHANGED_EXIT。pid 檔留到最後才刪：先刪的話 _watch_pid_file 可能搶先以 0 結束，
        systemd 看到 0 就不重起。"""
        global _exit_code
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [service] program changed on disk since start ({changed}): "
              f"exiting with code {CODE_CHANGED_EXIT} so the launcher starts the new code", file=sys.stderr, flush=True)
        _exit_code = CODE_CHANGED_EXIT
        server.shutdown()   # 在監看執行緒裡呼叫（不是 serve_forever 那條），等迴圈停下就回來

    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)
    threading.Thread(target=_watch_program, args=(restart_for_new_code, CODE_WATCH_INTERVAL_S), daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        cleanup()
    if _exit_code:
        server.server_close()
        pid_file.unlink(missing_ok=True)
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
        os._exit(_exit_code)   # 不走直譯器收尾：收尾期間 _watch_pid_file 醒來看到 pid 檔不見，會搶先以 0 結束


if __name__ == "__main__":
    # stdout／stderr 接到 vector-service.log：Windows 子行程預設用系統編碼（cp950），
    # 卡名有它編不出的字時 indexer 的 print 會丟例外、整輪索引中止。
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    import argparse
    _ap = argparse.ArgumentParser(description="Vector search service (HTTP, localhost).")
    _ap.add_argument("port", nargs="?", default="0",
                     help="listen port (default: vector_search.service_port in config, else the built-in default derived from the data root)")
    _a = _ap.parse_args()                  # --help 只印說明就結束，不會起伺服器
    try:
        port = int(_a.port)
    except ValueError:
        port = 0
    run_server(port or vector_service_port())
