"""
handlers/ups_inject.py — UserPromptSubmit injection assemble 段

從 user_prompt_submit.py 拆出。
職責：把 search 段排序後的候選組裝成注入內容：
- hot/cold 分類（cold → 1-line 摘要，injection.cold_lines 開才給、出廠關；向量找到的冷卡，最像這句的那一段語意分數 ≥ vector_search.full_text_min_score 就升成 hot 給全文，規則 VECTOR_CONFIDENT_FULL，寫碼回合不升）
- per-turn budget 硬上限（decide_atom_injection：ok/fallback/skip；塞不下時的印象節錄 injection.budget_fallback 開才給、出廠關）
- 技術卡（injection.tech_card_dirs 的卡）不是開發這則只給一行（wg_core.tech_cards_full）
- trigger 命中但被觸發詞處理表歸成「常見詞」的卡只給一行標題（form trigger_title，規則 TRIGGER_HANDLING_BY_KIND）
- section hints 局部抽取（SECTION_INJECT_THRESHOLD）
- Related-Edge Spreading（max_depth=1）
- ReadHits++ via lib.atom_access + 效用導向晉升提示（Wilson 下界）
- 寫碼回合精簡（規則 CODING_TURN_FULL_ONLY_ON_TRIGGER／POINTER_NO_NAME_ECHO／NO_RESEND_AFTER_RESUME，見 _lean_turn）
"""

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import json as _json_mod
import os
from datetime import datetime

from wg_core import CLAUDE_DIR, coding_turn, log_promotion_audit, _atom_debug_log, _estimate_tokens, v6_enabled
import i18n  # lib/（wg_core 已放進 sys.path）：給人看的提示走語言表
import wg_trigger_handling
from wg_atoms import (
    AtomEntry,
    _strip_atom_for_injection,
    bm25_match,
    spread_related, decide_atom_injection, compute_injection_rank,
    classify_hot_cold, format_cold_inject_line, atom_status_suffix, pointer_path,
    title_echoes_name, any_trigger_hit,
    _strip_atom_for_injection_impression_only,
    SECTION_INJECT_THRESHOLD, _extract_sections,
    _TURN_BUDGET_LIMIT,
    read_atom_text, load_access_cached,
)

# budget skip 連續次數上限：首顆超 budget 不再直接 break（後面可能有塞得下的
# 小顆/impression fallback），連 impression fallback 都塞不下連續 N 次才停。
_BUDGET_SKIP_STREAK_MAX = 2

# injection_log state 條目上限（session 累積、超出裁最舊）——供 Stop 取用端
# 稽核閘（AtomAudit）判定「trigger 命中但僅一行路標注入且未 Read」。
_INJECTION_LOG_CAP = 100

# skip 路標只帶標題前 N 字：路標的用途是「知道有這張、去 Read」，不是把長標題整行塞進 context
_POINTER_TITLE_CAP = 80


# 沒送到使用者那邊的 form：塞不下硬頂、最終裁切整塊丟掉、補位注入關掉被略過的 cold 卡
NOT_DELIVERED_FORMS = frozenset({"dropped", "dropped_trim", "cold_dropped"})

_INJECTION_TURNS_LOG = CLAUDE_DIR / "Logs" / "injection-turns.jsonl"
# 每回合 cards 明細最多留幾張：一回合正常幾十張，超過只留前 N 張並記 cards_truncated（被丟掉的張數），防單行無限長
_TURN_LOG_CARDS_CAP = 60


