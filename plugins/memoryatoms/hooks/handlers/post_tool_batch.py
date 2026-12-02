"""
handlers/post_tool_batch.py — PostToolBatch hook handler（選配 #4：壓縮後 atom 內文復原 / 注入端）

PostToolBatch：一批（含並行）工具呼叫全解析後觸發一次，於下個 model request 前（CC 2.1.159+；
payload: tool_calls[]；反編譯實證支援 hookSpecificOutput.additionalContext）。

職責：壓縮後卡片內文的補位——SessionStart(compact) 沒送成時，把 PostCompact 暫存的內文「一次性」送出
（SessionStart 送過就只清旗標）；插件點 PostToolBatch 回的話、PreToolUse 沒攔到的提問事後提醒
（wg_ask_gate）併進同一段送出。
收尾類守門的提醒（規則 REMIND_ON_PRIOR_RESULT；判定與送法照 wg_release_rules 檔尾的 RULE_MODE）：這一批改了程式檔，就算出目前欠的
各一行（closing_reminders：等值意圖、改了 MCP 檔、退縮歸屬、收尾檢核、同步、深度檢討、取用稽核）；
收尾那批附知識收割欠項與報告待寫。同一條規則同一個對象同一個 session
只提醒一次（state remind_sent 清單，wg_overview.remind_mark）；Stop 對同一件只留帳、不擋、不續跑（handlers/stop._remind_logged；知識收割例外：同 session 第偶數次判欠照擋）。
**每批都會跑** → idle 路徑必須極輕（讀 flag → early exit）。設計：plans/deep-wobbling-bentley.md。
"""

import sys
from typing import Any, Dict, List, Tuple

from wg_core import (_ensure_state, write_state, output_json, output_nothing, v6_enabled, coding_turn, guard_family_on,
                     write_paths_from_tool, _WRITE_TARGET_UNKNOWN)
from wg_lazy_re import lazy_module
from wg_ups_timeout import check_ups_cancelled
import i18n  # lib/：給人看的提示走語言表
import wg_plugins

_rr = lazy_module("wg_release_rules")   # 提醒一行的寫法（remind_line）；寫碼守門關時這支 handler 用不到，第一次用到才載


def _ask_module() -> Any:
    """提問閘模組（事後提醒與審計）；載不進來 → stderr 一行、回 None（這批的提問提醒停）。"""
    try:
        import wg_ask_gate
        return wg_ask_gate
    except Exception as e:  # noqa: BLE001
        print(i18n.t("hook.post_tool_batch.guardian_ask_ask_gate", etype=type(e).__name__, error=e), file=sys.stderr)
        return None


_SCHEDULED_CAP = 20   # 記下的排程提示最多幾則（新的在後，超過丟最舊的）


def note_scheduled_prompts(state: Dict[str, Any], tool_calls: Any) -> bool:
    """規則 SCHEDULED_PROMPT_NOT_USER：這批有排程工具（CronCreate、ScheduleWakeup）→ 把提示原文記進 state scheduled_prompts，
    之後 UserPromptSubmit 收到一模一樣的字就不當使用者的話（harness_text.mark_scheduled）。回 state 有沒有改。"""
    from harness_text import scheduled_prompts_in
    new = scheduled_prompts_in(tool_calls)
    if not new:
        return False
    kept = [p for p in state.get("scheduled_prompts") or [] if p not in new]
    state["scheduled_prompts"] = (kept + new)[-_SCHEDULED_CAP:]
    return True


CLOSING_TOOL_SUFFIX = "__anti_evasion_report"
HARVEST_SUFFIX = "__knowledge_harvest_report"


def _calls(tool_calls: Any) -> List[Tuple[str, Dict[str, Any]]]:
    out = []
    for c in tool_calls if isinstance(tool_calls, list) else []:
        c = c if isinstance(c, dict) else {}
        inp = c.get("tool_input", c.get("input"))
        out.append((str(c.get("tool_name") or c.get("name") or ""), inp if isinstance(inp, dict) else {}))
    return out


