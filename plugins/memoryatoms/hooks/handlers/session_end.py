"""
handlers/session_end.py — SessionEnd hook handler

收尾：DocDrift summary / state cleanup / 驗證暫存清理（ClaudeWork\\t\\，wg_work_temp_cleanup）/ extract worker / user-extract worker /
session evaluator / iteration metrics / oscillation / self-iterate atoms /
wisdom reflect / staging reminder / conflict detection / atom health fix /
review marker / vector reindex / vcs-sync worker spawn（記憶庫上版控）/ memory-server worker spawn（有設記憶伺服器才派；
full 模式先排 job/extract_hint）。有記憶伺服器（RemoteServer）時本機晉升掃描不判晉升、不折票（伺服器是唯一晉升者），其餘照跑。
"""

import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from wg_core import (
    CLAUDE_DIR, CODE_DIR, WORKFLOW_DIR,
    _ensure_state, _now_iso, write_state,
    _atom_debug_error, v6_enabled, guard_family_on,
    get_project_memory_dir, resolve_staging_dir, get_transcript_path,
)
import i18n  # lib/（wg_core 已放進 sys.path）：給人看的提示走語言表
from wg_atoms import (
    _self_iterate_atoms, _trigger_incremental_index,
)
from wg_extraction import _spawn_extract_worker
from wg_session_checks import _detect_atom_conflicts
import wg_plugins
from wg_lazy_re import lazy_module
chain_store = lazy_module("chain_store")   # 連鎖斷路器（守門家族，插件版不出廠）：守門家族開才清它的快照與帳
from wg_recall_miss import detect_recall_misses
from wg_evasion import (
    evaluate_session, flush_outcome_stats,
    _collect_iteration_metrics, _detect_oscillation, _save_oscillation_state,
    _save_review_marker, _tally_session_for_review,
)
from handlers._shared import (
    _cleanup_old_states,
    _maybe_spawn_user_extract_worker,
    DOCDRIFT_AVAILABLE, build_drift_advisory,
)


def _se_sentinel_path(session_id: str):
    # 取 wg_core.WORKFLOW_DIR 即時值（非 import 時綁定）：測試 monkeypatch 後仍生效
    import wg_core
    return wg_core.WORKFLOW_DIR / "se-sentinel" / f"{session_id}.json"


def _se_sentinel_arm(session_id: str) -> None:
    """SessionEnd 開頭 touch 哨兵、結尾清（_se_sentinel_clear）。哨兵殘留＝
    收尾流程未跑完即中斷（harness timeout / 例外）→ 下個 SessionStart 檢殘留
    浮一行告警（比照 UPS 哨兵；可觀測性鐵律：擁擠超時不得靜默）。fail-open。"""
    if not session_id:
        return
    try:
        p = _se_sentinel_path(session_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"at": _now_iso()}, ensure_ascii=False), encoding="utf-8", newline="\n")
    except OSError:
        pass


def _se_sentinel_clear(session_id: str) -> None:
    if not session_id:
        return
    try:
        p = _se_sentinel_path(session_id)
        if p.exists():
            p.unlink()
    except OSError:
        pass


