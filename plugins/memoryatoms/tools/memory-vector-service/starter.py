"""starter.py — Vector Service 啟動器 + 自癒（SessionStart 與 UPS re-kick 共用入口）。

職責（對症三類就緒空窗，外加舊碼）：
1. 服務活著只是 flag 遺失 → 首次 health 成功即回寫 flag（毫秒級恢復）。
2. 服務 hang 死佔 port（health timeout + port 被占）→ kill service.pid 舊程序後重啟。
3. 冷啟動慢（Ollama 不在 → bge-m3 fallback 載入可遠超 15s）→ 等待窗 120s，
   並以 spawn lock 防多 session 同時各起一隻重複載入 embedder。
4. 服務活著但跑舊碼（/health 的 code_stale 是 true，或沒有這欄＝加這欄之前起的服務）→ 請它結束（POST /shutdown）、
   等埠放掉，再照 3 起新的；結果多一欄 old_code_stopped。

可觀測性：service.py 的 stdout/stderr 落 `Logs/vector-service.log`（>5MB 輪替 .old），
starter 自身動作也以時間戳行寫入同檔；結果一行 JSON 寫 vector-observation-probe.log
（欄位相容舊 session_start 內嵌版，新增 phase / action / wait_s）。

用法：python starter.py [--phase sessionstart|ups_rekick|manual] [--session-id X]
（呼叫端 fire-and-forget spawn；本身無 daemon、跑完即退。環境有 WG_NO_VECTOR_AUTOSTART，或這台本機向量關著
（vector_search.client_vector；接了記憶伺服器的預設）時，sessionstart／ups_rekick 直接結束；manual 照常起。）
      python starter.py --print-port（印這個資料根的向量服務埠就結束：手動下 curl 用，不必記數字）
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

_CODE_ROOT = Path(__file__).resolve().parents[2]   # 程式碼根：lib.* 從本樹載
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))
from lib.project_root import claude_data_dir, vector_service_port  # noqa: E402
from lib.i18n import t  # noqa: E402
from lib.wg_platform import background_spawn_kwargs, no_window_flags  # noqa: E402
from lib.vector_venv import lancedb_available, plugin_edition, service_python  # noqa: E402

CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法
WORKFLOW_DIR = CLAUDE_DIR / "workflow"
LOGS_DIR = CLAUDE_DIR / "Logs"
SERVICE_SCRIPT = Path(__file__).resolve().parent / "service.py"
SERVICE_LOG = LOGS_DIR / "vector-service.log"
PROBE_LOG = LOGS_DIR / "vector-observation-probe.log"
FLAG_PATH = WORKFLOW_DIR / "vector_ready.flag"
PID_FILE = CLAUDE_DIR / "memory" / "_vectordb" / "service.pid"
SPAWN_LOCK = WORKFLOW_DIR / "vector_starting.lock"

READY_WAIT_S = 120.0     # 冷啟動需容納 fallback embedder（bge-m3）的分鐘級載入
SPAWN_LOCK_TTL_S = 150.0  # lock 新鮮期：期間內其他 starter 只等不重複 spawn
LOG_MAX_BYTES = 5 * 1024 * 1024
RELOAD_TIMEOUT_S = 15.0   # 請服務重建 embedder：問 Ollama 健康最多 5 秒，留餘裕
STOP_WAIT_S = 10.0        # 請舊碼服務結束後，最多等它放掉埠幾秒（它回完話 0.5 秒後就退出）
# 下面各函式的路徑參數預設 None＝呼叫當下取上面的模組常數（不在定義時綁死資料根，換常數換得到）


def _slog(msg: str, log_path: Optional[Path] = None) -> None:
    """Starter 動作記錄：時間戳行附加到 service log（失敗不擋流程）。"""
    log_path = log_path or SERVICE_LOG
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [starter] {msg}\n")
    except Exception:
        pass


def _health(port: int, timeout: float = 2.0) -> str:
    """回 'ok' | 'refused' | 'timeout' | 'error'。timeout 是 hang 死訊號，需區分。"""
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout)
        return "ok"
    except Exception as e:
        cause = getattr(e, "reason", e)
        if isinstance(cause, (socket.timeout, TimeoutError)) or "timed out" in str(e):
            return "timeout"
        if isinstance(cause, ConnectionRefusedError) or "refused" in str(e).lower():
            return "refused"
        return "error"


def _port_free(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


# pid 身分指紋：cmdline 必須同時含這兩段才視為本服務
# （單獨 "service.py" 太寬——verify_vector_service.py 等檔名也含該子字串）。
_SERVICE_CMDLINE_MARKS = ("memory-vector-service", "service.py")


def _pid_cmdline(pid: int) -> Optional[str]:
    """取 pid 的 command line；取不到回 None（呼叫端保守不殺）。

    Windows 免 psutil：PowerShell CIM 為主，wmic 為備（部分 Win11 已移除 wmic）。
    POSIX：讀 /proc/<pid>/cmdline。
    """
    if sys.platform == "win32":
        candidates = [
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            ["wmic", "process", "where", f"processid={pid}", "get", "commandline"],
        ]
        for cmd in candidates:
            try:
                out = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=10,
                    creationflags=no_window_flags(),
                ).stdout.strip()
                if out:
                    return out
            except Exception:
                continue
        return None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip() or None
    except OSError:
        return None


def _kill_stale_pid(pid_file: Optional[Path] = None) -> Optional[int]:
    """殺掉 pid file 指向的 hang 死服務。回被殺的 pid；無 pid file / 失敗 / 身分不符回 None。

    殺前驗證 pid 身分（Windows PID 會重用，殘留 pid file 可能指向無辜程序）：
    cmdline 須含 memory-vector-service + service.py 才殺；取不到 cmdline →
    保守不殺 + 落 log；cmdline 屬他程序 → 不殺、清掉過期 pid file。
    """
    pid_file = pid_file or PID_FILE
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except Exception:
        return None
    cmdline = _pid_cmdline(pid)
    if cmdline is None:
        _slog(f"pid {pid} cmdline unverifiable; refusing to kill (fail-safe)")
        return None
    if not all(mark in cmdline for mark in _SERVICE_CMDLINE_MARKS):
        _slog(f"pid {pid} belongs to another process ({cmdline[:120]!r}); "
              "not killing; removing stale pid file")
        try:
            pid_file.unlink()
        except OSError:
            pass
        return None
    try:
        os.kill(pid, signal.SIGTERM)
        return pid
    except Exception:
        return None


def _rotate_log(log_path: Optional[Path] = None, max_bytes: int = LOG_MAX_BYTES) -> bool:
    """>max_bytes 輪替為 .old（單代）。服務運行中持有 handle 時 replace 失敗屬預期，
    fail-open 續 append（輪替會在下次服務不在時成功）。"""
    log_path = log_path or SERVICE_LOG
    try:
        if log_path.exists() and log_path.stat().st_size > max_bytes:
            os.replace(str(log_path), str(log_path) + ".old")
            return True
    except Exception:
        pass
    return False


def _spawn_lock_fresh(lock_path: Optional[Path] = None, ttl_s: float = SPAWN_LOCK_TTL_S) -> bool:
    lock_path = lock_path or SPAWN_LOCK
    try:
        return (time.time() - lock_path.stat().st_mtime) < ttl_s
    except Exception:
        return False


def _spawn_service(port: int, service_script: Path = SERVICE_SCRIPT,
                   log_path: Optional[Path] = None) -> bool:
    """起 service.py，stdout/stderr 附加到 vector-service.log（可觀測性鐵律：
    啟動失敗原因不再進 DEVNULL 黑洞）。"""
    log_path = log_path or SERVICE_LOG
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_f = open(log_path, "a", encoding="utf-8", newline="\n")
        kw: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL, "stdout": log_f, "stderr": log_f,
        }
        kw.update(background_spawn_kwargs())
        subprocess.Popen([service_python(), str(service_script), str(port)], **kw)   # venv 裝好就用 venv 的 Python
        log_f.close()  # 子程序已繼承 handle
        return True
    except Exception as e:
        _slog(f"spawn failed: {e}", log_path)
        return False


def ensure_service(
    port: int,
    *,
    flag_path: Optional[Path] = None,
    pid_file: Optional[Path] = None,
    service_script: Path = SERVICE_SCRIPT,
    log_path: Optional[Path] = None,
    lock_path: Optional[Path] = None,
    ready_wait_s: float = READY_WAIT_S,
    poll_interval_s: float = 0.5,
) -> Dict[str, Any]:
    """主流程。回 {ready, action, wait_s, killed_pid}。"""
    flag_path, pid_file = flag_path or FLAG_PATH, pid_file or PID_FILE
    log_path, lock_path = log_path or SERVICE_LOG, lock_path or SPAWN_LOCK
    t0 = time.time()
    h = _health(port)
    old_code_stopped = False
    can_spawn = not (plugin_edition() and not lancedb_available())   # 起不了新的就不砍舊的，免得留下沒有服務的狀態
    if h == "ok" and can_spawn and _runs_old_code(port):
        old_code_stopped = _replace_old_service(port, log_path)
        h = _health(port)
    if h == "ok":
        _write_flag(flag_path)
        if _embedder_missing(port):
            _reload_embedder(port, log_path)
        _kick_incremental_index(port)
        return {"ready": True, "action": "already_up", "wait_s": 0.0, "killed_pid": None,
                "old_code_stopped": old_code_stopped}

    if not can_spawn:
        # 插件版還沒跑 setup-vector：起了也是缺 lancedb 當掉，開場紅字已邀請（session_start_vector）
        _slog("vector packages not set up (plugin edition) -> not spawning", log_path)
        return {"ready": False, "action": "not_installed", "wait_s": 0.0, "killed_pid": None,
                "old_code_stopped": old_code_stopped}

    killed_pid = None
    if h == "timeout" and not _port_free(port):
        killed_pid = _kill_stale_pid(pid_file)
        _slog(f"health timeout + port occupied → killed stale pid={killed_pid}", log_path)
        time.sleep(1.0)

    if _spawn_lock_fresh(lock_path):
        action = "wait_other"  # 他 session 剛 spawn，等它就緒即可，避免重複載 embedder
    else:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(str(time.time()), encoding="utf-8", newline="\n")
        except Exception:
            pass
        _rotate_log(log_path)
        action = "spawned" if _spawn_service(port, service_script, log_path) else "spawn_failed"
        _slog(f"action={action} port={port}", log_path)

    ready = False
    if action != "spawn_failed":
        deadline = t0 + ready_wait_s
        while time.time() < deadline:
            if _health(port) == "ok":
                ready = True
                break
            time.sleep(poll_interval_s)

    wait_s = round(time.time() - t0, 1)
    if ready:
        _write_flag(flag_path)
        _kick_incremental_index(port)
        try:
            lock_path.unlink(missing_ok=True)
        except Exception:
            pass
    _slog(f"result ready={ready} action={action} wait_s={wait_s}", log_path)
    return {"ready": ready, "action": action, "wait_s": wait_s, "killed_pid": killed_pid,
            "old_code_stopped": old_code_stopped}


def _runs_old_code(port: int) -> bool:
    """服務活著、但跑的是舊程式：/health 的 code_stale 是 true，或根本沒有這欄（加這欄之前起的服務，一定是舊碼）。問不到當作不是。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("code_stale", True))
    except Exception:
        return False


