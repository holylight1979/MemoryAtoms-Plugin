#!/usr/bin/env python3
"""
memory-write-gate.py — Atomic Memory Write Gate (v2.1)

寫入前品質評估 + 去重檢查。呼叫端：MCP atom_write（tools/workflow-guardian-mcp/lib/funnel.js execWriteGate，stdin JSON）。

Usage:
    python memory-write-gate.py --content "知識文字" [--classification "[觀]"] [--trigger-context "..."]
    python memory-write-gate.py --content "知識" --explicit-user
    python memory-write-gate.py --batch items.jsonl

Output: JSON {action, quality_score, reason, dedup_match?, kind, route_to, budget, missing_sections, depends_missing, how}
stdin JSON 另收 mode/existing_path/actions/depends/kind_hint/skip_gate（分型；舊呼叫端不給＝create 全檢）
與 dedupe（去重宣告 {verdict, of, why}：相似度達門檻時不再直接拒寫，回要宣告（need_declaration）＋候選卡，
等 AI 宣告同一條／取代／不同；config write_gate.dedupe_declaration=false 退回舊行為）

Requirements: Python 3.8+. Vector dedup needs the Memory Vector Service (port: lib.project_root.vector_service_port).
"""

import argparse
import importlib.util
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ─── Constants ───────────────────────────────────────────────────────────────

# lib 一律從本腳本所在 repo 根載入（worktree 內跑 verify 不得撈到 live 的 lib）；CLAUDE_DIR 只管 config／audit 落點
_SELF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_SELF_ROOT))
from lib.project_root import claude_data_dir, vector_service_port  # noqa: E402
from lib.edition import layered_config  # noqa: E402  插件版出廠設定墊底
from lib.i18n import t  # noqa: E402

CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法
CONFIG_PATH = CLAUDE_DIR / "workflow" / "config.json"
AUDIT_LOG = CLAUDE_DIR / "memory" / "_vectordb" / "audit.log"

# 大小預算 + 樣式警告：規則單一來源 lib/atom_spec；import 失敗時退最小 fallback
# （預算常數內建、樣式警告停用）並照舊放行其餘檢查——本 gate 不因依賴缺失而更擋人。
try:
    from lib.atom_spec import (
        KNOWLEDGE_BUDGET_BYTES as _BUDGET_DEFAULT,
        knowledge_style_warnings as _style_warnings,
        knowledge_sections_bytes as _knowledge_bytes,
        slugify as _slugify,
        SLUG_STEM_MAX_BYTES as _SLUG_MAX,
    )
except Exception as _e:  # pragma: no cover
    print(f"[write-gate] lib.atom_spec unavailable, minimal fallback ({_e})",
          file=sys.stderr)
    _BUDGET_DEFAULT = 3072
    _SLUG_MAX = 200

    def _slugify(title):
        return title or ""

    def _style_warnings(text):
        return []

    def _knowledge_bytes(text):
        return len((text or "").encode("utf-8"))

# 分型（指標／互補／現況帳／導讀／一般）的五段表與 hub 預算：lib/hub_card 單一來源。
# import 失敗時退最小 fallback（沒有 hub 判定＝全部當一般卡、預算照舊），但訊號必浮出。
try:
    from lib.hub_card import (
        HUB_CARD_BUDGET, HUB_STANDARD_NAMES, check_hub_card_sections, is_hub_card, missing_labels,
        depends_paths, route_doc_for, ROUTE_FALLBACK, budget_limit_for,
    )
except Exception as _e:  # pragma: no cover
    print(f"[write-gate] lib.hub_card unavailable, kind detection degraded ({_e})",
          file=sys.stderr)
    HUB_CARD_BUDGET = 4096
    HUB_STANDARD_NAMES = "做什麼／部位與權威／動手前必問／已知病灶／驗法"
    ROUTE_FALLBACK = "_AIDocs"

    def check_hub_card_sections(text):
        return {"found": [], "missing": [], "headings": []}

    def is_hub_card(text, title="", kind_hint=None):
        return kind_hint == "hub"

    def budget_limit_for(text, default_limit, title="", kind_hint=None):
        return HUB_CARD_BUDGET if kind_hint == "hub" else int(default_limit)

    def missing_labels(keys):
        return list(keys)

    def depends_paths(depends):
        return [str(d) for d in (depends or [])]

    def route_doc_for(paths):
        return ROUTE_FALLBACK

# Quality score components
QUALITY_RULES = {
    "length_20": 0.15,       # content length > 20 chars
    "length_50": 0.10,       # content length > 50 chars
    "tech_terms": 0.15,      # >= 2 technical terms
    "explicit_user": 0.35,   # user explicitly triggered
    "concrete_value": 0.15,  # contains version/path/config value
    "non_transient": 0.10,   # not transient (no timeout/retry/暫時)
    "actionable": 0.15,      # contains action pattern (when X → do Y)
}

# Technical term patterns (common in dev context)
TECH_TERM_PATTERNS = [
    r"\b(?:API|SDK|CLI|HTTP|REST|gRPC|SQL|JSON|YAML|XML|CSV)\b",
    r"\b(?:Git|Docker|Kubernetes|Node|Python|TypeScript|Rust|Go)\b",
    r"\b(?:hook|middleware|endpoint|schema|migration|deploy|build)\b",
    r"\b(?:vector|embedding|LLM|RAG|token|chunk|index)\b",
    r"\b(?:protobuf|flatbuffers|WebSocket|SSE|OAuth|JWT)\b",
    r"\b(?:VRAM|GPU|CUDA|ONNX|model|inference)\b",
    r"(?:版本|設定|路徑|配置|參數|模組|元件|架構|框架)",
]

# Actionable patterns (indicates knowledge that tells you what to do/avoid)
# Note: CJK text has no spaces, so use \s* (optional) for CJK patterns
ACTIONABLE_PATTERNS = [
    r"(?:需要|必須)\s*.{5,}",                                 # CJK directive
    r"(?:不要|避免)\s*.{5,}",                                 # CJK prohibition
    r"(?:否則|不然)\s*.{3,}",                                 # CJK consequence
    r"(?:因為|由於|原因是)\s*.{5,}",                           # CJK causal
    r"(?:如果|when|if)\s*.{3,}(?:就|then|→)",                 # conditional
    r"(?:should|must|need to)\s+.{5,}",                       # EN directive
    r"(?:don't|avoid|never)\s+.{5,}",                         # EN prohibition
    r"(?:because|otherwise)\s+.{5,}",                         # EN causal
    r"→|->|＝>",                                               # arrow = causation
]

# Transient patterns (suggests ephemeral issue, not worth storing)
TRANSIENT_PATTERNS = [
    r"\b(?:timeout|retry|retried|timed?\s*out)\b",
    r"(?:暫時|臨時|偶發|一次性|retry|重試)",
    r"\b(?:pip install .* timeout|npm ERR! network)\b",
]