def _append_injection_turn_log(
    session_id: str, turn_seq: int, records: List[Dict[str, Any]],
    used_tokens: int, config: Dict[str, Any], **extra: Any,
) -> None:
    """每 turn 一行落 Logs/injection-turns.jsonl：{at, session_id, turn_seq, ok, fallback,
    skip, cold, redundant, dropped, used_tokens, limit, cards, ＋extra（最終裁切統計、輸出字元數、
    vector_only＝送出的卡裡只靠向量才找到的張數，只在設了記憶伺服器時記）}。
    cards＝本回合每張卡 [{name, source（trigger／vector／bm25／related…）, form, tokens（估算 tok）}]，不寫 path（不洩本機路徑）；
    超過 _TURN_LOG_CARDS_CAP 張只留前面的，另記 cards_truncated＝丟掉幾張。
    以「最終送達」為準：form 看 form_final（裁切後），沒有就看 form。state 的 injection_log
    會被 cap 裁掉且 session 結束後不易聚合；這份持久紀錄供 memory-effect-report。fail-open。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return  # verify 套件以假 session 跑真 ups_inject，不得污染正式統計
    try:
        counts = {"ok": 0, "fallback": 0, "skip": 0, "cold": 0, "redundant": 0, "seen": 0,
                  "dropped": 0, "pointer_trim": 0, "dropped_trim": 0, "cold_dropped": 0, "tech_line": 0,
                  "trigger_title": 0}
        cards: List[Dict[str, str]] = []
        for r in records:
            f = r.get("form_final") or r.get("form")
            if f in counts:
                counts[f] += 1
            cards.append({"name": str(r.get("name") or ""), "source": str(r.get("source") or ""), "form": str(f or ""),
                          "tokens": int(r.get("tokens") or 0)})
        card_extra: Dict[str, Any] = {"cards": cards[:_TURN_LOG_CARDS_CAP]}
        if len(cards) > _TURN_LOG_CARDS_CAP:
            card_extra["cards_truncated"] = len(cards) - _TURN_LOG_CARDS_CAP
        row = {
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "session_id": session_id,
            "turn_seq": turn_seq,
            **counts,
            "used_tokens": int(used_tokens),
            "limit": int(_TURN_BUDGET_LIMIT),
            **card_extra,
            **extra,
        }
        _INJECTION_TURNS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _INJECTION_TURNS_LOG.open("a", encoding="utf-8") as fh:
            fh.write(_json_mod.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001 — 純遙測，不得影響注入
        _atom_debug_log("BUDGET", f"injection-turns log write error: {e}", config)


_REDUNDANCY_MIN_SHARED_DEFAULT = 3  # 與本 turn 已全文注入者 trigger 精確重疊 ≥N → 同題降節錄


def _redundancy_cfg(config: Dict[str, Any]) -> Tuple[bool, int]:
    rg = ((config or {}).get("injection") or {}).get("redundancy_gate") or {}
    return bool(rg.get("enabled", True)), int(rg.get("min_shared_triggers", _REDUNDANCY_MIN_SHARED_DEFAULT) or 0)


def _norm_triggers(triggers) -> set:
    return {str(t).strip().lower() for t in (triggers or []) if str(t).strip()}


def redundant_with(triggers, full_seen: List[Tuple[str, set]], min_shared: int) -> Optional[str]:
    """同題去冗判定：本 atom 的 trigger 與「本 turn 已全文注入」的某顆精確重疊 ≥ min_shared
    → 回該顆名稱（由它代表本題），否則 None。只比 trigger 精確字串（小寫），不比子字串——
    子字串重疊在泛 trigger（workflow-rules 類）上噪音大；全庫實測精確 ≥3 僅 4 對且皆真同題。"""
    if min_shared <= 0:
        return None
    mine = _norm_triggers(triggers)
    if len(mine) < min_shared:
        return None
    for seen_name, seen_set in full_seen:
        if len(mine & seen_set) >= min_shared:
            return seen_name
    return None


def _vector_confident(sections: Optional[List[Dict]], config: Optional[Dict[str, Any]]) -> bool:
    """規則 VECTOR_CONFIDENT_FULL：這張卡最像這句的那一段，語意分數 ≥ vector_search.full_text_min_score（預設 0.70）。
    sections 由服務照語意分數由高到低排好；沒有分數（舊服務不回 sections）就不升。"""
    if not sections:
        return False
    floor = float(((config or {}).get("vector_search") or {}).get("full_text_min_score", 0.70))
    return float(sections[0].get("score", 0.0)) >= floor


def tech_card_dirs(config: Optional[Dict[str, Any]]) -> Tuple[str, ...]:
    """config injection.tech_card_dirs：技術卡放在哪些資料夾（相對寫法、正斜線；出廠空＝沒有技術卡）。"""
    raw = ((config or {}).get("injection") or {}).get("tech_card_dirs") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(s for s in (str(p).replace("\\", "/").strip("/") for p in raw) if s)


def is_tech_card(atom_path: Path, dirs: Tuple[str, ...]) -> bool:
    """技術卡＝卡檔路徑含 dirs 某一個資料夾（以整段資料夾名比對：`dev` 不會配到 `devops/`）；
    不是開發這則只給一行（見 wg_core.tech_cards_full）。"""
    posix = "/" + Path(atom_path).as_posix().lstrip("/")
    return any(f"/{d}/" in posix for d in dirs)


def _lean_turn(state: Dict[str, Any], config: Dict[str, Any]) -> bool:
    """寫碼回合精簡注入：寫碼守門開、而且這個使用者回合已經是寫碼回合（wg_core.coding_turn：本回合改過程式檔或有判不出目標的寫入；
    prompt 關鍵字判成的寫碼意圖不算）。UPS 的 track_turn_prompts 在注入之前就把新回合的 turn_prompts_seq 往前推，所以使用者
    打字開的第一則永遠不瘦身（上一回合改的碼不算這一回合的）；同一回合排隊進來的後續 prompt，前面已改過碼才瘦身。
    成立時三條規則一起生效，不成立照舊：
    - CODING_TURN_FULL_ONLY_ON_TRIGGER：只有 trigger 命中的卡給整段；bm25／vector／related 命中的一律走一行（不看 hot／cold）。
    - POINTER_NO_NAME_ECHO：一行指標的摘要只是把卡名再寫一次時不重印，只留卡名＋路徑。
    - NO_RESEND_AFTER_RESUME：本 session 最近一次壓縮之後已整段送過的卡，再命中只給一行指回（resume 會清空 injected_atoms，
      但對話還在 context 裡）。
    一行送過的卡照舊進 injected_atoms（搜尋段排除它、失念偵測當它注入過），這則被 trigger 命中時由 _line_upgrades 補回整段。"""
    return v6_enabled(config or {}) and coding_turn(state or {}, config or {})


def _iso_ts(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


_LINE_FORMS = ("cold", "skip", "pointer_trim")   # 只送到一行、內容沒送出的 form


def delivered_forms(state: Dict[str, Any]) -> Dict[str, str]:
    """這個 session 每張卡送到哪一步（injection_log，以最終送達 form_final 為準）：
    "full"＝最近一次壓縮（PreCompact／PostCompact 的時間戳）之後整段送出過（form ok、不是只抽章節）——規則 NO_RESEND_AFTER_RESUME；
    "line"＝只送過一行（cold／skip／pointer_trim）、沒有整段——寫碼回合被 trigger 命中時補整段。整段優先。
    整段送出判不出在壓縮之後（紀錄沒有送出時間、或跟壓縮在同一秒內）不算整段，照常送。"""
    mark = max(_iso_ts(state.get("pre_compact_snapshot")), _iso_ts(state.get("post_compact_at")))
    out: Dict[str, str] = {}
    for rec in state.get("injection_log") or []:
        if not isinstance(rec, dict):
            continue
        name, form = str(rec.get("name") or ""), rec.get("form_final") or rec.get("form")
        at = rec.get("at")
        if form == "ok" and not rec.get("sections") and (not mark or (isinstance(at, (int, float)) and at > mark + 1)):
            out[name] = "full"
        elif form in _LINE_FORMS:
            out.setdefault(name, "line")
    return out


def _line_upgrades(
    matched: List[Tuple[AtomEntry, Path]], all_atoms: List[Tuple[AtomEntry, Path]], already_injected: List[str],
    delivered: Dict[str, str], prompt: str, atom_source: Dict[str, str],
    handling: Optional[Dict[str, Any]] = None, layer_of: Optional[Dict[str, str]] = None,
) -> List[Tuple[AtomEntry, Path]]:
    """CODING_TURN_FULL_ONLY_ON_TRIGGER 的補送：前面只送過一行（還在 injected_atoms，搜尋段不再給它當候選）、這則 trigger 命中的卡
    補回候選、來源記 trigger，排在第一個非 trigger 候選之前（同名取首見，同搜尋段）。改 atom_source（呼叫端傳本地副本）。
    handling（編譯過的觸發詞處理表）有值時，命中詞被歸成常見詞、判不到全文的卡不補（同搜尋段的判定）。"""
    have = {e[0][0] for e in matched}
    already = set(already_injected)
    pl = (prompt or "").lower()
    extra: List[Tuple[AtomEntry, Path]] = []
    for entry in all_atoms:
        name, _rel, triggers = entry[0]
        if name in have or name not in already or delivered.get(name) != "line":
            continue
        have.add(name)
        if any_trigger_hit(triggers, pl):
            if handling and wg_trigger_handling.card_outcome(
                    handling, (layer_of or {}).get(name, "global"), triggers, pl)[0] != wg_trigger_handling.FULL:
                continue
            extra.append(entry)
            atom_source[name] = "trigger"
    if not extra:
        return matched
    i = next((k for k, e in enumerate(matched) if atom_source.get(e[0][0]) != "trigger"), len(matched))
    return matched[:i] + extra + matched[i:]


def _filter_related_by_relevance(
    related_entries: List[Tuple[AtomEntry, Path]], config: Dict[str, Any],
    access_cache: Optional[Dict[str, Dict]] = None,
    prompt: str = "",
    all_entries: Optional[List[AtomEntry]] = None,
) -> Tuple[List[Tuple[AtomEntry, Path]], List[Tuple[str, str]]]:
    """Phase C：related-spread 最小高訊號集裁切（憲法 Context Confusion 對策）。

    related atom 不命中 prompt（純連結擴散）= 最易成 distractor。本閘**只動 related-spread**，
    主迴圈（trigger/bm25/vector 命中 prompt）完全不碰 → 不誤殺 prompt 相關或新 atom。
    規則：① query gate：鄰居還要跟**這一題**沾得上邊——對全池跑 BM25，分數低於
    `related_gate.query_gate_min`（預設 3.5，正式候選門檻 7.0 的一半）的鄰居不擴散
    （以前只看歷史 activation 不看 query，Related 佔曝光 110/206 卻沒有題目相關性）；
    ② skip_demoted：剔除「已證明低效用」者（demote_candidate, n≥min_n；只動證明過的，
    絕不誤殺新/未證 atom）③ 依注入 rank 降序、保留前 max_related（最小集）。
    關閉 / 無 config / 匯入失敗 → 原樣回傳（fail-open）。回 (kept, skipped:[(name,reason)])。
    """
    ig = ((config or {}).get("injection") or {}).get("related_gate") or {}
    if not ig.get("enabled", True) or not related_entries:
        return related_entries, []
    try:
        from lib.atom_access import usefulness_demote_candidate, WILSON_Z_DEFAULT
    except Exception:
        return related_entries, []  # fail-open
    skip_demoted = ig.get("skip_demoted", True)
    max_related = int(ig.get("max_related", 6))
    u = (config or {}).get("usefulness") or {}
    demote_min_n = int(u.get("demote_min_n", 5))
    z = float(u.get("wilson_z", WILSON_Z_DEFAULT))
    demote_lb = float(u.get("demote_lb", 0.35))

    skipped: List[Tuple[str, str]] = []
    # ① query gate（有 prompt 與全池才做；沒有就退回舊行為）
    query_ok: Optional[set] = None
    gate_mode = str(ig.get("query_gate", "bm25"))
    if gate_mode == "bm25" and prompt and all_entries:
        try:
            gate_min = float(ig.get("query_gate_min", 3.5))
            query_ok = {e[0] for e in bm25_match(prompt, all_entries, min_score=gate_min, top_k=200)}
        except Exception:
            query_ok = None  # fail-open：算不出來就不擋

    scored = []
    for entry in related_entries:
        (rname, rel_path, _t), base_dir = entry
        rdir = (base_dir / rel_path).parent if rel_path else (base_dir / "memory")
        if query_ok is not None and rname not in query_ok:
            skipped.append((rname, "no_query_relevance"))
            continue
        if skip_demoted:
            try:
                acc = load_access_cached(rdir / f"{rname}.md", access_cache)
                if usefulness_demote_candidate(acc, demote_lb=demote_lb, min_n=demote_min_n, z=z):
                    skipped.append((rname, "demoted"))
                    continue
            except Exception:
                pass
        scored.append(
            (compute_injection_rank(rname, rdir, config, access_cache), entry, rname)
        )
    scored.sort(key=lambda x: x[0], reverse=True)
    kept = [e for _, e, _ in scored[:max_related]]
    skipped.extend((nm, "min_set_cap") for _, _, nm in scored[max_related:])
    return kept, skipped


def assemble_injection(
    session_id: str,
    state: Dict[str, Any],
    config: Dict[str, Any],
    matched_with_dir: List[Tuple[AtomEntry, Path]],
    all_atoms: List[Tuple[AtomEntry, Path]],
    already_injected: List[str],
    atom_source: Dict[str, str],
    section_hints: Dict[str, List[Dict]],
    lines: List[str],
    caches: Optional[Dict[str, Dict]] = None,
    prompt: str = "",
) -> Tuple[List[str], Dict[str, Path]]:
    """組裝注入內容。mutate state（injected_atoms）/ append lines，
    回傳 (newly_injected, atom_source_dirs)。

    caches：search 段下傳的 {"content", "access"} 讀取快取（None 時自建空 dict，
    函式仍可獨測）——同 atom 本 prompt 只實讀一次。
    prompt：給 Related 擴散的 query gate 用（空字串＝不做 query gate，沿舊行為）；寫碼回合也拿它判一行送過的卡要不要補整段。"""
    newly_injected: List[str] = []
    atom_source_dirs: Dict[str, Path] = {}
    lean = _lean_turn(state, config)
    delivered = delivered_forms(state) if lean else {}
    sent_full = {n for n, k in delivered.items() if k == "full"}
    if lean:
        atom_source = dict(atom_source)
        handling = ((state.get("atom_index") or {}).get("trigger_handling")
                    if wg_trigger_handling.enabled(config or {}) else None)
        layer_of: Dict[str, str] = {}   # 卡名 → 所在層，順序同搜尋段（global、project、org；同名取首見）
        if handling:
            ai = state.get("atom_index") or {}
            for layer_ in ("global", "project", "org"):
                for e_ in ai.get(layer_) or []:
                    layer_of.setdefault(e_[0], layer_)
        matched_with_dir = _line_upgrades(matched_with_dir, all_atoms, already_injected, delivered, prompt, atom_source,
                                          handling=handling, layer_of=layer_of)
    if not matched_with_dir:
        return newly_injected, atom_source_dirs

    content_cache = (caches or {}).get("content")
    if content_cache is None:
        content_cache = {}
    access_cache = (caches or {}).get("access")
    if access_cache is None:
        access_cache = {}

    atom_lines: List[str] = []
    used_tokens = 0
    skip_streak = 0  # 連續 budget skip 計數（達 _BUDGET_SKIP_STREAK_MAX 才 break）
    redundancy_on, redundancy_min = _redundancy_cfg(config)
    # 補位注入開關（出廠都關：預算留給真正命中、能整張送到的卡）。
    # cold_lines：判 cold 的卡給不給 `(cold)` 一行；budget_fallback：全文塞不下時給不給印象節錄。
    inj_cfg = (config or {}).get("injection") or {}
    cold_lines_on = bool(inj_cfg.get("cold_lines", False))
    budget_fallback_on = bool(inj_cfg.get("budget_fallback", False))
    full_seen: List[Tuple[str, set]] = []  # 本 turn 已全文注入 (name, trigger set)，同題去冗比對用
    rescue_pairs: List[Tuple[str, str]] = []  # (atom, 實注入內容) → 救援日誌 watch
    # 本 turn 注入記錄（name/path/source/form/tokens），尾段落 state["injection_log"]。
    # form: ok=全文 / fallback=印象（budget_fallback 開才有） / skip=budget 一行 / cold=cold 一行（cold_lines 開才有）
    #       / dropped=塞不下硬頂；cold_dropped=補位注入關閉時被略過的 cold 卡；tech_line=不是開發這則的技術卡一行；
    #       trigger_title=被觸發詞處理表歸成常見詞的 trigger 命中卡只給一行標題
    inject_records: List[Dict[str, Any]] = []

    _atom_scopes: Dict[str, str] = (state.get("atom_index") or {}).get("scopes") or {}
    stamp = v6_enabled(config or {})          # 送出時間、只抽章節：NO_RESEND_AFTER_RESUME 的帳（寫碼守門關不記，照舊）

    def _record(name_: str, path_: Path, rel_: str, source_: str, form_: str, tokens_: int) -> None:
        """tokens_：這張卡這次的估算 tok（送出的就是送出那塊；dropped 是塞不下的那塊；cold_dropped 沒組區塊記 0）。"""
        rec = {
            "name": name_,
            "path": str(path_),
            "rel": rel_ or f"{name_}.md",
            "source": source_,
            "form": form_,
            "scope": _atom_scopes.get(name_, ""),
            "tokens": int(tokens_),
        }
        if stamp:
            rec["at"] = time.time()
        inject_records.append(rec)

    def _pointer(name_: str, raw_: str, title_: str, path_: Path, tag_: str = "") -> str:
        """一行路標：[Atom:名]（標籤）標題 [Status] (full: Read 路徑)；寫碼回合標題只是卡名再寫一次就不重印（POINTER_NO_NAME_ECHO）。"""
        tail = f"{atom_status_suffix(raw_)} (full: Read {pointer_path(path_)})"
        if lean and title_echoes_name(title_, name_):
            return f"[Atom:{name_}] {tag_}".rstrip() + tail
        return f"[Atom:{name_}] {tag_ + ' ' if tag_ else ''}{title_}{tail}"

    def _push_seen(name_: str, path_: Path, rel_: str, source_: str, related: bool = False) -> bool:
        """NO_RESEND_AFTER_RESUME：前面已整段送過 → 一行指回（form＝seen：不算路標，AtomAudit 不追問）。"""
        tag = i18n.t("hook.ups_inject.related_already_sent_full") if related else i18n.t("hook.ups_inject.already_sent_full_earlier")
        line = f"[Atom:{name_}] {tag} (full: Read {pointer_path(path_)})"
        if _push(line, name_, path_, rel_, source_, "seen"):
            _atom_debug_log("BUDGET", f"atom={name_} source={source_} decision=seen used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                            config)
            return True
        return False

    acct = {"used": 0}  # atom 段實際送出的估算 token（含標頭／路標／cold 行，全部計費）
    # 技術卡（injection.tech_card_dirs）這則只給一行：UPS 判這則不是在開發（wg_core.tech_cards_full 為假）；直接呼叫沒判過＝照舊
    tech_dirs = tech_card_dirs(config) if state.get("tech_cards_full", True) is False else ()

    def _push_line_only(name_: str, path_: Path, rel_: str, source_: str, raw_: str, tag_: str, form_: str,
                        extra_: Optional[Dict[str, Any]] = None) -> None:
        """只送一行標題（form 由呼叫端給：tech_line／trigger_title）：不進 injected_atoms（之後有更強證據的那則照常整段送）、
        不當 related 擴散起點、AtomAudit 不追問。塞不下硬頂記 dropped；extra_ 併進剛記的那筆紀錄。"""
        title_ = _strip_atom_for_injection(raw_).split("\n", 1)[0].strip("# ").strip()[:_POINTER_TITLE_CAP]
        line_ = _pointer(name_, raw_, title_, path_, tag_)
        tok_ = _estimate_tokens(line_)
        if acct["used"] + tok_ > _TURN_BUDGET_LIMIT:
            _record(name_, path_, rel_, source_, "dropped", tok_)
            return
        atom_lines.append(line_)
        acct["used"] += tok_
        _record(name_, path_, rel_, source_, form_, tok_)
        if extra_:
            inject_records[-1].update(extra_)
        _atom_debug_log("BUDGET", f"atom={name_} source={source_} decision={form_} used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                        config)

    def _push(block: str, name_: str, path_: Path, rel_: str, source_: str, form_: str,
              rescue_content: Optional[str] = None, final: bool = True) -> bool:
        """把一段 atom 文字放進輸出並記帳。塞不下 1,200 硬頂 → 不送、回 False；`final=True` 才記 dropped
        （中途嘗試全文／節錄失敗不記，避免同一顆留下 dropped＋skip 兩筆互相矛盾的紀錄）。
        以前 cold 行／skip 路標／標頭都不計費，硬頂形同虛設（離線重播 175 例 133 例超）。"""
        tok = _estimate_tokens(block)
        if acct["used"] + tok > _TURN_BUDGET_LIMIT:
            if final:
                _record(name_, path_, rel_, source_, "dropped", tok)
            _atom_debug_log(
                "BUDGET",
                i18n.t("hook.ups_inject.atom_source_form_tokens", name_=name_, source_=source_, form_=form_, tok=tok, final='dropped' if final else 'no_fit', acct=acct['used'], _TURN_BUDGET_LIMIT=_TURN_BUDGET_LIMIT),
                config,
            )
            return False
        atom_lines.append(block)
        newly_injected.append(name_)
        acct["used"] += tok
        _record(name_, path_, rel_, source_, form_, tok)
        if rescue_content:
            rescue_pairs.append((name_, rescue_content))
        return True

    title_map = (caches or {}).get("trigger_title") or {}   # 搜尋段判成「只送標題」的 trigger 命中卡

    for (name, rel_path, triggers), base_dir in matched_with_dir:
        atom_path = (base_dir / rel_path) if rel_path else (base_dir / "memory" / f"{name}.md")
        if not atom_path.exists():
            continue
        atom_source_dirs[name] = atom_path.parent
        raw_content = read_atom_text(atom_path, content_cache)
        if raw_content is None:
            continue

        source = atom_source.get(name, "vector")
        if name in sent_full:
            _push_seen(name, atom_path, rel_path, source)
            continue
        if tech_dirs and is_tech_card(atom_path, tech_dirs):
            _push_line_only(name, atom_path, rel_path, source, raw_content,
                            i18n.t("hook.ups_inject.tech_card_tag"), "tech_line")
            continue
        if source == "trigger" and name in title_map:
            _push_line_only(name, atom_path, rel_path, source, raw_content,
                            i18n.t("hook.ups_inject.trigger_title_tag", term=title_map[name]["term"]), "trigger_title",
                            {"trigger_kind": title_map[name]["kind"], "trigger_term": title_map[name]["term"]})
            continue
        # CODING_TURN_FULL_ONLY_ON_TRIGGER：寫碼回合只有 trigger 命中算 hot，其餘一律走一行
        # 平常 hot＝字打中（trigger／bm25）；vector 要靠下面的 VECTOR_CONFIDENT_FULL 才給全文
        classification = ("cold" if lean and source != "trigger"
                          else classify_hot_cold(source))
        # VECTOR_CONFIDENT_FULL：向量很有把握的冷卡也給全文；寫碼回合照舊一行
        if classification == "cold" and not lean and source == "vector" and _vector_confident(section_hints.get(name), config):
            classification = "hot"

        if classification == "cold":
            if not cold_lines_on:
                _record(name, atom_path, rel_path, source, "cold_dropped", 0)
                _atom_debug_log("BUDGET", f"atom={name} source={source} decision=cold_dropped (injection.cold_lines off)", config)
                continue
            cold_line = format_cold_inject_line(name, raw_content, rel_path, atom_path, drop_name_echo=lean)
            if _push(cold_line, name, atom_path, rel_path, source, "cold"):
                _atom_debug_log(
                    "BUDGET",
                    f"atom={name} source={source} classification=cold (1-line) used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                    config,
                )
            continue

        # 同題去冗：與本 turn 已全文注入者 trigger 重疊 ≥N → 只送表頭＋知識前兩句（節錄），
        # 註明由誰代表本題。不整張丟（精確度 > 省 token），但不重複講同一件事。
        if redundancy_on:
            covered_by = redundant_with(triggers, full_seen, redundancy_min)
            if covered_by:
                excerpt = _strip_atom_for_injection_impression_only(raw_content)
                block = i18n.t("hook.ups_inject.atom_same_topic_excerpt", name=name, covered_by=covered_by, excerpt=excerpt)
                if acct["used"] + _estimate_tokens(block) <= _TURN_BUDGET_LIMIT:
                    _push(block, name, atom_path, rel_path, source, "redundant", rescue_content=excerpt)
                    _atom_debug_log(
                        "REDUNDANCY",
                        f"atom={name} covered_by={covered_by} form=excerpt used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                        config,
                    )
                    continue
                # 連節錄都塞不下 → 落到下方一般 budget 三態（會 skip 成一行路標）

        content = _strip_atom_for_injection(raw_content)
        content_tokens = _estimate_tokens(content)

        sectioned = False
        if name in section_hints and content_tokens > SECTION_INJECT_THRESHOLD:
            extracted = _extract_sections(content, section_hints[name])
            if extracted is not None:
                content = extracted
                sectioned = True

        # 三態決策以「含標頭的完整區塊」為準：先試全文，塞不下再試印象式節錄（budget_fallback 開才試），都不行才路標。
        # decide_atom_injection 只算內文；標頭幾個 token 曾讓 1,199 tok 的內文被判 ok 卻在 _push 破頂，
        # 直接退成路標、丟掉可送的節錄（Codex #8 反例）。
        header_tok = _estimate_tokens(f"[Atom:{name}] (budget fallback)\n")
        decision, inject_content, _consumed = decide_atom_injection(
            raw_content, content, acct["used"] + header_tok
        )
        attempts = []
        if decision == "ok":
            attempts.append(("ok", f"[Atom:{name}]\n{inject_content}", inject_content))
            fb = _strip_atom_for_injection_impression_only(raw_content) if budget_fallback_on else ""
            if fb and _estimate_tokens(fb) < _estimate_tokens(inject_content):
                attempts.append(("fallback", f"[Atom:{name}] (budget fallback)\n{fb}", fb))
        elif decision == "fallback" and budget_fallback_on:
            attempts.append(("fallback", f"[Atom:{name}] (budget fallback)\n{inject_content}", inject_content))
        pushed = False
        for form, block, rescue_txt in attempts:
            if _push(block, name, atom_path, rel_path, source, form, rescue_content=rescue_txt, final=False):
                pushed = True
                skip_streak = 0
                if sectioned and stamp:
                    inject_records[-1]["sections"] = True   # 只送了命中的章節：不算整段送過
                if form == "ok":
                    full_seen.append((name, _norm_triggers(triggers)))
                _atom_debug_log(
                    "BUDGET",
                    f"atom={name} source={source} decision={form} used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                    config,
                )
                break
        if pushed:
            continue

        # skip（連 impression fallback 都塞不下、或加上標頭就破頂）→ 1-line 路標後 continue：
        # 排序偏後仍可能有塞得下的小顆；連續 skip/dropped 達上限才視為 budget 真枯竭。
        first_line = content.split("\n", 1)[0].strip("# ").strip()[:_POINTER_TITLE_CAP]
        pointer = _pointer(name, raw_content, first_line, atom_path)
        skip_streak += 1
        if _push(pointer, name, atom_path, rel_path, source, "skip"):
            _atom_debug_log(
                "BUDGET",
                f"atom={name} source={source} decision=skip streak={skip_streak} used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                config,
            )
        if skip_streak >= _BUDGET_SKIP_STREAK_MAX:
            break

    # Related-Edge Spreading（+ Phase C 最小高訊號集裁切：剔除已證明低效用、依 rank 保留前 N）
    # 深度由 config injection.related_depth 控制（預設 1；0＝關閉），對齊評估器據此做關閉／現況對照。
    related_depth = int(((config or {}).get("injection") or {}).get("related_depth", 1))
    related_entries = spread_related(
        set(newly_injected), all_atoms, already_injected, max_depth=related_depth,
        content_cache=content_cache,
    ) if related_depth > 0 else []
    related_entries, related_skipped = _filter_related_by_relevance(
        related_entries, config, access_cache=access_cache,
        prompt=prompt, all_entries=[e[0] for e in all_atoms])
    for _sk_name, _sk_reason in related_skipped:
        _atom_debug_log("RELEVANCE", f"atom={_sk_name}(related) skipped={_sk_reason}", config)
    skip_streak = 0
    for (rname, rel_path, _triggers), base_dir in related_entries:
        if rname in newly_injected:
            continue
        rpath = (base_dir / rel_path) if rel_path else (base_dir / "memory" / f"{rname}.md")
        if not rpath.exists():
            continue
        atom_source_dirs[rname] = rpath.parent
        raw_content = read_atom_text(rpath, content_cache)
        if raw_content is None:
            continue
        if rname in sent_full:
            _push_seen(rname, rpath, rel_path, "related", related=True)
            continue
        if tech_dirs and is_tech_card(rpath, tech_dirs):    # related 本就低確信：技術卡這則連一行都不給
            _record(rname, rpath, rel_path, "related", "cold_dropped", 0)
            _atom_debug_log("BUDGET", f"atom={rname}(related) decision=cold_dropped (technical card, not a development turn)",
                            config)
            continue
        related_classification = "cold" if lean else classify_hot_cold("related")
        if related_classification == "cold":
            if not cold_lines_on:
                _record(rname, rpath, rel_path, "related", "cold_dropped", 0)
                _atom_debug_log("BUDGET", f"atom={rname}(related) decision=cold_dropped (injection.cold_lines off)", config)
                continue
            cold_line = format_cold_inject_line(rname, raw_content, rel_path, rpath, drop_name_echo=lean)
            cold_line = cold_line.replace(f"[Atom:{rname}] (cold)", f"[Atom:{rname}] (related, cold)", 1)
            if _push(cold_line, rname, rpath, rel_path, "related", "cold"):
                _atom_debug_log(
                    "BUDGET",
                    f"atom={rname}(related) classification=cold (1-line) used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                    config,
                )
            continue

        content = _strip_atom_for_injection(raw_content)
        header_tok = _estimate_tokens(f"[Atom:{rname}] (related, budget fallback)\n")
        decision, inject_content, _consumed = decide_atom_injection(
            raw_content, content, acct["used"] + header_tok
        )
        attempts = []
        if decision == "ok":
            attempts.append(("ok", f"[Atom:{rname}] (related)\n{inject_content}", inject_content))
            fb = _strip_atom_for_injection_impression_only(raw_content) if budget_fallback_on else ""
            if fb and _estimate_tokens(fb) < _estimate_tokens(inject_content):
                attempts.append(("fallback", f"[Atom:{rname}] (related, budget fallback)\n{fb}", fb))
        elif decision == "fallback" and budget_fallback_on:
            attempts.append(("fallback", f"[Atom:{rname}] (related, budget fallback)\n{inject_content}", inject_content))
        pushed = False
        for form, block, rescue_txt in attempts:
            if _push(block, rname, rpath, rel_path, "related", form, rescue_content=rescue_txt, final=False):
                pushed = True
                skip_streak = 0
                _atom_debug_log(
                    "BUDGET",
                    f"atom={rname}(related) classification=hot decision={form} used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                    config,
                )
                break
        if pushed:
            continue
        first_line = content.split("\n", 1)[0].strip("# ").strip()[:_POINTER_TITLE_CAP]
        pointer = _pointer(rname, raw_content, first_line, rpath, "(related)")
        skip_streak += 1
        if _push(pointer, rname, rpath, rel_path, "related", "skip"):
            _atom_debug_log(
                "BUDGET",
                f"atom={rname}(related) classification=hot decision=skip streak={skip_streak} used={acct['used']}/{_TURN_BUDGET_LIMIT}",
                config,
            )
        if skip_streak >= _BUDGET_SKIP_STREAK_MAX:
            break

    if atom_lines:
        lines.extend(atom_lines)
        merged = already_injected + newly_injected
        state["injected_atoms"] = list(dict.fromkeys(merged)) if lean else merged   # 補整段的卡已在名單裡
        # 取用端稽核資料面：session 累積注入記錄（含 source/form），Stop AtomAudit
        # 閘據此判定「trigger 命中但僅一行路標且未 Read」。turn_seq 在 UPS 收尾才
        # +1（user_prompt_submit 尾段），此處先 +1 對齊「本 turn」序號。
        cur_turn = int(state.get("turn_seq", 0)) + 1
        for rec in inject_records:
            rec["turn_seq"] = cur_turn
        inj_log = state.setdefault("injection_log", [])
        inj_log.extend(inject_records)
        if len(inj_log) > _INJECTION_LOG_CAP:
            state["injection_log"] = inj_log[-_INJECTION_LOG_CAP:]
        if rescue_pairs:
            try:
                from wg_rescue import record_rescue_watch
                record_rescue_watch(state, rescue_pairs)
            except Exception as e:
                _atom_debug_log("RESCUE", f"watch record error: {e}", config)
    # 曝光（ReadHits）、回合注入 log、送達名單 → 等最終裁切後由 reconcile_injection_after_trim
    # 以「實際送出」提交；這裡只留待結算資料（記錄物件與 injection_log 共用，結算時就地改 form_final）。
    if inject_records:
        pending = {
            "turn": int(state.get("turn_seq", 0)) + 1,
            "records": inject_records,
            "used_tokens": acct["used"],
        }
        from wg_atoms_vector import server_configured   # 只給記憶伺服器看的記帳：沒設伺服器不記（回合 log 形狀同沒有本機制時）
        if server_configured(str((state.get("session") or {}).get("cwd") or "") or None):
            pending["vector_only"] = list((caches or {}).get("vector_only") or [])   # 搜尋段算的「只靠向量才找到」的卡名
        state["_turn_inject_pending"] = pending

    return newly_injected, atom_source_dirs


_ATOM_HEAD_RE = re.compile(r"^\[Atom:(\S+)\]")


def reconcile_injection_after_trim(
    session_id: str, state: Dict[str, Any], config: Dict[str, Any], final_lines: List[str],
) -> List[str]:
    """最終送達提交：對照裁切後真正要送出的 lines，修正本 turn 的注入記帳。

    - 被 _truncate_context_by_activation 整塊丟掉的 atom → form_final=dropped_trim，
      從 injected_atoms 移除（下輪還能再注）、rescue watch 撤掉它的 token、不計曝光。
    - 被降成一行指標的 → form_final=pointer_trim（仍算送達，但只是路標）。
    - 其餘 → form_final=form。
    - 曝光（ReadHits）只對實際送出者計；回合 log 帶最終統計與輸出字元數。
    回傳「實際送出」的本 turn atom 名單，供 turn_injected（Stop 效用歸因分母）。
    沒有待結算資料（本 turn 無注入）→ 回 []。fail-open。
    """
    pending = state.pop("_turn_inject_pending", None)
    if not pending:
        return []
    records: List[Dict[str, Any]] = pending.get("records") or []
    if not records:
        return []
    try:
        final_form: Dict[str, str] = {}
        for entry in final_lines or []:
            m = _ATOM_HEAD_RE.match(entry or "")
            if not m:
                continue
            head = entry.split("\n", 1)[0]
            final_form[m.group(1)] = "pointer_trim" if " (truncated) Read " in head else "kept"

        survivors: List[str] = []
        dropped: List[str] = []
        for rec in records:
            name = rec.get("name", "")
            if rec.get("form") == "dropped":
                rec["form_final"] = "dropped"
                continue
            ff = final_form.get(name)
            if ff is None:
                rec["form_final"] = "dropped_trim"
                dropped.append(name)
            elif ff == "pointer_trim":
                rec["form_final"] = "pointer_trim"
                survivors.append(name)
            else:
                rec["form_final"] = rec.get("form", "")
                survivors.append(name)

        pointer_trimmed = [r.get("name", "") for r in records if r.get("form_final") == "pointer_trim"]
        if dropped:
            drop_set = set(dropped)
            state["injected_atoms"] = [n for n in (state.get("injected_atoms") or []) if n not in drop_set]
        # rescue watch 只能留「真的送出過的內容」的 token：整塊丟掉的、降成指標的（全文沒送出）都撤，
        # 否則後續工具碰到沒送出的 token 也會被記成採用證據（Codex #8 反例）。
        unwatch = set(dropped) | set(pointer_trimmed)
        if unwatch:
            watch = state.get("rescue_watch") or {}
            for key in [k for k, v in watch.items() if str(v).split("\t", 1)[0] in unwatch]:
                watch.pop(key, None)
            _atom_debug_log(
                "BUDGET",
                i18n.t("hook.ups_inject.final_trim_reconciled_dropped", dropped=dropped, pointer_trimmed=pointer_trimmed),
                config,
            )

        _emit_usefulness_hints(config, [r for r in records if r.get("name") in set(survivors)])
        out_chars = len("\n".join(final_lines or []))
        # 只靠向量才找到的卡（觸發詞與 BM25 都沒命中）真的送出了幾張：兩週後回頭判語意搜尋值不值它的耗時
        # 沒設記憶伺服器（pending 沒這鍵）不記這欄
        extra = ({"vector_only": len(set(pending["vector_only"]) & set(survivors))} if "vector_only" in pending else {})
        _append_injection_turn_log(
            session_id, int(pending.get("turn", 0)), records, int(pending.get("used_tokens", 0)),
            config, out_chars=out_chars, delivered=len(survivors), **extra,
        )
        return survivors
    except Exception as e:  # noqa: BLE001 — 記帳不得影響注入輸出
        _atom_debug_log("BUDGET", f"reconcile error (fail-open): {e}", config)
        return [r.get("name", "") for r in records if r.get("form") != "dropped"]


def _emit_usefulness_hints(config: Dict[str, Any], delivered_records: List[Dict[str, Any]]) -> None:
    """曝光記帳：每顆「實際送出」的 atom ReadHits++（走 lib.atom_access funnel）。

    ReadHits 是純曝光計數、不進晉升；晉升由 SessionEnd 程式化路徑（Wilson 效用軌）執行。
    以記錄裡的 path 計，所以 Related 專有候選也會記曝光（以前只掃 matched_with_dir 漏掉它們）。
    以前這裡還會對「接近升門」的 atom 寫一列 `hint` 稽核——90 天 1,286/1,372 列全是它、
    沒有任何業務讀者，已停寫；健檢的管線活性改看 log_promotion_heartbeat。
    """
    try:
        from lib.atom_access import increment_read_hits
    except ImportError:
        return
    seen: set = set()
    for rec in delivered_records:
        path_str = rec.get("path", "")
        if not path_str or path_str in seen:
            continue
        seen.add(path_str)
        apath = Path(path_str)
        if apath.exists():
            try:
                increment_read_hits(apath, source="hook:atom-inject")
            except (OSError, ValueError):
                pass