_READ_TOOLS = ("Read",)


def batch_calls(tool_calls: Any, cwd: str) -> List[Dict[str, Any]]:
    """插件點 PostToolBatch 的 tool_calls：這批每個呼叫 {name, file}。file＝Read 讀的檔（tool_input.file_path 原樣），
    或寫到的檔（Edit／Write／NotebookEdit／MultiEdit 的路徑、Bash／PowerShell 判得出的第一個寫入目標，都照 wg_core.write_paths_from_tool）；
    判不出、其他工具是 None。單一呼叫解析出錯只印 stderr，那筆 file 記 None。"""
    out: List[Dict[str, Any]] = []
    for name, inp in _calls(tool_calls):
        file = None
        try:
            if name in _READ_TOOLS:
                file = str(inp.get("file_path") or "") or None
            else:
                known = [p for p in write_paths_from_tool(name, inp, cwd or None) if not p.startswith(_WRITE_TARGET_UNKNOWN)]
                file = known[0] if known else None
        except Exception as e:  # noqa: BLE001
            print(f"[Guardian:Degraded] PostToolBatch tool_calls: {name}: {type(e).__name__}: {e}", file=sys.stderr)
        out.append({"name": name, "file": file})
    return out


def closing_call(name: str) -> bool:
    """收尾那批的認法（規則 CLOSING_CALL_ALL_THREE）：收尾檢核（anti_evasion_report，harvest_items 欄帶著知識收割），
    或分開交的知識收割回報（knowledge_harvest_report）。"""
    return name.endswith(CLOSING_TOOL_SUFFIX) or name.endswith(HARVEST_SUFFIX)


# ─── 收尾類守門的提醒：掛在改程式檔那則工具結果（規則 REMIND_ON_PRIOR_RESULT） ──────────────────────────

_MCP_SEGMENT = "/tools/workflow-guardian-mcp/"
FIX_EQUIV = i18n.t("hook.post_tool_batch.after_last_code_change")
FIX_HOT = i18n.t("hook.post_tool_batch.closing_answer_one_question")
FIX_RELOAD = i18n.t("hook.post_tool_batch.service_must_reloaded_take")
FIX_DEFER = i18n.t("hook.post_tool_batch.closing_do_push_doable")
FIX_CLOSING = i18n.t("hook.post_tool_batch.end_closing_call_anti")
FIX_SYNC = i18n.t("hook.post_tool_batch.closing_report_per_command")
FIX_DPM = i18n.t("hook.post_tool_batch.before_finishing_use_atom")
FIX_AUDIT = i18n.t("hook.post_tool_batch.closing_state_one_line")
FIX_HARVEST = i18n.t("hook.post_tool_batch.write_what_worth_keeping")
FIX_HARVEST_ITEM = i18n.t("hook.post_tool_batch.every_item_harvest_list")
FIX_AEC_PENDING = i18n.t("hook.post_tool_batch.do_atom_write_now")


