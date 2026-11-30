"""
handlers/pre_compact.py — PreCompact hook handler

於 context 壓縮前記下已注入的卡名（壓縮會丟掉對話裡的脈絡，SessionStart(compact) 憑它把卡送回去）；
有記憶伺服器時派一支背景行程把事件佇列送一批（長 session 壓縮前帶走；hook 本身零網路）。
"""

import sys
from typing import Any, Dict

from wg_core import _ensure_state, output_nothing, write_state, _now_iso, _atom_debug_error
import wg_plugins


def handle_pre_compact(input_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    session_id = input_data.get("session_id", "")
    state = _ensure_state(session_id, input_data, config)
    if not state:
        output_nothing()
        return

    state["pre_compact_snapshot"] = _now_iso()
    # 快照壓縮前已注入的卡名：SessionStart(compact) 讀它把內文送回去（它跑在 PostCompact 之前、會清空 injected_atoms），
    # 沒送成才由 PostCompact 暫存、PostToolBatch 補位。上一輪壓縮的「已送」記號在這裡清，記號只代表這一輪。
    state["pre_compact_injected_atoms"] = list(dict.fromkeys(state.get("injected_atoms", []) or []))
    state.pop("compact_reinjected_at", None)

    wg_plugins.emit("PreCompact", state=state, config=config, session_id=session_id, input_data=input_data)

    write_state(session_id, state)
    _spawn_memory_server_flush(state, session_id, input_data.get("cwd") or (state.get("session") or {}).get("cwd"))
    output_nothing()


def _spawn_memory_server_flush(state: Dict[str, Any], session_id: str, cwd: Any) -> None:
    """記憶伺服器：派背景行程送一批（phase compact，hello 的 ended=false）。沒設伺服器（LocalServer）不派，
    也不載 lib/server_proxy（lib/server_config 只讀設定檔判）。"""
    try:
        from lib.server_config import server_configured
        if not server_configured():
            return
        from lib.server_proxy import PHASE_COMPACT, get_proxy
        get_proxy(cwd).submit_later(session_id, phase=PHASE_COMPACT,
                                    started_at=str((state.get("session") or {}).get("started_at") or ""))
    except Exception as e:   # 派不起來不擋壓縮；事件留在佇列，下一個時機再送
        _atom_debug_error("pre_compact:memory_server_flush", e)
        from degraded import server_step_failed   # lib/：畫面出一行（同一處一次）
        server_step_failed("pre_compact:memory_server_flush", e)