def _extract_hint_msgs(state: Dict[str, Any], transcript_path: Any = None) -> List[Dict[str, Any]]:
    """job/extract_hint 的 msg：state.pending_user_extract（UPS 意圖偵測標為像決策的使用者原話）照回合併成
    {turn, sentences[], assistant_prev?}。句子與回合序號用本機萃取同一套（hooks/user-extract-worker.py 的 candidate_text、
    candidate_turn）：只有使用者自己打的字，貼上的材料、通知、一次性 session 指示都剔掉。
    assistant_prev：逐字稿裡那回合之前助手最後一則文字（worker 的 candidate_assistant_prev：只取文字區塊、去程式碼圍欄、
    前 200 字），同回合多筆取最早那筆的時間；沒有逐字稿或取不到就不帶。工具輸出與其他回合的使用者原話都不進摘要。"""
    import importlib.util
    import wg_core
    from transcript import assistant_texts_with_time
    spec = importlib.util.spec_from_file_location("user_extract_worker", wg_core.CODE_DIR / "hooks" / "user-extract-worker.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    texts = assistant_texts_with_time(transcript_path) if transcript_path else []
    by_turn: Dict[int, List[str]] = {}
    first_cand: Dict[int, Dict[str, Any]] = {}
    for cand in state.get("pending_user_extract") or []:
        text, skip = worker.candidate_text(cand)
        if skip:
            continue
        turn = worker.candidate_turn(cand)
        first_cand.setdefault(turn, cand)
        by_turn.setdefault(turn, []).extend(ln.strip() for ln in text.splitlines() if ln.strip())
    msgs = []
    for turn, lines in sorted(by_turn.items()):
        if not lines:
            continue
        msg: Dict[str, Any] = {"turn": turn, "sentences": lines}
        prev = worker.candidate_assistant_prev(first_cand[turn], texts)
        if prev:
            msg["assistant_prev"] = prev
        msgs.append(msg)
    return msgs


def _hint_policy_fields(proxy: Any, state: Dict[str, Any], session_id: str, transcript_path: Any) -> Dict[str, Any]:
    """受管職能（萃取策略）才有的 extract_hint 選填欄；不受管 → {}。
    evidence：這場動過的證據檔 {stage, path}（lib/extract_evidence.session_evidence，本機萃取同一支），沒命中不放；
    staging_topics：本人既有發想主題檔名（lib/extract_staging.list_topics，新→舊最多 20 個），伺服器拿去讓 L2 沿用同名主題，沒有不放。
    view＝lib/extract_policy 的 load_policy（組織層根＝proxy 接的組織層、專案層＝這場專案的記憶目錄）＋effective_for，
    職能同 hello（proxy._roles）；主題檔所在層＝伺服器回暫存工作時客端寫的那層（proxy._layer_dir(proxy.who())）。
    出錯 stderr 一行回 {}。"""
    fields: Dict[str, Any] = {}
    try:
        from wg_core import find_project_root
        from lib.extract_evidence import session_evidence
        from lib.extract_policy import effective_for, load_policy
        from lib.extract_staging import list_topics
        root = Path(find_project_root(str(proxy.cwd)))
        view = effective_for(load_policy(proxy.identity.org_root, root / ".claude" / "memory"), proxy._roles(session_id))
        if view is None:
            return {}
        stage, rel = session_evidence(view, Path(transcript_path) if transcript_path else None, state, root)
        if stage and rel:
            fields["evidence"] = {"stage": stage, "path": rel}
        memory_dir = proxy._layer_dir(proxy.who())
        topics = list_topics(memory_dir, proxy.identity.user, view.staging_dir) if memory_dir else []
        if topics:
            fields["staging_topics"] = topics
    except Exception as e:  # noqa: BLE001 — 算不出來只少這幾欄，伺服器照 L2 判階段、自取主題名
        print(f"[memory-server] extract policy fields not attached: {type(e).__name__}: {e}", file=sys.stderr)
        return {}
    return fields


def extract_hint_envelopes(proxy: Any, state: Dict[str, Any], session_id: str, transcript_path: Any,
                           config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """記憶伺服器 full 模式要排的 job/extract_hint 信封（一回合一筆）；別的模式、沒開決策萃取 → 空清單。
    事件 id 固定 extract_hint-<session>-<回合>：同場同回合重送（resume 再收尾、下一場開場補送沒收尾的這場）伺服器照 id 去重。
    受管職能時每筆都帶這場的證據 evidence 與本人既有發想主題 staging_topics（_hint_policy_fields；一場算一次），不受管不帶。
    SessionEnd 與 hooks/memory-server-worker.py（補送上一場）共用這支。"""
    if proxy.mode() != "full" or not (config.get("userExtraction") or {}).get("enabled", False):
        return []
    msgs = _extract_hint_msgs(state, transcript_path)
    extra = _hint_policy_fields(proxy, state, session_id, transcript_path) if msgs else {}
    envs = []
    for msg in msgs:
        msg.update(copy.deepcopy(extra))   # 每筆各自一份
        env = proxy.event("job", "extract_hint", msg)
        env["id"] = f"extract_hint-{session_id}-{msg['turn']}"
        envs.append(env)
    return envs


WORKER_ENV = "WG_SESSION_END_WORKER"   # 背景 worker 自己跑本 handler 時帶著：不再派第二層


def _detach_to_worker(input_data: Dict[str, Any]) -> bool:
    """插件版：SessionEnd 預算硬上限 1.5 秒（官方 hooks.md：插件 hook 的 timeout 拉不高），所以只派一支脫離的背景
    worker（hooks/session_end_worker.py）跑下面整段收尾，自己立刻返回。安裝版、worker 自己、派不起來時回 False＝照舊在這裡跑。"""
    import os
    from edition import edition, PLUGIN
    if edition() != PLUGIN or os.environ.get(WORKER_ENV):
        return False
    import subprocess
    import wg_core
    from wg_platform import IS_WINDOWS, no_window_flags, DETACHED_PROCESS
    worker = wg_core.CODE_DIR / "hooks" / "session_end_worker.py"
    try:
        logs = wg_core.CLAUDE_DIR / "Logs"
        logs.mkdir(parents=True, exist_ok=True)
        inbox = wg_core.WORKFLOW_DIR / "se-worker"
        inbox.mkdir(parents=True, exist_ok=True)
        job = inbox / f"{input_data.get('session_id', '') or 'nosession'}-{os.getpid()}.json"
        job.write_text(json.dumps(input_data, ensure_ascii=False), encoding="utf-8", newline="\n")
        env = os.environ.copy()
        env[WORKER_ENV] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if IS_WINDOWS:
            kw = {"creationflags": no_window_flags() | DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        else:
            kw = {"start_new_session": True}
        with open(logs / "session-end-worker.log", "a", encoding="utf-8", newline="\n") as fh:
            subprocess.Popen([sys.executable, str(worker), str(job)], stdin=subprocess.DEVNULL,
                             stdout=fh, stderr=fh, env=env, cwd=str(wg_core.CODE_DIR), close_fds=True, **kw)
        return True
    except Exception as e:   # 派不起來：浮 stderr，退回就地跑（可能被 1.5 秒砍，但不無聲）
        print(i18n.t("hook.session_end.worker_spawn_failed", error=e), file=sys.stderr)
        _atom_debug_error("session_end:spawn_worker", e)
        return False


def handle_session_end(input_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    if _detach_to_worker(input_data):
        return
    session_id = input_data.get("session_id", "")
    state = _ensure_state(session_id, input_data, config)
    if not state:
        sys.exit(0)
        return

    _se_sentinel_arm(session_id)
    v6 = v6_enabled(config)     # 關＝只跑 9e476fd0 就有的收尾
    guard = guard_family_on(config)   # 關（插件版）＝DocDrift 摘要、連鎖斷路器清理不跑；萃取、衝突偵測、向量重建照跑

    state["ended_at"] = _now_iso()
    state["phase"] = "done"

    if guard and DOCDRIFT_AVAILABLE and config.get("docdrift", {}).get("enabled", True):
        try:
            drift_msg = build_drift_advisory(state, config)
            if drift_msg:
                print(f"[Guardian:DocDrift] {drift_msg}", file=sys.stderr)
        except Exception as e:
            _atom_debug_error("session_end:docdrift_advisory", e)

    ue_config = config.get("userExtraction", {})
    if not ue_config.get("enabled", False) and state.get("pending_user_extract"):
        state["pending_user_extract"] = []

    try:
        _cleanup_old_states()
    except Exception as e:
        print(f"SessionEnd cleanup error: {e}", file=sys.stderr)
    if guard:
        chain_store.session_cleanup(session_id)   # 連鎖斷路器：這個 session 的快照；7 天沒動的別 session 快照與連鎖帳（刪不掉浮 stderr）
        # 驗證暫存：%SystemDrive%\ClaudeWork\t\ 底下放超過 work_temp_cleanup.max_age_hours 的子資料夾刪掉；刪了幾個、刪不掉的原因都印
        try:
            import wg_work_temp_cleanup
            for _wt_line in wg_work_temp_cleanup.run(config):
                print(_wt_line, file=sys.stderr)
        except Exception as e:
            print(i18n.t("hook.wg_work_temp_cleanup.error", tag="[Guardian:WorkTemp]", root="ClaudeWork\\t",
                         err=f"{type(e).__name__}: {e}"), file=sys.stderr)

    rc = config.get("response_capture", {})
    # session_end 全文萃取 worker 的唯一下游是 session_end_flush（已停產）；
    # gate 綁 flush.enabled，避免每次 SessionEnd 白燒本機 LLM 30-60s 產出被 DEVNULL 丟棄的結果。
    # failure 萃取走獨立路徑，不受此 gate 影響。
    _sef_enabled = rc.get("session_end_flush", {}).get("enabled", True)
    if rc.get("enabled", True) and _sef_enabled:
        cwd = state.get("session", {}).get("cwd", "")
        tracker = state.get("topic_tracker", {})
        dist = tracker.get("intent_distribution", {})
        intent = max(dist, key=dist.get, default="build") if dist else "build"
        worker_ctx = {
            "session_id": session_id,
            "cwd": cwd,
            "config": config,
            "knowledge_queue": state.get("knowledge_queue", []),
            "session_intent": intent,
            "byte_offset": state.get("extraction_offset", 0),
        }
        pid = _spawn_extract_worker(worker_ctx)
        if pid:
            print(f"extract-worker spawned (pid={pid}, intent={intent})", file=sys.stderr)
        state["extract_worker_pid"] = 0

    # 效用歸因遙測：outcome unknown 比率落 workflow/outcome_stats.jsonl；連續偏高
    # → 寫 advisory marker（SessionStart 讀後注入並清除，同 realm automove 模式）。
    # 防換模型後完成語 regex 失配 → unknown 全吞 → α/β 晉升軌靜默停滯。
    try:
        _ow_advisory = flush_outcome_stats(state, config, session_id)
        if _ow_advisory:
            _ow_marker = WORKFLOW_DIR / "outcome-unknown-advisory.json"
            _ow_marker.write_text(
                json.dumps({"msg": _ow_advisory, "at": _now_iso()}, ensure_ascii=False),
                encoding="utf-8",
            newline="\n")
            print(_ow_advisory, file=sys.stderr)
    except Exception as e:
        _atom_debug_error("session_end:outcome_watch", e)

    worker_spawned = _maybe_spawn_user_extract_worker(session_id, state, config)

    if not worker_spawned and ue_config.get("enabled", False):
        try:
            evaluate_session(session_id, state, config, worker_stats=None)
        except Exception as e:
            _atom_debug_error("session_evaluator_fallback", e)

    mod_count = len(state.get("modified_files", []))
    kq_count = len(state.get("knowledge_queue", []))
    if state.get("sync_pending") and (mod_count > 0 or kq_count > 0):
        print(
            f"Warning: Session ending with unsaved work. "
            f"{mod_count} modified files, {kq_count} knowledge items.",
            file=sys.stderr,
        )

    try:
        metrics = _collect_iteration_metrics(state)
        state["iteration_metrics"] = metrics

        oscillations = _detect_oscillation(state, config)
        if oscillations:
            state["iteration_metrics"]["oscillations"] = oscillations
            for osc in oscillations:
                print(
                    f"Oscillation detected: {osc['atom']} "
                    f"({osc['count']} sessions)",
                    file=sys.stderr,
                )
        _save_oscillation_state(oscillations if oscillations else [], state, config)
        _tally_session_for_review(state)
    except Exception as e:
        print(f"Self-iteration metrics error: {e}", file=sys.stderr)

    vcs_sync_reason = "session_end"
    try:
        try:
            from lib.server_proxy import RemoteServer, get_proxy   # 有記憶伺服器：伺服器是唯一晉升者與折票者，本機只跳過判晉升與折票
            decide = not isinstance(get_proxy(state.get("session", {}).get("cwd", "")), RemoteServer)
        except ImportError as e:   # 載不到客端＝不可能有伺服器：照本機判晉升與折票（同沒設伺服器），說一聲
            print(f"[memory-server] lib.server_proxy not importable ({e}); promotion decided locally", file=sys.stderr)
            decide = True
        si_results = _self_iterate_atoms(state, config, decide=decide)
        if si_results.get("promoted"):
            for p in si_results["promoted"]:
                print(
                    i18n.t("hook.session_end.auto_promoted", t_from="[臨]", t_to="[觀]", atom=p['atom'], count=len(p['items'])),   # [臨]/[觀] 是卡片信心標記，不翻
                    file=sys.stderr,
                )
            vcs_sync_reason = "promotion"
        if si_results.get("archive_candidates"):
            _fr = si_results.get("forget") or {}
            if _fr.get("mode") == "isolated" and _fr.get("forgotten"):
                print(
                    i18n.t("hook.session_end.selective_forget_isolated_stale", count=len(_fr['forgotten'])),
                    file=sys.stderr,
                )
            else:
                # 報告落候選 atom 所屬記憶庫的 _staging（全域候選 → ~/.claude/memory/_staging，
                # 非 cwd 專案庫），故印實際路徑而非相對 "_staging/"。
                for rp in si_results.get("reports") or []:
                    print(
                        i18n.t("hook.session_end.archive_candidates_atoms_low", count=len(si_results['archive_candidates']), rp=rp),
                        file=sys.stderr,
                    )
            # 隔離後的索引／catalog 收尾若失敗，檔已搬走但索引或 catalog 還指著舊位置——
            # 不能無聲吞掉（可觀測性鐵律），逐條浮到 stderr 讓下個 session 看得到。
            for ie in _fr.get("index_errors") or []:
                print(f"Selective-forget index cleanup FAILED: {ie}", file=sys.stderr)
            for ce in _fr.get("catalog_errors") or []:
                print(f"Selective-forget catalog regen FAILED: {ce}", file=sys.stderr)
    except Exception as e:
        print(f"Self-iteration error: {e}", file=sys.stderr)


    try:
        edit_counts = state.get("edit_counts", {})
        if edit_counts:
            reverted = sum(1 for c in edit_counts.values() if c >= 2)
            if reverted > 0:
                print(
                    f"Over-engineering: {reverted}/{len(edit_counts)} files "
                    f"edited 2+ times",
                    file=sys.stderr,
                )
    except Exception as e:
        print(f"Over-engineering metrics error: {e}", file=sys.stderr)


    cwd = state.get("session", {}).get("cwd", "")
    staging_dir = resolve_staging_dir(cwd)

    wg_plugins.emit("SessionEnd", state=state, config=config, session_id=session_id, cwd=cwd, staging_dir=staging_dir,
                    input_data=input_data)

    if staging_dir.exists():
        staging_files = list(staging_dir.glob("*.md"))
        if staging_files:
            print(
                i18n.t("hook.session_end.staging_has_temporary_files", count=len(staging_files)),
                file=sys.stderr,
            )

    try:
        conflict_warnings = _detect_atom_conflicts(state, config)
        if conflict_warnings:
            state["conflict_warnings"] = conflict_warnings
            for cw in conflict_warnings:
                print(
                    f"Conflict: {cw['source']} ↔ {cw['target']} "
                    f"(score={cw['score']})",
                    file=sys.stderr,
                )
    except Exception as e:
        print(f"Conflict detection error: {e}", file=sys.stderr)


    # ── 失念偵測（recall-miss）：本 session 有失敗證據、庫中未注入 atom 的 trigger
    # 卻命中 ≥2 詞 → 落 Logs/recall-miss.jsonl（浮出走 effect-report D 節 + 週健檢黃燈）。
    # 純本地字串比對、fail-open 浮訊號，不阻斷收尾。
    if config.get("recall_miss", {}).get("enabled", True):
        try:
            _rm = detect_recall_misses(session_id, state)
            if _rm:
                _rm_names = ", ".join(r["atom"] for r in _rm[:5])
                print(
                    i18n.t("hook.session_end.recall_miss_atoms_should", count=len(_rm), _rm_names=_rm_names),
                    file=sys.stderr,
                )
        except Exception as e:
            print(f"[recall-miss] error: {e}", file=sys.stderr)
            _atom_debug_error("session_end:recall_miss", e)

    # 規則 READ_FAST_PATH：session 最後幾次 Read 還躺在 read-log（之後沒有非 Read 事件來補帳）→ 這裡補完、檔也清掉
    # （讀檔帳與工具結果體積才算完整；有累積才載 post_tool_use）
    try:
        import wg_read_fast
        if wg_read_fast.pending(session_id):
            from handlers.post_tool_use import replay_read_log
            replay_read_log(state, session_id, config, v6)
    except Exception as e:
        _atom_debug_error("session_end:read_fast_replay", e)

    # ── 工具結果體積：整場 per-tool 次數／總量／最大值聚合成一筆
    # Logs/guard-tool-result-stats.jsonl，per-session 暫存檔聚合後刪。純本地、fail-open。
    try:
        from wg_friction import flush_tool_result_stats
        _trs = flush_tool_result_stats(session_id, state)
        if _trs and _trs.get("oversized_n"):
            print(
                i18n.t("hook.session_end.tool_result_calls_totaling", _trs=_trs['calls'], _trs2=_trs['total_chars'] // 1000, _trs3=_trs['oversized_n'], _trs4=_trs['oversized_chars'] // 1000),
                file=sys.stderr,
            )
    except Exception as e:
        _atom_debug_error("session_end:tool_result_stats", e)

    if state.get("review_due"):
        try:
            print(f"Review marker saved (total={_save_review_marker()})", file=sys.stderr)
        except Exception as e:
            print(f"Review marker save error: {e}", file=sys.stderr)

    write_state(session_id, state)

    modified = state.get("modified_files", [])
    has_atom_changes = any(
        "/memory/" in m.get("path", "").replace("\\", "/")
        and m.get("path", "").endswith(".md")
        for m in modified
    )
    if has_atom_changes:
        _trigger_incremental_index(config)

    # 記憶庫上版控：晉升 sweep／realm 搬移全在上面跑完，這裡只 spawn 一次
    # （同 root 的 worker 以鎖＋dirty 合併請求，分兩次 spawn 只會多一個立刻退出的行程）。
    # reason 標 promotion 時代表本次含晉升改動；worker 不區分流程，只影響 log 與起訖帳。
    try:
        from wg_vcs_sync import spawn_vcs_sync
        _vs_pid = spawn_vcs_sync(session_id, cwd, reason=vcs_sync_reason)
        if _vs_pid:
            print(f"vcs-sync worker spawned (pid={_vs_pid}, reason={vcs_sync_reason})", file=sys.stderr)
    except Exception as e:
        # spawn 失敗絕不能拖垮 SessionEnd；改動留在工作樹，下個 SessionStart advisory 會浮出
        print(i18n.t("hook.session_end.vcs_sync_worker_failed", error=e), file=sys.stderr)

    # 記憶伺服器 full 模式：這場被意圖偵測標為像決策的使用者原話，一回合一筆 job/extract_hint 排進佇列（隨下面那批送出）。
    # 沒設伺服器＝LocalServer，mode() 固定 decide，不送
    try:
        from lib.server_proxy import get_proxy
        _proxy = get_proxy(cwd)
        if _proxy.mode() == "full":
            _transcript = input_data.get("transcript_path") or get_transcript_path(session_id, cwd)
            for _hint in extract_hint_envelopes(_proxy, state, session_id, _transcript, config):
                _proxy.enqueue(_hint)
    except Exception as e:
        print(f"[memory-server] extract hints not queued: {type(e).__name__}: {e}", file=sys.stderr)

    # 記憶伺服器：有設定就派背景行程把事件佇列送一批、拿回信，hello 標 ended=true（沒設定＝LocalServer，不派、不印）
    try:
        from lib.server_proxy import PHASE_END, get_proxy
        _ms_pid = get_proxy(cwd).submit_later(session_id, phase=PHASE_END,
                                              started_at=str((state.get("session") or {}).get("started_at") or ""))
        if _ms_pid:
            print(f"memory-server worker spawned (pid={_ms_pid})", file=sys.stderr)
    except Exception as e:
        print(f"[memory-server] submit worker failed: {type(e).__name__}: {e}", file=sys.stderr)

    # 走到這裡＝收尾完整跑完 → 拆哨兵（timeout 砍掉時到不了這行，哨兵殘留告警）
    _se_sentinel_clear(session_id)

    sys.exit(0)
