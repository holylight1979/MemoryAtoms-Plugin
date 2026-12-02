#!/usr/bin/env python3
"""
user-extract-worker.py — Stop hook detached worker

Spawned by workflow-guardian.py (Stop/SessionEnd) as a detached subprocess.
Reads pending_user_extract[] from state, runs L1+L2 LLM pipeline,
writes confirmed atoms via MCP atom_write.

Flow:
  state-{sid}.json/pending_user_extract[]
  → 來源重驗（user_own_text 為空＝沒有使用者自己打的字，例如通知、同伴訊息、整則貼上的材料 → skip）
  → session-directive filter（一次性 session 指示不送 LLM；兩種 skip 都在 _merge_history.log 記原因）
  → mixed-sentence filter
  → emotional-commitment filter
  → session budget tracker
  → L1 backend 預設模型 binary yes/no（remote gemma4:e4b；local 備援 qwen3:1.7b）
  → L2 gemma4:e4b structured extraction
  → conf-based routing (≥0.92 confirm / 0.70-0.92 pending / <0.70 skip)
  → ack-then-clear
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ─── Path setup ───────────────────────────────────────────────────────────────
_HOOKS_DIR = str(Path(__file__).resolve().parent)   # 本檔所在的 hooks/（不用 Path.home()）
if _HOOKS_DIR not in sys.path:
    sys.path.insert(0, _HOOKS_DIR)

from wg_core import (
    CLAUDE_DIR, WORKFLOW_DIR,
    cwd_to_project_slug, get_transcript_path, find_project_root,
    _is_under_claude_dir, user_own_text, append_guard_log,
)
from wg_roles import get_current_user
import i18n  # lib/：給人看的提示走語言表

_CLAUDE_ROOT = str(Path(__file__).resolve().parents[1])   # 程式碼用本檔位置，CLAUDE_DIR 只定位資料
if _CLAUDE_ROOT not in sys.path:
    sys.path.insert(0, _CLAUDE_ROOT)

from lib.state_rmw import update_state_locked
from lib.ollama_extract_core import (
    _atom_debug_log, _atom_debug_error,
    _estimate_tokens,
    ack_then_clear,
    SessionBudgetTracker,
    # 使用者決策萃取的純邏輯（判準詞表、門檻、樣板、回覆解析、卡名）單一份在 lib，本機與遠端萃取共用
    _EMOTION_WORDS, _DECISION_SIGNAL_WORDS, _EMOTIONAL_COMMITMENT,
    DECISION_MIN_CONF, DECISION_REVIEW_CONF,
    decision_prompt, parse_decision_response, decision_slug,
)
from lib.atom_io import auto_local_enabled, write_atom
from lib.memory_layout import assert_memory_path_allowed, pending_dir
from lib.transcript import last_assistant_text
from wg_evasion import evaluate_session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from ollama_client import get_client

# Windows cp950 → UTF-8
if sys.platform == "win32":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


# ─── Emotion / mixed-sentence patterns（詞表在 lib/ollama_extract_core）─────────

SNIPPET_MAX = 200   # 助手前一句取的字數上限（與記憶伺服器摘要的短引文欄同長）


def _is_mixed_sentence(prompt: str) -> bool:
    """Detect emotion + decision signal co-existing."""
    return bool(_EMOTION_WORDS.search(prompt) and _DECISION_SIGNAL_WORDS.search(prompt))


def _is_emotional_commitment(prompt: str) -> bool:
    """Detect emotional commitment patterns (「絕不/再也不」+ emotion)."""
    return bool(_EMOTIONAL_COMMITMENT.search(prompt) and _EMOTION_WORDS.search(prompt))


# ─── 一次性 session 指示 ──────────────────────────────────────────────────────
# 派給「這個 session」的角色、工作步驟、派工單路徑只在這次有效。它們常帶「一律／必須」而被偵測閘當成決策，
# 但不是跨專案知識；寫成根層 atom 會在之後每個 session 被注入（不相關卻佔 token）。
# 是不是決策交 LLM 判（L1／L2 prompt 有同一條準則）；這裡只攔「整則每個子句都對上一次性派工樣板」的情況，
# 省一次 LLM、也不讓它有機會誤寫。樣板與判定在 lib/harness_text（Quote 自動填共用同一套），規則說明見該處。
from lib.harness_text import (  # noqa: E402
    KICKOFF_CLAUSES as _KICKOFF_CLAUSES,
    kickoff_clause_kind as _kickoff_clause_kind,
    kickoff_clauses as _kickoff_clauses,
    session_directive_reason as _session_directive_reason,
)


# ─── Prompt template loading ──────────────────────────────────────────────────

_PROMPTS_DIR = Path(_CLAUDE_ROOT) / "prompts"   # 程式碼樹的樣板（worktree 裡跑就用 worktree 的）


def _extract_prompt_block(raw: str) -> str:
    """Extract the LAST fenced code block (the actual prompt).

    L2 prompt file contains an Output Schema ```json block before the real
    prompt block — taking the last match guarantees we get the prompt.
    """
    matches = re.findall(r"```(?:\w+)?\n(.*?)```", raw, re.DOTALL)
    return matches[-1] if matches else raw


def _load_l1_prompt(user_prompt: str) -> str:
    """Load L1 prompt template and fill {{user_prompt}}."""
    template_path = _PROMPTS_DIR / "user-decision-l1.md"
    try:
        raw = template_path.read_text(encoding="utf-8")
        template = _extract_prompt_block(raw)
        return template.replace("{{user_prompt}}", user_prompt)
    except (OSError, UnicodeDecodeError) as e:
        _atom_debug_error("user-extract:load_l1_prompt", e)
        return ""


def _load_l2_prompt(user_prompt: str, assistant_last: str) -> str:
    """Load L2 prompt template and fill placeholders（組法在 lib/ollama_extract_core.decision_prompt）。"""
    try:
        return decision_prompt(user_prompt, assistant_last)
    except (OSError, UnicodeDecodeError) as e:
        _atom_debug_error("user-extract:load_l2_prompt", e)
        return ""


# ─── Transcript helper: get assistant last 600 chars ─────────────────────────

def _get_assistant_last_600(session_id: str, cwd: str) -> str:
    """Read last assistant block from transcript, return last 600 chars."""
    transcript = get_transcript_path(session_id, cwd)
    if not transcript:
        return ""
    last_text = last_assistant_text(transcript)
    return last_text[-600:] if last_text else ""


# ─── LLM calls ───────────────────────────────────────────────────────────────

def _parse_l1_response(raw: str) -> Optional[bool]:
    """Parse L1 response robustly. Handles truncated JSON, variant keys."""
    if not raw:
        return None
    raw = raw.strip()

    # Try full JSON parse
    try:
        match = re.search(r'\{[^}]*\}', raw)
        if match:
            data = json.loads(match.group(0))
            # Accept variant keys: is_decision, decision, is_long_term_rule
            for key in ("is_decision", "decision", "is_long_term_rule"):
                if key in data:
                    return bool(data[key])
    except (json.JSONDecodeError, ValueError):
        pass

    # Fallback: search for boolean value after any key containing "decision"/"rule"
    lower = raw.lower()
    if re.search(r'"(?:is_decision|decision|is_long_term_rule)"\s*:\s*true', lower):
        return True
    if re.search(r'"(?:is_decision|decision|is_long_term_rule)"\s*:\s*false', lower):
        return False

    # Last resort: truncated JSON — look for `: true` pattern
    if ": true" in lower and "false" not in lower:
        return True
    if ": false" in lower:
        return False

    return None


def _call_l1(prompt_text: str) -> Optional[bool]:
    """L1: binary yes/no，用 backend 預設模型（remote gemma4:e4b 優先，掛了自動換 local qwen3:1.7b）。

    不指定 model：指定了就只送設定模型名相符的 backend，會跳過 remote 先等 local CPU 冷載入逾時。
    """
    try:
        client = get_client()
        raw = client.generate(
            prompt_text,
            timeout=15,
            think=False,
            temperature=0,
            num_predict=30,
        )
        return _parse_l1_response(raw)
    except Exception as e:
        _atom_debug_error("user-extract:_call_l1", e)
        return None


def _parse_l2_response(raw: str) -> Optional[Dict]:
    """Parse L2 JSON response. Handles code fences, truncation（解析在 lib/ollama_extract_core.parse_decision_response）。"""
    return parse_decision_response(raw)


def _call_l2(prompt_text: str) -> Optional[Dict]:
    """L2: gemma4:e4b structured extraction. Falls back to default model."""
    try:
        client = get_client()
        # Try preferred model first
        raw = client.generate(
            prompt_text,
            model="gemma4:e4b",
            timeout=120,
            think="auto",
            temperature=0,
            num_predict=200,
        )
        result = _parse_l2_response(raw)
        if result:
            return result

        # Fallback: use default backend model (auto-select)
        raw = client.generate(
            prompt_text,
            timeout=120,
            think="auto",
            temperature=0,
            num_predict=200,
        )
        return _parse_l2_response(raw)
    except Exception as e:
        _atom_debug_error("user-extract:_call_l2", e)
        return None


# ─── State I/O ────────────────────────────────────────────────────────────────

def _read_state(session_id: str) -> Optional[Dict]:
    """Read state-{sid}.json."""
    state_path = WORKFLOW_DIR / f"state-{session_id}.json"
    if not state_path.exists():
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


# ─── Atom write via MCP subprocess ───────────────────────────────────────────

def _slug_from_statement(statement: str) -> str:
    """Generate a filesystem-safe slug from statement（規則在 lib/ollama_extract_core.decision_slug）。"""
    return decision_slug(statement)


# 專案規則的「線索詞」（規則 PROJECT_RULE_WORDS_ARE_HINTS）：命中只代表「疑似專案專屬」，不替 AI 定案。
_PROJECT_RULE_MARKERS = (
    "此專案", "本專案", "這個專案", "專案內", "上傳", "上傳到", "發布", "publish", "deploy",
    "commit", "svn", "git", "必須", "禁止", "不得", "一律",
)


def project_rule_signal(statement: str, slug: str, triggers: List[str], cwd: str, l2_scope: str) -> Dict[str, Any]:
    """內容是不是「針對專案的規則」（該落 shared）：回 {"verdict": rule|hint|none, "why", "hits"}。
    rule（可定案）：L2（LLM）判 shared/project；或內容帶目前專案的專名／專案路徑／已登記專案名（realm_gate 查得到的事實）。
    hint（只是線索，規則 PROJECT_RULE_WORDS_ARE_HINTS）：只命中線索詞或字面「此專案」這類字樣 → 不自動定案，
    呼叫端落 personal 並列為「疑似專案專屬，待確認」（/memory classify 的建議表會再浮出）。
    none：沒有任何訊號。"""
    if str(l2_scope or "").lower() in ("shared", "project"):
        return {"verdict": "rule", "why": i18n.t("hook.user_extract_worker.l2_llm_judged_shared"), "hits": []}
    text = statement or ""
    low = text.lower()
    word_hits = [m for m in _PROJECT_RULE_MARKERS if m.lower() in low]
    if cwd:
        try:
            from lib.realm_gate import (LITERAL_SOURCE, is_core_root, project_root_of, scan_known_projects,
                                        scan_texts)
            root = project_root_of(cwd)
            # 只認「目前所在專案」的專名；根層 cwd 提到別的專案不代表是那個專案的規則
            if not is_core_root(root):
                fields = {"title": slug, "triggers": list(triggers or []), "knowledge": [text]}
                hits = scan_texts(root, fields) + scan_known_projects(fields)
                facts = sorted({h["term"] for h in hits if h["source"] != LITERAL_SOURCE})
                if facts:
                    return {"verdict": "rule", "why": i18n.t("hook.user_extract_worker.contains_project_proper_names") + i18n.t("hook.user_extract_worker.list_sep").join(facts[:4]), "hits": facts}
        except Exception as e:  # noqa: BLE001 — 專名推導失敗只失去這一路訊號
            _atom_debug_error("user-extract:project_rule_gate", e)
    if word_hits:
        return {"verdict": "hint", "why": i18n.t("hook.user_extract_worker.possibly_project_specific_confirmed") + i18n.t("hook.user_extract_worker.list_sep").join(word_hits[:4]) + i18n.t("hook.user_extract_worker.msg_x"),
                "hits": word_hits}
    return {"verdict": "none", "why": i18n.t("hook.user_extract_worker.personal_preference_no_project"), "hits": []}


REJECT_REALM_OFF = "realm OFF"            # 自動歸本地開著、詞表卻沒載入
REJECT_CATEGORY = "category REJECT"       # 全域卡分不出範疇（詞庫沒中、LLM 不確定）
REJECT_CATEGORY_ERROR = "category ERROR"  # 分類器本身出錯


def classify_write_target(write_scope: str, slug: str, triggers: List[str], statement: str,
                          config: Dict[str, Any]) -> Dict[str, Any]:
    """程式寫手寫卡前的範疇閘（lib/atom_io.write_atom 永不自動分類：scope=global／shared 的 create 要呼叫端給 domain）。
    決策萃取寫卡（_write_atom_via_mcp）與記憶伺服器客端照做候選卡（lib/server_proxy）共用這一支。只判不寫。
    回 {scope, realm, domain, reject, reason}：
      global：自動歸本地（realm.auto_migrate）開著，先照詞表判 local（core 全專案注入／local 只在 ~/.claude 注入；
        MCP 寫入鏈在 js 端會自動分，hook 寫入鏈寫前就分才與 MCP 對齊，安全預設 core），詞表沒載入 → reject REJECT_REALM_OFF；
        沒歸本地就判核心範疇（詞庫 → 本地 LLM，lib.atom_locations.classify_category），分不出 → reject
        REJECT_CATEGORY／REJECT_CATEGORY_ERROR（不落 Else）。
      shared：判 shared/<Lv1>/ 範疇，分不出就 scope 改 personal、reason 寫原因（不丟知識、不拒寫；
        專案規則只是暫時掛在本人名下，存量分流時再搬）。
      其餘 scope 原樣回，不分類。"""
    out: Dict[str, Any] = {"scope": write_scope, "realm": None, "domain": None, "reject": None, "reason": ""}
    if write_scope == "global" and auto_local_enabled(config):   # 自動歸本地關著：不分、詞表缺也不擋，走下面的核心範疇
        try:
            from lib.atom_locations import classify_realm
            rc = classify_realm(slug, triggers)
            if rc.get("realm") == "disabled":
                out["reject"] = REJECT_REALM_OFF
                return out
            if rc.get("realm") == "local" and rc.get("domain") and not rc.get("protected"):
                out["realm"], out["domain"] = "local", rc["domain"]
        except Exception as e:  # noqa: BLE001 — 分不出就走 core（原行為）
            _atom_debug_error("user-extract:classify_realm", e)
    if write_scope == "global" and out["realm"] is None:
        try:
            from lib.atom_locations import classify_category
            cls = classify_category(slug, triggers, layer="core", excerpt=statement, config=config)
        except Exception as e:  # noqa: BLE001 — 分類器本身炸＝error 態
            cls = {"status": "error", "category": None, "reason": repr(e)}
        if cls.get("status") in ("lex", "llm") and cls.get("category"):
            out["domain"] = cls["category"]
        else:
            out["reject"] = REJECT_CATEGORY_ERROR if cls.get("status") == "error" else REJECT_CATEGORY
            out["reason"] = cls.get("reason", "")
    if write_scope == "shared":
        try:
            from lib.atom_locations import classify_category
            cls = classify_category(slug, triggers, layer="shared", excerpt=statement, config=config)
        except Exception as e:  # noqa: BLE001
            cls = {"status": "error", "category": None, "reason": repr(e)}
        if cls.get("status") in ("lex", "llm") and cls.get("category"):
            out["domain"] = cls["category"]
        else:
            out["scope"], out["reason"] = "personal", cls.get("reason", "")
    return out


def _write_atom_via_mcp(
    l2_result: Dict, candidate: Dict, session_id: str, user: str,
    config: Dict,
) -> str:
    """Write atom via funnel write_atom (lib/atom_io).

    走 funnel — 自動產生 audit log + 統一 atomic write 行為。
    Returns 'wrote' | 'deduped' | 'failed'.
    """
    statement = l2_result.get("statement", "")
    scope = l2_result.get("scope", "personal")
    audience_raw = l2_result.get("audience", "programmer")
    triggers = l2_result.get("trigger", [])
    if not isinstance(triggers, list):
        triggers = [str(triggers)]
    triggers = [t.strip() for t in triggers if t and str(t).strip()]
    if not triggers:
        triggers = ["auto"]
    turn_id = candidate.get("turn_id", "")
    cwd = candidate.get("cwd", "")

    audience_list = (
        [a.strip() for a in audience_raw.split(",") if a.strip()]
        if isinstance(audience_raw, str)
        else list(audience_raw or [])
    )

    # Title 對拍原行為：從 statement 推導的 slug 當 title（funnel 內部會 slugify）。
    slug = _slug_from_statement(statement)
    knowledge_lines = [f"- [臨] {statement}", f"<!-- src: {turn_id} -->"]

    # 落點三分：cwd 在 ~/.claude → global（~/.claude 本身即 global root）；
    # 專案內且內容是「專案規則」（L2 判 shared，或提到目前專案的專名／路徑）→ shared 並記提出者
    # （Author=使用者，日後異議找 Author）；只命中線索詞（此專案／上傳／必須／禁止…）→ 不定案，落 personal、
    # 留帳 guard-scope_hint，等 /memory classify 建議表列「疑似專案專屬，待確認」由人判；其餘 → 本人×專案 personal。
    in_claude_dir = _is_under_claude_dir(cwd) if cwd else False
    sig = {"verdict": "none"} if in_claude_dir else project_rule_signal(statement, slug, triggers, cwd, scope)
    if in_claude_dir:
        write_scope = "global"
    elif sig["verdict"] == "rule":
        write_scope = "shared"
    else:
        write_scope = "personal"
        if sig["verdict"] == "hint":
            print(i18n.t("hook.user_extract_worker.scope_hint_user_extract", slug=slug, sig=sig['why']),
                  file=sys.stderr)
            append_guard_log("scope_hint", {"event": "hint", "rule": "PROJECT_RULE_WORDS_ARE_HINTS", "session_id": session_id,
                                            "slug": slug, "hits": sig["hits"], "statement": statement[:120]})

    # 去重預檢：用 funnel 的正規定位（locate_atom）找既有檔。核心層 atom 住
    # memory/<範疇>/[Lv2]/，自算扁平路徑永遠 miss、去重形同死碼。
    pre_path = None
    try:
        from lib.atom_io import locate_atom
        loc = locate_atom(slug, write_scope, project_cwd=cwd or None, user=user)
        if getattr(loc, "ok", False) and getattr(loc, "path", None) and Path(loc.path).exists():
            pre_path = Path(loc.path)
    except Exception as e:  # noqa: BLE001 — 定位失敗只失去去重，不擋寫入
        _atom_debug_error("user-extract:locate", e)
    if pre_path is not None:
        try:
            existing = pre_path.read_text(encoding="utf-8")
            if statement in existing:
                return "deduped"
        except (OSError, UnicodeDecodeError):
            pass
        # 同名不同意 → 改名（funnel 以 title slugify）
        for i in range(2, 10):
            alt_slug = f"{slug}-{i}"
            if not (pre_path.parent / f"{alt_slug}.md").exists():
                slug = alt_slug
                break

    # 範疇寫入閘（判法與各態在 classify_write_target）：分不出 → 拒寫，候選改進 _pending.candidates.md＋stderr 浮訊號
    target = classify_write_target(write_scope, slug, triggers, statement, config)
    if target["reject"] == REJECT_REALM_OFF:   # 詞表沒載入：判不出就不落卡，候選留在候選檔（開場紅字已講怎麼補）
        _write_pending_candidate(l2_result, candidate, user, cwd, prefix=f"[{REJECT_REALM_OFF}]")
        return "rejected"
    if target["reject"]:
        tag = "ERROR" if target["reject"] == REJECT_CATEGORY_ERROR else "REJECT"
        print(f"[category] {tag} user-extract '{slug}': {target['reason']}",
              file=sys.stderr)
        _write_pending_candidate(l2_result, candidate, user, cwd,
                                 prefix=f"[{target['reject']}]")
        return "rejected"
    if target["scope"] != write_scope:
        print(f"[category] shared→personal fallback user-extract '{slug}': {target['reason']}",
              file=sys.stderr)
    write_scope, realm, domain = target["scope"], target["realm"], target["domain"]

    # 來源：Source 指到 session（turn_id 非 transcript uuid，故只記 session＋日期）；
    # Quote 存使用者原話（消毒單行 ≤200 字），transcript 清掉後仍回得出原句。
    provenance = None
    quote_line = None
    try:
        from lib.provenance import format_quote, format_source_session, is_kickoff_text, sanitize_quote
        from datetime import date as _date
        if session_id:
            provenance = format_source_session(session_id, None, _date.today().isoformat())
        prompt_text = candidate.get("prompt", "") or ""
        # 開工句裡夾的決策可以萃成卡，但開工句本身不是那張卡的使用者原話（判定同 wg_provenance）
        q = "" if is_kickoff_text(prompt_text) else sanitize_quote(prompt_text)
        quote_line = format_quote(q) if q else None
    except Exception as e:
        _atom_debug_error("user-extract:provenance", e)
    try:
        result = write_atom(
            title=slug,
            scope=write_scope,
            confidence="[臨]",
            triggers=triggers,
            knowledge=knowledge_lines,
            audience=audience_list or None,
            user=user,
            project_cwd=cwd or None,
            mode="create",
            source="hook:user-extract",
            author=user,  # 提出此規則的使用者；來源標記走知識段的 <!-- src: turn --> 與 audit source
            domain=domain,
            realm=realm,
            provenance=provenance,
            quote=quote_line,
        )
    except Exception as e:
        _atom_debug_error("user-extract:_write_atom", e)
        return "failed"

    if result.ok:
        # 卡的實際落點記回這筆（呼叫端傳進來的 candidate 就是 confirmed_extraction）：UPS 通知與否決問句才指得出要撤哪張
        candidate["atom_path"] = str(getattr(result, "path", None) or "")
        return "wrote"
    err = result.error or ""
    if "already exists" in err:
        return "deduped"
    if (getattr(result, "extra", None) or {}).get("blocked") == "sensitive":   # 背景沒人判隱私：知識落根層待審，不丟
        from lib.atom_io import write_sensitive_pending
        return "rejected" if write_sensitive_pending(slug, knowledge_lines) else "failed"
    _atom_debug_error("user-extract:_write_atom", Exception(err))
    return "failed"


def _project_memory_ready(project_root: Path) -> bool:
    """專案層記憶算不算已初始化。安裝版一律 True（照舊）；插件版要 <專案>/.claude/memory/ 在、而且有
    tools/init-project-memory.py 建的 MEMORY.md 或 _atom_index.json 其一（只有空資料夾不算）。"""
    from lib.edition import edition, PLUGIN
    if edition() != PLUGIN:
        return True
    mem = project_root / ".claude" / "memory"
    return (mem / "MEMORY.md").is_file() or (mem / "_atom_index.json").is_file()


def _write_pending_candidate(
    l2_result: Dict, candidate: Dict, user: str, cwd: str, prefix: str = "",
) -> bool:
    """Write conf 0.70-0.92 candidate to _pending.candidates.md.
    `prefix`（如 "[category REJECT]"）：範疇閘拒寫的候選沿用同檔，前綴標明原因。"""
    project_root = find_project_root(cwd) if cwd else None
    if project_root and not _project_memory_ready(Path(project_root)):
        project_root = None   # 插件版：專案記憶沒初始化就不在使用者專案裡建資料夾，落資料根（讀者兩處都掃）
    mem_root = Path(project_root) / ".claude" / "memory" if project_root else CLAUDE_DIR / "memory"
    auto_dir = pending_dir(mem_root, user)
    pending_file = auto_dir / "_pending.candidates.md"
    if not assert_memory_path_allowed(pending_file):   # 記憶根允許清單閘：不合法就不寫（stderr 已印一行）
        return False
    auto_dir.mkdir(parents=True, exist_ok=True)

    statement = l2_result.get("statement", "")
    conf = l2_result.get("conf", 0.0)
    scope = l2_result.get("scope", "personal")
    turn_id = candidate.get("turn_id", "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    lead = f"{prefix} " if prefix else ""
    entry = f"- {lead}[{now}] conf={conf:.2f} scope={scope} turn={turn_id}: {statement}\n"

    try:
        with open(pending_file, "a", encoding="utf-8", newline="\n") as f:
            f.write(entry)
        return True
    except OSError:
        return False


# ─── Merge history log ────────────────────────────────────────────────────────

def _append_merge_history(session_id: str, action: str, details: str = "") -> bool:
    """Append to _merge_history.log；寫不進去回 False 並 stderr 一行（不靜默）。"""
    log_path = WORKFLOW_DIR / "_merge_history.log"
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"[{ts}] action={action} session={session_id} {details}\n")
        return True
    except OSError as e:
        print(i18n.t("hook.user_extract_worker.user_extract_cannot_write", log_path=log_path, error=e), file=sys.stderr)
        return False


def _record_skip(session_id: str, reason: str, candidate: Dict, text: str) -> bool:
    """候選不送萃取時在萃取紀錄留一行原因（可觀測，不靜默）；寫不進去回 False，呼叫端把候選留在佇列等下次再記。"""
    excerpt = " ".join((text or "").split())[:60]
    return _append_merge_history(session_id, "user-extract-skip",
                                 f"reason={reason} turn={candidate.get('turn_id', '')} text={excerpt!r}")


# ─── 候選的使用者原話與回合序號 ────────────────────────────────────────────────
# UPS 的意圖偵測（hooks/handlers/ups_gates.py 的 User Decision Detector）把像決策的那則使用者原話排進
# state.pending_user_extract[]：{turn_id: "<session_id>-<回合序號>", prompt, score, matched, ts}。
# 本機萃取（run_user_extraction）與送記憶伺服器的摘要（hooks/handlers/session_end.py 的 job/extract_hint）都用下面兩支取。

def candidate_text(candidate: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """候選 → (使用者自己打的字（保留換行）, 不送萃取的原因)；原因是 None 才送。
    來源權威不交 LLM 判：舊版排進佇列的通知、其他 session 的訊息、貼上的材料在這裡擋下（not-user-typed）；
    一次性 session 指示也不送（session-directive(<樣板>)）。"""
    typed = user_own_text(candidate.get("prompt", "") or "", keep_lines=True)
    directive = _session_directive_reason(typed) if typed else None
    if not typed or directive:
        return typed, (f"session-directive({directive})" if typed else "not-user-typed")
    return typed, None


_CODE_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)   # 程式碼圍欄整段（沒收尾的到結尾）


def _parse_ts(value: Any) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return ts if ts.tzinfo else None   # 沒時區的比不了先後（逐字稿是 UTC Z、候選是本地帶時差）


def candidate_assistant_prev(candidate: Dict[str, Any], assistant_texts: List[Tuple[str, str]]) -> str:
    """候選那回合之前助手最後一則文字（記憶伺服器摘要的 assistant_prev，伺服器填進 L2 prompt 的「助手前一句」）。
    assistant_texts 是 lib/transcript.assistant_texts_with_time 讀出的 (時間, 文字)——同 _get_assistant_last_600 的讀法，
    只看文字區塊；這裡只取候選 ts（UPS 排進佇列的時間）之前最後一則，去掉程式碼圍欄、空白併成一格，取前 SNIPPET_MAX 字。
    候選沒有 ts 或之前沒有助手文字回 ""。"""
    before = _parse_ts(candidate.get("ts"))
    if before is None:
        return ""
    prev = ""
    for at, text in assistant_texts:
        ts = _parse_ts(at)
        if ts is not None and ts < before:
            prev = text
    return " ".join(_CODE_FENCE_RE.sub(" ", prev).split())[:SNIPPET_MAX]


def candidate_turn(candidate: Dict[str, Any]) -> int:
    """候選的回合序號：turn_id 最後一個 "-" 之後的數字（UPS 當時的 topic_tracker.prompt_count）；讀不出回 0。"""
    tail = str(candidate.get("turn_id") or "").rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


# ─── Main extraction pipeline ────────────────────────────────────────────────

def run_user_extraction(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Main pipeline: process pending_user_extract candidates."""
    session_id = ctx.get("session_id", "")
    cwd = ctx.get("cwd", "")
    config = ctx.get("config", {})
    user = ctx.get("user") or get_current_user()

    ue_config = config.get("userExtraction", {})
    token_budget = ue_config.get("tokenBudget", 240)

    state = _read_state(session_id)
    if not state:
        return {"processed": 0, "confirmed": 0, "skipped": 0}

    pending = state.get("pending_user_extract", [])
    if not pending:
        return {"processed": 0, "confirmed": 0, "skipped": 0}

    # Get assistant context
    assistant_last = _get_assistant_last_600(session_id, cwd)

    # Session budget tracker
    budget = SessionBudgetTracker(budget=token_budget)

    confirmed_extractions = []
    processed_indices = []
    stats = {"processed": 0, "confirmed": 0, "skipped": 0, "l1_yes": 0, "l1_no": 0,
             "skipped_not_user": 0, "skipped_directive": 0}
    l2_confs: List[float] = []  # for avg_l2_conf in session evaluator
    dedup_hit = 0
    l2_ran = False

    for idx, candidate in enumerate(pending):
        prompt_text = candidate.get("prompt", "") or ""
        stats["processed"] += 1

        # ── 來源重驗（空候選也算）＋一次性 session 指示：不送 LLM，萃取紀錄留一行 skip 原因（判法在 candidate_text）──
        typed, reason = candidate_text(candidate)
        if reason:
            if _record_skip(session_id, reason, candidate, prompt_text):
                processed_indices.append(idx)   # 紀錄寫進去才清佇列；寫不進去留著下次再記
            stats["skipped"] += 1
            stats["skipped_directive" if typed else "skipped_not_user"] += 1
            continue
        prompt_text = typed
        candidate["prompt"] = typed   # 之後的 L1／L2 與 atom 的 Quote 都用清理後的文字

        # ── Mixed sentence detection ──────────────────────────────────
        if _is_mixed_sentence(prompt_text):
            _atom_debug_log(
                "user-extract:mixed",
                f"Mixed sentence skipped: {prompt_text[:80]}",
                config,
            )
            # Will be surfaced via systemMessage by guardian
            processed_indices.append(idx)
            stats["skipped"] += 1
            continue

        # ── Emotional commitment detection ───────────────────────────
        if _is_emotional_commitment(prompt_text):
            _atom_debug_log(
                "user-extract:emotional",
                f"Emotional commitment → 24h cooldown: {prompt_text[:80]}",
                config,
            )
            # Mark for 24h cooldown — leave in pending with cooldown timestamp
            candidate["emotional_commitment"] = True
            candidate["cooldown_until"] = (
                datetime.now().timestamp() + 86400  # 24h
            )
            stats["skipped"] += 1
            continue

        # ── Budget check ──────────────────────────────────────────────
        if budget.is_exceeded():
            _atom_debug_log(
                "user-extract:budget",
                f"Budget exceeded ({budget.remaining()} remaining), stopping",
                config,
            )
            break

        l1_only = budget.remaining() <= 20  # <20 tok left → L1 only

        # ── L1: binary yes/no ─────────────────────────────────────────
        l1_prompt = _load_l1_prompt(prompt_text)
        if not l1_prompt:
            processed_indices.append(idx)
            stats["skipped"] += 1
            continue

        # Budget counts user-side delta only (amortized user-delta tok, not wall
        # cost). Few-shot template is a fixed overhead independent of pending count.
        l1_tok = _estimate_tokens(prompt_text) + 12  # user prompt + ~12 tok yes/no response
        budget.spend(l1_tok)

        l1_result = _call_l1(l1_prompt)
        if l1_result is None:
            # Timeout / error → skip, keep pending for retry
            candidate["retry_count"] = candidate.get("retry_count", 0) + 1
            if candidate["retry_count"] > 2:
                processed_indices.append(idx)  # >2 retries → discard
            stats["skipped"] += 1
            continue

        if not l1_result:
            # L1 says not a decision
            processed_indices.append(idx)
            stats["l1_no"] += 1
            continue

        stats["l1_yes"] += 1

        # ── Budget gate: L1-only mode ─────────────────────────────────
        if l1_only:
            _atom_debug_log(
                "user-extract:budget",
                f"L1-only mode (budget={budget.remaining()}), skipping L2",
                config,
            )
            processed_indices.append(idx)
            stats["skipped"] += 1
            continue

        # ── L2: structured extraction ─────────────────────────────────
        l2_prompt = _load_l2_prompt(prompt_text, assistant_last)
        if not l2_prompt:
            processed_indices.append(idx)
            stats["skipped"] += 1
            continue

        # Budget counts user-side delta only (user prompt + assistant context
        # window + ~180 tok structured response). Few-shot template is fixed
        # overhead.
        l2_tok = (
            _estimate_tokens(prompt_text)
            + _estimate_tokens(assistant_last[:600])
            + 180
        )
        budget.spend(l2_tok)

        l2_result = _call_l2(l2_prompt)
        if l2_result is None:
            candidate["retry_count"] = candidate.get("retry_count", 0) + 1
            if candidate["retry_count"] > 2:
                processed_indices.append(idx)
            stats["skipped"] += 1
            continue

        l2_ran = True

        # Check L2 decision
        if not l2_result.get("decision", False):
            processed_indices.append(idx)
            continue

        conf = l2_result.get("conf", 0.0)
        try:
            l2_confs.append(float(conf))
        except (TypeError, ValueError):
            pass

        # ── Conf-based routing ────────────────────────────────────────
        if conf < DECISION_REVIEW_CONF:
            # Low confidence → skip
            processed_indices.append(idx)
            continue

        if conf < DECISION_MIN_CONF:
            # Medium confidence → write to _pending.candidates.md
            _write_pending_candidate(l2_result, candidate, user, cwd)
            processed_indices.append(idx)
            _atom_debug_log(
                "user-extract:pending",
                f"conf={conf:.2f} → _pending.candidates: {l2_result.get('statement', '')[:60]}",
                config,
            )
            continue

        # ── conf ≥ 0.92 → confirmed ──────────────────────────────────
        confirmed_extractions.append({
            "statement": l2_result.get("statement", ""),
            "scope": l2_result.get("scope", "personal"),
            "audience": l2_result.get("audience", "programmer"),
            "trigger": l2_result.get("trigger", []),
            "conf": conf,
            "turn_id": candidate.get("turn_id", ""),
            "cwd": cwd,
            "prompt": candidate.get("prompt", ""),  # 使用者原話 → atom `- Quote:`
        })
        processed_indices.append(idx)
        stats["confirmed"] += 1

        _atom_debug_log(
            "user-extract:confirmed",
            f"conf={conf:.2f} → confirmed: {l2_result.get('statement', '')[:80]}",
            config,
        )

    # ── Write confirmed extractions to state for guardian ─────────────
    if confirmed_extractions:
        state.setdefault("confirmed_extractions", []).extend(confirmed_extractions)

    # ── Ack-then-clear processed candidates ───────────────────────────
    if processed_indices:
        ack_then_clear(session_id, "pending_user_extract", processed_indices)

    # ── Direct atom write for confirmed (pre-write, pending user veto) ──
    # 先寫 atom 再存 state，讓每筆 confirmed_extraction 帶 write_result，
    # UPS 宣告時能區分成功/失敗（可觀測性鐵律：寫入失敗必須浮出訊號）。
    write_failed: List[str] = []
    category_rejected: List[str] = []
    for ext in confirmed_extractions:
        result = _write_atom_via_mcp(ext, ext, session_id, user, config)
        ext["write_result"] = result
        if result == "deduped":
            dedup_hit += 1
        elif result == "failed":
            write_failed.append(ext.get("statement", "")[:80])
        elif result == "rejected":  # 範疇閘分不出或隱私字眼擋下 → 候選已進 _pending.candidates.md
            category_rejected.append(ext.get("statement", "")[:80])

    # Save state with confirmed_extractions (含 write_result)：鎖裡重讀最新那份再加（同一把 state 鎖，拿不到留待併帳）
    if confirmed_extractions:
        def _apply(fresh_state: Dict[str, Any]) -> bool:
            fresh_state.setdefault("confirmed_extractions", []).extend(confirmed_extractions)
            if write_failed:
                fresh_state.setdefault("user_extract_write_failed", []).extend(write_failed)
            if category_rejected:
                fresh_state.setdefault("user_extract_category_rejected", []).extend(category_rejected)
            return True
        update_state_locked(session_id, _apply)

    # ── Merge history log ─────────────────────────────────────────────
    _append_merge_history(
        session_id,
        "auto-extract-v41",
        f"processed={stats['processed']} confirmed={stats['confirmed']} "
        f"l1_yes={stats['l1_yes']} l1_no={stats['l1_no']} skipped={stats['skipped']} "
        f"skipped_not_user={stats['skipped_not_user']} skipped_directive={stats['skipped_directive']}",
    )

    # ── Augment stats for session evaluator ──
    avg_l2_conf = (sum(l2_confs) / len(l2_confs)) if l2_confs else 0.0
    token_used = max(0, budget._budget - budget.remaining())
    stats["avg_l2_conf"] = round(avg_l2_conf, 4)
    stats["dedup_hit"] = dedup_hit
    stats["token_used"] = token_used
    stats["l2_ran"] = l2_ran

    _atom_debug_log(
        "user-extract:summary",
        f"session={session_id} | {json.dumps(stats, ensure_ascii=False)}",
        config,
    )

    # ── Session evaluator — run on latest state snapshot ──
    try:
        fresh_state = _read_state(session_id) or state
        score_entry = evaluate_session(session_id, fresh_state, config, stats)
        _atom_debug_log(
            "user-extract:score",
            f"session={session_id} weighted={score_entry['scores']['weighted_total']}",
            config,
        )
    except Exception as e:
        _atom_debug_error("user-extract:evaluate_session", e)

    return stats


# ─── Entry point ──────────────────────────────────────────────────────────────

def main():
    try:
        raw_input = sys.stdin.read()
        ctx = json.loads(raw_input)
        if ctx.get("session_id"):   # 這支 worker 寫的卡算這場的（lib/atom_io 插件點 AtomIo.written 取這個環境變數）
            os.environ["CLAUDE_CODE_SESSION_ID"] = str(ctx["session_id"])
        result = run_user_extraction(ctx)
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
    except Exception as e:
        print(f"[user-extract-worker] error: {e}", file=sys.stderr)
        _atom_debug_error("user-extract-worker:main", e)
        sys.stdout.write(json.dumps({"processed": 0, "confirmed": 0, "error": str(e)}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # Silent failure — never block Claude Code
