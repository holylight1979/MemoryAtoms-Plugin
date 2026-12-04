#!/usr/bin/env python3
"""memory-server-worker.py — 記憶伺服器送批的 detached worker。

由 lib/server_proxy.RemoteServer.submit_later 起（pythonw、stderr → Logs/memory-server.log），四個時間點：
  SessionStart（phase start）、Stop 到時間或筆數（phase stop）、PreCompact（phase compact）、SessionEnd（phase end）。
stdin JSON：{session_id, cwd, data_root, phase, started_at}（沒帶 phase＝end，舊呼叫端只有 SessionEnd）
  - 同一場同時只一支（workflow/memory-server/submit-<session>.lock，拿不到就退出：重複觸發）
  - 別場的 worker 正在送就排隊等（submit.lock，最多 SUBMIT_LOCK_WAIT_S；等不到就退出，佇列留給下一批，重送也無害）
  - phase start 先補送這台沒收尾的上一場（CC 當掉、視窗直接關掉，SessionEnd 沒跑）：照 workflow/state-*.json 找
    沒有 ended_at、phase 不是 done、逐字稿在、而且逐字稿與 state 都超過 RECOVER_IDLE_S 沒動的 session，
    full 模式排它的 job/extract_hint（handlers/session_end.extract_hint_envelopes，同 SessionEnd），
    再用它的身分送一批 hello ended=true；補過的在它的 state 記 memory_server_recovered_at（之後逐字稿又動過才會再補）
  - 送批、存回信、套用全在 RemoteServer.submit；送失敗照舊留佇列、不重試不等待
  - 送 Remote 前跑一次 `claude agents --json`（timeout NAME_TIMEOUT_S）用 session 編號對出這場在本機的名字
    （--name 起的軌名，沒取的是系統配的 claude-xx），放進 hello 的 name；找不到 claude、逾時、對不到就不帶（log 一行），不擋送批。
    名字會換（VS Code 重載），所以每批都重取；補送上一場不取（那場已經不在清單上）
怎麼跑（手動除錯）：echo {"session_id":"x","cwd":".","phase":"stop"} | python hooks/memory-server-worker.py
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

_HOOKS = Path(__file__).resolve().parent
_CODE_ROOT = str(_HOOKS.parent)   # 本檔所在的樹（lib.server_proxy 從這裡載）
for _p in (_CODE_ROOT, str(_HOOKS)):   # hooks/：補送上一場要用 wg_core 與 handlers.session_end
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib.server_proxy import (PHASE_END, PHASE_START, PHASES, STATE_DIR_REL, SUBMIT_LOCK_WAIT_S,  # noqa: E402
                              ExcludedServer, RemoteServer, ServerProxy, _locked, _now_iso, _parse_ts,
                              session_lock_name)
from lib.wg_platform import find_claude, no_window_kwargs  # noqa: E402

RECOVER_IDLE_S = 30 * 60          # 逐字稿與 state 都這麼久沒動，才當那場已經不在（還開著只是閒著的，補了也無害：下次 Stop 心跳再標回活著）
RECOVERED_KEY = "memory_server_recovered_at"   # state 裡記「補送過了」的鍵
NAME_TIMEOUT_S = 5                # claude agents --json 最多等這麼久


def _log(msg: str) -> None:
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    print(f"[{now}] [pid {os.getpid()}] {msg}", file=sys.stderr, flush=True)


def session_name(session_id: str) -> Optional[str]:
    """這場在本機 Claude Code 的名字：`claude agents --json` 每列 {sessionId, name, ...} 對自己的 session 編號。
    找不到 claude、跑失敗、逾時、輸出不是 JSON、清單裡沒有這場 → None（失敗 log 一行；對不到不算失敗）。"""
    if not session_id:
        return None
    exe = find_claude()
    if not exe:
        _log("session name skipped: claude not found (PATH, ~/.local/bin, editor extensions)")
        return None
    try:
        proc = subprocess.run([exe, "agents", "--json"], capture_output=True, timeout=NAME_TIMEOUT_S,
                              stdin=subprocess.DEVNULL, **no_window_kwargs())
        rows = json.loads(proc.stdout.decode("utf-8", errors="replace") or "null")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        _log(f"session name skipped: claude agents --json failed ({type(e).__name__}: {e})")
        return None
    if proc.returncode != 0 or not isinstance(rows, list):
        _log(f"session name skipped: claude agents --json exit={proc.returncode}")
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("sessionId") == session_id:
            name = str(row.get("name") or "").strip()
            return name or None
    return None


def _unfinished_sessions(workflow_dir: Path, current_sid: str, now_s: float, wg_core: Any
                         ) -> Iterator[Tuple[str, Dict[str, Any], Path]]:
    """這台沒收尾、已經不在的 session：(session 編號, state, 逐字稿路徑)。"""
    for fp in sorted(workflow_dir.glob("state-*.json")):
        sid = fp.stem[len("state-"):]
        if not sid or sid == current_sid:
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("session"), dict):
            continue
        if data.get("phase") == "done" or data.get("ended_at") or data.get("merged_into"):
            continue
        cwd = str(data["session"].get("cwd") or "")
        transcript = Path(data["order_transcript"]) if data.get("order_transcript") else wg_core.get_transcript_path(sid, cwd)
        if not transcript or not transcript.is_file():
            continue
        t_mtime = transcript.stat().st_mtime
        if now_s - max(fp.stat().st_mtime, t_mtime) < RECOVER_IDLE_S:
            continue   # 可能還開著
        recovered = _parse_ts(data.get(RECOVERED_KEY))
        if recovered is not None and recovered >= t_mtime:
            continue   # 補過了，之後逐字稿沒再動
        yield sid, data, transcript


def _recover_one(data_root: Path, sid: str, state: Dict[str, Any], transcript: Path, config: Dict[str, Any],
                 wg_core: Any) -> str:
    """替一場沒收尾的 session 補送：full 模式排它的 extract_hint、用它的身分送 hello ended=true、在它的 state 記補過了。"""
    session = state["session"]
    proxy = ServerProxy.from_config(data_root, cwd=str(session.get("cwd") or "") or None)
    envs: List[Dict[str, Any]] = []
    if state.get("pending_user_extract"):
        from handlers.session_end import extract_hint_envelopes
        envs = extract_hint_envelopes(proxy, state, sid, transcript, config)
    for env in envs:
        proxy.enqueue(env)
    ok = proxy.submit(session_id=sid, started_at=str(session.get("started_at") or ""), ended=True)
    fresh = wg_core.read_state(sid) or state
    fresh[RECOVERED_KEY] = _now_iso()
    wg_core.write_state(sid, fresh)
    return f"extract_hints={len(envs)} ended_hello_ok={ok}"


def _recover_unfinished(data_root: Path, current_sid: str) -> None:
    """補送沒收尾的上一場（見檔頭）。一場出錯只 log 一行、跳下一場。"""
    import wg_core
    if Path(wg_core.WORKFLOW_DIR).resolve() != (data_root / "workflow").resolve():
        _log(f"recover skipped: state dir {wg_core.WORKFLOW_DIR} is not under data root {data_root}")
        return
    todo = list(_unfinished_sessions(data_root / "workflow", current_sid, time.time(), wg_core))
    if not todo:
        return
    config = wg_core.load_config()
    for sid, state, transcript in todo:
        try:
            _log(f"recovered sid={sid[:8]} {_recover_one(data_root, sid, state, transcript, config, wg_core)}")
        except Exception as e:   # 一場壞不擋別場、不擋這場自己的送批
            _log(f"recover failed sid={sid[:8]} {type(e).__name__}: {e}")


def main() -> int:
    if sys.platform == "win32":
        for _stream in (sys.stdout, sys.stderr):
            if _stream is not None and hasattr(_stream, "reconfigure"):
                _stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        ctx = json.loads(sys.stdin.read() or "{}")
        session_id = str(ctx.get("session_id") or "")
        phase = ctx.get("phase") if ctx.get("phase") in PHASES else PHASE_END
        started_at = str(ctx.get("started_at") or "")
        data_root = Path(ctx["data_root"]) if ctx.get("data_root") else None
        proxy = ServerProxy.from_config(data_root, cwd=ctx.get("cwd") or None)
        state_dir = proxy.data_root / STATE_DIR_REL
        session_lock = state_dir / session_lock_name(session_id)
        held = False
        try:
            with _locked(session_lock, wait_s=0):
                held = True
                with _locked(state_dir / "submit.lock", wait_s=SUBMIT_LOCK_WAIT_S):
                    _log(f"start sid={session_id[:8]} phase={phase} impl={type(proxy).__name__} mode={proxy.mode()}")
                    if phase == PHASE_START:
                        _recover_unfinished(proxy.data_root, session_id)
                    sends = isinstance(proxy, RemoteServer) and not isinstance(proxy, ExcludedServer)   # 真的會送才取名
                    name = (session_name(session_id) or "") if sends else ""
                    ok = proxy.submit(session_id=session_id, started_at=started_at, ended=phase == PHASE_END, name=name)
                    _log(f"finish ok={ok} alive_at={proxy.alive_at()}")
        except TimeoutError as e:
            _log(f"skip sid={session_id[:8]} phase={phase}: {e}")
        if held:
            try:
                session_lock.unlink()   # 一場一個鎖檔，用完就清（別支正握著時刪不掉，留著無害）
            except OSError:
                pass
        return 0
    except Exception as e:   # 永不無聲：crash 也留一行 log
        _log(f"crash {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