def _health_json(port: int) -> Dict[str, Any]:
    """/health 的 JSON 內容；問不到回空 dict。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            info = json.loads(r.read().decode("utf-8"))
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


def _replace_old_service(port: int, log_path: Optional[Path] = None) -> bool:
    """舊碼服務：正在索引就交給它自己跑完退出；埠上是別的資料根的服務就不碰；否則請它結束。回是否已停掉。"""
    info = _health_json(port)
    if info.get("indexing"):
        _slog("舊版服務正在索引，交給它自己跑完退出", log_path)
        return False
    their_root = info.get("data_root")
    if their_root and os.path.normcase(str(Path(str(their_root)).resolve())) != os.path.normcase(str(CLAUDE_DIR.resolve())):
        _slog(f"埠上是別的資料根的服務（{their_root}），不砍", log_path)
        return False
    _slog("service runs old code (program changed on disk since it started) -> stopping it to start the new code",
          log_path)
    return _stop_service(port, log_path)


def _stop_service(port: int, log_path: Optional[Path] = None, wait_s: float = STOP_WAIT_S,
                  poll_interval_s: float = 0.2) -> bool:
    """請服務結束（POST /shutdown：回完話 0.5 秒後退出），等到 /health 不再回 ok；等到了回 True。
    請求失敗或等不到只落 log 回 False（呼叫端照 /health 現況走：還活著就當已就緒，下次再試）。"""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/shutdown", data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except Exception as e:
        _slog(f"old code -> shutdown request failed: {e}", log_path)
        return False
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if _health(port) != "ok":
            return True
        time.sleep(poll_interval_s)
    _slog(f"old code -> still answering {wait_s:.0f}s after shutdown; leaving it", log_path)
    return False


def _embedder_missing(port: int) -> bool:
    """服務活著、但 /health 報沒有嵌入後端（開機那時 Ollama 還沒裝或沒起）。問不到當作不是。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return json.loads(r.read().decode("utf-8")).get("embedder") == "none"
    except Exception:
        return False


