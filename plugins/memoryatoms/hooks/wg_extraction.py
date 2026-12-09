"""
wg_extraction.py — 萃取 Worker spawn / Failure 偵測 / User Signal / Plan classify（V5）

統合：
- failure keyword 偵測、worker spawn（原 wg_extraction）
- L0 User Decision Detector（前 wg_user_extract.detect_signal）
- 內容分類 plan vs knowledge（前 wg_content_classify）
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from wg_core import (
    CLAUDE_DIR, CODE_DIR, WORKFLOW_DIR,
    _now_iso, _atom_debug_log, _atom_debug_error,
)
import i18n  # lib/（wg_core 已放進 sys.path）：給人看的提示走語言表
from wg_platform import background_spawn_kwargs, gui_python, pid_alive  # noqa: E402


def _kw_match(*a: Any, **k: Any) -> Any:
    """wg_atoms._kw_match 的惰性入口（HOOK_IMPORT_ON_USE）：只有萃取觸發判斷用到，import 本模組的 hook 不先載 wg_atoms。"""
    from wg_atoms import _kw_match as _f
    return _f(*a, **k)


# ─── Process Utilities ───────────────────────────────────────────────────────


def _is_pid_alive(pid: int) -> bool:
    return pid_alive(pid)


# ─── Lease-based Concurrency ────────────────────────────────────────────────

_DEFAULT_LEASE_TTL = 300


def _is_lease_valid(state: dict, key: str) -> bool:
    """Check if a worker lease is still valid (not expired AND PID alive)."""
    lease = state.get(key)
    if not lease:
        return False
    if isinstance(lease, int):
        return _is_pid_alive(lease)
    pid = lease.get("pid", 0)
    expires_at = lease.get("expires_at", 0)
    if time.time() > expires_at:
        return False
    return _is_pid_alive(pid)


def _set_lease(state: dict, key: str, pid: int, ttl: int = _DEFAULT_LEASE_TTL) -> None:
    state[key] = {"pid": pid, "expires_at": time.time() + ttl}


# ─── Worker Spawning ─────────────────────────────────────────────────────────


def _gui_python() -> str:
    """回傳 GUI-subsystem pythonw（無 console 視窗）；找不到退回 sys.executable。

    坑：hermes venv 的 pythonw 是 **console-subsystem**（uv venv trampoline 會 re-exec
    成 base python.exe），spawn 出來會閃黑窗；且 `CREATE_NO_WINDOW | DETACHED_PROCESS`
    組合在 console 子行程上不保證壓窗。故改用穩定的 uv default-shim GUI pythonw
    （`AppData\\Local\\Python\\bin\\pythonw.exe`，路徑無版本號→ uv 升級不破）。
    與 settings.json hook interpreter 同源；見 atom
    windows-cc-hook-閃-console-pythonw-修-layer-1勿只補巢狀-creationflags。"""
    return gui_python()


def _spawn_extract_worker(ctx_dict: dict) -> int:
    """Spawn extract-worker.py as detached subprocess. Returns PID or 0."""
    import subprocess as _sp
    worker_path = CODE_DIR / "hooks" / "extract-worker.py"
    if not worker_path.exists():
        return 0
    try:
        kwargs = background_spawn_kwargs(detached=True)
        worker_log = CLAUDE_DIR / "workflow" / "extract-worker.log"
        worker_log_fh = open(worker_log, "a", encoding="utf-8", newline="\n")
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            json_ctx = json.dumps(ctx_dict, ensure_ascii=False)
            proc = _sp.Popen(
                [_gui_python(), str(worker_path)],
                stdin=_sp.PIPE,
                stdout=_sp.DEVNULL,
                stderr=worker_log_fh,
                env=env,
                **kwargs,
            )
        except Exception:
            worker_log_fh.close()
            raise
        proc.stdin.write(json_ctx.encode("utf-8"))
        proc.stdin.close()
        worker_log_fh.close()
        # 起訖帳：spawn 在這裡、finish/crash 由 worker 自己記，健檢比對 spawn 與 finish 數
        try:
            from wg_core import append_guard_log
            append_guard_log("worker-runs", {
                "event": "spawn", "pid": proc.pid,
                "mode": ctx_dict.get("mode", "session_end"),
                "session_id": ctx_dict.get("session_id", ""),
            })
        except Exception:
            pass
        return proc.pid
    except Exception as e:
        _atom_debug_error("萃取:_spawn_extract_worker", e)
        return 0


# ─── Failure Detection ───────────────────────────────────────────────────────


def _detect_failure_keywords(prompt: str, config: dict) -> bool:
    """偵測使用者輸入是否含失敗回報關鍵字。"""
    fc = config.get("response_capture", {}).get("failure_extraction", {})
    if not fc.get("enabled", False):
        return False

    strong = fc.get("strong_keywords", [])
    weak = fc.get("weak_keywords", [])
    weak_min = fc.get("weak_min_match", 2)
    prompt_lower = prompt.lower()

    for kw in strong:
        if _kw_match(kw, prompt_lower):
            return True

    weak_hits = sum(1 for kw in weak if _kw_match(kw, prompt_lower))
    return weak_hits >= weak_min


def _maybe_spawn_failure_extraction(
    session_id: str, state: dict, config: dict,
    clean_prompt: str, lines: list,
) -> None:
    """偵測失敗關鍵字 → spawn extract-worker failure mode。"""
    from wg_core import user_own_text
    # 只看使用者自己打的字：sub-agent 完成通知、其他 session 的訊息內文、貼上的日誌裡的失敗詞不觸發萃取
    typed = user_own_text(clean_prompt)
    if not typed or not _detect_failure_keywords(typed, config):
        return

    fc = config.get("response_capture", {}).get("failure_extraction", {})
    cooldown = fc.get("cooldown_seconds", 180)

    last_at = state.get("last_failure_extraction_at", "")
    if last_at:
        try:
            dt = datetime.fromisoformat(last_at)
            if (datetime.now().astimezone() - dt).total_seconds() < cooldown:
                return
        except (ValueError, TypeError):
            pass

    if _is_lease_valid(state, "failure_worker_pid"):
        return

    prev_offset = max(0, state.get("extraction_offset", 0) - 2000)
    cwd = state.get("session", {}).get("cwd", "")

    worker_ctx = {
        "session_id": session_id,
        "cwd": cwd,
        "config": config,
        "knowledge_queue": state.get("knowledge_queue", []),
        "session_intent": "debug",
        "mode": "failure",
        "byte_offset": prev_offset,
        "failure_prompt": typed[:500],
    }
    pid = _spawn_extract_worker(worker_ctx)
    if pid:
        _set_lease(state, "failure_worker_pid", pid)
        state["last_failure_extraction_at"] = _now_iso()
        lines.append(i18n.t("hook.wg_extraction.guardian_failuredetect_failure_report"))
        _atom_debug_log(
            "FailureDetect",
            f"Spawned failure extraction (pid={pid}), prompt: {clean_prompt[:100]}",
            config,
        )


# ─── L0 User Decision Detector (was wg_user_extract.detect_signal) ──────────

_STRONG: List[Tuple[str, float]] = [
    ("記住", 1.0), ("永遠", 1.0), ("從此", 1.0), ("以後都要", 1.0),
    ("禁止", 1.0), ("一律", 1.0), ("統一", 1.0), ("決定", 1.0),
    ("規定", 1.0), ("約定", 1.0),
    ("remember", 1.0), ("always", 1.0), ("never", 1.0),
    ("from now on", 1.0), ("must", 1.0),
]
_MEDIUM: List[Tuple[str, float]] = [
    ("改用", 0.6), ("不要再", 0.6), ("下次", 0.6), ("固定", 0.6),
    ("偏好", 0.6), ("我要", 0.6), ("我不要", 0.6),
    ("prefer", 0.6), ("switch to", 0.6), ("stop using", 0.6),
]
_NEGATIVE: List[Tuple[str, float]] = [
    ("也許", -0.8), ("可能", -0.8), ("試試", -0.8), ("好不好", -0.8),
    ("maybe", -0.8), ("perhaps", -0.8), ("might", -0.8),
]
_ALL_KEYWORDS: List[Tuple[str, float]] = _STRONG + _MEDIUM + _NEGATIVE

_SYNTAX_MODAL = re.compile(
    r"[我我們](?:以後|之後|未來)?"
    r"(?:要|會|得|該|必須|應該|都要|一定要|不要|不再|別再)"
    r".{2,30}",
)
_SYNTAX_UNIFORM = re.compile(
    r"(?:都|一律|固定|統一|全部)"
    r"(?:用|改|換|採用|寫|設|跑|走|使用|改成)"
    r".{1,30}",
)
_SYNTAX_NEGATE = re.compile(
    r"(?:不要|不準|不可以|禁止|別|勿|停止|不用|不再)"
    r"(?:用|寫|加|改|跑|裝|使用|建立|產生)"
    r".{1,30}",
)
_SYNTAX_PATTERNS: List[Tuple[re.Pattern, str, float]] = [
    (_SYNTAX_MODAL, "syntax:modal", 0.5),
    (_SYNTAX_UNIFORM, "syntax:uniform", 0.5),
    (_SYNTAX_NEGATE, "syntax:negate", 0.5),
]

_QUESTION_END = re.compile(r"[?？]$|嗎\s*$|呢\s*$")
_CODE_FENCE = re.compile(r"^```", re.MULTILINE)
_CODE_INDENT = re.compile(r"^    \S", re.MULTILINE)


def _is_mostly_code(text: str) -> bool:
    lines = text.split("\n")
    if not lines:
        return False
    fence_count = len(_CODE_FENCE.findall(text))
    if fence_count >= 2:
        in_fence = False
        code_lines = 0
        for line in lines:
            if _CODE_FENCE.match(line):
                in_fence = not in_fence
                code_lines += 1
            elif in_fence:
                code_lines += 1
        if code_lines / len(lines) > 0.8:
            return True
    indent_lines = len(_CODE_INDENT.findall(text))
    if indent_lines / len(lines) > 0.8:
        return True
    return False


def _should_skip(prompt: str) -> bool:
    stripped = prompt.strip()
    if len(stripped) < 8 or len(stripped) > 500:
        return True
    if _QUESTION_END.search(stripped):
        return True
    if _is_mostly_code(stripped):
        return True
    return False


_SIGNAL_THRESHOLD = 0.4


def detect_signal(prompt: str, *, threshold: Optional[float] = None, suppress_negative: bool = False) -> Dict:
    """Detect user decision/preference signals in prompt text.

    threshold：門檻（預設 _SIGNAL_THRESHOLD）；suppress_negative：不扣內建負詞（「試試」「可能」對企劃是試做訊號，不是猶豫）。
    兩個都不帶＝內建詞與門檻，行為同前。
    Returns {"signal": bool, "score": float, "matched": ["keyword1", "pattern2"]}
    """
    if _should_skip(prompt):
        return {"signal": False, "score": 0.0, "matched": []}

    keywords = _STRONG + _MEDIUM if suppress_negative else _ALL_KEYWORDS
    prompt_lower = prompt.lower()
    score = 0.0
    matched: List[str] = []

    for keyword, weight in keywords:
        if keyword in prompt_lower:
            score += weight
            matched.append(keyword)

    for pattern, name, weight in _SYNTAX_PATTERNS:
        if pattern.search(prompt):
            score += weight
            matched.append(name)

    signal = score >= (_SIGNAL_THRESHOLD if threshold is None else threshold)
    return {"signal": signal, "score": round(score, 2), "matched": matched}


# 受管職能（企劃等）：單一層詞句分不出「在想今天吃什麼」和「在想新手引導要不要改」，改成兩訊號組合——
# 階段詞（發想／嘗試／規劃／確認的口語）＋目標物（講的是哪個東西），兩個都在才過門檻；明確要求記下單獨就過。
_STAGE_WEIGHT = 0.3          # 階段詞：命中幾個都只算一次，單獨不過門檻
_TARGET_WEIGHT = 0.2         # 目標物：詞庫命中或有受詞的句型，單獨不過門檻
_WINDOW_BONUS = 0.1          # 上一則＋本則合起來兩者都有（目標物在上一則講、本則才說「在想要不要」）
_RECORD_WEIGHT = 0.4         # 明確要求記下：單獨就過，主題由 L2 回看上一句補
_RECORD_ASKS = ("記著", "先記", "幫我記", "先存", "記一下")
# 有受詞的句型：「把／將 <2–12 字> 改成…」，「把 X 從 A 改成 B」的 X 也算（新概念第一次出現時詞庫還沒有）
_TARGET_SYNTAX = re.compile(r"[把將][^，。！？,.!?\n]{2,12}?(?:從|改成|調成|換成|改為|設成|拿掉|加上)")


def _first_word(text_lower: str, words: Sequence[str]) -> Optional[str]:
    return next((w for w in words if w and w.lower() in text_lower), None)


def _target_in(text: str, terms: Sequence[str], strip_words: Sequence[str]) -> Optional[str]:
    """目標物：先看有受詞的句型；再拿掉階段詞與記下要求的字樣，比對詞庫（小寫；ASCII 詞前後不可接英數字）。"""
    if _TARGET_SYNTAX.search(text):
        return "syntax:object"
    rest = text.lower()
    for w in strip_words:
        rest = rest.replace(w.lower(), "\n")
    for term in terms:
        i = rest.find(term)
        while i >= 0:
            end = i + len(term)
            if not term.isascii() or ((i == 0 or not _ascii_alnum(rest[i - 1]))
                                      and (end >= len(rest) or not _ascii_alnum(rest[end]))):
                return term
            i = rest.find(term, i + 1)
    return None


def _ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def detect_role_signal(prompt: str, *, stage_cues: Sequence[str], target_terms: Sequence[str],
                       prev_prompt: str = "", threshold: Optional[float] = None) -> Dict:
    """受管職能的偵測：內建正向詞與句型照算（不扣負詞），加兩訊號組合——階段詞 0.3、目標物 0.2、
    上一則＋本則合起來兩者都有再 +0.1、明確要求記下 0.4；門檻預設 _SIGNAL_THRESHOLD。
    stage_cues：職能的階段詞（lib/extract_policy 的 RoleView.signal_cues）；target_terms：小寫詞庫（專案詞、範疇詞、學到的詞、
    專案卡的觸發詞）；prev_prompt：上一則使用者訊息。回傳形狀同 detect_signal。"""
    if _should_skip(prompt):
        return {"signal": False, "score": 0.0, "matched": []}
    base = detect_signal(prompt, suppress_negative=True)
    score, matched = base["score"], list(base["matched"])
    low = prompt.lower()
    strip = tuple(stage_cues) + _RECORD_ASKS
    stage = _first_word(low, stage_cues)
    target = _target_in(prompt, target_terms, strip)
    if stage:
        score += _STAGE_WEIGHT
        matched.append(f"stage:{stage}")
    if target:
        score += _TARGET_WEIGHT
        matched.append(f"target:{target}")
    window_stage = stage or (prev_prompt and _first_word(prev_prompt.lower(), stage_cues))
    window_target = target or (prev_prompt and _target_in(prev_prompt, target_terms, strip))
    if (stage or target) and window_stage and window_target:
        score += _WINDOW_BONUS
        matched.append("window")
    record = _first_word(low, _RECORD_ASKS)
    if record:
        score += _RECORD_WEIGHT
        matched.append(f"record:{record}")
    score = round(score, 2)   # 0.3+0.1 這類浮點和先收齊再比門檻
    return {"signal": score >= (_SIGNAL_THRESHOLD if threshold is None else threshold), "score": score, "matched": matched}


# ─── 否決剛記的決策：字樣只是提示（規則 EXTRACT_VETO_NEEDS_JUDGMENT）───────────
# 決策萃取（user-extract-worker）信心夠高就直接寫成卡，下一則 UPS 通知。使用者那則含「否」之類的字不再整批丟掉通知
# （「是否」「否則」都會中，而且舊做法沒撤卡、只是不說）：通知照送，另問 AI 是不是在否決；AI 判是就 atom_retire 撤卡。

EXTRACT_VETO_LABELS = ("否決記憶", "memory veto")   # 宣告行的記號，解析兩語言都認；提示教目前語言那個（規則 PROTOCOL_LINES_BOTH_LANGUAGES）
EXTRACT_VETO_MARKER = "[Guardian:ExtractVeto]"
EXTRACT_VETO_HINTS = ("否", "不要記", "別記", "取消記憶", "don't remember", "do not remember", "don't record", "do not record",
                      "don't save", "do not save", "forget that", "forget it")


def extract_veto_hints(typed: str) -> List[str]:
    """使用者本人打的字裡出現的否決提示字樣（子字串，只是提示）。"""
    low = (typed or "").lower()
    return [w for w in EXTRACT_VETO_HINTS if w in low]


def extract_veto_question(hints: List[str], confirmed: List[Dict[str, Any]]) -> str:
    """UPS 問 AI 的那一句（切入點登錄表靠 EXTRACT_VETO_MARKER 認）；列剛記的卡（有路徑才列路徑）。"""
    items = "；".join(
        f"「{str(e.get('statement', ''))[:60]}」" + (f"（{e['atom_path']}）" if e.get("atom_path") else "")
        for e in confirmed[:3]) + (i18n.t("hook.wg_extraction.more_notices_above", count=len(confirmed) - 3) if len(confirmed) > 3 else "")
    return i18n.t("hook.wg_extraction.extract_veto", marker=EXTRACT_VETO_MARKER, hints=i18n.t("hook.wg_extraction.list_sep").join(hints), items=items,
                  label=i18n.t("hook.wg_extraction.veto_label"), yes=i18n.t("hook.wg_extraction.veto_yes"), no=i18n.t("hook.wg_extraction.veto_no"))


def settle_pending_veto(state: Dict[str, Any], session_id: str) -> None:
    """上次問了、到下一則使用者訊息 AI 都沒回 → 留帳 undeclared（不自動撤卡：沒人判過不動已寫的卡）。"""
    pending = state.pop("extract_veto_pending", None)
    if isinstance(pending, dict):
        from wg_core import append_guard_log
        append_guard_log("extract_veto", {"session_id": session_id, "turn_seq": pending.get("turn"), "event": "undeclared",
                                          "hints": pending.get("hints", []), "statements": pending.get("statements", []),
                                          "atoms": pending.get("atoms", [])})


def resolve_extract_veto(state: Dict[str, Any], session_id: str, text: str) -> Optional[bool]:
    """Stop：有待判、本回合文字有理由有填的「否決記憶｜是／不是：<理由>」→ 留帳 judged、清待判。
    回 True／False＝AI 判是／不是；None＝沒有待判或還沒回。撤卡是 AI 自己呼叫 atom_retire，這裡只記判斷。"""
    pending = state.get("extract_veto_pending")
    if not isinstance(pending, dict):
        return None
    import wg_release_rules as rr
    decl = rr.yes_no_declaration(text, EXTRACT_VETO_LABELS)
    if decl is None:
        return None
    state.pop("extract_veto_pending", None)
    from wg_core import append_guard_log
    append_guard_log("extract_veto", {"session_id": session_id, "turn_seq": pending.get("turn"), "event": "judged",
                                      "veto": decl["yes"], "reason": decl["reason"], "hints": pending.get("hints", []),
                                      "statements": pending.get("statements", []), "atoms": pending.get("atoms", [])})
    return decl["yes"]


# ─── Content Classify: plan vs knowledge (was wg_content_classify) ──────────

PLAN_CONTENT_RE = re.compile(
    r"(?i)"
    r"(plan|todo|roadmap|draft|wip|scratch|調查|規劃|暫存)"
    r"|phase[- _]?\d"
    r"|設計方案|待辦|草稿|下一步|next[- _]?step|action[- _]?item"
)

PLAN_FACT_RE = re.compile(
    r"(?i)"
    r"(預計|計畫|規劃|打算|下一步|將要|準備|TODO|TBD|待確認|待實作|待處理)"
    r"|(Phase\s*\d+\s*.{0,5}(預計|計畫|目標|排程))"
    r"|(下個\s*(session|階段|sprint))"
    r"|(尚未|還沒|未來|之後再)"
)


def is_plan_filename(filename: str) -> bool:
    return bool(PLAN_CONTENT_RE.search(filename))


def is_plan_content(text: str) -> bool:
    if not text or len(text) < 10:
        return False
    return bool(PLAN_FACT_RE.search(text))


def classify_extracted_item(item: dict) -> str:
    content = item.get("content", "")
    if is_plan_content(content):
        return "plan"
    return "knowledge"
