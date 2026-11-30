"""
ollama_client.py — Multi-Backend Ollama Client

統一所有 Ollama 呼叫，支援多 backend 優先順序 + 自動切換。
三階段退避：正常 → 短DIE (60s) → 長DIE (等到下一個 6h 時間段)。
後端設 breaker=short 只有短DIE 那級、不升長DIE（記憶伺服器用；memory_server_backend() 產這種後端設定）。

純 stdlib，不引入新依賴。

怎麼跑（完整參數見 --help）：
    python tools/ollama_client.py                 # 自測：選哪個 backend、生成與嵌入各打一次
    python tools/ollama_client.py --trace on      # 開呼叫追蹤：每次請求打到哪個 backend 寫進 Logs/ollama-backend.log
    python tools/ollama_client.py --trace off     # 關（預設關）
    python tools/ollama_client.py --trace status  # 看開關與 log 最後幾行
"""

import json
import logging
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CODE_DIR = Path(__file__).resolve().parents[1]   # 程式碼根：lib.* 從本樹載
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))
from lib.project_root import claude_data_dir  # noqa: E402
from lib.edition import layered_config  # noqa: E402  讀：插件版出廠設定墊底；停用後端照寫資料根
from lib.i18n import t  # noqa: E402
from lib.edition import PLUGIN, edition, plugin_option  # noqa: E402

logger = logging.getLogger("ollama_client")

CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），hook 讀的 config 和這裡寫的是同一份
CONFIG_PATH = CLAUDE_DIR / "workflow" / "config.json"
TOKEN_PATH = CLAUDE_DIR / "workflow" / ".ollama_token.json"

# 插件版的遠端 LLM 帳密：插件 userConfig 的兩個欄（password 設 sensitive，存在系統鑰匙圈、hook 從環境變數拿）
REMOTE_USER_OPTION = "remote_llm_user"
REMOTE_PASSWORD_OPTION = "remote_llm_password"


def _tls_context(url: str) -> Optional[ssl.SSLContext]:
    """https 連線的 TLS 設定（http 回 None）。插件版一律驗憑證；安裝版照舊不驗（自架內部服務可能用自簽憑證）。"""
    if not url.startswith("https"):
        return None
    ctx = ssl.create_default_context()
    if edition() != PLUGIN:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


# Health check cache TTL
HEALTH_TTL = 60  # seconds

# Short DIE: fallback 後 60s 重試
SHORT_DIE_COOLDOWN = 60  # seconds
SHORT_BREAKER_COOLDOWN = 15  # seconds：breaker=short 的停打窗（連續 2 次失敗才開）
SHORT_BREAKER_THRESHOLD = 2  # breaker=short 連續失敗幾次才熔斷

# Long DIE: 10 分鐘內 2 次短DIE → 等到下一個時間段
LONG_DIE_WINDOW = 600  # 10 minutes

# 時間段邊界（每天 4 個）
TIME_BOUNDARIES = [0, 6, 12, 18]

# 後端的熔斷級數（OllamaBackend.breaker）
BREAKER_FULL = "full"    # 兩級：短 DIE 60 秒，10 分鐘內兩次升長 DIE 停到下個 6 小時整點（今天的行為，預設）
BREAKER_SHORT = "short"  # 只有短那級（連續 2 次失敗停 15 秒）、不升長 DIE：記憶伺服器用，伺服器重啟常見，六小時太久
BREAKERS = (BREAKER_FULL, BREAKER_SHORT)

# 記憶伺服器那台釘住常駐的 Ollama 在 ollama_backends 裡的名字（effective_backends 依組織層設定合入）
MEMORY_SERVER_BACKEND = "memory-server"
# 本機數字檔：嵌入延遲樣本、呼叫次數、退 BM25 次數、熔斷次數，給 lib/server_proxy 組 health/report。
# 寫者兩個：hooks/wg_atoms_vector.py 記 samples（每筆 {at, ms}）／calls／fallbacks，本檔記 breaker_trips（MIRROR：兩邊都只改自己的欄、保留別的欄）
EMBED_STATS_PATH = CLAUDE_DIR / "workflow" / "memory-server" / "embed-stats.json"

# 呼叫追蹤：旗標檔存在才寫 log。每次請求都看一次檔案，常駐程序（向量服務）不用重啟就生效
TRACE_FLAG = CLAUDE_DIR / "workflow" / ".ollama_trace"
TRACE_LOG = CLAUDE_DIR / "Logs" / "ollama-backend.log"