def _reload_embedder(port: int, log_path: Optional[Path] = None) -> None:
    """請服務重讀設定、重建一次 embedder（POST /reload）：之後才裝好或叫起 Ollama 時，不用重起服務，/health 當下就跟著變，
    `install.py --apply` 接著做的健康檢查與下一場開場都看得到真實狀態。還是建不起來（服務回 500）或請求失敗只落 log。"""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/reload", data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=RELOAD_TIMEOUT_S) as r:
            _slog(f"embedder was none -> reload: {r.read().decode('utf-8', 'replace')[:200]}", log_path)
    except urllib.error.HTTPError as e:
        _slog(f"embedder was none -> reload: still no embedding backend (HTTP {e.code})", log_path)
    except Exception as e:
        _slog(f"embedder was none -> reload request failed (fail-open): {e}", log_path)


def _kick_incremental_index(port: int) -> None:
    """服務就緒後補打增量索引：把 git pull 拉進來、尚未入庫的 atom 立即納入語意召回
    （trigger/BM25 讀 .md 即時生效，但向量端過去只在 atom 寫入/SessionEnd 才補索引，
    pull 後首個 session 的語意召回會漏掉新 atom）。庫無變動時 indexer 逐檔比對
    file_hash 全 skip（零 embedding、零寫入），成本僅掃檔算 hash。
    fail-open：索引已在跑（already_running）或請求失敗都不影響啟動流程，只落 log。"""
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/index/incremental",
            data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=2)
        _slog("kicked incremental index (post-ready)")
    except Exception as e:
        _slog(f"incremental index kick failed (fail-open): {e}")


