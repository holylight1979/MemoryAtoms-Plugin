"""
handlers/post_compact.py — PostCompact hook handler（壓縮後把卡片內文送回去：組卡函式＋補位暫存）

壓縮的事件順序：PreCompact（快照壓縮前已注入的卡名 pre_compact_injected_atoms）→ SessionStart(source=compact)
→ PostCompact（輸入帶 trigger∈{manual,auto} 與 compact_summary）。
主路：SessionStart(compact) 用本檔的 recovery_blob 組緊湊內文、以 additionalContext 直接送出，並記
compact_reinjected_at（規則 COMPACT_REINJECT_AT_SESSION_START）。
補位：PostCompact 沒有輸出可以送進對話（官方 hooks.md 決策控制表：PostCompact「無決定控制，用於副作用」，
不收 additionalContext），所以本 handler 只在沒有 compact_reinjected_at 時把內文暫存進 state、設 pending_reinjection，
由下一個 PostToolBatch 一次性送出（見 post_tool_batch.py）。

只補卡片內文：atom 索引（MEMORY.md）經 CLAUDE.md @import 常駐系統提示、壓縮後重載，不重送。
名單來源＝PreCompact 快照，沒有快照才退回 injected_atoms；內文經 wg_atoms.load_atoms_within_budget
（印象式精簡＋預算，config atoms.post_compact_budget，預設 800 tok）。卡分三批依序吃同一個預算：全域、本專案、
組織層（接了組織層才有，atom_index 的 org／org_base，與 ups_search 同來源）。

插件點 PostCompact：輸入（含 compact_summary、trigger）交給插件，state 的改動照寫回。
插件點 SessionStart.compact_reinjected（emit_compact_reinjected）：卡真的送回對話時叫，主路與補位共用。
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

from wg_core import _ensure_state, write_state, output_nothing, _now_iso, MEMORY_DIR
import i18n  # lib/（wg_core 已放進 sys.path）：給人看的提示走語言表
import wg_plugins
from wg_atoms import load_atoms_within_budget

_DEFAULT_BUDGET = 800   # 印象式重注入 token 預算（緊湊；config: atoms.post_compact_budget）

AtomEntry = Tuple[str, str, List[str]]


def _resolve_injected_entries(
    state: Dict[str, Any], names: List[str],
) -> Tuple[List[AtomEntry], List[AtomEntry], List[AtomEntry], List[str]]:
    """把 atom 名單解析回 (name, rel_path, triggers) entry。

    回 (global_matched, project_matched, org_matched, unresolved)。rel_path 格式（_atom_index.json 實證）：
    global = 'memory/x.md' / '_AIDocs/Failures/x.md'，相對 MEMORY_DIR.parent（與 build_injection_blob 同基準）。
    組織層相對 org_base（`<org_root>/.claude`，與 ups_search 同基準）；沒接組織層（org_base 空）就不解析組織層。
    """
    idx = state.get("atom_index", {}) or {}
    g = {e[0]: (e[0], e[1], list(e[2])) for e in idx.get("global", []) if e}
    p = {e[0]: (e[0], e[1], list(e[2])) for e in idx.get("project", []) if e}
    o = {e[0]: (e[0], e[1], list(e[2])) for e in (idx.get("org") or []) if e} if idx.get("org_base") else {}
    gm: List[AtomEntry] = []
    pm: List[AtomEntry] = []
    om: List[AtomEntry] = []
    unresolved: List[str] = []
    for n in names:
        if n in g:
            gm.append(g[n])
        elif n in p:
            pm.append(p[n])
        elif n in o:
            om.append(o[n])
        else:
            unresolved.append(n)
    return gm, pm, om, unresolved


def recovery_blob(state: Dict[str, Any], config: Dict[str, Any], trigger: str = "") -> Tuple[str, List[str], List[str]]:
    """壓縮前已注入卡的緊湊內文（SessionStart(compact) 主路與本檔補位共用）。卡路徑照 state 的 atom_index 解析。
    回 (內文, 送出的卡名, 索引查不到的卡名)；名單空或載不到 → ("", [], 查不到的)。"""
    raw = state.get("pre_compact_injected_atoms") or state.get("injected_atoms") or []
    names = list(dict.fromkeys(raw))  # 去重保序
    if not names:
        return "", [], []
    budget = int(config.get("atoms", {}).get("post_compact_budget", _DEFAULT_BUDGET))
    gm, pm, om, unresolved = _resolve_injected_entries(state, names)
    lines: List[str] = []
    injected: List[str] = []
    if gm:
        gl, gi, used = load_atoms_within_budget(gm, MEMORY_DIR.parent, budget, [])
        lines += gl
        injected += gi
        budget -= used
    if pm and budget > 0:
        proj_mem = state.get("atom_index", {}).get("project_memory_dir", "")
        if proj_mem:
            base_proj = Path(proj_mem).parent
            pl, pi, used = load_atoms_within_budget(pm, base_proj, budget, [])
            lines += pl
            injected += pi
            budget -= used
    if om and budget > 0:   # 組織層排在全域、本專案之後，用剩下的預算
        ol, oi, _u = load_atoms_within_budget(om, Path(state["atom_index"]["org_base"]), budget, [])
        lines += ol
        injected += oi
    if not injected:
        return "", [], unresolved
    when = i18n.t("hook.post_compact.after_compaction", trigger=trigger) if trigger else i18n.t("hook.post_compact.after_compaction_x")
    header = (
        i18n.t("hook.post_compact.atom_recovery_restored_compact", when=when, count=len(injected))
    )
    return header + "\n\n" + "\n\n".join(lines), injected, unresolved


def emit_compact_reinjected(state: Dict[str, Any], config: Dict[str, Any], session_id: str, cards: List[str]) -> None:
    """插件點 SessionStart.compact_reinjected（觀測用）：壓縮前的卡真的送回對話時叫——主路 SessionStart(compact)、
    補位 PostToolBatch 同一個點；ctx {state, config, session_id, cards（送回的卡名）}。插件機制叫不起來只印 stderr 一行，送卡照常。"""
    try:
        wg_plugins.emit("SessionStart.compact_reinjected", state=state, config=config, session_id=session_id,
                        cards=list(cards))
    except Exception as e:  # noqa: BLE001
        print(f"[Guardian:Degraded] SessionStart.compact_reinjected plug point failed: {type(e).__name__}: {e}",
              file=sys.stderr)


def handle_post_compact(input_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    session_id = input_data.get("session_id", "")
    state = _ensure_state(session_id, input_data, config)
    if not state:
        output_nothing()
        return

    wg_plugins.emit("PostCompact", state=state, config=config, session_id=session_id, input_data=input_data)

    try:
        if state.get("compact_reinjected_at"):   # 規則 COMPACT_REINJECT_AT_SESSION_START：SessionStart(compact) 已送過這次壓縮的卡
            state["post_compact_at"] = _now_iso()   # 壓縮時間點照記（ups_inject.delivered_forms 用它判「壓縮後送過」）
            write_state(session_id, state)
            output_nothing()
            return

        trigger = input_data.get("trigger", "")
        atom_blob, injected, unresolved = recovery_blob(state, config, trigger)
        if not atom_blob:
            write_state(session_id, state)   # 沒有內文要暫存，插件點 PostCompact 對 state 的改動照寫回
            output_nothing()
            return

        state["pending_reinjection"] = True
        state["pending_reinjection_blob"] = atom_blob
        state["pending_reinjection_atoms"] = injected
        state["post_compact_at"] = _now_iso()
        if unresolved:   # no-silent-cap：未解析名單留痕
            state["pending_reinjection_unresolved"] = unresolved
        write_state(session_id, state)
    except Exception as e:
        print(f"[#4] post_compact stash error: {e}", file=sys.stderr)

    # PostCompact 的輸出送不進對話 → 不輸出；暫存的內文交給下一個 PostToolBatch
    output_nothing()
