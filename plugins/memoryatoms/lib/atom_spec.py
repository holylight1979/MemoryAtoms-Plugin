"""atom_spec.py — 全系統「什麼是合法 atom」的唯一規則來源

純資料 + 純函式，零 IO（除 resolve_scope_dir 需訪問 fs 標記）。
被 memory-audit / atom-health-check / atom_io 共用 import，避免規則漂移。

行為等價對拍 server.js: slugify / buildAtomContent / validateAtomContent / resolveMemDir
（V4 SPEC §4 metadata 順序、§8 scope dir 結構）。
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from .project_root import claude_data_dir
except ImportError:  # 頂層模組載入（含單獨按檔案載入、lib/ 不在 sys.path）：從本檔所在的 lib/ 找
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from project_root import claude_data_dir
try:
    from .edition import CODE_ROOT, edition
except ImportError:
    from edition import CODE_ROOT, edition
try:
    from .wg_platform import fold_path_case, strip_extended_prefix
except ImportError:
    from wg_platform import fold_path_case, strip_extended_prefix
try:
    from . import i18n
except ImportError:
    import i18n


# ─── 共用名字（多處引用的檔名／資料夾名只寫在這裡） ─────────────────────────
# 別處要用就 import 這裡的常數；各工具的跳過名單用這些常數組，內容依用途各自不同。
# lib/verify/verify_name_lists_single_source.py 擋「本檔之外用字串再寫一份同組名字清單」。

# 索引檔
MEMORY_INDEX = "MEMORY.md"              # 記憶庫總索引，每個 session 載入
ATOM_INDEX = "_ATOM_INDEX.md"           # atom 觸發詞表（給人看）
ATOM_INDEX_JSON = "_atom_index.json"    # atom 機器索引，hook 依它注入

# 檔名位元組上限：Linux 檔名上限 255 位元組（Windows 算 255 字元）；中文一字 3 位元組。
# 卡名 slug（不含副檔名）給 200，留 `.access.json`（12）、`.md`、日後後綴的餘裕。
# 寫入閘（tools/memory-write-gate.py）以此拒寫；MCP 端不另算 slug，走同一個閘，數字只此一處。
FILENAME_MAX_BYTES = 255
SLUG_STEM_MAX_BYTES = 200
LAYER_INDEX = "_INDEX.md"               # 範疇各層的 atom 列表
LOCAL_CATALOG = "_local_catalog.md"     # 本地範疇（realm=local）的根索引
INDEX_FILES = (MEMORY_INDEX, ATOM_INDEX, ATOM_INDEX_JSON)      # 合併驅動 atomindex 管的三檔
ALL_INDEX_FILES = INDEX_FILES + (LAYER_INDEX, LOCAL_CATALOG)    # 拉取、解衝突時可自動語意合併的全部索引檔

# 記憶樹裡的資料夾
META_DIR_NAME = "_meta"                       # 系統設定與稽核紀錄（taxonomy、audit log），非 atom
REFERENCE_DIR_NAME = "_reference"             # 參考資料，非 atom
STAGING_DIR_NAME = "_staging"                 # 清單、進行中的正本，非 atom
VECTORDB_DIR_NAME = "_vectordb"               # 根層向量庫（本機快取）
VECTOR_DB_DIR_NAME = "vector-db"              # 專案層向量庫（本機快取）
DISTANT_DIR_NAME = "_distant"                 # 久未用而移出的卡，不入索引不注入
PENDING_REVIEW_DIR_NAME = "_pending_review"   # shared 敏感卡待裁決
REJECTED_DIR_NAME = "_rejected"               # memory-undo 撤銷、被退回的卡
DRAFTS_DIR_NAME = "_drafts"                   # auto-capture 草稿隔離區（extract-worker）
ARCHIVED_DIR_NAME = "_archived"               # 封存的舊卡（例 personal/_archived/）
EPISODIC_DIR_NAME = "episodic"                # 舊安裝留下的 session 摘要資料夾（不再產生）：不是卡，掃描略過、不進版控
TEMPLATES_DIR_NAME = "templates"              # 範本，長得像 atom 但不是
SHARED_DIR_NAME = "shared"                    # 專案記憶 shared scope 子樹
PERSONAL_DIR_NAME = "personal"                # personal scope 子樹（含 role.md 宣告檔）
ROLES_DIR_NAME = "roles"                      # role scope 子樹
WISDOM_DIR_NAME = "wisdom"                    # Wisdom Engine 設計文件（DESIGN.md），非 atom
LOCAL_DIR_NAME = "_local"                     # 已退場的本地區（realm=local）：memory/_local/<分類>/ 只剩還沒搬走的舊卡，不收新卡；
                                              # 從 memory/ 往下掃一律跳過，有這個資料夾才由本地根自己掃（lib/atom_locations.atom_search_roots）

# 衍生物：可從 atom 檔重建、不進版控（lib/vcs_ignore 自動設 ignore）
DERIVED_FILES = (ATOM_INDEX_JSON, ATOM_INDEX, ATOM_INDEX_JSON + ".lock")   # .lock＝索引跨行程鎖旁檔（lib/atom_index_json.index_lock）
DERIVED_DIRS = (STAGING_DIR_NAME, EPISODIC_DIR_NAME, VECTOR_DB_DIR_NAME)

# 專案記憶按 scope 分層時的三個子樹；任一存在就是分層佈局
SCOPE_DIR_NAMES = (SHARED_DIR_NAME, ROLES_DIR_NAME, PERSONAL_DIR_NAME)

# ─── Constants（單一規則來源） ───────────────────────────────────────────────

# 子目錄跳過清單（rglob 掃描時用）；feedback/ 是行為 atom，必掃
# LOCAL_DIR_NAME：以 memory/ 為根看不到本地卡（本地根另掃），否則同一張卡會被兩個根各算一次、被當成核心卡
SKIP_DIRS = frozenset({
    META_DIR_NAME, REFERENCE_DIR_NAME, STAGING_DIR_NAME, VECTORDB_DIR_NAME, DISTANT_DIR_NAME,
    EPISODIC_DIR_NAME, TEMPLATES_DIR_NAME, PERSONAL_DIR_NAME, WISDOM_DIR_NAME, PENDING_REVIEW_DIR_NAME,
    REJECTED_DIR_NAME, DRAFTS_DIR_NAME, ARCHIVED_DIR_NAME, LOCAL_DIR_NAME,
})

# 系統檔前綴（檔名等級跳過）
SKIP_PREFIXES = ("SPEC_", "_")

# Last-used / Confirmations / ReadHits 居 <atom>.access.json，
# 故 atom .md 不再 require 這些欄位（OPTIONAL_METADATA 仍接受 legacy 欄位過渡）。
REQUIRED_METADATA = frozenset({"Scope", "Confidence", "Trigger"})
OPTIONAL_METADATA = frozenset({
    "Last-used", "Confirmations", "ReadHits",  # legacy 過渡欄；migration 後清空
    "Privacy", "Source", "Type", "Created", "TTL",
    "Expires-at", "Tags", "Related", "Supersedes", "Quality",
    "Audience", "Author", "Pending-review-by", "Merge-strategy", "Created-at",
    "Decided-by",  # conflict-review 核可 shared atom 時寫入（核可者）
    "Aka",  # 這顆 atom 用過的舊檔名（逗號分隔）；索引把它登錄成指向同一顆的鍵，
            # 改名後舊 Related 仍解析得到，不必去改所有連進來的檔（那些是別人的檔）
    "Verified-at",  # 最近一次確認卡片仍對的日期（atom_edit_meta verified=true、append／replace 自動蓋；健檢「依賴比卡新」拿它比）
    "Depends", "Evidence",  # 壞滅緣（validity conditions）/ 證據等級（了義裁決）
    "Status",  # 選填現況一行（如「案結 2026-07-29」）；cold/skip 一行注入時附帶。
    "Quote",  # 觸發這張卡片的使用者原話引述（單行 ≤200 字）；PostToolUse 自動填、回填腳本補
               # 只寫現況，禁歷史敘事/版本脈絡（feedback-live-檔與記憶不留版本操作脈絡）
    "Entry",  # 切入點代號標記（逗號分隔，如 E04, E08）；沒有程式依它送卡或搬卡
})

# 行動 always required; 知識 or 印象（指標型 atom 變體）二選一
REQUIRED_SECTIONS = frozenset({"行動"})
KNOWLEDGE_SECTIONS = frozenset({"知識", "印象"})

VALID_CONFIDENCE = frozenset({"[固]", "[觀]", "[臨]"})
VALID_SCOPES = frozenset({"global", "shared", "role", "personal"})

# ─── Depends（壞滅緣 validity conditions）/ Evidence（證據等級） ────────────────
# 兩欄皆 optional：既有 atom 缺欄位一律靜默通過（向後相容鐵則）。
# Depends 條目三型：
#   - path 型 `path:<相對或~路徑>` — 機器可驗：存在性＋相依檔改動日晚於卡驗證日（疑似過期）；相對路徑以 ~/.claude 為根
#   - exists 型 `exists:<相對或~路徑>` — 只查檔還在不在、不比改動時間（登記卡用：卡只記「做什麼、怎麼叫」，相依檔內容改了多半不影響）；路徑寫法同 path 型
#   - 自由文字型（如 `decision:xxx`、版本描述）— 不可驗，僅展示
DEPENDS_PATH_PREFIX = "path:"
DEPENDS_EXISTS_PREFIX = "exists:"


def parse_depends_entry(entry: Optional[str]) -> Tuple[Optional[str], str]:
    """單條 Depends 條目 → (kind, 路徑)：`path:x` → ("path", "x")；`exists:x` → ("exists", "x")；其他（自由文字、空）→ (None, 原文 strip)。
    讀 Depends 的程式用它分型，不各自比前綴。"""
    s = str(entry or "").strip()
    for kind, prefix in (("path", DEPENDS_PATH_PREFIX), ("exists", DEPENDS_EXISTS_PREFIX)):
        if s.startswith(prefix):
            return kind, s[len(prefix):].strip()
    return None, s

# Evidence：實證（實際跑過/測過）> 引述（文件/網路來源）> 推測（模型推斷）> 未標
VALID_EVIDENCE = frozenset({"實證", "引述", "推測"})
EVIDENCE_RANK = {"實證": 3, "引述": 2, "推測": 1}  # 未標/非法 = 0

TRIGGER_MIN = 3
TRIGGER_MAX = 12
ATOM_MAX_LINES = 200
INDEX_MAX_LINES = 40  # 全域 MEMORY.md 行數上限：Lv1 範疇目錄一行一列 + 表頭 + 指標列。超過代表 always-load 索引又長胖，該瘦身而非再調高
PROJECT_INDEX_MAX_LINES = 150  # 專案層 MEMORY.md 上限：專案層不生成各範疇 _INDEX.md（sync-memory-index 延後），逐顆列表住在 MEMORY.md 本身，容量比全域寬

# ─── Knowledge 區大小預算（寫入端硬拒；audit 的 ATOM_MAX_LINES 為事後 warning）──
# 門檻依據：注入端 per-turn 預算 TURN_BUDGET_LIMIT=1250 tok（hooks/wg_core.py）+
# 知識段注入上限 _KNOWLEDGE_CAP_TOKENS_DEFAULT=200 tok（hooks/wg_atoms.py）——
# 知識段超過 ~1KB 時全文注入必被截斷/降級，寫再多也到不了模型眼前。管線查無
# 單顆 byte 硬門檻可直接反推，取 3KB 為硬拒線：低於截斷點的 3 倍餘裕內仍容
# 得下正常結論型 atom；超過即代表在堆個案敘事而非結論。
KNOWLEDGE_BUDGET_BYTES = 3072

# 達預算此比例即預警：撞牆才發現要重整時，選項只剩「刪既有內容」
KNOWLEDGE_BUDGET_WARN_RATIO = 0.8

# 清單型內容的硬拒門檻（待辦標記數）。清單會一直長大，放 atom 必然撞預算，
# 且知識段注入上限 200 tok 會先把它截掉——第一次寫入就擋，不等它長到上限。
TASK_LIST_MIN_ITEMS = 3

# 內容樣式軟警門檻（逐筆表格列數 / 含路徑行數）
STYLE_TABLE_MIN_ROWS = 6
STYLE_PATH_MIN_LINES = 8


# ─── Pure functions ───────────────────────────────────────────────────────────


_SLUG_SPACE_RE = re.compile(r"[\s_]+")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9一-鿿㐀-䶿-]")
_SLUG_DASH_RE = re.compile(r"-+")


def slugify(title: str) -> str:
    """Atom 檔名 slug。對拍 server.js:655-663 行為等價。

    規則：lowercase → 空白/底線→`-` → 非 ascii/cjk/dash 剝除 → 連續 dash 合併 → trim dash
    """
    s = (title or "").lower()
    s = _SLUG_SPACE_RE.sub("-", s)
    s = _SLUG_STRIP_RE.sub("", s)
    s = _SLUG_DASH_RE.sub("-", s)
    s = s.strip("-")
    return s or "untitled"


# ─── 程式自動寫的卡：觸發詞規則 ───────────────────────────────────────────────
# 來源以這些前綴開頭＝程式自動寫的卡（hook 背景萃取、工具批量產卡、記憶伺服器回信照做）。
# 手寫（mcp：對話裡的 atom_write）、使用者確認（user:）、測試（test）不算，觸發詞規則不管它們。
AUTO_WRITE_SOURCE_PREFIXES = ("hook:", "tool:", "server:")

# 日常字與種類單字：一句平常話就會出現，當觸發詞會讓卡每場都被送。整個觸發詞（不分大小寫、去頭尾空白標點）等於其中一個才算；
# 「名稱＋種類」片語（例：memory-search 工具）與專名（git、ollama）不在這裡。
AUTO_TRIGGER_COMMON_WORDS = frozenset({
    # 英文常用字
    "about", "access", "action", "actions", "add", "after", "again", "all", "also", "and", "any", "app", "apply",
    "auto", "back", "bad", "base", "before", "best", "better", "block", "both", "build", "but", "call", "can",
    "case", "change", "changes", "check", "clean", "clear", "close", "code", "copy", "create", "current", "data",
    "default", "delete", "detail", "details", "do", "done", "edit", "else", "end", "error", "errors", "event",
    "example", "fail", "failed", "file", "files", "find", "first", "fix", "for", "from", "get", "good", "help",
    "here", "how", "idea", "info", "input", "issue", "item", "items", "just", "keep", "key", "last", "line",
    "lines", "list", "load", "log", "look", "main", "make", "more", "move", "must", "name", "need", "new", "next",
    "not", "note", "now", "old", "one", "only", "open", "option", "options", "other", "out", "output", "page",
    "part", "path", "plan", "please", "problem", "read", "real", "reason", "remove", "report", "result", "review",
    "rule", "rules", "run", "same", "save", "see", "set", "should", "show", "some", "start", "state", "status",
    "step", "still", "stop", "sure", "take", "task", "test", "text", "that", "the", "then", "there", "thing",
    "this", "time", "todo", "try", "two", "type", "update", "use", "used", "user", "using", "value", "version",
    "view", "want", "way", "what", "when", "where", "which", "why", "will", "with", "work", "write", "yes", "you",
    # 這套系統的種類單字
    "agent", "agents", "atom", "atoms", "auto-capture", "card", "cards", "claude", "command", "commands", "config",
    "doc", "docs", "guardian", "hook", "hooks", "index", "mcp", "memory", "model", "plugin", "plugins", "project",
    "projects", "prompt", "prompts", "readme", "script", "scripts", "server", "session", "sessions", "setting",
    "settings", "skill", "skills", "tool", "tools", "trigger", "triggers", "workflow",
    # 中文常用字
    "資料", "程式", "程式碼", "懷疑", "問題", "檔案", "設定", "修改", "測試", "錯誤", "使用者", "專案", "工具",
    "文件", "功能", "方法", "結果", "東西", "處理", "執行", "檢查", "確認", "需要", "這個", "那個", "現在", "今天",
    "一下", "卡片", "記憶", "規則", "系統", "指令", "技能", "對話", "回覆", "說明", "內容", "時間", "版本", "更新",
    "新增", "刪除", "注意", "重要", "原因", "做法", "步驟", "目標", "計畫",
})

AUTO_TRIGGER_COMMON = "common_word"   # screen_auto_triggers 擋下的原因：日常字、種類單字、太短、沒有字
AUTO_TRIGGER_CARD_NAME = "card_name"  # 擋下的原因：等於別張卡的卡名

_TRIGGER_EDGE_PUNCT = " \t\"'`.,;:!?()[]{}<>「」『』（）【】，。；：！？、"
_HAS_WORD_CHAR_RE = re.compile(r"[^\W_]")   # 任一語言的字母或數字


def is_auto_write_source(source: Optional[str]) -> bool:
    """這筆寫入是不是程式自動寫的（來源前綴見 AUTO_WRITE_SOURCE_PREFIXES）。"""
    return str(source or "").startswith(AUTO_WRITE_SOURCE_PREFIXES)


def is_named_auto_source(source: Optional[str]) -> bool:
    """來源是「自動寫入前綴＋非空名字」（hook:x／tool:x／server:x）。atom_io 與 atom_access 的來源檢查用它：
    新工具、新 hook 不必逐個登記進清單；光一個前綴（"tool:"）不算。"""
    s = str(source or "")
    return any(s.startswith(p) and s[len(p):].strip() for p in AUTO_WRITE_SOURCE_PREFIXES)


def _is_common_trigger(term: str) -> bool:
    """整個觸發詞是日常字或種類單字、ASCII 兩字以下、單一非 ASCII 字，或沒有任何字母數字中文。"""
    if not _HAS_WORD_CHAR_RE.search(term):
        return True
    if term.isascii() and len(term) <= 2:
        return True
    if not term.isascii() and len(term) == 1:
        return True
    return term.casefold() in AUTO_TRIGGER_COMMON_WORDS


def screen_auto_triggers(triggers: Iterable[Any], *, title: str = "",
                         card_names: Iterable[str] = ()) -> Tuple[List[str], List[Tuple[str, str]]]:
    """程式自動寫的卡的觸發詞篩選（規則：批量產生的觸發詞只放專名與「名稱＋種類」片語）。
    回 (留下的, 擋下的 [(觸發詞, 原因)])，原因是 AUTO_TRIGGER_COMMON 或 AUTO_TRIGGER_CARD_NAME。
    card_names：同層看得到的卡名；觸發詞 slugify 後等於其中一張（這張自己的 title 不算）就擋。空字串與重複的直接略過。"""
    own = slugify(title) if title else ""
    names = {slugify(n) for n in card_names if n} - {own}
    kept: List[str] = []
    dropped: List[Tuple[str, str]] = []
    seen: set = set()
    for raw in triggers or []:
        term = str(raw or "").strip()
        if not term or term.casefold() in seen:
            continue
        seen.add(term.casefold())
        core = term.strip(_TRIGGER_EDGE_PUNCT)
        if _is_common_trigger(core):
            dropped.append((term, AUTO_TRIGGER_COMMON))
        elif slugify(core) in names:
            dropped.append((term, AUTO_TRIGGER_CARD_NAME))
        else:
            kept.append(term)
    return kept, dropped


def is_atom_file(path: Path, memory_root: Path) -> bool:
    """判斷一個 .md 是否為合法 atom 檔（會被 audit/health/index 計入）。

    排除：MEMORY.md / _ATOM_INDEX.md / SPEC_* / _* 前綴 / SKIP_DIRS 中間目錄。
    """
    if not path.is_file() or path.suffix != ".md":
        return False
    if path.name == MEMORY_INDEX or path.name == ATOM_INDEX:
        return False
    if any(path.name.startswith(p) for p in SKIP_PREFIXES):
        return False
    try:
        rel_parts = path.relative_to(memory_root).parts
    except ValueError:
        return False
    # rel_parts: directory parts + filename. Check intermediate dirs only.
    if is_personal_atom_rel_parts(rel_parts):
        return True  # personal/<user>/<slug>.md 是 atom（role.md / auto 草稿夾除外）
    if any(part in SKIP_DIRS for part in rel_parts[:-1]):
        return False
    return True


def is_personal_atom_rel_parts(rel_parts) -> bool:
    """memory root 下 personal/<user>/…/<slug>.md ⇒ True。
    排除：personal/<user>/role.md（V4 角色宣告）、personal/auto/（自動萃取候選）、`_` 前綴段。
    全域根（本人跨專案偏好）與專案根（本人×專案）同一規則。"""
    parts = list(rel_parts)
    if len(parts) < 3 or parts[0] != "personal":
        return False
    owner = parts[1]
    if owner == "auto" or owner.startswith("_"):
        return False
    if any(p.startswith("_") for p in parts[2:-1]):
        return False
    return parts[-1] != "role.md"


_META_LINE_RE = re.compile(r"^-\s+([\w-]+):[ \t]*(.*)$")


def parse_frontmatter(content: str) -> Dict[str, str]:
    """解析 atom-style metadata block（`- Key: Value` 列表）。

    從 # 標題後的 `- Key: Value` 區塊抽 metadata；空行不結束區塊（conflict-review 核可會在
    標題下插 `- Decided-by:` 再接空行），第一個非空、非 `- Key:` 的行（通常 `## 知識`）才結束。
    值為空的欄位（如 `- Related:`）仍屬區塊、但不放進 dict，呼叫端的 `.get(k, 預設)` 照常生效。
    支援 BOM。回傳 dict（無 `_format` key — atom_spec 不關心 Claude-native YAML）。
    """
    if content.startswith("﻿"):
        content = content[1:]
    fm: Dict[str, str] = {}
    in_meta = False
    for line in content.splitlines():
        if line.strip() == "":
            continue
        m = _META_LINE_RE.match(line) if line.startswith("- ") else None
        if m:
            value = m.group(2).strip()
            if value:
                fm[m.group(1)] = value
            in_meta = True
        elif in_meta:
            break
    return fm


# `- Related:` 行。冒號後只吃同行空白：`\s*` 會跨過換行，值為空時把下一行（通常 `## 知識`）
# 當成值——讀的一方會拿標題當連結名，寫的一方會把連結接到標題後面。
RELATED_LINE_RE = re.compile(r"^- Related:[ \t]*(.*)$", re.MULTILINE)
AKA_LINE_RE = re.compile(r"^- Aka:[ \t]*(.*)$", re.MULTILINE)
ENTRY_LINE_RE = re.compile(r"^- Entry:[ \t]*(.*)$", re.MULTILINE)
_SECTION_START_RE = re.compile(r"^## ", re.MULTILINE)


def _find_meta_line(text: str, pattern: "re.Pattern[str]") -> Optional["re.Match[str]"]:
    """metadata 區塊內第一個符合的行（第一個 `## ` 標題之前）；沒有回 None。"""
    section = _SECTION_START_RE.search(text)
    return pattern.search(text, 0, section.start() if section else len(text))


def find_related_line(text: str) -> Optional["re.Match[str]"]:
    """metadata 區塊的 `- Related:` 行。

    讀寫都以這一行為準。檔內留有版控衝突區段時會同時存在多行 Related，
    只要讀與寫定位到不同行，去重判斷就擋不住重複追加。
    """
    return _find_meta_line(text, RELATED_LINE_RE)


def find_aka_line(text: str) -> Optional["re.Match[str]"]:
    """metadata 區塊的 `- Aka:` 行（改名前用過的檔名）。"""
    return _find_meta_line(text, AKA_LINE_RE)


def find_entry_line(text: str) -> Optional["re.Match[str]"]:
    """metadata 區塊的 `- Entry:` 行（這張卡是哪幾個切入點的判準卡）。"""
    return _find_meta_line(text, ENTRY_LINE_RE)


def split_related(value: str) -> List[str]:
    """逗號分隔的名稱欄（Related / Aka / Entry）→ 名稱清單；空值與 `(none)` 都是零項。"""
    if not value or value.strip() == "(none)":
        return []
    return [n.strip().removesuffix(".md") for n in value.split(",") if n.strip()]


_CONFLICT_OPEN_RE = re.compile(r"^<{7}(?: |$)")
_CONFLICT_CLOSE_RE = re.compile(r"^>{7}(?: |$)")


def has_conflict_markers(text: str) -> bool:
    """內容含未解的版控衝突區段：先有 `<<<<<<<` 起頭行、後有 `>>>>>>>` 收尾行。

    git merge-file / diff3 / svn 產生的標記同形。``` 區塊內的不算——談衝突處理的 atom
    會在範例裡放標記，那是內容不是衝突。
    """
    in_fence = False
    opened = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _CONFLICT_OPEN_RE.match(line):
            opened = True
        elif opened and _CONFLICT_CLOSE_RE.match(line):
            return True
    return False


def parse_depends(raw: Optional[str]) -> List[Dict[str, str]]:
    """解析 `- Depends:` 值（逗號分隔）為 typed 條目清單。

    回傳 [{"type": "path"|"exists"|"free", "value": str}, ...]：
      - path 型：`path:<路徑>` → value 為去前綴後的路徑字串（可為空 → 格式警告）
      - exists 型：`exists:<路徑>` → 同上，但只驗存在、不比改動時間
      - free 型：其他任何條目（decision:xxx、版本描述等）原文保留
    空/None 輸入回傳空清單（欄位 optional，缺欄靜默）。
    """
    entries: List[Dict[str, str]] = []
    for item in re.split(r"[,，]", raw or ""):
        item = item.strip()
        if not item:
            continue
        kind, value = parse_depends_entry(item)
        if kind:
            entries.append({"type": kind, "value": value})
        else:
            entries.append({"type": "free", "value": item})
    return entries


_CODE_DEP_RE = re.compile(r"^~[\\/]\.claude[\\/]((?:hooks|lib|tools|skills)(?:[\\/].*)?)$")


def _plugin_code_path(value: str) -> Optional[Path]:
    """插件版：`~/.claude/<hooks|lib|tools|skills>/…` 指的是記憶系統程式，改對程式碼根解析；其他情況回 None。
    安裝版程式碼根就是 ~/.claude，不必轉，行為不變。"""
    if edition() != "plugin":
        return None
    m = _CODE_DEP_RE.match(str(value).strip())
    return (CODE_ROOT / m.group(1).replace("\\", "/")) if m else None


def resolve_depends_path(value: str, claude_dir: Optional[Path] = None,
                         base: Optional[Path] = None) -> Path:
    """path／exists 型 Depends 條目（前綴已去）→ 絕對路徑。

    - 插件版的 `~/.claude/<hooks|lib|tools|skills>/…` → 插件程式碼根下同一路徑
    - `~` 開頭 → expanduser
    - 絕對路徑 → 原樣
    - 相對路徑 → 以 base 為根（專案卡＝專案根；根層卡＝資料根）；沒給 base 用 claude_dir（預設資料根 claude_data_dir()）
    """
    code = _plugin_code_path(value)
    if code is not None:
        return code
    root = base or claude_dir or claude_data_dir()
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = root / p
    return p


def depends_base_for(mem_dir: Path) -> Path:
    """索引目錄 → 該索引卡片 `path:` 相對路徑的解析根：根層 `<資料根>/memory` → 資料根；
    專案層 `<root>/.claude/memory` → `<root>`；其他佈局退 mem_dir 的上一層。"""
    mem_dir = Path(mem_dir)
    try:
        if mem_dir.resolve() == (claude_data_dir() / "memory").resolve():
            return mem_dir.parent
    except OSError:
        pass
    if mem_dir.parent.name == ".claude":
        return mem_dir.parent.parent
    return mem_dir.parent


def depends_base_for_file(atom_path: Path) -> Optional[Path]:
    """卡片檔 → 它 `path:` 相對路徑的解析根：往上找名為 memory 的索引目錄交 depends_base_for；找不到回 None（退資料根）。"""
    for anc in Path(atom_path).parents:
        if anc.name == "memory":
            return depends_base_for(anc)
    return None


_OTHER_HOME_CLAUDE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]Users[\\/][^\\/]+|/home/[^/]+|/Users/[^/]+)[\\/]\.claude(?P<rest>[\\/].*)?$", re.I)


def _anchor_missing(p: Path) -> bool:
    """絕對路徑的最上層錨點本機不存在（C:/Projects、C:/Users/<別人>）→ 這是別台機器的路徑。家目錄多看一層到 <名>。"""
    if not p.is_absolute() or len(p.parts) < 2:
        return False
    anchor = Path(p.parts[0]) / p.parts[1]
    if p.parts[1].lower() in ("users", "home") and len(p.parts) >= 3:
        anchor = anchor / p.parts[2]
    return not anchor.exists()


def classify_depends_path(value: str, claude_dir: Optional[Path] = None,
                          base: Optional[Path] = None) -> Tuple[str, Path]:
    """path 型 Depends 的存在性分級，回 (級別, 判定用的路徑)：
    ok      — 解析後存在
    missing — 本機該在卻不在：本機路徑；或別人 `<家目錄>/.claude/<rest>` 換到本機資料根後也不在（卡片跨機共享，作者機的
              .claude 對應本機的 .claude，例：tools/x.py 搬走了）
    foreign — 別台機器的絕對路徑（最上層錨點本機沒有：C:/Projects/…、C:/Users/<別人>/<非 .claude>）：本機驗不到，不算壞滅緣。
    健檢只把 missing 當壞滅緣；foreign 另列資訊。"""
    resolved = resolve_depends_path(value, claude_dir, base)
    if resolved.exists():
        return "ok", resolved
    m = _OTHER_HOME_CLAUDE_RE.match(str(value).strip())
    if m:
        rest = (m.group("rest") or "").lstrip("\\/")
        local = _plugin_code_path("~/.claude/" + rest) or (claude_dir or claude_data_dir()) / rest
        return ("ok" if local.exists() else "missing"), local
    if _anchor_missing(resolved):
        return "foreign", resolved
    return "missing", resolved


def portable_depends_path(p: Path, project_root: Optional[Path] = None, claude_dir: Optional[Path] = None) -> str:
    """寫 `path:` 時用能跨機器的寫法：在專案根下 → 專案相對（專案卡的解析根就是專案根）；在資料根下 → `~/.claude/<rel>`；
    其他照絕對路徑（posix）。作者機的絕對路徑寫進卡片，別台機器的健檢會判成他機路徑、召回也對不到。"""
    p = Path(p)
    for root, head in ((project_root, ""), (claude_dir or claude_data_dir(), "~/.claude/")):
        if root is None:
            continue
        try:
            return head + p.resolve().relative_to(Path(root).resolve()).as_posix()
        except (ValueError, OSError):
            continue
    return p.as_posix()


def _norm_fs_path(p: Path) -> str:
    """路徑比對鍵：resolve（不要求存在）→ 剝 `\\\\?\\`／`\\\\?\\UNC\\` → 正斜線 → Windows 不分大小寫。"""
    try:
        s = str(Path(p).resolve(strict=False))
    except (OSError, ValueError, RuntimeError):
        s = str(p)
    s = strip_extended_prefix(s)     # Path.resolve 對 extended-length 前綴的處理隨版本不同，兩邊都剝掉才可比
    s = s.replace("\\", "/").rstrip("/")
    return fold_path_case(s)


def atoms_depending_on(path, mem_dirs) -> List[Dict[str, Any]]:
    """哪些卡的索引 `depends` 有 `path:` 條目指到這個檔（或它所在目錄的前綴）。

    mem_dirs：索引目錄清單；每項是 Path（解析根由 depends_base_for 推）或 (mem_dir, base) 二元組（明給根）。
    命中規則：條目解析成絕對路徑後與 path 相等，或 path 在該條目之下（`src/x` 只命中 `src/x/**`，不命中 `src/xy.cs`）。
    回 [{"name", "path"（索引相對路徑）, "card"（卡絕對路徑）, "dep"（原條目）, "mem_dir"}]，依 mem_dirs 順序、同卡只列一次。
    索引讀不到／條目壞掉一律略過（召回是旁路，不得讓讀檔 hook 炸）。
    """
    try:
        from .atom_index_json import load_atom_index_json
    except ImportError:  # 頂層模組載入（hooks 以 sys.path.insert(lib) 方式）
        from atom_index_json import load_atom_index_json  # type: ignore
    target = _norm_fs_path(Path(path))
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in mem_dirs or []:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            mem_dir, base = Path(item[0]), Path(item[1])
        else:
            mem_dir = Path(item)
            base = depends_base_for(mem_dir)
        try:
            atoms = load_atom_index_json(mem_dir).get("atoms", [])
        except (OSError, ValueError):
            continue
        for a in atoms:
            name = a.get("name") or ""
            deps = a.get("depends")
            if not name or not isinstance(deps, list) or name in seen:
                continue
            for raw in deps:
                if not isinstance(raw, str):
                    continue
                kind, value = parse_depends_entry(raw)
                if not kind or not value:
                    continue
                dep = _norm_fs_path(resolve_depends_path(value, base=base))
                if target == dep or target.startswith(dep + "/"):
                    seen.add(name)
                    out.append({"name": name, "path": a.get("path") or "",
                                "card": str(mem_dir.parent / (a.get("path") or "")),
                                "dep": raw.strip(), "mem_dir": str(mem_dir)})
                    break
    return out


def depends_warnings(raw: Optional[str]) -> List[str]:
    """Depends 值的格式警告（warning 級，不 fail；缺欄/空值不警告）。"""
    warns: List[str] = []
    for e in parse_depends(raw):
        if e["type"] in ("path", "exists") and not e["value"]:
            warns.append(i18n.t("hook.atom_spec.depends_no_path"))
    return warns


def parse_evidence(raw: Optional[str]) -> Optional[str]:
    """解析 `- Evidence:` 值。合法值原樣回傳；缺欄/空/非法 → None（視同未標）。"""
    v = (raw or "").strip()
    return v if v in VALID_EVIDENCE else None


def evidence_warning(raw: Optional[str]) -> Optional[str]:
    """Evidence 非法值警告（warning 級，不 fail）。缺欄/空值回 None（optional）。"""
    v = (raw or "").strip()
    if v and v not in VALID_EVIDENCE:
        return i18n.t("hook.atom_spec.evidence_invalid", value=v)
    return None


def evidence_rank(raw: Optional[str]) -> int:
    """Evidence 裁決權重：實證3 > 引述2 > 推測1 > 未標/非法0。"""
    return EVIDENCE_RANK.get((raw or "").strip(), 0)


def validate_atom_content(content: str) -> Optional[str]:
    """驗證 atom 內容結構。回傳 None 表通過；錯誤字串表第一個違規。

    對拍 server.js:724-742 validateAtomContent 行為等價。
    （注意：不檢 REQUIRED_METADATA 完整性，那是 audit 報告層級的檢查；
      此函式只驗 build_atom_content 產出契約。）
    """
    if "---\n" in content and content.index("---\n") < 5:
        return "YAML frontmatter (---) is forbidden in atom files"
    if not re.search(r"^# .+", content, re.MULTILINE):
        return "Missing # title heading"
    # 知識 / 印象 二選一（KNOWLEDGE_SECTIONS；指標型 atom 用 ## 印象 取代 ## 知識，
    # 對齊 memory-audit validate_format 的判定）
    if not any(f"## {sec}" in content for sec in KNOWLEDGE_SECTIONS):
        return "Missing ## 知識 or ## 印象 section"
    if "## 行動" not in content:
        return "Missing ## 行動 section"
    # 只在檔頭（第一個 `## ` 之前）找、[ \t]* 不跨行：空的 Confidence 行不能拿下一行的 [臨] 充數（同 js atom-render.validateAtomContent）
    h = re.search(r"^## ", content, re.MULTILINE)
    m = re.search(r"^- Confidence:[ \t]*(.+)$", content[:h.start()] if h else content, re.MULTILINE)
    if not m or m.group(1).strip() not in VALID_CONFIDENCE:
        return "Missing or invalid Confidence metadata"
    return None


def knowledge_sections_bytes(content: str) -> int:
    """atom 全文中 ## 知識 + ## 印象 區 body 的 utf-8 bytes 總和（大小預算量測口徑）。"""
    total = 0
    for sec in KNOWLEDGE_SECTIONS:
        m = re.search(
            r"^##[ \t]+" + re.escape(sec) + r"[ \t]*\n([\s\S]*?)(?=^## |\Z)",
            content, re.MULTILINE,
        )
        if m:
            total += len(m.group(1).encode("utf-8"))
    return total


def knowledge_budget_error(nbytes: int, budget: int = KNOWLEDGE_BUDGET_BYTES) -> Optional[str]:
    """knowledge 區超過大小預算 → 錯誤訊息（寫入端硬拒）；否則 None。budget<=0 停用。"""
    if budget <= 0 or nbytes <= budget:
        return None
    return i18n.t("hook.atom_spec.budget_over", nbytes=nbytes, budget=budget)


def knowledge_budget_warning(nbytes: int, budget: int = KNOWLEDGE_BUDGET_BYTES,
                             ratio: float = KNOWLEDGE_BUDGET_WARN_RATIO) -> Optional[str]:
    """已達預算 ratio 但未超額 → 預警訊息；否則 None。budget<=0 停用。"""
    if budget <= 0 or nbytes > budget or nbytes < int(budget * ratio):
        return None
    return i18n.t("hook.atom_spec.budget_near", nbytes=nbytes, budget=budget, percent=int(ratio * 100))


# 清單型的訊號＝待辦標記。不能用「條列多」當判準——atom 本來就通篇條列
_TASK_ITEM_RE = re.compile(r"^[ \t]*[-*][ \t]+\[[ xX]\]", re.MULTILINE)


def knowledge_task_list_error(content: str,
                              min_items: int = TASK_LIST_MIN_ITEMS) -> Optional[str]:
    """knowledge 區是待辦清單（待辦標記 >= min_items）→ 錯誤訊息；否則 None。min_items<=0 停用。

    清單會持續長大，而 atom 每次 trigger 整顆注入：越完整越貴，且知識段注入上限約
    200 tok 會先把它截斷——長清單放 atom 根本到不了模型眼前。故於第一次寫入即擋。
    """
    if min_items <= 0:
        return None
    items = 0
    for sec in KNOWLEDGE_SECTIONS:
        m = re.search(
            r"^##[ \t]+" + re.escape(sec) + r"[ \t]*\n([\s\S]*?)(?=^## |\Z)",
            content, re.MULTILINE,
        )
        if m:
            items += len(_TASK_ITEM_RE.findall(m.group(1)))
    if items < min_items:
        return None
    return i18n.t("hook.atom_spec.task_list", items=items)


_STYLE_PATH_RE = re.compile(r"[\w~.\\-]*[/\\][\w.\\-]+\.\w{1,5}")


def knowledge_style_warnings(text: str) -> List[str]:
    """內容樣式軟警（不硬拒）：逐筆表格 / 逐輪檔名·路徑清單 → 應為文件錨點一行。"""
    lines = text.splitlines()
    warns: List[str] = []
    table_rows = sum(1 for ln in lines if ln.lstrip().startswith("|"))
    if table_rows >= STYLE_TABLE_MIN_ROWS:
        warns.append(i18n.t("hook.atom_spec.style_table", rows=table_rows))
    path_lines = sum(1 for ln in lines if _STYLE_PATH_RE.search(ln))
    if path_lines >= STYLE_PATH_MIN_LINES:
        warns.append(i18n.t("hook.atom_spec.style_paths", lines=path_lines))
    return warns


def _is_block_knowledge(item: str) -> bool:
    """knowledge 元素是否為原樣輸出 block（markdown 表格列，或三反引號 fence）。"""
    s = item.lstrip()
    return s.startswith("|") or s.startswith("```")


def render_knowledge_lines(knowledge: Iterable[str]) -> List[str]:
    """渲染 knowledge 為 ## 知識 區行清單（block-aware）。

    - 一般元素：首行補 `- ` bullet（已 `- ` 開頭不重複），維持多行巢狀 bullet。
    - block 元素（表格/fence）：整段原樣輸出，前後補空行（GFM 渲染需要）。
    對拍 server.js renderKnowledgeLines —— 須 byte-identical。
    """
    out: List[str] = []
    for k in knowledge:
        if _is_block_knowledge(k):
            if out and out[-1] != "":
                out.append("")
            out.extend(k.split("\n"))
            out.append("")
        else:
            out.append(k if k.startswith("- ") else f"- {k}")
    while out and out[-1] == "":
        out.pop()
    return out


def build_atom_content(
    *,
    title: str,
    scope: str,
    confidence: str,
    triggers: Iterable[str],
    knowledge: Iterable[str],
    actions: Optional[Iterable[str]] = None,
    related: Optional[Iterable[str]] = None,
    audience: Optional[Iterable[str]] = None,
    author: Optional[str] = None,
    pending_review_by: Optional[str] = None,
    merge_strategy: Optional[str] = None,
    created_at: Optional[str] = None,
    today: Optional[str] = None,
    status: Optional[str] = None,
    supersedes: Optional[Iterable[str]] = None,
    provenance: Optional[str] = None,
    depends: Optional[Iterable[str]] = None,
    quote: Optional[str] = None,
    entry: Optional[Iterable[str]] = None,
) -> str:
    """從結構化參數構造 atom 檔內容。

    對拍 tools/workflow-guardian-mcp/lib/atom-render.js buildAtomContent —— byte-identical 等價契約。
    SPEC §4 metadata 順序：Scope → Audience → Author → Source → Quote → Confidence → Trigger →
    Status → Last-used → Confirmations → ReadHits → Pending-review-by →
    Merge-strategy → Created-at → Depends → Entry → Related → Supersedes。空值欄位省略（status /
    supersedes / provenance / depends / entry 未給時輸出與既有 parity fixture byte-identical）。
    entry：切入點代號標記，渲染為 `- Entry:`。
    supersedes：本顆取代的舊 atom（被取代者不再注入、檔案保留）；None 或空 → 不輸出。
    provenance：來源（路徑／URL／commit），渲染為 `- Source:`（write_atom 的 source 是稽核白名單，故另名）。
    depends：壞滅緣條目（`path:<路徑>` 或自由文字），渲染為逗號清單 `- Depends:`。
    quote：觸發寫入的使用者原話（已消毒單行），渲染為 `- Quote:`，緊接 Source 之後。
    """
    today = today or date.today().isoformat()
    triggers_list = list(triggers)
    knowledge_list = list(knowledge)
    actions_list = list(actions) if actions else []
    related_list = list(related) if related else []
    supersedes_list = list(supersedes) if supersedes else []
    audience_list = list(audience) if audience else []
    depends_list = list(depends) if depends else []
    entry_list = list(entry) if entry else []

    lines: List[str] = [f"# {title}", ""]
    lines.append(f"- Scope: {scope}")
    if audience_list:
        lines.append(f"- Audience: {', '.join(audience_list)}")
    if author:
        lines.append(f"- Author: {author}")
    if provenance:
        lines.append(f"- Source: {provenance}")
    if quote:
        lines.append(f"- Quote: {quote}")
    lines.append(f"- Confidence: {confidence}")
    lines.append(f"- Trigger: {', '.join(triggers_list)}")
    if status:
        lines.append(f"- Status: {status}")
    # Last-used / Confirmations / ReadHits 居 <atom>.access.json，不再寫入 .md 檔頭
    if pending_review_by:
        lines.append(f"- Pending-review-by: {pending_review_by}")
    if merge_strategy and merge_strategy != "ai-assist":
        lines.append(f"- Merge-strategy: {merge_strategy}")
    lines.append(f"- Created-at: {created_at or today}")
    if depends_list:
        lines.append(f"- Depends: {', '.join(depends_list)}")
    if entry_list:
        lines.append(f"- Entry: {', '.join(entry_list)}")
    if related_list:
        lines.append(f"- Related: {', '.join(related_list)}")
    if supersedes_list:
        lines.append(f"- Supersedes: {', '.join(supersedes_list)}")
    lines.extend(["", "## 知識", ""])
    lines.extend(render_knowledge_lines(knowledge_list))
    lines.extend(["", "## 行動", ""])
    if actions_list:
        for a in actions_list:
            lines.append(a if a.startswith("- ") else f"- {a}")
    else:
        lines.append("- （依知識內容判斷）")
    lines.append("")
    return "\n".join(lines)


def resolve_scope_dir(
    scope: str,
    base_dir: Path,
    role: Optional[str] = None,
    user: Optional[str] = None,
) -> Optional[Path]:
    """V4 scope → 子目錄解析。對拍 server.js:777-824 resolveMemDir 結構部分。

    base_dir 含義：
      - global: ~/.claude/memory/  → 直接回傳 base_dir
      - shared/role/personal: {project_root}/.claude/memory/ → 回傳對應子層

    這支函式只負責結構映射，不做 fs marker 檢查（那是 atom_io 呼叫端職責）。
    無效輸入（unknown scope / 必填欄位缺）回傳 None；caller 自行 raise。
    """
    if scope == "global":
        return base_dir
    if scope == "shared":
        return base_dir / "shared"
    if scope == "role":
        if not role:
            return None
        return base_dir / "roles" / role
    if scope == "personal":
        if not user:
            return None
        return base_dir / "personal" / user
    return None


# ─── Helpers used by audit/health-check ───────────────────────────────────────


def iter_atom_files(memory_root: Path):
    """yield memory_root 下所有合法 atom .md（遞迴）。

    audit/health-check 共用，以 is_atom_file 為唯一判定。
    """
    if not memory_root.is_dir():
        return
    for md in sorted(memory_root.rglob("*.md")):
        if is_atom_file(md, memory_root):
            yield md


# V5+ 多 root atom 搜尋與物理位置規則已搬到 lib/atom_locations.py
# （atom_spec 只負責「什麼是合法 atom」；路徑/路由屬 atom_locations 範疇）