# Concrete value patterns (version, path, config)
CONCRETE_VALUE_PATTERNS = [
    r"\bv?\d+\.\d+(?:\.\d+)?\b",                    # version numbers
    r"[~/\\][\w./\\-]{5,}",                          # file paths
    r"\b\d{4,5}\b",                                   # port numbers
    r"\b(?:true|false|null|none)\b",                  # config values
    r'["\'][\w./-]+["\']',                            # quoted identifiers
    r"\b\w+=\w+\b",                                   # key=value
]

# Explicit user trigger phrases
EXPLICIT_TRIGGERS = [
    "記住", "以後都這樣", "永遠不要", "永遠", "always", "never",
    "remember", "from now on", "以後",
]

# 可再生內容（Compound Engineering 反事實）：能從最終程式碼／測試／既有文件直接讀出的
# 內容不該進 atom——拿掉它，未來不會重犯、也不用付昂貴重查成本。只加警告訊息，不進分數。
REGENERABLE_LINE_PATTERNS = {
    # `path/file.ext` — 摘要   （檔案索引／導覽目錄）
    "file_listing": re.compile(r"^\s*(?:[-*|]\s*)?`[^`\n]+\.[A-Za-z0-9]{1,5}`\s*(?:—|–|-|:|：|\|)", re.MULTILINE),
    # - `--flag` / `-x`：說明     （CLI 參數逐項）
    "option_listing": re.compile(r"^\s*(?:[-*|]\s*)?`?--?[A-Za-z][\w-]*`?\s*(?::|：|\|)", re.MULTILINE),
    # def foo(...) / function bar(...) / class Baz  （簽名清單）
    "signature_listing": re.compile(r"^\s*(?:[-*|]\s*)?`?(?:def|function|func|class|fn|public|private|static)\s+[A-Za-z_]\w*", re.MULTILINE),
}
REGENERABLE_LINE_MIN = 3
REGENERABLE_TITLE_WORDS = re.compile(
    r"(?:文件索引|目錄結構|檔案清單|檔案索引|函式清單|函數清單|參數一覽|參數說明|API 一覽|欄位說明|doc[- ]?index|file list|directory tree)",
    re.IGNORECASE,
)
REGENERABLE_CODE_FENCE_LINES = 8
REGENERABLE_HINT = t("cli.memory_write_gate.regenerable_hint")


def regenerable_signals(content: str) -> List[str]:
    """回可再生內容的訊號名清單（空＝沒命中）。純啟發式，只用來出警告，不擋。"""
    signals: List[str] = []
    for name, pat in REGENERABLE_LINE_PATTERNS.items():
        n = len(pat.findall(content))
        if n >= REGENERABLE_LINE_MIN:
            signals.append(f"{name}x{n}")
    if REGENERABLE_TITLE_WORDS.search(content):
        signals.append("index_title")
    fenced = 0
    in_fence = False
    for line in content.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            fenced += 1
    if fenced >= REGENERABLE_CODE_FENCE_LINES:
        signals.append(f"code_dump_{fenced}l")
    return signals


# ─── 分型（寫進去的東西要有用）─────────────────────────────────────────
# kind ∈ pointer（指標卡：只留一行指標）／complement（互補：append 前算預算）／
# ledger（現況帳：放文件）／hub（導讀卡：五段齊＋Depends、預算 4096）／plain（一般）。
# 超預算不截斷內容，改告訴寫入者該去哪（route_to）、缺哪段（missing_sections）。

KINDS = ("pointer", "complement", "ledger", "hub", "plain")
MODES = ("create", "append", "replace")

_LEDGER_DATE_RE = re.compile(r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b|\b\d{1,2}/\d{1,2}\b")
# 帳目數字＝「數字＋量詞或單位」；純技術名詞裡的數字（HTTP 429、UTF-8、TLS 1.2、v1.2.3）不算
_LEDGER_QTY_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:筆|次|個|項|行|檔|張|顆|條|件|列|人|天|日|週|月|年|萬|倍|分鐘|小時|秒|"
    r"%|％|ms|s|m|h|KB|MB|GB|k|K|px|tok|tokens?|errors?|warnings?|fails?|failed|pass(?:ed)?|tests?|cases?)"
    r"(?![A-Za-z0-9.])",
    re.IGNORECASE,
)
_LEDGER_HEADER_RE = re.compile(r"^\s*\|[^\n]*(?:現況|狀態|進度|日期|結果|完成度)[^\n]*\|", re.MULTILINE)
LEDGER_MIN_ROWS = 3

HOW_BY_KIND = {
    "pointer": t("cli.memory_write_gate.how_pointer"),
    "complement": t("cli.memory_write_gate.how_complement"),
    "ledger": t("cli.memory_write_gate.how_ledger"),
    "hub": t("cli.memory_write_gate.how_hub"),
    "plain": t("cli.memory_write_gate.how_plain"),
}


def ledger_signals(content: str) -> List[str]:
    """現況帳訊號：≥LEDGER_MIN_ROWS 行「日期＋（數字＋量詞／單位）」、或表格列、或現況表頭；空＝不是帳。
    日期去掉後只剩技術名詞裡的數字（HTTP 429、UTF-8、TLS 1.2）不算帳目行。"""
    rows = 0
    for line in (content or "").splitlines():
        if not _LEDGER_DATE_RE.search(line):
            continue
        rest = _LEDGER_DATE_RE.sub(" ", line)
        if line.lstrip().startswith("|") or _LEDGER_QTY_RE.search(rest):
            rows += 1
    out: List[str] = []
    if rows >= LEDGER_MIN_ROWS:
        out.append(f"dated_rows x{rows}")
    if _LEDGER_HEADER_RE.search(content or ""):
        out.append("status_table")
    return out


def _read_existing(existing_path: Optional[str]) -> str:
    if not existing_path:
        return ""
    try:
        return Path(existing_path).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return ""