def closing_reminders(state: Dict[str, Any], sid: str, input_data: Dict[str, Any], config: Dict[str, Any]) -> Tuple[List[str], bool]:
    """這一批之後欠的收尾類守門，各一行（remind_line）→ (要附的行, state 有沒有改)。
    時點：這批改了程式檔（modified_files 的 last_seq 比上次看到的大，state remind_mark[sid]）→ 等值意圖、改了 MCP 檔、退縮歸屬、收尾檢核、同步、深度檢討、取用稽核；
    這批是收尾那批（closing_call）→ 知識收割、收割對帳、報告待寫。
    每條規則每個對象每 session 一次（wg_overview.remind_mark：已送鍵存 state remind_sent 清單，與工具前守門的提醒帳同一份）。判定重用各閘的純函式，不另複製；
    一段判不出只少那一段、浮 stderr。沒有任何時點成立就不做事（idle 極輕）。"""
    own = [m for m in state.get("modified_files") or [] if isinstance(m, dict) and m.get("path")
           and m.get("session_id", sid) == sid]
    marks = state.setdefault("remind_mark", {})
    mark = int(marks.get(sid) or 0)
    top = max([int(m.get("last_seq") or 0) for m in own], default=0)
    changed = False
    if top != mark:
        marks[sid] = top
        changed = True
    calls = _calls(input_data.get("tool_calls"))
    closing = any(closing_call(n) for n, _inp in calls)
    try:
        from wg_code_path import is_code_path
        new_code = [m for m in own if int(m.get("last_seq") or 0) > mark and is_code_path(str(m["path"]), config)]
    except Exception as e:  # noqa: BLE001
        new_code = []
        print(i18n.t("hook.post_tool_batch.guardian_reminder_cannot_tell", etype=type(e).__name__, error=e), file=sys.stderr)
    if not (new_code or closing):
        return [], changed
    from wg_overview import remind_mark   # 提醒帳本只有一份（state remind_sent 清單），與 remind_flush 同一支記法
    lines: List[str] = []
    turn_seq = int(state.get("turn_seq", 0) or 0)
    cwd = str(input_data.get("cwd") or (state.get("session") or {}).get("cwd") or "")

    def say(rule: str, what: str, fix: str, obj: Any = "") -> None:
        if remind_mark(state, rule, obj):
            lines.append(_rr.remind_line(rule, what, fix))

    def part(name: str, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(i18n.t("hook.post_tool_batch.guardian_reminder_could_determined", name=name, etype=type(e).__name__, error=e), file=sys.stderr)

    if new_code:
        part(i18n.t("hook.post_tool_batch.equivalence_intent"), lambda: _equivalence_reminders(state, config, cwd, say))
        if any(_MCP_SEGMENT in str(m["path"]).replace("\\", "/").lower() for m in new_code):
            say("RELOAD_ADVICE_ALREADY_LOADED", i18n.t("hook.post_tool_batch.changed_files_under_tools"), FIX_RELOAD)
        if (config.get("deferral_gate") or {}).get("enabled", True):
            say("DEFERRAL_OF_DOABLE_WORK", i18n.t("hook.post_tool_batch.code_was_changed_turn"), FIX_DEFER)
        part(i18n.t("hook.post_tool_batch.closing_checklist"), lambda: _closing_check_reminder(own, config, say))
        if (config.get("sync_reminder") or {}).get("enabled", True):
            say("SYNC_REMINDER_UNSYNCED", i18n.t("hook.post_tool_batch.session_changed_files", count=len({str(m['path']) for m in own})), FIX_SYNC)
        part(i18n.t("hook.post_tool_batch.deep_review_consumption_audit"), lambda: _postmortem_audit_reminders(state, sid, config, say))
    if closing:
        part(i18n.t("hook.post_tool_batch.knowledge_harvest"), lambda: _closing_batch_reminders(state, sid, own, config, turn_seq, say))
    return lines, changed or bool(lines)


def _equivalence_reminders(state, config, cwd, say) -> None:
    """意圖 refactor／perf（state turn_intent，只由使用者本人的字判）、等值閘開著 → 第一次改程式檔就提醒等值證法與熱路徑那一問。"""
    from wg_overview import _intent_of
    from handlers.stop import _equivalence_on
    intent = _intent_of(state)
    if intent not in ("refactor", "perf") or not _equivalence_on(config, cwd):
        return
    if intent == "refactor":
        say("REFACTOR_NEEDS_EQUIVALENCE", i18n.t("hook.post_tool_batch.intent_refactor_code_changed"), FIX_EQUIV)
    say("PERF_HOT_PATH_NEEDS_MEASURE", i18n.t("hook.post_tool_batch.intent_code_changed", intent=intent), FIX_HOT)


def _closing_check_reminder(own, config, say) -> None:
    from wg_evasion import completion_threshold_met
    if (config.get("aec") or {}).get("scan_report_gate", True) is False:
        return
    if completion_threshold_met("", own, int(config.get("min_files_to_block", 2)), claimed=True):
        say("CLOSING_CHECK_REQUIRED", i18n.t("hook.post_tool_batch.session_touched_core_files"), FIX_CLOSING)


def _postmortem_audit_reminders(state, sid, config, say) -> None:
    from handlers.stop import _audit_pointer_atom_consumption, _dpm_marker, _should_deep_postmortem
    if _should_deep_postmortem(state, config, True) and not _dpm_marker(sid).exists():
        say("DEEP_POSTMORTEM_ON_FAILURE", i18n.t("hook.post_tool_batch.session_has_real_failure"), FIX_DPM)
    if (config.get("atom_audit") or {}).get("enabled", True):
        aa = _audit_pointer_atom_consumption(state)
        if aa:
            prompted = state.setdefault("atom_audit_prompted", [])
            prompted.extend(n for n in aa[1] if n not in prompted)
            say("ATOM_CONSUMPTION_AUDIT", i18n.t("hook.post_tool_batch.injected_pointer_cards_have", aa=i18n.t("hook.post_tool_batch.list_sep").join(aa[1][:3])), FIX_AUDIT, "|".join(sorted(aa[1])[:5]))


def _closing_batch_reminders(state, sid, own, config, turn_seq, say) -> None:
    """收尾那批：知識收割欠不欠、收割對帳待補、收尾檢核把記憶寫入推到之後。"""
    from wg_harvest import harvest_gate_reason, pending_gate_reason
    from wg_release_rules import in_turn, user_turn
    uturn = user_turn(state, turn_seq)
    hv = harvest_gate_reason(state, sid, "", config, own, turn_seq, gate_turn=uturn, claimed=True)
    if hv:
        say("HARVEST_AT_PHASE_DONE", i18n.t("hook.post_tool_batch.phase_completion_has_no"), FIX_HARVEST, uturn)
    hp = pending_gate_reason(state, sid, turn_seq, "", gate_turn=uturn)
    if hp:
        items = (state.get("knowledge_harvest", {}).get(sid) or {}).get("pending", [])[:5]
        say("HARVEST_ITEM_NEEDS_RECEIPT", i18n.t("hook.post_tool_batch.harvest_report_has_items", count=len(items)), FIX_HARVEST_ITEM, "|".join(map(str, items)))
    aec = state.get("anti_evasion_report") or {}
    pending = aec.get("d_pending") or []
    if pending and aec.get("session_id") == sid and in_turn(aec.get("turn_seq"), turn_seq, uturn):
        say("CLOSING_CHECK_MEMORY_NOT_DEFERRED", i18n.t("hook.post_tool_batch.closing_checklist_deferred_memory", count=len(pending)), FIX_AEC_PENDING, aec.get("turn_seq"))


def handle_post_tool_batch(input_data: Dict[str, Any], config: Dict[str, Any]) -> None:
    session_id = input_data.get("session_id", "")
    state = _ensure_state(session_id, input_data, config)
    # 關＝只做 9e476fd0 就有的壓縮後 atom 復原與插件的話；守門家族關（插件版）同樣只做這兩件（提問閘、收尾類提醒不出廠）
    v6 = v6_enabled(config) and guard_family_on(config)
    # 子代理的工具批次（hook 輸入帶 agent_id）：提問的事後提醒、收尾一輪與收尾類提醒都是主 session 的
    sub = bool(input_data.get("agent_id"))
    coding = bool(state) and v6 and not sub and coding_turn(state, config)    # 規則 CODING_TURN_ONLY
    ask = _ask_module() if coding else None
    ask_due = bool(ask) and ask.has_ask_calls(input_data.get("tool_calls"))
    # 排程提示記下來（記憶本體的判斷，守門家族關也照做；子代理建的排程一樣送進這個 session）
    sched_changed = bool(state) and note_scheduled_prompts(state, input_data.get("tool_calls"))
    remind_lines, remind_changed = ([], False)
    if state and v6 and not sub:
        try:
            remind_lines, remind_changed = closing_reminders(state, session_id, input_data, config)
        except Exception as e:  # noqa: BLE001
            print(i18n.t("hook.post_tool_batch.guardian_reminder_closing_type", etype=type(e).__name__, error=e), file=sys.stderr)
    # 插件這一批要附的話：每批都問，沒事的插件回 None（插件的登記表 load_config 時已讀過，這裡不多讀檔）
    plugin_lines = wg_plugins.emit("PostToolBatch", state=state, config=config, session_id=session_id,
                                   input_data=input_data, turn_seq=state.get("turn_seq"),
                                   tool_calls=batch_calls(input_data.get("tool_calls"), str(input_data.get("cwd") or ""))
                                   ) if state else []
    # 規則 UPS_CANCEL_WARN_NEXT_HOOK：這則訊息的注入被 Claude Code 逾時丟掉 → 趁回合還在跑就示警（記憶本體的訊號，守門家族關也照做）
    ups_warn, ups_user_msg = ("", "")
    if state and not sub:
        ups_warn, ups_user_msg = check_ups_cancelled(state, session_id, str(input_data.get("transcript_path") or ""), "post_tool_batch")
    # idle 極輕路徑：pending 皆無、這批也沒有提問立即退出（每批觸發，杜絕常態開銷）
    if not state or not (
        state.get("pending_reinjection") or plugin_lines
        or ask_due or remind_lines or remind_changed or ups_warn or sched_changed
    ):
        output_nothing()
        return

    parts: list = [ups_warn] if ups_warn else []
    try:
        # (1) 壓縮後卡片內文補位（一次性）：主路是 SessionStart(compact) 直接送；它送過（compact_reinjected_at，
        #     規則 COMPACT_REINJECT_AT_SESSION_START）就只清旗標不重送，沒送成才由這裡送 PostCompact 暫存的內文
        if state.get("pending_reinjection"):
            blob = state.get("pending_reinjection_blob", "") or ""
            atoms = state.get("pending_reinjection_atoms", []) or []
            state["pending_reinjection"] = False
            state.pop("pending_reinjection_blob", None)
            state.pop("pending_reinjection_atoms", None)
            # 復原名單 merge 回 injected_atoms（若 SessionStart(compact) 曾清空亦復原；
            # 維持 PostToolUse use 偵測 / Phase 2 效用歸因不中斷）
            if atoms:
                merged = list(dict.fromkeys((state.get("injected_atoms", []) or []) + atoms))
                state["injected_atoms"] = merged
            if blob and not state.get("compact_reinjected_at"):
                parts.append(blob)
                from handlers.post_compact import emit_compact_reinjected
                emit_compact_reinjected(state, config, session_id, atoms)

        # (2) 插件點 PostToolBatch 回的話（與 (1) 合流同一 additionalContext）
        parts.extend(plugin_lines)

        # (3) 提問的事後提醒與審計（PreToolUse 沒處理到的提問）：判不了只寫 stderr，不擋其他段
        if ask_due:
            try:
                parts.extend(ask.batch_lines(session_id, state, input_data.get("tool_calls")))
            except Exception as e:  # noqa: BLE001
                print(i18n.t("hook.post_tool_batch.guardian_ask_post_tool", etype=type(e).__name__, error=e), file=sys.stderr)

        parts.extend(remind_lines)    # (4) 收尾類守門的提醒（REMIND_ON_PRIOR_RESULT）：每規則每對象每 session 一行
        write_state(session_id, state)
    except Exception as e:
        print(f"[#4] post_tool_batch reinject error: {e}", file=sys.stderr)
        output_nothing()
        return

    if not parts:
        output_nothing()
        return

    output_json({
        **({"systemMessage": ups_user_msg} if ups_user_msg else {}),
        "hookSpecificOutput": {
            "hookEventName": "PostToolBatch",
            "additionalContext": "\n\n".join(parts),
        }
    })