def _trace(backend_name: str, endpoint: str, model: str, result: str, t0: float = None):
    """result: ok / fail / skip:<原因>。旗標關時零輸出；寫檔失敗不影響請求。"""
    if not TRACE_FLAG.exists():
        return
    ms = f" {int((time.time() - t0) * 1000)}ms" if t0 else ""
    caller = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "?"
    line = (f"{datetime.now().isoformat(timespec='seconds')} {result} backend={backend_name} "
            f"model={model} endpoint={endpoint}{ms} caller={caller}\n")
    try:
        TRACE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(TRACE_LOG, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
    except OSError as e:
        logger.warning(t("cli.ollama_client.trace_write_failed", error=e))


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class OllamaBackend:
    name: str
    base_url: str  # e.g. "https://<your-server>/ollama" or "http://127.0.0.1:11434"
    auth: Optional[Dict[str, str]] = None  # {"type", "login_url", "user", ...}
    llm_model: Optional[str] = None
    embedding_model: Optional[str] = None
    priority: int = 99
    enabled: bool = True  # 靜態旗標：false 時完全跳過此 backend
    think: bool = False  # 此 backend 的 LLM 是否支援/啟用 thinking mode
    llm_num_predict: int = 2048  # 此 backend 的 LLM num_predict 預設值
    breaker: str = BREAKER_FULL  # 熔斷級數：full 兩級（預設）／short 只有短那級（連 2 次失敗停 15 秒）
    keep_alive: Optional[int] = None  # 每次請求帶給 Ollama 的 keep_alive（-1＝載了不卸）；None＝不帶，照那台 daemon 的預設


@dataclass
class BackendState:
    status: str = "normal"  # "normal" | "short_die" | "long_die"
    consecutive_failures: int = 0
    last_failure_at: float = 0.0
    short_die_count: int = 0
    first_short_die_at: float = 0.0
    long_die_until: Optional[float] = None


# ---------------------------------------------------------------------------
# OllamaClient
# ---------------------------------------------------------------------------

class OllamaClient:

    def __init__(self, backends: List[OllamaBackend]):
        self._backends = sorted(backends, key=lambda b: b.priority)
        self._health_cache: Dict[str, Tuple[bool, float]] = {}
        self._token_cache: Dict[str, str] = {}
        self._state: Dict[str, BackendState] = {}
        # 載入已快取的 token
        self._load_cached_tokens()

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    def generate(self, prompt: str, model: str = None,
                 timeout: int = 120, format: str = None,
                 think=False, **options) -> str:
        """LLM text generation. Internally uses /api/chat.

        think=False: no reasoning tokens.
        think=True: 啟用 reasoning.
        think="auto": 依 backend config 自動決定（remote=True, local=False）.
        """
        backend = self._pick_backend("llm")
        if not backend:
            return ""
        # think="auto" → 依 backend 設定決定
        effective_think = backend.think if think == "auto" else think
        payload: Dict[str, Any] = {
            "model": model or backend.llm_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": effective_think,
        }
        if format:
            payload["format"] = format
        # think="auto" 時，也套用 backend 的 num_predict（除非呼叫端已指定）
        if think == "auto" and "num_predict" not in options:
            options["num_predict"] = backend.llm_num_predict
        if options:
            payload["options"] = options
        result = self._request_with_failover(
            "llm", "/api/chat", payload, timeout,
            explicit_model=model,
            auto_think=think == "auto",
        )
        if result is None:
            return ""
        if not isinstance(result, dict):
            return str(result) if result else ""
        msg = result.get("message", {})
        if isinstance(msg, str):
            return msg
        if isinstance(msg, dict):
            return msg.get("content", "")
        return ""

    def chat(self, messages: List[Dict[str, str]], system: str = "",
             model: str = None, timeout: int = 30) -> str:
        """POST /api/chat — 替換 reranker + conflict-detector"""
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.extend(messages)
        backend = self._pick_backend("llm")
        if not backend:
            return ""
        payload = {
            "model": model or backend.llm_model,
            "messages": msgs,
            "stream": False,
            "think": False,
        }
        result = self._request_with_failover(
            "llm", "/api/chat", payload, timeout,
            explicit_model=model,
        )
        if result is None:
            return ""
        if not isinstance(result, dict):
            return str(result) if result else ""
        msg = result.get("message", {})
        if isinstance(msg, str):
            return msg
        if isinstance(msg, dict):
            return msg.get("content", "")
        return ""

    def embed(self, texts: List[str], model: str = None,
              timeout: int = 120) -> List[List[float]]:
        """POST embedding request.

        Uses /api/embed (Ollama native) for direct backends,
        /api/v1/embeddings (OpenAI-compatible) for Open WebUI proxied backends.
        Open WebUI's OpenAI endpoint is at root (not under /ollama/ proxy path).
        """
        backend = self._pick_backend("embedding")
        if not backend:
            return []
        emb_model = model or backend.embedding_model
        if backend.auth:
            # Open WebUI: try OpenAI-compatible endpoint first
            # Strip /ollama proxy prefix to get OWU root URL
            result = self._owu_embed(backend, emb_model, texts, timeout)
            if result is not None:
                return result
            # Fallback: try Ollama native through proxy
        payload = {"model": emb_model, "input": texts}
        result = self._request_with_failover(
            "embedding", "/api/embed", payload, timeout,
            explicit_model=model,
        )
        if result is None:
            return []
        return result.get("embeddings", [])

    def _owu_embed(self, backend: OllamaBackend, model: str,
                   texts: List[str], timeout: int) -> Optional[List[List[float]]]:
        """Embed via Open WebUI's OpenAI-compatible /api/v1/embeddings."""
        base = backend.base_url.rstrip("/")
        # Strip Ollama proxy path to get OWU root
        for suffix in ("/ollama", "/ollama/"):
            if base.endswith(suffix.rstrip("/")):
                base = base[:-len(suffix.rstrip("/"))]
                break
        url = base + "/api/v1/embeddings"
        payload = json.dumps({"model": model, "input": texts}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        token = self._ensure_auth(backend)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        t0 = time.time()
        try:
            ctx = _tls_context(url)
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                data = json.loads(resp.read())
                _trace(backend.name, "/api/v1/embeddings", model, "ok", t0)
                return [item["embedding"] for item in data.get("data", [])
                        if "embedding" in item]
        except Exception as e:
            _trace(backend.name, "/api/v1/embeddings", model, "fail", t0)
            logger.warning("[%s] OWU embed failed: %s", backend.name, e)
            return None

    def is_available(self, need: str = "llm") -> bool:
        """Check if any backend with the needed capability is reachable."""
        return self._pick_backend(need) is not None

    # -----------------------------------------------------------------------
    # Request with failover
    # -----------------------------------------------------------------------

    def _request_with_failover(self, need: str, endpoint: str,
                               payload: dict, timeout: int,
                               explicit_model: str = None,
                               auto_think: bool = False) -> Optional[dict]:
        """Try backends in priority order, with failover on failure.

        When explicit_model is None, model field is updated per-backend
        to match each backend's configured model (fixes failover using
        wrong model name on fallback backend).

        auto_think=True: failover 時也依 backend config 調整 think + num_predict.
        """
        tried = set()
        while True:
            backend = self._pick_backend(need, exclude=tried)
            if not backend:
                return None
            tried.add(backend.name)
            # Skip backend when explicit_model doesn't match its configured model
            # (don't count as failure — avoids poisoning health_cache for subsequent calls).
            model_attr = "embedding_model" if need == "embedding" else "llm_model"
            if explicit_model:
                backend_model = getattr(backend, model_attr, None)
                if backend_model and backend_model != explicit_model:
                    _trace(backend.name, endpoint, explicit_model,
                           f"skip:config_model={backend_model}")
                    continue
            actual_payload = payload
            needs_copy = False
            # Adjust model for this backend (unless caller specified explicit model)
            if not explicit_model and "model" in payload:
                backend_model = getattr(backend, model_attr, None)
                if backend_model and payload["model"] != backend_model:
                    if not needs_copy:
                        actual_payload = dict(payload)
                        needs_copy = True
                    actual_payload["model"] = backend_model
            if backend.keep_alive is not None:   # 釘住模型：daemon 預設 5 分鐘沒用就卸載，冷啟要好幾秒、超過嵌入逾時就退 BM25
                if not needs_copy:
                    actual_payload = dict(payload)
                    needs_copy = True
                actual_payload["keep_alive"] = backend.keep_alive
            # auto_think: adjust think + num_predict per backend
            if auto_think:
                if not needs_copy:
                    actual_payload = dict(payload)
                    needs_copy = True
                actual_payload["think"] = backend.think
                opts = dict(actual_payload.get("options", {}))
                opts["num_predict"] = backend.llm_num_predict
                actual_payload["options"] = opts
            t0 = time.time()
            result = self._do_request(backend, endpoint, actual_payload, timeout)
            model_sent = actual_payload.get("model", "")
            if result is not None:
                _trace(backend.name, endpoint, model_sent, "ok", t0)
                self._record_success(backend)
                return result
            _trace(backend.name, endpoint, model_sent, "fail", t0)
            self._record_failure(backend)

    def _do_request(self, backend: OllamaBackend, endpoint: str,
                    payload: dict, timeout: int) -> Optional[dict]:
        """Single request attempt to one backend."""
        url = backend.base_url.rstrip("/") + endpoint
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}

        # Auth
        if backend.auth:
            token = self._ensure_auth(backend)
            if token:
                headers["Authorization"] = f"Bearer {token}"

        try:
            ctx = _tls_context(url)

            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return json.loads(resp.read())

        except urllib.error.HTTPError as e:
            if e.code == 401 and backend.auth:
                # Token 過期，重新登入一次
                logger.info("[%s] 401, re-authenticating...", backend.name)
                self._token_cache.pop(backend.name, None)
                token = self._ensure_auth(backend, force=True)
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    try:
                        req2 = urllib.request.Request(url, data=data, headers=headers, method="POST")
                        with urllib.request.urlopen(req2, timeout=timeout, context=ctx) as resp2:
                            return json.loads(resp2.read())
                    except Exception:
                        pass
            logger.warning("[%s] HTTP %s: %s", backend.name, e.code, endpoint)
            return None
        except Exception as e:
            logger.warning("[%s] %s: %s", backend.name, type(e).__name__, e)
            return None

    # -----------------------------------------------------------------------
    # Backend selection with 3-stage backoff
    # -----------------------------------------------------------------------

    def _pick_backend(self, need: str, exclude: set = None) -> Optional[OllamaBackend]:
        """Pick the best available backend for the given need."""
        now = time.time()
        exclude = exclude or set()

        for backend in self._backends:
            if backend.name in exclude:
                continue
            if not backend.enabled:
                continue

            # Check capability
            if need == "embedding" and not backend.embedding_model:
                continue
            if need == "llm" and not backend.llm_model:
                continue

            state = self._get_state(backend)

            # Long DIE: skip until time boundary
            if state.status == "long_die":
                if state.long_die_until and now < state.long_die_until:
                    continue
                # Time boundary reached — reset to normal
                logger.info("[%s] long_die expired, resetting to normal", backend.name)
                self._reset_state(backend)

            # Short DIE: skip if within cooldown
            if state.status == "short_die":
                cooldown = SHORT_BREAKER_COOLDOWN if backend.breaker == BREAKER_SHORT else SHORT_DIE_COOLDOWN
                if (now - state.last_failure_at) < cooldown:
                    continue
                # Cooldown passed — try again

            # Health check (cached)
            cached = self._health_cache.get(backend.name)
            if cached:
                healthy, ts = cached
                if (now - ts) < self._health_ttl(backend, healthy):
                    if healthy:
                        return backend
                    continue  # known unhealthy within TTL

            # Actual health check
            healthy = self._check_health(backend)
            if healthy:
                self._health_cache[backend.name] = (True, now)
                return backend
            self._mark_unhealthy(backend, now)

        return None

    def _record_success(self, backend: OllamaBackend):
        """Any success resets state to normal."""
        state = self._get_state(backend)
        if state.status != "normal":
            logger.info("[%s] recovered → normal", backend.name)
            self._clear_long_die_marker()
        self._reset_state(backend)
        # Also refresh health cache
        self._health_cache[backend.name] = (True, time.time())

    @staticmethod
    def _health_ttl(backend: OllamaBackend, healthy: bool) -> float:
        """健康快取多久內算數：short 後端記成不通的那筆只算 15 秒，其餘 HEALTH_TTL。"""
        return SHORT_BREAKER_COOLDOWN if (backend.breaker == BREAKER_SHORT and not healthy) else HEALTH_TTL

    def _mark_unhealthy(self, backend: OllamaBackend, now: float):
        """健康快取記成不通：停打窗內不再打它。short 後端每開一次這種停打窗記一次熔斷（已在窗內不重記）。"""
        cached = self._health_cache.get(backend.name)
        already_open = cached is not None and not cached[0] and (now - cached[1]) < self._health_ttl(backend, False)
        self._health_cache[backend.name] = (False, now)
        if backend.breaker == BREAKER_SHORT and not already_open:
            _count_breaker_trip(backend.name)

    def _record_failure(self, backend: OllamaBackend):
        """Record a failure and possibly escalate state."""
        now = time.time()
        state = self._get_state(backend)
        state.consecutive_failures += 1
        state.last_failure_at = now

        if backend.breaker == BREAKER_SHORT:
            # 只有短那級：連續 SHORT_BREAKER_THRESHOLD 次才進短 DIE（第 1 次只記次數、不跳過它），
            # 冷卻 SHORT_BREAKER_COOLDOWN 秒後再失敗就再停一窗；不累計短 DIE 次數、不升長 DIE、不寫長 DIE 標記
            if state.consecutive_failures >= SHORT_BREAKER_THRESHOLD:
                if state.status == "normal":
                    state.status = "short_die"
                    logger.info("[%s] → short_die (breaker=short)", backend.name)
                self._health_cache[backend.name] = (False, now)
                _count_breaker_trip(backend.name)
            return

        # Invalidate health cache
        self._mark_unhealthy(backend, now)

        if state.consecutive_failures >= 2 and state.status == "normal":
            # → short_die
            state.status = "short_die"
            state.short_die_count += 1
            if state.first_short_die_at == 0:
                state.first_short_die_at = now
            logger.info("[%s] → short_die (#%d)", backend.name, state.short_die_count)

            # Check long_die escalation
            if state.short_die_count >= 2:
                if (now - state.first_short_die_at) <= LONG_DIE_WINDOW:
                    state.status = "long_die"
                    state.long_die_until = _next_time_boundary()
                    until_str = datetime.fromtimestamp(state.long_die_until).strftime("%H:%M")
                    logger.warning("[%s] → long_die until %s", backend.name, until_str)
                    self._write_long_die_marker(backend, until_str, state.long_die_until)
                else:
                    # 10-minute window expired, reset short_die counters
                    state.short_die_count = 1
                    state.first_short_die_at = now

        elif state.consecutive_failures >= 2 and state.status == "short_die":
            # Already in short_die, check if should escalate
            state.short_die_count += 1
            if state.short_die_count >= 2:
                if (now - state.first_short_die_at) <= LONG_DIE_WINDOW:
                    state.status = "long_die"
                    state.long_die_until = _next_time_boundary()
                    until_str = datetime.fromtimestamp(state.long_die_until).strftime("%H:%M")
                    logger.warning("[%s] → long_die until %s", backend.name, until_str)
                    self._write_long_die_marker(backend, until_str, state.long_die_until)

    def _get_state(self, backend: OllamaBackend) -> BackendState:
        if backend.name not in self._state:
            self._state[backend.name] = BackendState()
        return self._state[backend.name]

    def _reset_state(self, backend: OllamaBackend):
        self._state[backend.name] = BackendState()

    # -----------------------------------------------------------------------
    # Health check
    # -----------------------------------------------------------------------

    def _check_health(self, backend: OllamaBackend) -> bool:
        """GET /api/tags — lightweight health check."""
        url = backend.base_url.rstrip("/") + "/api/tags"
        headers = {}
        if backend.auth:
            token = self._ensure_auth(backend)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        try:
            ctx = _tls_context(url)
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                return resp.status == 200
        except Exception:
            return False

    # -----------------------------------------------------------------------
    # Auth / Token management
    # -----------------------------------------------------------------------

    def _ensure_auth(self, backend: OllamaBackend, force: bool = False) -> Optional[str]:
        """Get auth token — from cache, file, or fresh login."""
        if not backend.auth:
            return None

        # Memory cache
        if not force and backend.name in self._token_cache:
            return self._token_cache[backend.name]

        # File cache
        if not force:
            token = self._load_token_from_file(backend.name)
            if token:
                self._token_cache[backend.name] = token
                return token

        # Login
        auth = backend.auth
        if auth.get("type") == "bearer_ldap":
            token = self._ldap_login(auth, backend.name)
            if token:
                self._token_cache[backend.name] = token
                self._save_token_to_file(backend.name, token)
                return token

        return None

    def _ldap_login(self, auth: dict, backend_name: str = "") -> Optional[str]:
        """POST to login_url with user/password, return JWT token."""
        import os
        login_url = auth.get("login_url", "")
        # 插件版：帳密先看安裝對話框填的（userConfig），沒填才走 workflow/config.json 的設定
        plugin = edition() == PLUGIN
        user = (plugin and plugin_option(REMOTE_USER_OPTION)) or auth.get("user", "") or os.getlogin()
        password = (plugin and plugin_option(REMOTE_PASSWORD_OPTION)) or self._resolve_password(auth)

        if not login_url or not user:
            logger.error("LDAP auth config incomplete (no login_url or user)")
            return None
        if not password:
            logger.warning("[%s] LDAP password file not found", backend_name)
            return None

        payload = json.dumps({"user": user, "password": password}).encode("utf-8")
        try:
            ctx = _tls_context(login_url)
            req = urllib.request.Request(
                login_url, data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
                data = json.loads(resp.read())
                token = data.get("token")
                if token:
                    logger.info("LDAP login success: %s", user)
                    return token
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if e.code == 400 and ("incorrect" in body.lower() or "invalid" in body.lower()):
                self._token_cache.pop(backend_name, None)
                try:
                    TOKEN_PATH.unlink(missing_ok=True)
                except OSError:
                    pass
            logger.error("[%s] LDAP login failed (HTTP %s): %s", backend_name, e.code, user)
        except Exception as e:
            logger.error("[%s] LDAP login failed: %s", backend_name, e)
        return None

    def _resolve_password(self, auth: dict) -> str:
        """Resolve password from: password_file > password_env > password."""
        import os
        # password_file
        pf = auth.get("password_file")
        if pf:
            path = Path(pf).expanduser()
            if path.exists():
                return path.read_text(encoding="utf-8").strip()
        # password_env
        pe = auth.get("password_env")
        if pe:
            val = os.environ.get(pe, "")
            if val:
                return val
        # direct password (not recommended)
        return auth.get("password", "")

    def _load_token_from_file(self, backend_name: str) -> Optional[str]:
        if TOKEN_PATH.exists():
            try:
                data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
                if data.get("backend") == backend_name:
                    return data.get("token")
            except (json.JSONDecodeError, OSError):
                pass
        return None

    def _save_token_to_file(self, backend_name: str, token: str):
        try:
            TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
            TOKEN_PATH.write_text(
                json.dumps({
                    "backend": backend_name,
                    "token": token,
                    "obtained_at": datetime.now().isoformat(),
                }, ensure_ascii=False),
                encoding="utf-8",
            newline="\n")
        except OSError as e:
            logger.warning("Failed to save token: %s", e)

    def _load_cached_tokens(self):
        if TOKEN_PATH.exists():
            try:
                data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
                name = data.get("backend")
                token = data.get("token")
                if name and token:
                    self._token_cache[name] = token
            except (json.JSONDecodeError, OSError):
                pass

    # -----------------------------------------------------------------------
    # Long DIE marker (向使用者確認是否永久停用)
    # -----------------------------------------------------------------------

    LONG_DIE_MARKER = CLAUDE_DIR / "workflow" / ".backend_long_die.json"

    @staticmethod
    def _write_long_die_marker(backend: 'OllamaBackend', until_str: str, until_ts: float):
        """Write marker when long_die triggers — hooks/sessions ask user to disable.

        until_at 記恢復時刻：過了就是已自動重試，check_long_die_status 自己清掉標記、不再問。
        """
        try:
            OllamaClient.LONG_DIE_MARKER.parent.mkdir(parents=True, exist_ok=True)
            OllamaClient.LONG_DIE_MARKER.write_text(json.dumps({
                "type": "long_die",
                "backend": backend.name,
                "until": until_str,
                "until_at": datetime.fromtimestamp(until_ts).isoformat(timespec="seconds"),
                "message": t("cli.ollama_client.long_die", name=backend.name, until=until_str),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
        except OSError:
            pass

    @staticmethod
    def _clear_long_die_marker():
        try:
            OllamaClient.LONG_DIE_MARKER.unlink(missing_ok=True)
        except OSError:
            pass


def check_long_die_status() -> Optional[Dict[str, str]]:
    """Check if a backend entered long_die and needs user decision.

    Returns None if no pending decision, or a dict with:
      {"type": "long_die", "backend": ..., "until": ..., "message": ...}

    After user decides, call disable_backend() or clear the marker.
    """
    marker = OllamaClient.LONG_DIE_MARKER
    if not marker.exists():
        return None
    try:
        info = json.loads(marker.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    try:
        recovered = datetime.now() >= datetime.fromisoformat(info["until_at"])
    except (KeyError, TypeError, ValueError):
        recovered = False   # 沒記恢復時刻的舊標記：照舊問到使用者回覆為止
    if recovered:
        logger.info(t("cli.ollama_client.long_die_recovered", backend=info.get("backend"), until=info.get("until")))
        OllamaClient._clear_long_die_marker()
        return None
    return info


def disable_backend(backend_name: str) -> bool:
    """Permanently disable a backend by setting enabled=false in config.json."""
    if not CONFIG_PATH.exists():
        return False
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        backends = config.get("vector_search", {}).get("ollama_backends", {})
        if backend_name not in backends:
            return False
        backends[backend_name]["enabled"] = False
        CONFIG_PATH.write_text(
            json.dumps(config, indent=2, ensure_ascii=False),
            encoding="utf-8",
        newline="\n")
        # Clear marker + reset singleton so next get_client() picks up change
        OllamaClient._clear_long_die_marker()
        global _client_instance
        _client_instance = None
        logger.info("[%s] permanently disabled in config", backend_name)
        return True
    except (json.JSONDecodeError, OSError, KeyError) as e:
        logger.error("Failed to disable backend %s: %s", backend_name, e)
        return False


def enable_backend(backend_name: str) -> bool:
    """Re-enable a previously disabled backend."""
    if not CONFIG_PATH.exists():
        return False
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        backends = config.get("vector_search", {}).get("ollama_backends", {})
        if backend_name not in backends:
            return False
        backends[backend_name]["enabled"] = True
        CONFIG_PATH.write_text(
            json.dumps(config, indent=2, ensure_ascii=False),
            encoding="utf-8",
        newline="\n")
        OllamaClient._clear_long_die_marker()
        global _client_instance
        _client_instance = None
        logger.info("[%s] re-enabled in config", backend_name)
        return True
    except (json.JSONDecodeError, OSError, KeyError) as e:
        logger.error("Failed to enable backend %s: %s", backend_name, e)
        return False


# ---------------------------------------------------------------------------
# 記憶伺服器後端（breaker=short）與本機數字檔
# ---------------------------------------------------------------------------

def _count_breaker_trip(backend_name: str) -> None:
    """本機數字檔 breaker_trips 加一：只累計、不阻塞；寫不進去吞掉並 stderr 一行（別的欄原樣保留）。"""
    path = EMBED_STATS_PATH
    try:
        try:
            stats = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            stats = {}
        except ValueError as e:   # 壞檔：只是累計數字，從空的重來，不讓它每句都寫不進去
            print(f"[ollama_client] embed-stats 壞檔、從空的重來（{path}）：{e}", file=sys.stderr)
            stats = {}
        if not isinstance(stats, dict):
            stats = {}
        stats.setdefault("samples", [])
        stats.setdefault("calls", 0)
        stats.setdefault("fallbacks", 0)
        stats["breaker_trips"] = int(stats.get("breaker_trips", 0)) + 1
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(stats, ensure_ascii=False), encoding="utf-8", newline="\n")
        tmp.replace(path)
    except (OSError, ValueError, TypeError) as e:
        print(f"[ollama_client] embed-stats 記不了熔斷次數（{path}）：{type(e).__name__}: {e}", file=sys.stderr)


def memory_server_backend(host: str, port: Optional[int], embed_port: Optional[int], embedding_model: str) -> dict:
    """記憶伺服器那台釘住常駐的 Ollama，寫成 ollama_backends 的一筆設定；名字用 MEMORY_SERVER_BACKEND。

    網址照 lib.server_proxy.server_ollama_url：embed_port 沒寫（或等於 port）走伺服器轉發 http://host:port/ollama，
    _do_request／_check_health 接上 /api/embed、/api/tags 就是伺服器放行的那兩條；寫了 embed_port 照舊直連。

    只給嵌入（不帶 llm_model：生成類工作不打這台，那台只載嵌入模型）；breaker short：只有 60 秒那級。
    priority 0：排在所有既有後端前面（出廠設定已有 priority 1 的後端，同值時順序看 dict 插入先後，不可靠）。
    keep_alive -1：每次請求都釘住模型。那台 Ollama 專給嵌入，不釘的話 daemon 預設 5 分鐘沒人用就卸載，
    下一句話冷啟好幾秒、超過嵌入逾時就退 BM25 還熔斷 60 秒（實機量過：冷啟 8 秒、熱 0.4 秒）。
    """
    from lib.server_proxy import server_ollama_url
    return {
        "base_url": server_ollama_url(host, port, embed_port),
        "embedding_model": embedding_model,
        "priority": 0,
        "enabled": True,
        "breaker": BREAKER_SHORT,
        "keep_alive": -1,
    }


# ---------------------------------------------------------------------------
# Time boundary helper
# ---------------------------------------------------------------------------

def _next_time_boundary() -> float:
    """Return timestamp of the next 6h boundary (00:00/06:00/12:00/18:00)."""
    now = datetime.now()
    for h in TIME_BOUNDARIES:
        t = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if t > now:
            return t.timestamp()
    # Next day 00:00
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


# ---------------------------------------------------------------------------
# Config loading + Singleton
# ---------------------------------------------------------------------------

_client_instance: Optional[OllamaClient] = None


def _legacy_backend_cfg(vs: dict) -> dict:
    """舊格式（沒列 ollama_backends）那一個本機後端的設定。"""
    return {
        "base_url": vs.get("ollama_base_url", "http://127.0.0.1:11434"),
        "llm_model": vs.get("ollama_llm_model", "qwen3:1.7b"),
        "embedding_model": vs.get("embedding_model", "qwen3-embedding"),
        "priority": 1,
    }


def _org_server_config() -> Optional[dict]:
    """這台的組織層記憶伺服器設定（lib.server_proxy.read_server_config）；沒設定回 None，讀不了 stderr 一行回 None。"""
    try:
        from lib.server_proxy import read_server_config
        return read_server_config(CLAUDE_DIR)
    except Exception as e:  # noqa: BLE001 — 讀不了就照沒有伺服器建後端，不擋嵌入
        print(f"[ollama_client] memory-server config unreadable, backends unchanged: {type(e).__name__}: {e}",
              file=sys.stderr)
        return None


def server_serves_embedding(org_config: Optional[dict]) -> bool:
    """組織層設定有 host（還有 port 或 embed_port 可連）＝伺服器提供嵌入：沒寫 embed_port 就走伺服器的 /ollama 轉發。"""
    org = org_config or {}
    return bool(org.get("host") and (org.get("embed_port") or org.get("port")))


def effective_backends(config: dict, org_config: Optional[dict]) -> dict:
    """這台實際用的 ollama_backends：vector_search.ollama_backends（或頂層的 ollama_backends）原樣；
    伺服器提供嵌入（server_serves_embedding）時合入記憶伺服器那筆（MEMORY_SERVER_BACKEND：priority 0、breaker short、只做嵌入）。
    舊格式（沒列後端）又有伺服器時，舊格式那個本機後端寫成 local 一筆，跟伺服器那筆並列。"""
    vs = config.get("vector_search", config) if isinstance(config, dict) else {}
    backends = dict(vs.get("ollama_backends") or {})
    if not server_serves_embedding(org_config):
        return backends
    if not backends:
        backends["local"] = _legacy_backend_cfg(vs)
    backends[MEMORY_SERVER_BACKEND] = memory_server_backend(
        str(org_config["host"]), org_config.get("port"), org_config.get("embed_port"),
        vs.get("embedding_model") or _legacy_backend_cfg({})["embedding_model"])
    return backends


def _with_server_backend(config: dict, org_config: Optional[dict]) -> dict:
    """伺服器提供嵌入：回一份 ollama_backends 換成 effective_backends 的設定；沒有就回原物件（與今天逐位元相同）。"""
    if not server_serves_embedding(org_config):
        return config
    vs = config.get("vector_search", config) if isinstance(config, dict) else {}
    return {"vector_search": {**vs, "ollama_backends": effective_backends(config, org_config)}}


def _build_backends_from_config(config: dict) -> List[OllamaBackend]:
    """Build backend list from config. Supports new and legacy formats."""
    vs = config.get("vector_search", config)
    backends_cfg = vs.get("ollama_backends", {})

    if backends_cfg:
        # New format
        backends = []
        for name, cfg in backends_cfg.items():
            enabled = cfg.get("enabled", True)
            breaker = cfg.get("breaker", BREAKER_FULL)
            if breaker not in BREAKERS:
                logger.warning("[%s] breaker=%r 不認得（只有 %s），照 %s 走", name, breaker, "／".join(BREAKERS), BREAKER_FULL)
                breaker = BREAKER_FULL
            backends.append(OllamaBackend(
                name=name,
                base_url=cfg.get("base_url", "http://127.0.0.1:11434"),
                auth=cfg.get("auth"),
                llm_model=cfg.get("llm_model"),
                embedding_model=cfg.get("embedding_model"),
                priority=cfg.get("priority", 99),
                enabled=enabled,
                think=cfg.get("think", False),
                llm_num_predict=cfg.get("llm_num_predict", 2048),
                breaker=breaker,
                keep_alive=cfg.get("keep_alive"),
            ))
        return backends

    # Legacy format — single local backend
    return [OllamaBackend(name="local", auth=None, **_legacy_backend_cfg(vs))]


def get_client(config: dict = None) -> OllamaClient:
    """Get or create singleton OllamaClient."""
    global _client_instance
    if _client_instance is not None:
        return _client_instance

    if config is None:
        config = layered_config(CONFIG_PATH)

    # 設定了記憶伺服器嵌入埠的機器：伺服器那台 Ollama 排第一順位（effective_backends）
    backends = _build_backends_from_config(_with_server_backend(config, _org_server_config()))
    _client_instance = OllamaClient(backends)
    return _client_instance


def reset_client():
    """Reset singleton (for testing)."""
    global _client_instance
    _client_instance = None


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

def _trace_cli(action: str) -> None:
    if action == "on":
        TRACE_FLAG.parent.mkdir(parents=True, exist_ok=True)
        TRACE_FLAG.write_text("on\n", encoding="utf-8", newline="\n")
    elif action == "off":
        TRACE_FLAG.unlink(missing_ok=True)
    print(t("cli.ollama_client.trace_state", state='ON' if TRACE_FLAG.exists() else 'OFF', flag=TRACE_FLAG))
    print(f"log: {TRACE_LOG}")
    if action == "status" and TRACE_LOG.exists():
        lines = TRACE_LOG.read_text(encoding="utf-8").splitlines()
        print(t("cli.ollama_client.trace_tail", shown=min(10, len(lines)), total=len(lines)))
        for ln in lines[-10:]:
            print("  " + ln)


if __name__ == "__main__":
    import argparse
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap =argparse.ArgumentParser(description=t("cli.ollama_client.description"))
    ap.add_argument("--trace", choices=["on", "off", "status"],
                    help=t("cli.ollama_client.trace"))
    args = ap.parse_args()
    if args.trace:
        _trace_cli(args.trace)
        sys.exit(0)

    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    client = get_client()
    print(f"Backends: {[b.name for b in client._backends]}")

    # Test LLM
    llm_be = client._pick_backend("llm")
    print(f"LLM backend: {llm_be.name if llm_be else 'NONE'}")
    if llm_be:
        resp = client.generate("Reply with just the word 'OK'", timeout=30)
        print(f"Generate test: {repr(resp[:100])}")

    # Test embedding
    emb_be = client._pick_backend("embedding")
    print(f"Embedding backend: {emb_be.name if emb_be else 'NONE'}")
    if emb_be:
        vecs = client.embed(["hello world"])
        if vecs:
            print(f"Embed test: {len(vecs[0])} dims")
        else:
            print("Embed test: FAILED")

    print("Done.")