def classify_kind(
    content: str,
    title: str = "",
    mode: str = "create",
    existing_content: str = "",
    kind_hint: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    actions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """回 {kind, hub:{found,missing}, ledger:[訊號], existing_hub:bool}。
    優先序：pointer（明給或指標標題且無段）> hub > ledger > complement（append）> plain。kind_hint 只在合法時採用，
    且 hub 仍要過五段檢查（hint 不能把缺段卡變成合格 hub）。"""
    config = config or {}
    hint = kind_hint if kind_hint in KINDS else None
    scan = content + ("\n" + "\n".join(str(a) for a in (actions or [])) if actions else "")
    hub = check_hub_card_sections(scan)
    existing_hub = bool(existing_content) and is_hub_card(existing_content)
    ledger = ledger_signals(content)
    # 指標卡優先：明給 kind_hint=pointer，或標題帶指標詞（導讀／hub索引…）且內容一段都沒有（一行指標）
    if hint == "pointer" or (mode != "append" and is_pointer_title(title, config) and not hub["found"]):
        kind = "pointer"
    elif mode != "append" and is_hub_card(scan, title, hint):
        kind = "hub"
    elif ledger or hint == "ledger":
        kind = "ledger"
    elif mode == "append" or hint == "complement":
        kind = "complement"
    else:
        kind = hint or "plain"
    return {"kind": kind, "hub": hub, "ledger": ledger, "existing_hub": existing_hub, "scan": scan}


# ─── Config ──────────────────────────────────────────────────────────────────


def load_config() -> Dict[str, Any]:
    """Load write_gate config from workflow config."""
    defaults = {
        "enabled": True,
        # 品質分數只分寫／不寫：舊的 ask 級（0.3～0.5）呼叫端從沒接過、一律照寫，故拿掉，線留在原 ask 線
        "quality_floor": 0.3,
        "dedup_score": 0.80,
        "dedupe_declaration": True,   # 相似度達門檻 → 要 AI 宣告（false＝舊行為：>0.95 skip、其餘 suggest update）
        "skip_on_explicit_user": True,
        "knowledge_budget_bytes": _BUDGET_DEFAULT,  # <=0 停用大小硬拒
    }
    write_gate = layered_config(CONFIG_PATH).get("write_gate", {})
    if isinstance(write_gate, dict):
        defaults.update(write_gate)
    if not _v6_on():
        defaults["dedupe_declaration"] = False   # 寫碼守門關閉：相似不要求宣告，回 9e476fd0 的 skip／suggest update
    return defaults


def _v6_on() -> bool:
    """寫碼守門總開關（判法只在 hooks/wg_core.v6_enabled：WG_CODING_GUARD／舊名 WG_V6 環境變數、config.local.json 覆寫）；載不進來當關（出廠預設）並 stderr。"""
    for name in ("WG_CODING_GUARD", "WG_V6"):   # 同 wg_core.coding_guard_env：新名優先、舊名仍認
        env = os.environ.get(name, "").strip()
        if env in ("0", "1"):
            return env == "1"
    try:
        hooks_dir = str(_SELF_ROOT / "hooks")
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        from wg_core import load_config as _wg_load_config, v6_enabled
        return v6_enabled(_wg_load_config())
    except Exception as e:  # noqa: BLE001
        print(t("cli.memory_write_gate.switch_failed", error=f"{type(e).__name__}: {e}"), file=sys.stderr)
        return False


# ─── Quality Score ───────────────────────────────────────────────────────────


def compute_quality_score(
    content: str,
    explicit_user: bool = False,
    trigger_context: str = "",
) -> Tuple[float, List[str]]:
    """Compute rule-based quality score. Returns (score, reasons)."""
    score = 0.0
    reasons: List[str] = []

    # Length checks
    if len(content) > 20:
        score += QUALITY_RULES["length_20"]
        reasons.append(f"length>{20}")
    if len(content) > 50:
        score += QUALITY_RULES["length_50"]
        reasons.append(f"length>{50}")

    # Technical terms
    tech_count = 0
    combined = content + " " + trigger_context
    for pattern in TECH_TERM_PATTERNS:
        tech_count += len(re.findall(pattern, combined, re.IGNORECASE))
    if tech_count >= 2:
        score += QUALITY_RULES["tech_terms"]
        reasons.append(f"tech_terms={tech_count}")

    # Explicit user trigger
    if explicit_user:
        score += QUALITY_RULES["explicit_user"]
        reasons.append("explicit_user")
    else:
        # Check if trigger_context contains explicit phrases
        for phrase in EXPLICIT_TRIGGERS:
            if phrase in trigger_context.lower():
                score += QUALITY_RULES["explicit_user"]
                reasons.append(f"explicit_phrase={phrase}")
                break

    # Concrete values
    for pattern in CONCRETE_VALUE_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            score += QUALITY_RULES["concrete_value"]
            reasons.append("concrete_value")
            break

    # Non-transient
    is_transient = False
    for pattern in TRANSIENT_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            is_transient = True
            reasons.append("transient_content")
            break
    if not is_transient:
        score += QUALITY_RULES["non_transient"]
        reasons.append("non_transient")

    # Actionability check
    for pattern in ACTIONABLE_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            score += QUALITY_RULES["actionable"]
            reasons.append("actionable")
            break

    return min(score, 1.0), reasons


# ─── Dedup Check ─────────────────────────────────────────────────────────────


_POINTER_MARKERS_DEFAULT = ["導讀", "hub索引", "指標卡", "索引卡", "知識地圖"]


def is_pointer_title(title: str, config: Dict[str, Any]) -> bool:
    """指標卡（導讀／hub 索引／知識地圖）：只列位置與必問、不複述本體，跟內容卡的詞彙天生重疊。"""
    markers = config.get("pointer_markers") or _POINTER_MARKERS_DEFAULT
    t = (title or "").lower()
    return any(m.lower() in t for m in markers)


def dedup_threshold_for(config: Dict[str, Any], title: str = "") -> float:
    """一般卡用 dedup_score（0.80）；指標卡用 dedup_pointer_score（0.95，只擋真重複）。"""
    if is_pointer_title(title, config):
        return float(config.get("dedup_pointer_score", 0.95))
    return float(config.get("dedup_score", 0.80))


# ─── 去重宣告（相似 → AI 判同一條／取代／不同；程式只核形狀、照宣告路由、留帳）──────────
# 判斷交 AI：程式不判「像到什麼程度算同一條」，門檻只決定要不要問。
# 核對只看三件事：verdict 三選一、of 指得到一張卡（這次列出的候選，或這次比對的層裡同名的卡）、why 有字（不是空白／佔位／純標點）。

DEDUPE_VERDICTS = ("same", "supersedes", "different")
DEDUPE_FORMS = (
    ("same", t("cli.memory_write_gate.form_same")),
    ("supersedes", t("cli.memory_write_gate.form_supersedes")),
    ("different", t("cli.memory_write_gate.form_different")),
)
DEDUPE_QUERY_TIMEOUT_S = 8   # 寫卡前查重複的向量查詢最多等幾秒：寫卡一場才幾次、重複卡的代價高，比每句話的 3 秒寬；
                             # 小顯卡上長段知識（900 字）嵌入要 3 到 4 秒，3 秒會讓查重複整個失效而不出聲
DEDUPE_CANDIDATES_MAX = 3   # 候選張數＝向量查詢 top_k：要逐張對照，3 張已涵蓋同主題的改名／拆卡，再多只是雜訊
DEDUPE_EXCERPT_LINES = 2    # 每張節錄知識段前 2 行：認得出那張卡在講什麼就夠判；要細看 AI 自己開檔
_DEDUPE_WHY_TEMPLATE = t("cli.memory_write_gate.why_template")   # 寫法範本裡的佔位字，照抄回來不算理由
_KNOWLEDGE_BODY_RE = re.compile(r"^##[ \t]+(?:知識|印象)[ \t]*\n([\s\S]*?)(?=^## |\Z)", re.MULTILINE)
_BULLET_RE = re.compile(r"^[-*]\s+")


def _knowledge_excerpt(file_path: str, fallback_text: str) -> List[str]:
    """候選卡知識段前 DEDUPE_EXCERPT_LINES 行（去 bullet、每行 ≤120 字）；檔讀不到就退用向量命中的那段文字。"""
    body = ""
    if file_path:
        try:
            m = _KNOWLEDGE_BODY_RE.search(Path(file_path).read_text(encoding="utf-8-sig"))
            body = m.group(1) if m else ""
        except (OSError, ValueError):
            body = ""
    lines = (_BULLET_RE.sub("", ln.strip()) for ln in (body or fallback_text or "").splitlines())
    return [ln[:120] for ln in lines if ln][:DEDUPE_EXCERPT_LINES]


def _dedupe_candidates(results: List[Dict[str, Any]], threshold: float) -> List[Dict[str, Any]]:
    """門檻以上的命中，依分數排、取前 DEDUPE_CANDIDATES_MAX 張（同層同名只留一次）。
    ref＝of 要照抄的名字：卡名在候選裡唯一就是卡名；不同層有同名卡就寫成 <layer>:<卡名>，兩張都列、交 AI 選。"""
    out: List[Dict[str, Any]] = []
    seen = set()
    for r in sorted(results, key=lambda r: r.get("score", 0), reverse=True):
        name, layer = r.get("atom_name", ""), r.get("layer", "")
        if not name or (layer, name) in seen or r.get("score", 0) < threshold:
            continue
        seen.add((layer, name))
        out.append({
            "atom_name": name,
            "score": round(r.get("score", 0), 3),
            "layer": layer,
            "excerpt": _knowledge_excerpt(r.get("file_path", ""), r.get("text", "")),
        })
    out = out[:DEDUPE_CANDIDATES_MAX]
    names = [c["atom_name"] for c in out]
    for c in out:
        c["ref"] = c["atom_name"] if names.count(c["atom_name"]) == 1 else f"{c['layer']}:{c['atom_name']}"
    return out


def _why_has_content(why: Any) -> bool:
    """why 去掉標點／符號／空白／控制字元後還有字，且不是範本佔位字照抄。"""
    core = "".join(ch for ch in str(why or "") if unicodedata.category(ch)[0] not in "PSZC")
    return bool(core) and core != _DEDUPE_WHY_TEMPLATE


def _cards_in_layers(name: str, layers: Optional[List[str]]) -> Tuple[List[str], str]:
    """這次比對的層（layers；None＝全部層）裡叫 name 的卡 → 所在層名清單（同層多張只算一次）。
    層與卡的認定和向量索引同一套（tools/memory-vector-service/indexer：候選就是從那裡搜出來的）。
    查不了回 ([], 原因)：呼叫端當「找不到」，原因帶進訊息、stderr 也浮一行。"""
    try:
        spec = importlib.util.spec_from_file_location(
            "write_gate_indexer", _SELF_ROOT / "tools" / "memory-vector-service" / "indexer.py")
        idx = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(idx)
        picked = [lay for lay in idx.discover_layers() if layers is None or lay[0] in layers]
        found = sorted({layer for layer, p, _ in idx.discover_atoms(picked) if p.stem == name})
        return found, ""
    except Exception as e:  # noqa: BLE001
        print(t("cli.memory_write_gate.layer_lookup_failed", name=name, error=f"{type(e).__name__}: {e}"), file=sys.stderr)
        return [], f"{type(e).__name__}: {e}"


def resolve_dedupe(dedupe: Any, candidates: List[Dict[str, Any]], layers: Optional[List[str]]
                   ) -> Tuple[List[str], Optional[Dict[str, Any]]]:
    """核對 AI 的去重宣告形狀並找出 of 指的卡，回 (問題清單, 卡{atom_name, layer, score})；問題清單空才有卡。
    不判宣告內容對不對——那是 AI 的判斷，抽查靠 audit。
    of 先比這次列出的候選（ref 原字）；不在候選就到這次比對的層找同名卡（候選只是相似度前幾名，內容一改名單就換，
    宣告的卡還在那幾層就收；不同層同名寫成 <layer>:<卡名>），這種卡沒有分數（score=None）。"""
    if not isinstance(dedupe, dict):
        return [t("cli.memory_write_gate.dedupe_not_object")], None
    problems = []
    verdict = dedupe.get("verdict")
    if verdict not in DEDUPE_VERDICTS:
        problems.append(t("cli.memory_write_gate.bad_verdict", value=repr(verdict)))
    of = str(dedupe.get("of") or "").strip()
    target = next((c for c in candidates if c["ref"] == of), None)
    same_name = [c["ref"] for c in candidates if c["atom_name"] == of]
    if target is None and same_name:
        problems.append(t("cli.memory_write_gate.of_in_layers", of=of, refs=t("cli.memory_write_gate.or_join").join(same_name)))
    elif target is None:
        layer, _, name = of.rpartition(":")
        scope = [layer] if layer else layers
        found, err = _cards_in_layers(name, scope) if name and (not layer or layers is None or layer in layers) else ([], "")
        if len(found) == 1:
            target = {"atom_name": name, "layer": found[0], "score": None}
        elif found:
            problems.append(t("cli.memory_write_gate.of_in_layers", of=of, refs=t("cli.memory_write_gate.or_join").join(f'{lay}:{name}' for lay in found)))
        else:
            where = "、".join(layers) if layers else t("cli.memory_write_gate.all_layers")
            problems.append(t("cli.memory_write_gate.of_not_found", of=of, where=where)
                            + (t("cli.memory_write_gate.lookup_error", error=err) if err else ""))
    if target is not None and verdict == "supersedes":
        # Supersedes 行只記卡名，落檔後先解析寫入者同層、再退全域（lib/atom_io._resolve_supersedes_target）：
        # 比對的層裡有兩張同名卡，就保證不了取代到的是宣告的那張
        found, _ = _cards_in_layers(target["atom_name"], layers)
        if len(found) > 1:
            problems.append(t("cli.memory_write_gate.supersedes_ambiguous", name=target['atom_name'], layers='、'.join(found)))
    if not _why_has_content(dedupe.get("why")):
        problems.append(t("cli.memory_write_gate.why_required"))
    return problems, (None if problems else target)


def declaration_request(candidates: List[Dict[str, Any]], threshold: float, problems: List[str]) -> str:
    """要宣告（need_declaration）的 reason：（宣告不收的原因）＋候選卡（名、分數、層、知識段節錄）＋三種寫法。js 原文轉述。"""
    lines = [t("cli.memory_write_gate.declaration_rejected", problems="；".join(problems))] if problems else []
    lines.append(t("cli.memory_write_gate.declaration_needed", threshold=f"{threshold:.2f}"))
    lines.append(t("cli.memory_write_gate.candidates_header"))
    for i, c in enumerate(candidates, 1):
        layer = t("cli.memory_write_gate.candidate_layer", layer=c['layer']) if c.get("layer") else ""
        lines.append(t("cli.memory_write_gate.candidate_line", index=i, ref=c['ref'], score=c['score'], layer=layer))
        lines.extend(f"   ｜{ln}" for ln in c["excerpt"])
    lines.append(t("cli.memory_write_gate.forms_header"))
    for verdict, meaning in DEDUPE_FORMS:
        lines.append(t("cli.memory_write_gate.form_line", meaning=meaning, verdict=verdict, why=_DEDUPE_WHY_TEMPLATE))
    lines.append(t("cli.memory_write_gate.old_mcp_note"))
    return "\n".join(lines)


# 查重沒跑完的三種（check_dedup 的 verdict／similarity_kind；MCP 寫卡回覆照種類各一行，tools/workflow-guardian-mcp/lib/atom-tools.js gateLines）
DEDUP_UNCHECKED = "unchecked"     # verdict：沒查重（照寫不擋，回覆帶「相似度檢查沒跑」那行）
DEDUP_INCOMPLETE = "incomplete"   # verdict：沒命中，但送去的層有的伺服器沒收（回覆帶「相似度檢查沒跑完」那行，不當沒命中）
SIMILARITY_FAILED = "failed"      # 本機向量關著、問記憶伺服器沒問到（沒設伺服器、這場不連、連不上、逾時、回錯）
SIMILARITY_SECRET = "secret"      # secret 卡：接了記憶伺服器就不送去比（伺服器查重與伺服器那台的嵌入都不送）
SIMILARITY_UNINDEXED = "unindexed"   # 送去的層裡伺服器沒收的（unindexed_layers）
SECRET_REASON = "secret card is not sent to the memory server"


def _dedup_match(results: List[Dict[str, Any]], threshold: float) -> Optional[Dict[str, Any]]:
    """向量命中（依分數高到低）→ 最像那張的比對結果與候選卡；沒有、或最像的也沒到門檻回 None。本機路與伺服器路共用。"""
    if not results:
        return None
    top = results[0]
    score = top.get("score", 0)
    if score < threshold:
        return None
    return {
        "atom_name": top.get("atom_name", ""),
        "score": round(score, 3),
        "text_preview": top.get("text", "")[:80],
        "verdict": "duplicate" if score > 0.95 else "similar",
        "candidates": _dedupe_candidates(results, threshold),
    }


def _server_proxy(project_cwd: Optional[str]) -> Any:
    """這次寫卡那場的 ServerProxy（lib/server_proxy；cwd＝atom_write 的 project_cwd，沒給用本行程 cwd）。
    載不到回 None：照今天走本機向量服務，stderr 一行。"""
    try:
        from lib.server_proxy import ServerProxy
        return ServerProxy.from_config(CLAUDE_DIR, cwd=project_cwd)
    except Exception as e:  # noqa: BLE001
        print(f"[write-gate] memory server proxy unavailable ({type(e).__name__}: {e}); dedup uses the local vector service",
              file=sys.stderr)
        return None


def _server_configured() -> bool:
    """這台接了記憶伺服器（組織層 config/memory-server.json 有 host）：本機向量服務的嵌入也走伺服器那台
    （tools/ollama_client.effective_backends 同一個判法）。讀不到當沒接（照今天）。"""
    try:
        from lib.server_proxy import read_server_config
        return read_server_config(CLAUDE_DIR) is not None
    except Exception:  # noqa: BLE001
        return False


def _remote_dedup(proxy: Any, content: str, layers: Optional[List[str]], threshold: float) -> Optional[Dict[str, Any]]:
    """本機向量關著：查重問記憶伺服器 /vector/similar（同樣只比 layers；客端等 DEDUPE_QUERY_TIMEOUT_S）。
    要 2×DEDUPE_CANDIDATES_MAX 張，命中換回本機層名、補上本機檔，本機沒有的那張丟掉（lib/server_proxy.local_card_files），
    候選照舊最多 DEDUPE_CANDIDATES_MAX 張；purpose=dedup（伺服器期限 7 秒）。沒問到或失敗 → {verdict: unchecked}；
    這張要寫進去的那層（lib/server_proxy.write_target_layer）伺服器沒收 → 比對結果多帶 incomplete_layers（沒命中時 verdict:
    incomplete）。都照寫不擋，寫卡回覆各帶一行（不再悄悄當沒重複）。"""
    from lib.server_proxy import VECTOR_PURPOSE_DEDUP, write_target_layer
    layers = list(layers or ["global"])
    answer = proxy.vector_similar(content, layers=layers, top_k=2 * DEDUPE_CANDIDATES_MAX,
                                  timeout_s=DEDUPE_QUERY_TIMEOUT_S, purpose=VECTOR_PURPOSE_DEDUP)
    if answer.reason:
        write_audit_log("dedup_skipped_remote", content, 0, error=answer.reason[:120])
        print(f"[write-gate] dedup skipped: {answer.reason}", file=sys.stderr)
        return {"verdict": DEDUP_UNCHECKED, "similarity_kind": SIMILARITY_FAILED, "reason": answer.reason}
    match = _dedup_match([h for h in answer.hits if h.get("score", 0) >= threshold], threshold)
    target = write_target_layer(layers)
    if target not in answer.unindexed:
        return match
    print(f"[write-gate] dedup incomplete: memory server has not indexed {target}", file=sys.stderr)
    return {**(match or {"verdict": DEDUP_INCOMPLETE}), "incomplete_layers": [target]}


def similarity_note(dedup: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """check_dedup 的結果 → (查重沒跑完的種類, 原因一句)；跑完了回 ("", "")。evaluate 把它放進 similarity_kind／similarity_unchecked。"""
    if not dedup:
        return "", ""
    if dedup.get("verdict") == DEDUP_UNCHECKED:
        return str(dedup.get("similarity_kind") or SIMILARITY_FAILED), str(dedup.get("reason") or "?")
    if dedup.get("incomplete_layers"):
        return SIMILARITY_UNINDEXED, ", ".join(dedup["incomplete_layers"])
    return "", ""


def check_dedup(
    content: str,
    config: Dict[str, Any],
    layers: Optional[List[str]] = None,
    title: str = "",
    project_cwd: Optional[str] = None,
    secret: bool = False,
) -> Optional[Dict[str, Any]]:
    """Check for duplicate knowledge via Vector Service. Returns match info or None.

    layers：只跟這幾層比（global + 當前專案自己的層）。不傳 = 全庫比對，會撞到
    別的專案／別人 personal 層的 atom（寫入者根本不能 append 到那裡）。
    title：指標卡（見 is_pointer_title）門檻提高，避免導讀卡撞內容卡。
    本機向量關著（vector_search.client_vector；接了記憶伺服器的預設）→ _remote_dedup（問伺服器）；
    開著照今天打本機向量服務（服務沒回應回 None、audit＋stderr 一行）。project_cwd：這次寫卡那場的專案（判 ServerProxy）。
    secret（落點 personal/<人>/secret/）且接了記憶伺服器 → 不比（伺服器查重、伺服器那台的嵌入都不送），回 verdict=unchecked。
    """
    full_cfg = layered_config(CONFIG_PATH)
    full_cfg = full_cfg if isinstance(full_cfg, dict) else {}
    port = vector_service_port(full_cfg)

    dedup_threshold = dedup_threshold_for(config, title)
    if secret and _server_configured():
        write_audit_log("dedup_skipped_secret", "", 0)   # 不留內容節錄
        return {"verdict": DEDUP_UNCHECKED, "similarity_kind": SIMILARITY_SECRET, "reason": SECRET_REASON}
    proxy = _server_proxy(project_cwd)
    if proxy is not None and not proxy.local_vector_on(full_cfg.get("vector_search") or {}):
        return _remote_dedup(proxy, content, layers, dedup_threshold)

    try:
        query: Dict[str, Any] = {"q": content, "top_k": DEDUPE_CANDIDATES_MAX, "min_score": dedup_threshold}
        if layers:
            query["layers"] = ",".join(layers)
        params = urllib.parse.urlencode(query)
        url = f"http://127.0.0.1:{port}/search?{params}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=DEDUPE_QUERY_TIMEOUT_S) as resp:
            results = json.loads(resp.read())
        return _dedup_match(results, dedup_threshold)
    except Exception as e:
        # Vector service unavailable — fail-open skip dedup，但必留訊號（可觀測性鐵律）
        write_audit_log("dedup_skipped_service_down", content, 0, error=str(e)[:120])
        print(f"[write-gate] dedup skipped: vector service unavailable ({e})",
              file=sys.stderr)
        return None


# ─── Audit Log ───────────────────────────────────────────────────────────────


def write_audit_log(action: str, content_preview: str, quality: float, **extra: Any) -> None:
    """Append to audit.log (JSONL)。寫不進去不擋閘、但必浮出 stderr（去重宣告靠這本帳抽查）。"""
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "content": content_preview[:80],
        "quality": round(quality, 2),
    }
    entry.update(extra)
    try:
        # mkdir 也在 try 裡：建不起來時若讓例外冒出去，整個閘沒輸出，MCP 端會走 fail-open 直接落檔
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_LOG, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        # Log rotation: >10MB → rotate
        if AUDIT_LOG.stat().st_size > 10 * 1024 * 1024:
            _rotate_log()
    except OSError as e:
        print(f"[write-gate] audit log write failed ({action}): {e}", file=sys.stderr)


def _rotate_log() -> None:
    """Simple log rotation: keep 3 copies."""
    for i in range(2, 0, -1):
        src = AUDIT_LOG.with_suffix(f".log.{i}")
        dst = AUDIT_LOG.with_suffix(f".log.{i + 1}")
        if src.exists():
            if i == 2:
                try:
                    src.unlink()
                except OSError:
                    pass
            else:
                try:
                    src.rename(dst)
                except OSError:
                    pass
    try:
        AUDIT_LOG.rename(AUDIT_LOG.with_suffix(".log.1"))
    except OSError:
        pass


# ─── Gate Decision ───────────────────────────────────────────────────────────


def evaluate(
    content: str,
    classification: str = "[臨]",
    trigger_context: str = "",
    explicit_user: bool = False,
    config: Optional[Dict[str, Any]] = None,
    layers: Optional[List[str]] = None,
    title: str = "",
    mode: str = "create",
    existing_path: Optional[str] = None,
    actions: Optional[List[str]] = None,
    depends: Optional[List[str]] = None,
    kind_hint: Optional[str] = None,
    skip_gate: bool = False,
    dedupe: Any = None,
    project_cwd: Optional[str] = None,
    secret: bool = False,
) -> Dict[str, Any]:
    """Main Write Gate evaluation. Returns decision dict.

    舊鍵不變：action／quality_score／reason／dedup_match?／warnings?／regenerable_signals?。
    新鍵（每次都回）：kind ∈ KINDS、route_to（部位文件路徑或層名）、budget{bytes,limit,existing_bytes}、
    missing_sections[]（hub 缺段白話名）、depends_missing（hub 無 Depends）、how（一句怎麼做）。
    layers：去重只比這幾層（見 check_dedup）。title：指標卡去重門檻提高。
    mode≠create 或 skip_gate：跳 dedup／quality，只做預算與分型（append 預算＝既有 knowledge 區＋新增）。
    dedupe：去重宣告（見 resolve_dedupe）。相似度達門檻時：沒宣告或宣告不收 → 拒寫要宣告（action=skip＋
    need_declaration=true、candidates[]、reason 列候選與三種寫法）；收 → audit dedupe_declared，same 回 action=append＋append_to{atom_name,layer}，
    supersedes／different 照常往下判，結果帶 dedupe_declared{verdict,of,why,score}（of 不在候選、在比對層找到的卡 score=None）。
    沒命中仍給：same／supersedes 照宣告走（of 找不到 → 拒寫並說明，不另建新卡）；different 或形狀不對 → dedupe_note。
    project_cwd：這次寫卡那場的專案（本機向量關著時查重問記憶伺服器，判 ServerProxy 用）；secret：落點是 personal/<人>/secret/。
    查重沒跑完（本機向量關著伺服器沒問到、secret 卡、伺服器沒收某層）→ 之後每個結果都帶 similarity_kind（failed／secret／unindexed）
    與 similarity_unchecked＝原因一句（照寫不擋；MCP 寫卡回覆照種類轉成一行）。
    """
    if config is None:
        config = load_config()
    similarity_kind, similarity_unchecked = "", ""   # 查重沒跑完的種類與原因：_kinded 讀它（下面 check_dedup 之後才會有值）
    mode = mode if mode in MODES else "create"
    existing = _read_existing(existing_path) if mode != "create" else ""
    cls = classify_kind(content, title, mode, existing, kind_hint, config, actions)
    kind = cls["kind"]
    hub_check = cls["hub"]

    # 預算：hub（或 append 到既有 hub 卡）用 HUB_CARD_BUDGET（根層固定）；其餘用 config。
    try:
        budget = int(config.get("knowledge_budget_bytes", _BUDGET_DEFAULT))
    except (TypeError, ValueError):
        budget = _BUDGET_DEFAULT
    # 預算上限與落檔端同源（lib/hub_card.budget_limit_for）：append 看既有卡全文（H1 含導讀／五段齊），
    # create／replace 看新內容＋標題＋kind_hint
    hint = kind_hint if kind_hint in KINDS else None
    limit = (budget_limit_for(existing, budget) if mode == "append"
             else budget_limit_for(cls["scan"], budget, title, hint))
    nbytes = len(content.encode("utf-8"))
    existing_bytes = _knowledge_bytes(existing) if (mode == "append" and existing) else 0
    total = nbytes + existing_bytes
    route_paths = depends_paths(depends) + ([existing_path] if existing_path else [])
    route_to = route_doc_for(route_paths)
    missing = missing_labels(hub_check["missing"]) if kind == "hub" else []
    # Depends 三態：None＝未提供（replace 沿用舊檔的 Depends 行）；[]＝明給清空（視為沒有）；非空＝用新的
    if depends is None:
        has_depends = _existing_depends(existing)
    else:
        has_depends = bool(depends_paths(depends))
    depends_missing = kind == "hub" and not has_depends

    def _kinded(result: Dict[str, Any]) -> Dict[str, Any]:
        result.update({
            "kind": kind,
            "route_to": route_to,
            "budget": {"bytes": nbytes, "limit": limit, "existing_bytes": existing_bytes},
            "missing_sections": missing,
            "depends_missing": bool(depends_missing),
            "how": HOW_BY_KIND[kind],
        })
        if similarity_unchecked:
            result["similarity_kind"] = similarity_kind
            result["similarity_unchecked"] = similarity_unchecked
        return result

    # 卡名過長：檔名（slug）超過位元組上限，Linux 上 .access.json 會 ENAMETOOLONG。不截斷、不豁免。
    if mode == "create" and title:
        stem_bytes = len(_slugify(title).encode("utf-8"))
        if stem_bytes > _SLUG_MAX:
            write_audit_log("skip", content, 0, reason="name_too_long", bytes=stem_bytes, limit=_SLUG_MAX)
            return _kinded({
                "action": "skip",
                "quality_score": 0,
                "reason": t("cli.memory_write_gate.name_too_long", bytes=stem_bytes, limit=_SLUG_MAX),
            })

    # 現況帳：不進 atom，路由到文件（不看預算、不看 explicit_user）
    if kind == "ledger":
        write_audit_log("skip", content, 0, reason="ledger", signals=cls["ledger"], route_to=route_to)
        return _kinded({
            "action": "skip",
            "quality_score": 0,
            "reason": (
                t("cli.memory_write_gate.ledger_skip", names=', '.join(cls['ledger']) or kind_hint, route_to=route_to)
            ),
        })

    # 大小預算硬拒：排最前：explicit_user / pitfall 捷徑皆不豁免（「記住」不等於
    # 可以把個案敘事整坨塞進 atom）。不截斷內容：告訴寫入者該去哪、剩多少。
    # 落檔端 lib/atom_io_cli 另有同源 floor 檢查（skip_gate 繞過本 gate 時仍會被攔）。
    if 0 < limit < total:
        if mode == "append":
            kind = "complement"
        write_audit_log("skip", content, 0, reason="over_budget",
                        bytes=total, budget=limit, kind=kind, route_to=route_to)
        detail = (t("cli.memory_write_gate.over_budget_detail", existing=existing_bytes, added=nbytes) if existing_bytes else "")
        hub_hint = (
            t("cli.memory_write_gate.hub_hint", names=HUB_STANDARD_NAMES)
            if kind == "plain" else ""
        )
        if mode == "append":   # 舊卡已滿：縮新內容再 append 照樣滿，直接給兩條出路
            reason = t("cli.memory_write_gate.append_full", title=title, total=total, detail=detail, limit=limit, route_to=route_to)
        else:
            reason = t("cli.memory_write_gate.over_budget", total=total, detail=detail, limit=limit, route_to=route_to) + hub_hint
        return _kinded({"action": "skip", "quality_score": 0, "reason": reason})

    # 導讀卡：五段齊＋Depends 必填（缺的列出來，不放行）
    if kind == "hub" and (missing or depends_missing):
        parts = []
        if missing:
            parts.append(t("cli.memory_write_gate.hub_missing_sections", count=len(missing), names=t("cli.memory_write_gate.sep_item").join(missing)))
        if depends_missing:
            parts.append(t("cli.memory_write_gate.hub_missing_depends"))
        write_audit_log("skip", content, 0, reason="hub_incomplete",
                        missing=hub_check["missing"], depends_missing=bool(depends_missing))
        return _kinded({
            "action": "skip",
            "quality_score": 0,
            "reason": t("cli.memory_write_gate.hub_incomplete", parts=t("cli.memory_write_gate.sep_clause").join(parts)),
        })

    # write_gate.enabled=false：品質／去重評分整段關（同 skip_gate）；上面的現況帳、預算、導讀卡檢查照做
    if not config.get("enabled", True):
        print(t("cli.memory_write_gate.gate_disabled"), file=sys.stderr)
        write_audit_log("add", content, 1.0, reason="gate_disabled", kind=kind)
        return _kinded({
            "action": "add",
            "quality_score": 1.0,
            "reason": f"write_gate disabled: budget {total}/{limit} ok, kind={kind}",
        })

    # mode≠create／skip_gate：只做預算與分型，不跑 dedup／quality
    if mode != "create" or skip_gate:
        write_audit_log("add", content, 1.0, reason=f"{mode}_budget_only", kind=kind)
        result = {
            "action": "add",
            "quality_score": 1.0,
            "reason": f"{mode}: budget {total}/{limit} ok, kind={kind}",
        }
        if dedupe is not None:
            result["dedupe_note"] = t("cli.memory_write_gate.dedupe_ignored_mode", reason='skip_gate' if skip_gate else 'mode=' + mode)
        return _kinded(result)

    # 內容樣式軟警 + 可再生內容判準（都不擋、不進分數，附掛在放行結果上；caller 端轉述給寫入者）
    style_warns = list(_style_warnings(content))
    regen = regenerable_signals(content)
    soft_warns = style_warns + (
        [t("cli.memory_write_gate.regenerable_suspected", signals=', '.join(regen), hint=REGENERABLE_HINT)] if regen else []
    )

    declared: Optional[Dict[str, Any]] = None   # 收下的去重宣告（supersedes／different 往下判時帶出去）
    dedupe_note: Optional[str] = None

    def _with_warnings(result: Dict[str, Any]) -> Dict[str, Any]:
        if soft_warns and result.get("action") == "add":
            result["warnings"] = soft_warns
        if regen:
            result["regenerable_signals"] = regen
        if declared:
            result["dedupe_declared"] = declared
        if dedupe_note:
            result["dedupe_note"] = dedupe_note
        return _kinded(result)

    # Fast path: explicit user trigger → always add
    # Note: [固] no longer fast-paths here — 移除反向激勵，[固] 也需過 dedup/quality
    if explicit_user:
        write_audit_log("add", content, 1.0, classification=classification, reason="explicit_user")
        return _with_warnings({
            "action": "add",
            "quality_score": 1.0,
            "reason": "explicit user trigger",
        })

    # Dedup check（先於 pitfall 捷徑：pitfall 只豁免品質評分，不豁免去重——
    # 相似的坑知識照樣要宣告；舊行為 >0.95 skip、相似建議 update）
    dedup = check_dedup(content, config, layers, title, project_cwd=project_cwd, secret=secret)
    similarity_kind, similarity_unchecked = similarity_note(dedup)
    if dedup and dedup.get("verdict") in (DEDUP_UNCHECKED, DEDUP_INCOMPLETE):
        dedup = None   # 往下照「沒命中」走，結果帶 similarity_kind／similarity_unchecked
    dedup_match = {k: v for k, v in (dedup or {}).items() if k != "candidates"}   # 舊鍵形狀不變
    if dedup and not config.get("dedupe_declaration", True):
        if dedup["verdict"] == "duplicate":
            write_audit_log("skip", content, 0, reason="duplicate", dedup_match=dedup["atom_name"])
            return _kinded({
                "action": "skip",
                "quality_score": 0,
                "reason": f"duplicate of {dedup['atom_name']} (score={dedup['score']})",
                "dedup_match": dedup_match,
            })
        # Similar but not identical → suggest update
        write_audit_log("update", content, 0.6, dedup_match=dedup["atom_name"])
        return _kinded({
            "action": "update",
            "quality_score": 0.6,
            "reason": f"similar to {dedup['atom_name']} (score={dedup['score']}), suggest update",
            "dedup_match": dedup_match,
        })
    candidates = (dedup or {}).get("candidates") or []   # 命中卻沒卡名＝無從宣告，當沒命中
    # 沒候選但宣告了併入／取代：照宣告走（of 要是這次比對的層裡存在的卡），不悄悄另建新卡
    acts_on_card = (config.get("dedupe_declaration", True) and isinstance(dedupe, dict)
                    and dedupe.get("verdict") in ("same", "supersedes"))
    if candidates or acts_on_card:
        problems, target = ([], None) if dedupe is None else resolve_dedupe(dedupe, candidates, layers)
        if problems and not candidates:
            write_audit_log("need_declaration", content, 0, candidates=[], problems=problems)
            return _kinded({
                "action": "skip",
                "need_declaration": True,
                "quality_score": 0,
                "reason": t("cli.memory_write_gate.rejected_no_candidates", problems="；".join(problems),
                            threshold=f"{dedup_threshold_for(config, title):.2f}"),
                "candidates": [],
            })
        if dedupe is None or problems:
            write_audit_log("need_declaration", content, 0,
                            candidates=[c["ref"] for c in candidates], problems=problems)
            # action 用 skip（不用新動作名）：合併後 py 立即生效、各 session 的 MCP js 要 Reload 才換新碼，
            # 舊 js 只認 skip／update 為拒寫，新動作名會被它當放行直接落檔；新 js 認 need_declaration 轉述
            return _kinded({
                "action": "skip",
                "need_declaration": True,
                "quality_score": 0,
                "reason": declaration_request(candidates, dedup_threshold_for(config, title), problems),
                "dedup_match": dedup_match,
                "candidates": candidates,
            })
        declared = {"verdict": dedupe["verdict"], "of": target["atom_name"],
                    "why": str(dedupe["why"]).strip(), "score": target["score"]}
        write_audit_log("dedupe_declared", content, 0, **declared)
        if declared["verdict"] == "same":
            score = t("cli.memory_write_gate.score_prefix", score=target['score']) if target["score"] is not None else ""
            return _kinded({
                "action": "append",
                "quality_score": 1.0,
                "reason": t("cli.memory_write_gate.same_merged", name=target['atom_name'], score=score),
                "append_to": {"atom_name": target["atom_name"], "layer": target["layer"]},
                "dedupe_declared": declared,
            })
    elif dedupe is not None:
        dedupe_note = t("cli.memory_write_gate.dedupe_ignored_no_candidates")

    # Pitfall/trap detection → add with [觀]（僅豁免品質評分；dedup 已在上方跑過）
    pitfall_keywords = ["陷阱", "坑", "pitfall", "gotcha", "注意", "caution", "bug", "重入"]
    if any(kw in content.lower() or kw in trigger_context.lower() for kw in pitfall_keywords):
        quality = 0.7
        write_audit_log("add", content, quality, classification="[觀]", reason="pitfall_detected")
        return _with_warnings({
            "action": "add",
            "quality_score": quality,
            "reason": "pitfall/trap detected, auto-add as [觀]",
        })

    # Quality score：只分寫／不寫（寫的人就是要寫的 AI，沒有「再問一次」的中間級）
    quality, reasons = compute_quality_score(content, explicit_user, trigger_context)
    quality_floor = config.get("quality_floor", 0.3)
    action = "add" if quality >= quality_floor else "skip"

    write_audit_log(action, content, quality, classification=classification, reasons=reasons)

    return _with_warnings({
        "action": action,
        "quality_score": round(quality, 2),
        "reason": f"quality={quality:.2f} ({'>=' if action == 'add' else '<'}floor {quality_floor}), factors: {', '.join(reasons)}",
    })


_DEPENDS_LINE_RE = re.compile(r"^- Depends:\s*(.+)$", re.MULTILINE)


def _existing_depends(existing: str) -> bool:
    """既有卡檔頭已有 `- Depends:` 行（replace 未給 depends 時沿用原行，不算缺）。"""
    m = _DEPENDS_LINE_RE.search(existing or "")
    return bool(m and m.group(1).strip())


_GATE_OPT_KEYS = ("mode", "existing_path", "actions", "depends", "kind_hint", "skip_gate", "dedupe", "project_cwd", "secret")


def _gate_opts(item: Dict[str, Any]) -> Dict[str, Any]:
    """stdin／batch 的分型選項：只取有給的鍵（舊呼叫端不給＝create 全檢，行為不變）。"""
    out: Dict[str, Any] = {}
    for k in _GATE_OPT_KEYS:
        if item.get(k) is not None:
            out[k] = item[k]
    return out


# ─── CLI ─────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="Atomic Memory Write Gate (v2.1)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--content", type=str, help=t("cli.memory_write_gate.content"))
    parser.add_argument("--classification", type=str, default="[臨]",
                        help=t("cli.memory_write_gate.classification"))
    parser.add_argument("--trigger-context", type=str, default="",
                        help=t("cli.memory_write_gate.trigger_context"))
    parser.add_argument("--explicit-user", action="store_true",
                        help=t("cli.memory_write_gate.explicit_user"))
    parser.add_argument("--batch", type=str, metavar="FILE",
                        help=t("cli.memory_write_gate.batch"))

    args = parser.parse_args()
    config = load_config()

    if args.batch:
        # Batch mode: process JSONL
        try:
            with open(args.batch, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    item = json.loads(line)
                    result = evaluate(
                        content=item.get("content", ""),
                        classification=item.get("classification", "[臨]"),
                        trigger_context=item.get("trigger_context", ""),
                        explicit_user=item.get("explicit_user", False),
                        config=config,
                        layers=item.get("layers") or None,
                        title=item.get("title", "") or "",
                        **_gate_opts(item),
                    )
                    print(json.dumps(result, ensure_ascii=False))
        except (OSError, json.JSONDecodeError) as e:
            print(json.dumps({"error": str(e)}))
            sys.exit(1)
    elif args.content:
        result = evaluate(
            content=args.content,
            classification=args.classification,
            trigger_context=args.trigger_context,
            explicit_user=args.explicit_user,
            config=config,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        # Read from stdin (for pipe usage)
        raw = sys.stdin.read().strip()
        if raw:
            try:
                item = json.loads(raw)
                result = evaluate(
                    content=item.get("content", ""),
                    classification=item.get("classification", "[臨]"),
                    trigger_context=item.get("trigger_context", ""),
                    explicit_user=item.get("explicit_user", False),
                    config=config,
                    layers=item.get("layers") or None,
                    title=item.get("title", "") or "",
                    **_gate_opts(item),
                )
                print(json.dumps(result, ensure_ascii=False, indent=2))
            except json.JSONDecodeError:
                # Treat as plain text
                result = evaluate(content=raw, config=config)
                print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            parser.print_help()
            sys.exit(1)


if __name__ == "__main__":
    main()
