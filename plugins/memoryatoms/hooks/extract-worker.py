#!/usr/bin/env python3
"""Extraction worker for response capture.

Spawned by workflow-guardian.py as a detached subprocess.
Three modes:
  - SessionEnd (default): full transcript extraction
  - per_turn: incremental extraction from byte_offset, lighter, writes back to state
  - failure: failure-pattern extraction triggered by user complaints, writes to failure atoms

Reads context from stdin (JSON), outputs results to stdout (JSON).
Survives hook timeout — runs about a minute on an entry-level GPU.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

# ─── Import centralized paths from wg_core (V5: wg_paths merged into wg_core) ─
_HOOKS_DIR = str(Path(__file__).resolve().parent)   # 本檔所在的 hooks/（不用 Path.home()）
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)

from wg_core import vector_service_port  # noqa: E402
from wg_core import (
    cwd_to_project_slug,
    get_transcript_path,
    resolve_failures_dir,
    CLAUDE_DIR,
    CODE_DIR,
)
from wg_extraction import classify_extracted_item

import i18n  # lib/：給人看的提示走語言表
# route failure atom writes through atom_io funnel
_LIB_PARENT = str(Path(__file__).resolve().parents[1])
if _LIB_PARENT not in sys.path:
    sys.path.insert(0, _LIB_PARENT)
from lib.atom_io import narrative_date_error, write_atom, write_raw, write_sensitive_pending  # noqa: E402
from lib.atom_spec import slugify  # noqa: E402
from lib.auto_write_gate import (  # noqa: E402  自動寫卡閘：落點層在不在、觸發詞乾不乾淨（單一來源）
    LAYER_NONE, LAYER_ROOT, auto_write_layer, check as auto_write_check, no_layer_line,
)
from lib.identity import current_user  # noqa: E402
from lib.sensitive_gate import sensitive_words, write_fields_text  # noqa: E402

WORKFLOW_DIR = CLAUDE_DIR / "workflow"

# ─── Import shared core from lib/ ───────────────────────────────────────────
_CLAUDE_ROOT = str(Path(__file__).resolve().parents[1])   # 程式碼用本檔位置，CLAUDE_DIR 只定位資料
if _CLAUDE_ROOT not in sys.path:
    sys.path.insert(0, _CLAUDE_ROOT)

from lib.state_rmw import update_state_locked
from lib.transcript import parse_record, assistant_text_blocks
from lib.ollama_extract_core import (
    _call_ollama,
    _parse_llm_response,
    _dedup_items,
    _word_overlap_score,
    _atom_debug_log,
    _atom_debug_error,
    _estimate_tokens,
    ack_then_clear,
    VALID_TYPES,
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def _empty_result() -> Dict[str, Any]:
    return {
        "extracted_items": [],
        "cross_session_observations": [],
        "aggregation_suggestions": [],
    }


# ─── Transcript helpers ──────────────────────────────────────────────────────


def _read_assistant_segments(
    transcript_path: Path, max_chars: int = 20000, byte_offset: int = 0
) -> tuple:
    """Read assistant text blocks from JSONL transcript, keeping each block's origin.

    Returns (segments: list[{"text", "uuid", "ts"}], final_byte_offset: int).
    `uuid`/`ts` are the transcript record's own `uuid`/`timestamp` fields (stable
    identifiers; a line number would be wrong after a byte_offset seek, so none
    is derived). Missing fields stay "" — callers must treat that as "no source".
    When byte_offset > 0, seeks to that position first (incremental read).
    """
    segments = []
    total = 0
    final_offset = byte_offset
    try:
        with open(transcript_path, "r", encoding="utf-8") as f:
            if byte_offset > 0:
                f.seek(byte_offset)
            # readline() 而非 for-in：文字檔在 for 迭代中 f.tell() 會拋
            # 「telling position disabled by next() call」，原本 max_chars 中斷後
            # final_offset 永遠退回傳入值（per_turn 增量讀每次重讀同一段）。
            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                obj = parse_record(raw_line)
                if obj is None:
                    continue
                uuid = str(obj.get("uuid") or "")
                ts = str(obj.get("timestamp") or "")
                for t in assistant_text_blocks(obj, min_chars=31):
                    segments.append({"text": t, "uuid": uuid, "ts": ts})
                    total += len(t)
                if total >= max_chars:
                    break
            final_offset = f.tell()
    except (OSError, UnicodeDecodeError) as e:
        _atom_debug_error("extract_worker:transcript_read", e)
        pass
    return segments, final_offset


def _extract_all_assistant_texts(
    transcript_path: Path, max_chars: int = 20000, byte_offset: int = 0
) -> tuple:
    """Text-only view of _read_assistant_segments: (texts: list[str], final_byte_offset)."""
    segments, final_offset = _read_assistant_segments(
        transcript_path, max_chars=max_chars, byte_offset=byte_offset)
    return [s["text"] for s in segments], final_offset


# ─── Failure provenance（萃取項 → 來源訊息對回） ───────────────────────────────
#
# LLM 回的失敗項不帶出處；這裡用注入端同一把 extract_distinctive_tokens 把每項
# 對回「LLM 實際看到的那幾段」中重疊最大的段，取該段 transcript 紀錄的 uuid 當
# 來源。對不回就不寫來源（禁止補造）；由骨架端明示「未對回原句」。

_SEGMENT_SEP = "\n---\n"
_SRC_MIN_SHARED = 3        # 至少共享 3 個識別 token（單一 bigram 巧合太多）
_SRC_MIN_RATIO = 0.20      # 且覆蓋萃取項 token 的 20%（短段偶中長項不算）
_SRC_MAX_PER_ITEM = 2      # 跨段結論最多引兩段
_SRC_SECONDARY_RATIO = 0.5  # 第二來源的重疊數須達最佳段的一半，否則只是同話題殘影


def _visible_segments(segments: List[dict], limit: int) -> List[tuple]:
    """依 run_extraction 的 combined[:limit] 切法，還原每段實際進 prompt 的部分。

    Returns [(segment, visible_text)]；完全被截掉的段不列（LLM 沒看過，不可當來源）。
    """
    out = []
    used = 0
    for i, seg in enumerate(segments):
        if i:
            used += len(_SEGMENT_SEP)
        if used >= limit:
            break
        text = seg.get("text", "")
        vis = text[:limit - used]
        used += len(text)
        if vis.strip():
            out.append((seg, vis))
    return out


def _match_failure_sources(content: str, visible: List[tuple]) -> List[str]:
    """回傳與 content 重疊達門檻的段的 uuid（重疊多者在前，去重，最多 _SRC_MAX_PER_ITEM）。"""
    try:
        from wg_atoms import extract_distinctive_tokens
    except Exception as e:  # noqa: BLE001 — 對不回＝無來源，不擋寫入
        _atom_debug_error("failure_provenance:import", e)
        return []
    item_toks = extract_distinctive_tokens(content)
    if not item_toks:
        return []
    scored = []
    for seg, vis in visible:
        uuid = seg.get("uuid", "")
        if not uuid:
            continue
        shared = len(item_toks & extract_distinctive_tokens(vis))
        if shared >= _SRC_MIN_SHARED and shared / len(item_toks) >= _SRC_MIN_RATIO:
            scored.append((shared, uuid))
    scored.sort(key=lambda x: x[0], reverse=True)
    uuids: List[str] = []
    for shared, u in scored:
        if uuids and shared < scored[0][0] * _SRC_SECONDARY_RATIO:
            break
        if u not in uuids:
            uuids.append(u)
    return uuids[:_SRC_MAX_PER_ITEM]


def _attach_failure_sources(
    items: List[dict], segments: List[dict], session_id: str, limit: int,
    config: dict = None,
) -> None:
    """就地為每個失敗項補 `sources`（["{sid8}#{uuid8}", …]，對不回為 []）與 `source_session`。"""
    visible = _visible_segments(segments, limit)
    sid8 = (session_id or "")[:8]
    prefix = f"{sid8}#" if sid8 else ""
    for it in items:
        uuids = _match_failure_sources(it.get("content", ""), visible)
        it["sources"] = [f"{prefix}{u[:8]}" for u in uuids]
        it["source_session"] = sid8
        if not uuids:
            _atom_debug_log(
                "failure_provenance",
                f"unresolved source ({len(visible)} visible segments): "
                f"{it.get('content', '')[:80]}",
                config,
            )


# ─── Prompt templates ─────────────────────────────────────────────────────────

_SYSTEM_CONTEXT = (
    i18n.t("hook.extract_worker.you_are_knowledge_extractor")
)

_FORMAT_SPEC = (
    i18n.t("hook.extract_worker.output_json_array_content")
)

_RULES_COMMON = (
    i18n.t("hook.extract_worker.rules_extract_only_concrete")
)

_PROMPT_TEMPLATES = {
    "build": (
        _SYSTEM_CONTEXT
        + i18n.t("hook.extract_worker.session_type_development_build")
        + _FORMAT_SPEC + _RULES_COMMON
        + i18n.t("hook.extract_worker.session_text_json")
    ),
    "debug": (
        _SYSTEM_CONTEXT
        + i18n.t("hook.extract_worker.session_type_debugging_focus")
        + _FORMAT_SPEC + _RULES_COMMON
        + i18n.t("hook.extract_worker.session_text_json")
    ),
    "design": (
        _SYSTEM_CONTEXT
        + i18n.t("hook.extract_worker.session_type_design_focus")
        + _FORMAT_SPEC + _RULES_COMMON
        + i18n.t("hook.extract_worker.session_text_json")
    ),
}

_FAILURE_PROMPT = (
    i18n.t("hook.extract_worker.you_are_failure_pattern")
)

VALID_FAILURE_TYPES = ("env", "assumption", "silent", "cognitive")


def _build_prompt(intent: str, text: str, existing_items: List[dict] = None) -> str:
    template = _PROMPT_TEMPLATES.get(intent, _PROMPT_TEMPLATES["build"])
    prompt = template.replace("{text}", text[:4000])
    # Removed pre-filter dedup injection (was ~200 tok/call).
    # Post-filter _dedup_items() at threshold=0.65 is sufficient to catch duplicates.
    return prompt


# ─── Pattern aggregation ──────────────────────────────────────────────────────


def _check_trigger_overlap(items: List[dict]) -> List[dict]:
    """Check for overlapping topics among extracted items (n<=5, O(n^2) ok)."""
    suggestions = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            ca = items[i].get("content", "")
            cb = items[j].get("content", "")
            score = _word_overlap_score(ca, cb)
            if score > 0.40:
                suggestions.append({
                    "item_a": ca,
                    "item_b": cb,
                    "overlap_score": round(score, 2),
                })
    return suggestions


# ─── Cross-session observation ────────────────────────────────────────────────


def _cross_session_search(
    items: List[dict], session_id: str, config: Dict[str, Any]
) -> List[dict]:
    """Vector search each item for cross-session patterns."""
    if not (config.get("cross_session") or {}).get("enabled", True):
        return []   # config cross_session.enabled=false：整個跨 session 去重關掉（TECH §12.1 的一鍵關）
    vs_config = config.get("vector_search", {})
    if not vs_config.get("enabled", True):
        return []

    port = vector_service_port(config)
    cs_config = config.get("cross_session", {})
    min_score = cs_config.get("min_score", 0.75)
    timeout_s = cs_config.get("timeout_seconds", 15)

    observations = []

    for item in items:
        content = item.get("content", "")
        if not content or len(content) < 20:
            continue

        try:
            params = urllib.parse.urlencode({
                "q": content[:200],
                "top_k": 5,
                "min_score": min_score,
            })
            url = f"http://127.0.0.1:{port}/search/ranked?{params}"
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    results = json.loads(resp.read())
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    url = f"http://127.0.0.1:{port}/search?{params}"
                    req = urllib.request.Request(url, headers={"Accept": "application/json"})
                    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                        results = json.loads(resp.read())
                else:
                    continue

            session_atoms = set()
            for r in results:
                atom_name = r.get("atom_name", "")
                if atom_name:
                    session_atoms.add(f"atom:{atom_name}")

            hit_count = len(session_atoms)
            if hit_count < 2:
                continue

            # Increment confirmations (no classification change)
            item["confirmations"] = item.get("confirmations", 1) + hit_count

            obs = {
                "content": content[:80],
                "sessions_hit": hit_count,
                "matched_atoms": sorted(session_atoms),
                "suggest_promotion": hit_count >= 4,
            }

            if hit_count >= 4:
                item["promotion_hint"] = i18n.t("hook.extract_worker.promotion_hint", hit_count=hit_count, tier="[觀]")

            observations.append(obs)

        except Exception as e:
            _atom_debug_error("萃取:_cross_session_search", e)
            continue  # Skip this item, try next

    return observations


# ─── Main orchestrator ────────────────────────────────────────────────────────


def run_extraction(ctx: Dict[str, Any]) -> Dict[str, Any]:
    session_id = ctx.get("session_id", "")
    cwd = ctx.get("cwd", "")
    config = ctx.get("config", {})
    knowledge_queue = ctx.get("knowledge_queue", [])
    intent = ctx.get("session_intent", "build")
    mode = ctx.get("mode", "session_end")
    is_per_turn = mode == "per_turn"
    is_failure = mode == "failure"

    # recall sessions rarely produce new knowledge
    if intent == "recall" and not is_failure:
        return _empty_result()

    # Find and read transcript
    transcript = get_transcript_path(session_id, cwd)
    if not transcript:
        return _empty_result()

    rc = config.get("response_capture", {})
    pt = rc.get("per_turn", {})
    fc = rc.get("failure_extraction", {})

    if is_failure:
        byte_offset = ctx.get("byte_offset", 0)
        max_chars = 3000
        max_items = fc.get("max_items", 2)
    elif is_per_turn:
        byte_offset = ctx.get("byte_offset", 0)
        max_chars = 4000
        max_items = pt.get("max_items", 3)
    else:
        # SessionEnd skips already-extracted bytes with overlap for context
        prev_offset = ctx.get("byte_offset", 0)
        overlap = 1000  # chars of overlap to maintain context continuity
        byte_offset = max(0, prev_offset - overlap)
        max_chars = rc.get("session_end_max_chars", 20000)
        max_items = rc.get("session_end_max_items", 5)

    segments, final_offset = _read_assistant_segments(
        transcript, max_chars=max_chars, byte_offset=byte_offset
    )
    texts = [s["text"] for s in segments]
    if not texts:
        return _empty_result()

    combined = _SEGMENT_SEP.join(texts)
    if len(combined) < 50:
        return _empty_result()

    # Build prompt based on mode
    if is_failure:
        failure_prompt = ctx.get("failure_prompt", "")[:500]
        prompt = _FAILURE_PROMPT.replace("{failure_prompt}", failure_prompt)
        prompt = prompt.replace("{text}", combined[:3000])
    else:
        # LLM extraction with intent-aware prompt
        # Pass existing items so LLM avoids duplicates in generation
        prompt = _build_prompt(intent, combined,
                               existing_items=knowledge_queue if knowledge_queue else None)

    raw = _call_ollama(prompt)
    parsed = _parse_llm_response(raw)
    if not parsed:
        return _empty_result()

    # Dedup against existing knowledge_queue (0.65 for both modes)
    items = _dedup_items(parsed, knowledge_queue, threshold=0.65)
    # Cap items
    items = items[:max_items]
    if not items:
        return _empty_result()

    # Content-type gate — filter out plan/draft items (route to _staging)
    plan_items = [it for it in items if classify_extracted_item(it) == "plan"]
    items = [it for it in items if classify_extracted_item(it) != "plan"]
    if plan_items:
        print(f"Filtered {len(plan_items)} plan-type items from extraction", file=sys.stderr)
    if not items and not is_failure:
        return _empty_result()

    # Tag source
    source_tag = "failure" if is_failure else ("per-turn" if is_per_turn else "session-end")
    for item in items:
        item["source"] = source_tag
    if is_failure:
        # LLM 只看到 combined[:3000]（見上方 prompt 組裝）；對回時用同一個上限
        _attach_failure_sources(items, segments, session_id, 3000, config)

    # Pattern aggregation
    aggregation = _check_trigger_overlap(items)

    # Cross-session vector search (skip in per_turn and failure if configured)
    # lazy mode — only search items that overlap with existing knowledge_queue,
    # since brand-new items (confirmations=1) are unlikely to have cross-session hits.
    observations = []
    if not (is_per_turn and pt.get("skip_cross_session", True)) and not is_failure:
        # Pre-filter: only items with word overlap against existing queue worth searching
        searchable = []
        for item in items:
            ic = item.get("content", "")
            for eq in knowledge_queue:
                if _word_overlap_score(ic, eq.get("content", "")) >= 0.30:
                    searchable.append(item)
                    break
        if searchable:
            observations = _cross_session_search(searchable, session_id, config)

    result = {
        "extracted_items": items,
        "cross_session_observations": observations,
        "aggregation_suggestions": aggregation,
    }
    if is_per_turn:
        result["final_offset"] = final_offset
    return result


# ─── State writeback (for per-turn mode) ─────────────────────────────────


def _per_turn_writeback(ctx: dict, result: dict) -> None:
    """Write per-turn extraction results back to session state（update_state_locked：跟 hook 同一把 state 鎖，拿不到留待併帳）。"""
    session_id = ctx.get("session_id", "")
    if not session_id:
        return
    items = result.get("extracted_items", [])

    def _apply(state: dict) -> bool:
        if items:
            state["knowledge_queue"] = state.get("knowledge_queue", []) + items
        if result.get("final_offset"):
            state["extraction_offset"] = result["final_offset"]
        state["extract_worker_pid"] = 0  # clear lease (worker done)
        return True

    update_state_locked(session_id, _apply)
    # Note: ack_then_clear (imported from lib/) is available for
    # user-extract-worker.py to pop from pending_user_extract after
    # successful atom_write. Not called here — per_turn appends to
    # knowledge_queue for later session_end processing.

# ─── Session-end writeback: flush knowledge → [臨] atoms ──────────────────────
#
# 把本 session 累積的 knowledge_queue（per_turn）＋ session_end 全文萃取寫成 [臨] 卡，全自動、不問使用者。
# 每條都過自動寫卡同一道閘才落地：落點層要在（lib/auto_write_gate；沒記憶層的專案整批不寫、不退回根層）、
# 觸發詞只留專名、跟活卡比相似（tools/memory-write-gate.py，MCP atom_write 同一支）、範疇分得出，最後走 write_atom。
# 沒過的不寫，所以每場寫幾張不固定、沒東西就零張。只清「已判完」的 queue 項（寫了、重複、閘擋），寫入失敗者留待下次重試。

_FLUSH_MIN_LEN = 12  # 過短碎句不值得建 atom（內聯常數，非旋鈕）
_FLUSH_SOURCE = "hook:extract-worker"
_FLUSH_TITLE_CHARS = 60
_FLUSH_MAX_TRIGGERS = 6
# 像專名的 ASCII 識別字：中間帶 . : - 的（qwen3:1.7b、min-score）、字母後接數字的（qwen3）、大小寫混排的（LanceDB）
_FLUSH_IDENT_RE = re.compile(
    r"(?<![\w.:-])([A-Za-z][A-Za-z0-9]*(?:[.:_-][A-Za-z0-9]+)+|[A-Za-z]+[0-9][A-Za-z0-9]*|[a-z]+[A-Z][A-Za-z0-9]*|[A-Z][a-z]+[A-Z][A-Za-z0-9]*)")


def _flush_route(cwd):
    """收尾萃取的落點：根層 → ("global", cwd, 去重比對層)；有記憶層的專案 → ("shared", cwd, 去重比對層)；
    沒有記憶層（含空 cwd）→ None：整批不寫、不退回根層。去重比對層同 MCP atom_write（realm.js dedupLayersFor）。"""
    kind, root = auto_write_layer(cwd)
    if kind == LAYER_NONE:
        return None
    layers = ["global", "extra:local-atoms"]
    if kind == LAYER_ROOT:
        return "global", cwd, layers
    return "shared", cwd, layers + [f"shared:{cwd_to_project_slug(str(root))}"]


def _flush_triggers(content: str, tags: list) -> list:
    """候選觸發詞：萃取帶的 domain_tags＋內容裡的高特異 token（路徑、code span、常數、識別字）；之後還要過 auto_write_check。"""
    out: List[str] = [str(t).strip() for t in (tags or []) if t and str(t).strip()]
    try:
        from wg_rescue import extract_specific_tokens
        out += extract_specific_tokens(content)
    except Exception as e:  # noqa: BLE001 — 抽不到只少一路候選
        _atom_debug_error("session_end_writeback:tokens", e)
    out += [m.group(1) for m in _FLUSH_IDENT_RE.finditer(content)]
    seen, picked = set(), []
    for t in out:
        if 0 < len(t) <= 30 and t.casefold() not in seen:   # 30＝索引觸發詞長度上限（lib/atom_index_json.TRIGGER_MAX_LEN）
            seen.add(t.casefold())
            picked.append(t)
    return picked[:_FLUSH_MAX_TRIGGERS]


_LOADED: Dict[str, Any] = {}


def _load_code(rel: str, name: str):
    """載程式碼樹裡檔名帶連字號的模組（tools/memory-write-gate.py、hooks/user-extract-worker.py），一個行程載一次。"""
    if name not in _LOADED:
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, CODE_DIR / rel)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LOADED[name] = mod
    return _LOADED[name]


def _live_card_gate(content: str, title: str, layers: list, project_cwd) -> str:
    """跟活卡比：MCP atom_write 同一支寫入閘（tools/memory-write-gate.py evaluate）。回 "" 表示可以寫，否則是不寫的原因。
    背景沒人能宣告「同一條／取代」，相似度達門檻就不寫；向量服務沒回應時照閘的既有行為只看品質分（閘會 stderr 一行）。"""
    gate = _load_code("tools/memory-write-gate.py", "memory_write_gate")
    verdict = gate.evaluate(content=content, classification="[臨]", title=title, layers=layers,
                            mode="create", project_cwd=project_cwd)
    return "" if verdict.get("action") == "add" else str(verdict.get("reason") or verdict.get("action") or "?")


def _flush_target(scope: str, title: str, triggers: list, content: str, config: dict) -> dict:
    """範疇閘：決策萃取寫卡、記憶伺服器候選卡同一支（hooks/user-extract-worker.classify_write_target）。"""
    uew = _load_code("hooks/user-extract-worker.py", "user_extract_worker")
    return uew.classify_write_target(scope, slugify(title), triggers, content, config)


def _flush_item_to_atom(content: str, triggers: list, *, scope: str = "global", project_cwd=None,
                        layers=None, config=None) -> str:
    """把一條萃取知識寫成 [臨] 卡（write_atom）。依序：隱私字眼（命中→落根層待審）→ 自動寫卡閘（落點層、觸發詞）→
    跟活卡比相似 → 範疇閘（決策萃取寫卡同一支 classify_write_target）→ write_atom。
    Returns 'wrote' | 'deduped'（同名卡已在）| 'skipped'（閘擋下：沒有乾淨觸發詞、跟活卡相似、品質不夠、分不出範疇）|
    'pending'（隱私字眼，已落根層待審）| 'failed'。"""
    config = config or {}
    content = content.strip()
    title = content[:_FLUSH_TITLE_CHARS].strip()
    knowledge = [f"- [臨] {content}"]
    if sensitive_words(write_fields_text({"title": title, "triggers": triggers, "knowledge": [content]})):
        return "pending" if write_sensitive_pending(slugify(title), [content]) else "failed"
    gate = auto_write_check(_FLUSH_SOURCE, mode="create", title=title, triggers=triggers, project_cwd=project_cwd)
    if not gate.ok:
        _atom_debug_log("session_end_writeback", f"gate {gate.blocked}: {title}", config)
        return "skipped"
    try:
        why_not = _live_card_gate(content, title, layers or ["global"], project_cwd)
    except Exception as e:  # noqa: BLE001 — 閘載不起來就不寫：背景路徑不繞過閘
        _atom_debug_error("session_end_writeback:write_gate", e)
        return "failed"
    if why_not:
        _atom_debug_log("session_end_writeback", f"write gate: {why_not[:160]}", config)
        return "skipped"
    try:
        target = _flush_target(scope, title, gate.triggers, content, config)
    except Exception as e:  # noqa: BLE001
        _atom_debug_error("session_end_writeback:classify", e)
        return "failed"
    if target.get("reject"):
        _atom_debug_log("session_end_writeback", f"category {target['reject']}: {title}", config)
        return "skipped"
    write_scope = target["scope"]
    try:
        res = write_atom(
            title=title, scope=write_scope, confidence="[臨]", triggers=gate.triggers, knowledge=knowledge,
            user=current_user() if write_scope == "personal" else None, project_cwd=project_cwd,
            mode="create", source=_FLUSH_SOURCE, author="auto-captured",
            domain=target.get("domain"), realm=target.get("realm"),
        )
    except Exception as e:  # noqa: BLE001
        _atom_debug_error("session_end_writeback:write_atom", e)
        return "failed"
    if res.ok:
        return "wrote"
    err = res.error or ""
    if "already exists" in err:
        return "deduped"
    if (res.extra or {}).get("blocked") == "sensitive":
        return "pending" if write_sensitive_pending(slugify(title), knowledge) else "failed"
    if (res.extra or {}).get("blocked"):   # write_atom 端的自動寫卡閘（落點層、觸發詞）：判完了，不重試
        return "skipped"
    _atom_debug_error("session_end_writeback:write_atom", Exception(err))
    return "failed"


def _session_end_writeback(ctx: dict, result: dict) -> None:
    """Flush session_end 萃取 + 累積 knowledge_queue → [臨] atoms（全自動）。

    順序：先 fresh（session_end 全文萃取的精選 top-N，品質較高）再 queue（per_turn
    累積）。達 max_atoms 上限即停（上限，不是配額），未處理的 queue 項留在 queue 下次再 flush（不丟）。
    cwd 的專案沒有記憶層 → 整批不寫、不退回根層，stderr 一行。
    """
    config = ctx.get("config", {})
    sef = config.get("response_capture", {}).get("session_end_flush", {})
    if not sef.get("enabled", True):
        return

    session_id = ctx.get("session_id", "")
    queue = ctx.get("knowledge_queue", []) or []
    fresh = result.get("extracted_items", []) or []
    if not queue and not fresh:
        return
    max_atoms = sef.get("max_atoms", 8)
    cwd = ctx.get("cwd", "")
    route = _flush_route(cwd)
    if route is None:
        _no_layer_signal(cwd, config, "session_end_writeback")
        return
    flush_scope, flush_pcwd, layers = route

    # fresh 先（origin='fresh'，不在 queue 不需清）；queue 後（記原 index 供 ack-clear）
    tagged = [("fresh", -1, it) for it in fresh] + \
             [("queue", i, it) for i, it in enumerate(queue)]

    written_q_indices = []
    n_written = 0
    seen: List[str] = []
    for origin, qidx, it in tagged:
        if n_written >= max_atoms:
            break
        content = (it.get("content") or "").strip()
        if len(content) < _FLUSH_MIN_LEN or classify_extracted_item(it) == "plan":
            continue
        if any(_word_overlap_score(content, s) >= 0.65 for s in seen):
            if origin == "queue":
                written_q_indices.append(qidx)  # 已被本批其他項涵蓋 → 視為已捕捉、可清
            continue
        status = _flush_item_to_atom(
            content, _flush_triggers(content, it.get("domain_tags", [])),
            scope=flush_scope, project_cwd=flush_pcwd, layers=layers, config=config)
        if status in ("wrote", "deduped", "pending", "skipped"):   # 判完了（寫了、重複、閘擋、隱私待審），不再重試
            seen.append(content)
            if status == "wrote":
                n_written += 1
            if origin == "queue":
                written_q_indices.append(qidx)
        # failed → 不清，留 queue 下次重試

    if written_q_indices and session_id:
        ack_then_clear(session_id, "knowledge_queue", written_q_indices)

    _atom_debug_log(
        "session_end_writeback",
        f"flushed {n_written} atoms → {flush_scope}, cleared {len(written_q_indices)} queue items",
        config,
    )


# ─── Failure writeback ────────────────────────────────────────────────────────

_FAILURE_TYPE_FILE = {
    "env": "env-traps.md",
    "assumption": "wrong-assumptions.md",
    "silent": "silent-failures.md",
    "cognitive": "cognitive-patterns.md",
}

# 每型的名字（單一來源）：中文名、無主題標題括號裡的英文名、有主題時觸發詞用的英文詞
_FAILURE_TYPE_NAMES = {
    "env": ("環境踩坑", "Environment Traps", "env trap"),
    "assumption": ("假設錯誤", "Wrong Assumptions", "wrong assumption"),
    "silent": ("靜默失敗", "Silent Failures", "silent failure"),
    "cognitive": ("認知模式偏差", "Cognitive Patterns", "cognitive pattern"),
}

_FAILURE_TITLES = {k: f"{zh}（{en}）" for k, (zh, en, _w) in _FAILURE_TYPE_NAMES.items()}

# 全域失敗家族的檔名後綴：專案層同主題同型的帳與全域同 stem 時，專案那張會遮蔽全域那張；
# 後綴不前綴——失敗家族判定看的是 index stem 與 feedback- 等開頭，後綴不改分類。
_FAILURE_GLOBAL_SUFFIX = "-global"

# ── 失敗深記：多區塊骨架 ──────────────────────────────────────────────
#
# 舊版失敗只寫一行「- [臨] {content}」——根因/設計脈絡全丟。改成五區塊骨架：
# 始末/根因/設計原理/運作邏輯/防再犯。腳本（小模型）一律自動寫能填的部分（始末＝
# LLM 敘事、根因＝從「（根因: …）」拆出），其餘空段留「待補」標記給 Claude 在
# 高 effort 時用 atom_write 深寫補完（見 handlers/stop.py Deep Post-Mortem Gate）。

_FAILURE_SKELETON_SECTIONS = ("始末", "根因", "設計原理", "運作邏輯", "防再犯")
_FAILURE_TODO_MARK = "_(待補：深寫時由 Claude 補完)_"
_ROOT_CAUSE_RE = re.compile(r"[（(]\s*根因\s*[:：]\s*(.+?)\s*[）)]\s*$")


def _split_root_cause(content: str) -> tuple:
    """從 LLM content「{敘事}…（根因: X）」尾端拆出根因。無「（根因: …）」則
    回 (原文, "")。Returns (narrative, root_cause)。"""
    content = (content or "").strip()
    m = _ROOT_CAUSE_RE.search(content)
    if m:
        narrative = content[:m.start()].strip()
        return (narrative or content), m.group(1).strip()
    return content, ""


def _build_failure_skeleton(
    content: str, tags: list, now: str,
    sources: list = None, source_session: str = "",
) -> str:
    """組多區塊失敗骨架。始末填 LLM 敘事；能拆出根因就填，其餘留待補。

    來源註解沿用 user-extract 的 `<!-- src: … -->` 慣例，緊接始末行：
      sources 有值 → `<!-- src: {sid8}#{uuid8} … -->`（transcript 紀錄 uuid，可 grep 回查）
      sources 為 [] 且知 session → `<!-- src: {sid8}#unresolved 未對回原句 -->`（明示缺來源）
      sources 為 None（呼叫端沒做對回）→ 不寫任何來源行
    註解行不是 `- ` 開頭：索引／節錄 parser 與 _failure_dedup_hit 都不會把它當知識條目。
    """
    narrative, root = _split_root_cause(content)
    tag_str = "  " + " ".join(f"#{t}" for t in tags) if tags else ""
    # 標題取觸發場景（→ 前段）首 40 字，純供人眼掃讀
    title = (narrative.split("→")[0].strip() or narrative)[:40]
    lines = [
        f"### [臨] {title}{tag_str}  ({now})",
        "",
        f"- **始末**：{narrative}",
    ]
    if sources:
        lines.append(f"  <!-- src: {' '.join(sources)} -->")
    elif sources is not None and source_session:
        lines.append(f"  <!-- src: {source_session}#unresolved 未對回原句 -->")
    lines += [
        f"- **根因**：{root or _FAILURE_TODO_MARK}",
        f"- **設計原理**：{_FAILURE_TODO_MARK}",
        f"- **運作邏輯**：{_FAILURE_TODO_MARK}",
        f"- **防再犯**：{_FAILURE_TODO_MARK}",
    ]
    return "\n".join(lines)


def _failure_dedup_hit(existing_text: str, content: str) -> bool:
    """與既有失敗檔比對是否已記過同一條（新骨架的始末行 + 舊單行格式皆涵蓋）。"""
    for line in existing_text.split("\n"):
        ls = line.strip()
        if "**始末**" in ls:
            cmp_line = ls.split("：", 1)[-1] if "：" in ls else ls
        elif ls.startswith("- ["):  # 舊版 - [臨] 單行格式 backward-compat
            cmp_line = ls
        else:
            continue
        if _word_overlap_score(content, cmp_line) >= 0.65:
            return True
    return False


def _failure_topic(content: str, tags: list, ftype: str, config: dict) -> str:
    """失敗紀錄的主題（＝核心 Lv1 名）：classify_category(layer=failures) 命中 → 用；
    unsure/error → taxonomy failure_type_fallback[ftype]（env→OS-Windows、silent→驗證與實證…）。
    **永不拒**：失敗紀錄漏寫代價 > 分錯主題。taxonomy 整個缺 → 回 ""（caller 落家族根）。"""
    try:
        from lib.atom_locations import classify_category
        from lib.atom_taxonomy import failure_type_fallback
    except Exception as e:  # noqa: BLE001 — lib 缺就退根，不擋寫入
        _atom_debug_log("failure_writeback", f"classify unavailable: {e!r}", config)
        return ""
    # 只拿敘事段當 name、根因當 trigger：骨架用語「根因」本身是 思考與決策 的詞庫詞，
    # 不剝掉會讓每條失敗都命中該主題。
    narrative, root_cause = _split_root_cause(content)
    triggers = [str(t) for t in (tags or [])] + ([root_cause] if root_cause else [])
    try:
        r = classify_category(narrative[:200], triggers, layer="failures", config=config)
        if r.get("status") in ("lex", "llm") and r.get("category"):
            return str(r["category"]).split("/", 1)[0]
        _atom_debug_log("failure_writeback",
                        f"classify {r.get('status')} ({r.get('reason')}) → fallback[{ftype}]", config)
        return failure_type_fallback(ftype) or ""
    except Exception as e:  # noqa: BLE001 — taxonomy 缺/壞：stderr 已由 loader 浮出
        _atom_debug_log("failure_writeback", f"classify failed: {e!r}; landing at family root", config)
        return ""


def _is_global_memory_path(p: Path) -> bool:
    """p 是否在全域記憶樹（atom_locations.GLOBAL_MEMORY_DIR）底下；檔名規則與索引 scope 共用這一個判法。"""
    from lib.atom_locations import GLOBAL_MEMORY_DIR
    return p.resolve().is_relative_to(GLOBAL_MEMORY_DIR.resolve())


def _failure_target(failures_dir: Path, ftype: str, topic: str) -> Path:
    """專案層：<failures_dir>/<主題>/<type>-<主題slug>.md；無主題 → <failures_dir>/<type>.md。
    全域家族：同上再加 -global 後綴（<type>-<主題slug>-global.md／<type>-global.md），
    免得專案層同主題同型的帳同 stem、把全域那張遮蔽掉。
    檔名帶主題 slug：index 以 name 為鍵，不同主題的同型檔不能同 stem。"""
    stem = _FAILURE_TYPE_FILE[ftype].removesuffix(".md")
    suffix = _FAILURE_GLOBAL_SUFFIX if _is_global_memory_path(failures_dir) else ""
    if not topic:
        return failures_dir / f"{stem}{suffix}.md"
    return failures_dir / topic / f"{stem}-{slugify(topic)}{suffix}.md"


def _failure_title(ftype: str, topic: str) -> str:
    """新建帳的標題：有主題 →「<型別中文名>（<主題>）」；無主題 → 舊標題。"""
    if topic and ftype in _FAILURE_TYPE_NAMES:
        return f"{_FAILURE_TYPE_NAMES[ftype][0]}（{topic}）"
    return _FAILURE_TITLES.get(ftype, ftype)


def _failure_triggers(ftype: str, topic: str) -> list:
    """新建帳的觸發詞（檔內 Trigger 與索引 triggers 同一份）。
    有主題 → 主題詞、主題詞＋型別中文名、型別中文名、該型英文詞：同型不同主題的帳彼此只共用
    後兩個、和無主題那組也只共用兩個（memory-audit 判重複的門檻是共用 ≥3）。無主題 → 每型固定那組。"""
    if topic and ftype in _FAILURE_TYPE_NAMES:
        zh, _en, word = _FAILURE_TYPE_NAMES[ftype]
        return [topic, f"{topic}{zh}", zh, word]
    fixed = _FAILURE_TRIGGERS.get(ftype, _FAILURE_TRIGGERS["assumption"])
    return [s.strip() for s in fixed.split(",") if s.strip()]


def _failure_index_upsert(target: Path, ftype: str, config: dict, topic: str = "") -> None:
    """新建失敗檔同時 upsert 索引（否則 audit 報未索引）。全域家族 → memory/_atom_index.json；
    專案層 → <mem>/_atom_index.json。失敗只記 debug log，不擋。"""
    try:
        from lib.atom_io import write_index
        from lib.atom_locations import GLOBAL_MEMORY_DIR
        t = target.resolve()
        gm = GLOBAL_MEMORY_DIR.resolve()
        if _is_global_memory_path(target):
            base, root, scope = gm, gm.parent, "global"
        else:
            base = next((p for p in t.parents if (p / "_atom_index.json").exists()), None)
            if base is None:
                _atom_debug_log("failure_writeback", f"no _atom_index.json above {target}", config)
                return
            root, scope = base.parent, "shared"
        triggers = _failure_triggers(ftype, topic)
        res = write_index(base, target.stem, t.relative_to(root).as_posix(), triggers,
                          source="hook:extract-worker", scope=scope)
        if not res.ok:
            _atom_debug_log("failure_writeback", f"index upsert failed: {res.error}", config)
    except Exception as e:  # noqa: BLE001
        _atom_debug_log("failure_writeback", f"index upsert error: {e!r}", config)


def _no_layer_signal(cwd: str, config: dict, tag: str) -> None:
    """cwd 的專案沒有記憶層：stderr 一行（怎麼初始化）＋ atom-debug 一筆，這次的自動產物不寫、不退回根層。"""
    line = no_layer_line(_FLUSH_SOURCE, auto_write_layer(cwd)[1] or cwd)
    print(line, file=sys.stderr)
    _atom_debug_log(tag, line, config)


def _failure_dir_for(cwd: str, config: dict):
    """失敗紀錄的家：先問 lib/auto_write_gate.auto_write_layer 這個 cwd 有沒有能寫的層——沒有 → None（stderr 一行，
    不退回根層）；有 → wg_core.resolve_failures_dir（根層 → 全域失敗家族，有記憶層的專案 → 專案層 failures/）。"""
    if auto_write_layer(cwd)[0] == LAYER_NONE:
        _no_layer_signal(cwd, config, "failure_writeback")
        return None
    return resolve_failures_dir(cwd)


def _failure_writeback(ctx: dict, items: list) -> None:
    """將萃取的失敗記錄寫入對應 failure atom 檔（檔名規則見 _failure_target；全域家族多 -global 後綴）。

    主題經 _failure_topic（classify → fallback，永不拒）；新建檔同時 upsert 索引。
    """
    cwd = ctx.get("cwd", "")
    config = ctx.get("config", {})

    failures_dir = _failure_dir_for(cwd, config)
    if failures_dir is None:
        return

    written = 0
    for item in items:
        ftype = item.get("failure_type", "assumption")
        if ftype not in _FAILURE_TYPE_FILE:
            ftype = "assumption"

        content = item.get("content", "").strip()
        tags = item.get("domain_tags", [])
        if not content or len(content) < 10:
            continue
        if sensitive_words(content):   # 失敗紀錄會進版控，背景工作沒人能判是不是個人敏感資訊
            _atom_debug_log("failure_writeback", i18n.t("hook.extract_worker.skipped_one_entry_its"), config)
            continue
        topic = _failure_topic(content, tags, ftype, config)
        target = _failure_target(failures_dir, ftype, topic)

        # Dedup：與目標檔案既有條目比對（新骨架始末行 + 舊單行格式）
        if target.exists() and _failure_dedup_hit(
            target.read_text(encoding="utf-8-sig"), content
        ):
            continue

        # 組多區塊骨架（始末/根因/設計原理/運作邏輯/防再犯）
        now = datetime.now().strftime("%Y-%m-%d")
        entry_block = _build_failure_skeleton(
            content, tags, now,
            sources=item.get("sources"), source_session=item.get("source_session", ""))
        # 失敗回寫走 write_raw 不經 write_atom，日期閘在這裡看同一份判式（標題行的日期是標題，不算）；擋下一律記 ERROR
        date_err = narrative_date_error(entry_block.split("\n"))
        if date_err:
            _atom_debug_log("ERROR", i18n.t("hook.extract_worker.failure_writeback_blocked", name=target.name, date_err=date_err), config)
            continue

        # 走 atom_io.write_raw funnel（保留原 marker fallback 行為，
        # 但統一經過 audit log + PreToolUse 強制門禁放行）
        if target.exists():
            text = target.read_text(encoding="utf-8-sig")
            inserted = False
            for marker in ("## 行動", "## 演化日誌"):
                idx = text.find(marker)
                if idx > 0:
                    text = text[:idx] + entry_block + "\n\n" + text[idx:]
                    inserted = True
                    break
            if not inserted:
                text += "\n" + entry_block + "\n"
            res = write_raw(target, text, source="hook:extract-worker", op="failure_append")
            if not res.ok:
                _atom_debug_log("failure_writeback", f"funnel reject: {res.error}", config)
                continue
        else:
            _create_failure_atom(target, ftype, entry_block, topic)
            _failure_index_upsert(target, ftype, config, topic)
        written += 1

    if written:
        _atom_debug_log(
            "failure_writeback",
            f"Wrote {written} failure entries to {failures_dir}",
            config,
        )
        _failure_catalog_sync(failures_dir, config)


def _failure_catalog_sync(failures_dir: Path, config: dict) -> None:
    """失敗家族寫入後接上目錄重產（MEMORY.md / _INDEX.md / 橋接檔）。

    這條寫入鏈不經 MCP funnel，原本寫完只 upsert _atom_index.json，目錄與橋接檔
    要等下次 MCP 寫入或人工跑 sync-memory-index 才更新（一條龍中斷）。同步跑、
    收 stderr、失敗只 debug log（fail-open）。專案層 failures 走 --memory-dir。"""
    try:
        script = CODE_DIR / "tools" / "sync-memory-index.py"   # 程式碼；--memory-dir（資料）仍由 CLAUDE_DIR 判
        if not script.exists():
            return
        argv = [sys.executable, str(script), "--write"]
        mem_dir = failures_dir.parent
        try:
            is_global = mem_dir.resolve() == (CLAUDE_DIR / "memory").resolve()
        except OSError:
            is_global = False
        if not is_global:
            argv += ["--memory-dir", str(mem_dir)]
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=40,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            _atom_debug_log("failure_writeback",
                            f"catalog sync exit {r.returncode}: {(r.stderr or '')[-300:]}", config)
    except Exception as e:  # noqa: BLE001
        _atom_debug_log("failure_writeback", f"catalog sync error: {e!r}", config)
    # 向量庫增量重建（MCP 寫入鏈由 funnel.triggerVectorReindex 做；這條鏈原本沒接）
    try:
        from wg_atoms import _trigger_incremental_index
        _trigger_incremental_index(config)
    except Exception as e:  # noqa: BLE001
        _atom_debug_log("failure_writeback", f"vector incremental error: {e!r}", config)


# 每型固定 Trigger：health 的 REQUIRED_METADATA 含 Trigger，缺了整檔判格式錯（腦內世界標 🤢）
_FAILURE_TRIGGERS = {
    "env": "環境踩坑, 環境陷阱, env trap, 路徑問題, 工具鏈",
    "assumption": "假設錯誤, 誤判, 直覺假設, wrong assumption, 前提錯",
    "silent": "靜默失敗, silent failure, 沒報錯, 無聲吞掉, 假成功",
    "cognitive": "認知偏差, 認知模式, cognitive pattern, 思考陷阱",
}


def _create_failure_atom(path: Path, ftype: str, first_block: str, topic: str = "") -> None:
    """建立最小 failure atom 檔（專案層首次寫入用）。first_block 為多區塊骨架。
    標題與 Trigger 帶主題（_failure_title／_failure_triggers），各主題的帳才不會被判成重複卡。

    走 atom_io.write_raw funnel（failures 子族不符 V4 build_atom_content
    規範 — 用 Type/Created 而非 Last-used，故走 raw escape hatch；Trigger 仍必填）。
    範疇閘：不經 write_atom，主題由 caller（_failure_topic）決定、路徑已含 <主題>/；
    索引 upsert 由 _failure_index_upsert 補。
    """
    content = (
        f"# {_failure_title(ftype, topic)}\n\n"
        f"- Scope: project\n"
        f"- Confidence: [臨]\n"
        f"- Trigger: {', '.join(_failure_triggers(ftype, topic))}\n"
        f"- Type: procedural\n"
        f"- Created-at: {datetime.now().strftime('%Y-%m-%d')}\n\n"
        f"## 知識\n\n{first_block}\n\n"
        f"## 行動\n\n- 同全域 failures 共通行動規則\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_raw(path, content, source="hook:extract-worker", op="failure_create")


# ─── Entry point ──────────────────────────────────────────────────────────────


def _log_worker_run(event: str, ctx: Dict[str, Any], **extra: Any) -> None:
    """worker 起訖帳（Logs/guard-worker-runs.jsonl）；spawn 端由 wg_extraction 記。fail-open。"""
    try:
        from wg_core import append_guard_log
        payload = {"event": event, "pid": os.getpid(),
                   "mode": (ctx or {}).get("mode", "session_end"),
                   "session_id": (ctx or {}).get("session_id", "")}
        payload.update(extra)
        append_guard_log("worker-runs", payload)
    except Exception:
        pass


def main():
    ctx: Dict[str, Any] = {}
    t_start = time.monotonic()
    try:
        # New interface: read JSON from stdin
        raw_input = sys.stdin.read()
        ctx = json.loads(raw_input)
        if ctx.get("session_id"):   # 這支 worker 寫的卡算這場的（lib/atom_io 插件點 AtomIo.written 取這個環境變數）
            os.environ["CLAUDE_CODE_SESSION_ID"] = str(ctx["session_id"])
        _log_worker_run("start", ctx)
        if (ctx.get("mode", "session_end") in ("failure", "session_end")
                and auto_write_layer(ctx.get("cwd", ""))[0] == LAYER_NONE):
            # 這兩種模式的產物都是卡；專案沒有記憶層就不寫，連本機模型都不叫
            _no_layer_signal(ctx.get("cwd", ""), ctx.get("config", {}), "extract_worker")
            _log_worker_run("finish", ctx, items=0, skipped="no_project_memory",
                            elapsed_s=round(time.monotonic() - t_start, 1))
            sys.stdout.write(json.dumps(_empty_result()))
            return
        result = run_extraction(ctx)

        # atom-debug: log extraction results (human-readable)
        _cfg = ctx.get("config", {})
        mode = ctx.get("mode", "session_end")
        items = result.get("extracted_items", [])
        tag = f"萃取:{mode}"

        # Build human-readable summary
        _KT_LABEL = {"factual": "事實", "procedural": "程序", "architectural": "架構",
                      "pitfall": "踩坑", "decision": "決策", "observation": "觀察"}
        if items:
            dest_label = {"per_turn": "→ knowledge_queue", "session_end": "→ knowledge_queue",
                          "failure": i18n.t("hook.extract_worker.failure_atom_file")}
            dest = dest_label.get(mode, "→ ?")
            summary_lines = [i18n.t("hook.extract_worker.extracted", count=len(items), dest=dest)]
            for i, it in enumerate(items, 1):
                cls = it.get("classification", "?")
                kt = _KT_LABEL.get(it.get("knowledge_type", ""), it.get("knowledge_type", "?"))
                content = it.get("content", "")[:80]
                summary_lines.append(f"  {i}. {cls}{kt}: {content}")
            body = "\n".join(summary_lines)
        else:
            body = None
        _atom_debug_log(tag, body, _cfg)

        # Mode-specific writeback
        if mode == "failure":
            items = result.get("extracted_items", [])
            if items:
                _failure_writeback(ctx, items)
        elif mode == "per_turn":
            _per_turn_writeback(ctx, result)
        else:  # session_end (default) — flush queue + fresh extraction → [臨] atoms
            _session_end_writeback(ctx, result)
        _log_worker_run("finish", ctx, items=len(items),
                        elapsed_s=round(time.monotonic() - t_start, 1))

        sys.stdout.write(json.dumps(result, ensure_ascii=False))
    except Exception as e:
        print(f"[extract-worker] error: {e}", file=sys.stderr)
        _atom_debug_error("萃取:extract-worker:main", e)
        sys.stdout.write(json.dumps(_empty_result()))


def _legacy_main():
    """Backward-compatible CLI args mode (for pre-S3A guardian)."""
    session_id = sys.argv[1]
    cwd = sys.argv[2]
    config = json.loads(sys.argv[3])

    # Read state to get knowledge_queue
    state_path = WORKFLOW_DIR / f"state-{session_id}.json"
    state = {}
    if state_path.exists():
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass

    ctx = {
        "session_id": session_id,
        "cwd": cwd,
        "config": config,
        "knowledge_queue": state.get("knowledge_queue", []),
        "session_intent": "build",  # legacy mode defaults to build
    }
    result = run_extraction(ctx)

    # Legacy mode: write results back to state file（同一把 state 鎖，拿不到留待併帳）
    if result.get("extracted_items"):
        def _apply(st: dict) -> bool:
            st["pending_extraction"] = result["extracted_items"]
            return True
        update_state_locked(session_id, _apply)


if __name__ == "__main__":
    # Windows cp950 → UTF-8 (detached subprocess doesn't inherit guardian's encoding)
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        if len(sys.argv) >= 4:
            _legacy_main()
        else:
            main()
    except Exception as e:
        _atom_debug_error("extract_worker:entry", e)
        _log_worker_run("crash", {}, error=f"{type(e).__name__}: {e}"[:200])
        pass  # never block Claude Code；crash 仍留一筆帳，健檢才分得出「沒跑完」與「沒被叫」