def _write_flag(flag_path: Optional[Path] = None) -> None:
    flag_path = flag_path or FLAG_PATH
    try:
        flag_path.parent.mkdir(parents=True, exist_ok=True)
        flag_path.write_text("ready", encoding="utf-8", newline="\n")
    except Exception:
        pass


def _log_probe(rec: Dict[str, Any], probe_log: Optional[Path] = None) -> None:
    probe_log = probe_log or PROBE_LOG
    try:
        probe_log.parent.mkdir(parents=True, exist_ok=True)
        with open(probe_log, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _sessionstart_probe(port: int) -> Dict[str, Any]:
    """沿用舊內嵌版的 A/B 對照探針：vector ranked 查詢 vs memory/ 關鍵字命中數。"""
    probe_q = "workflow guardian SessionStart 機制"
    vec_count = -1
    try:
        urllib.request.urlopen(
            f"http://127.0.0.1:{port}/search?q=warmup&top_k=1&min_score=0.99", timeout=15)
    except Exception:
        pass
    try:
        params = urllib.parse.urlencode({"q": probe_q, "top_k": 5, "min_score": 0.5})
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/search/ranked?{params}", timeout=10) as r:
            data = json.loads(r.read())
            vec_count = len(data) if isinstance(data, list) else 0
    except Exception:
        vec_count = -1

    kw_count = 0
    try:
        pattern = re.compile("workflow|guardian|SessionStart", re.IGNORECASE)
        for md in (CLAUDE_DIR / "memory").rglob("*.md"):
            try:
                if pattern.search(md.read_text(encoding="utf-8", errors="ignore")):
                    kw_count += 1
            except Exception:
                pass
    except Exception:
        pass
    return {"result_count": vec_count, "kw_count": kw_count, "probe_q": probe_q}


def _client_vector_on() -> bool:
    """這台本機向量開不開（vector_search.client_vector，判法在 lib/server_proxy.ServerProxy.local_vector_on；
    "auto"＝設了記憶伺服器就關）。判不出（載不到、炸掉）照今天開著、落一行 log。"""
    try:
        from lib.server_proxy import ServerProxy, _vector_config
        return ServerProxy.from_config(CLAUDE_DIR).local_vector_on(_vector_config())
    except Exception as e:  # noqa: BLE001
        _slog(f"client_vector switch unreadable ({type(e).__name__}: {e}); starting as before")
        return True


def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="manual",
                    choices=["sessionstart", "ups_rekick", "manual"])
    ap.add_argument("--session-id", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--print-port", action="store_true", help=t("cli.memory_vector_starter.print_port"))
    args = ap.parse_args(argv)

    port = args.port or vector_service_port()
    if args.print_port:
        print(port)
        return 0
    # 測試行程（repo 根的 conftest.py 設 WG_NO_VECTOR_AUTOSTART）：開場與每句自癒叫起來的這一趟直接結束，
    # 不起服務、不寫資料根（暫存資料根刪掉後不留服務行程與 log）；手動起（manual：安裝器、/vector start）照常
    if args.phase != "manual" and os.environ.get("WG_NO_VECTOR_AUTOSTART"):
        return 0
    if args.phase != "manual" and not _client_vector_on():
        _slog(f"local vector is off on this machine (vector_search.client_vector) -> {args.phase} does not start the service; "
              "manual start (/vector start) still works")
        return 0

    try:
        res = ensure_service(port)
    except Exception as e:
        _slog(f"ensure_service crashed: {e!r}")
        res = {"ready": False, "action": "starter_error", "wait_s": 0.0, "killed_pid": None}

    rec: Dict[str, Any] = {
        "ts": time.time(),
        "session_id": args.session_id,
        "fn": "session_start_probe" if args.phase == "sessionstart" else f"{args.phase}_probe",
        "flag_state": "ready" if res["ready"] else "no_flag",
        "result_count": -1,
        "fallback_used": not res["ready"],
        "phase": args.phase,
        "action": res["action"],
        "wait_s": res["wait_s"],
    }
    if res.get("killed_pid"):
        rec["killed_pid"] = res["killed_pid"]
    if res.get("old_code_stopped"):
        rec["old_code_stopped"] = True
    if args.phase == "sessionstart" and res["ready"]:
        rec.update(_sessionstart_probe(port))
        rec["fallback_used"] = rec["result_count"] < 0
    _log_probe(rec)
    return 0 if res["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
