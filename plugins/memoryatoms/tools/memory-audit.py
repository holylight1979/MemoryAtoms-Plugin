#!/usr/bin/env python3
"""
memory-audit.py — Atomic Memory System Health Checker

掃描 Claude Code 記憶層（全域 + 專案），驗證 atom 格式、
檢查過期、建議晉升/降級、驗證索引一致性、偵測重複。

Usage:
    python memory-audit.py
    python memory-audit.py --global-only
    python memory-audit.py --project <專案 slug，如 d--repo-app>
    python memory-audit.py --search-distant handler
    python memory-audit.py --restore path/to/atom.md
    python memory-audit.py --move-distant path/to/atom.md
    python memory-audit.py --json

Requirements: Python 3.8+, no external dependencies.
"""

import sys, io
# Force UTF-8 stdout on Windows (cp950 codepage causes mojibake in JSON output)
if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
if sys.stderr.encoding != 'utf-8':
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

import argparse
import errno
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# route memory-audit atom writes through funnel
_CODE_ROOT = Path(__file__).resolve().parent.parent   # 程式碼根：lib.* 從本樹載
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))
from lib.atom_io import narrative_date_error, write_index, write_raw, write_index_full  # noqa: E402
from lib.edition import layered_config  # noqa: E402  插件版出廠設定墊底
from lib.project_root import vector_service_port  # noqa: E402
from lib.wg_platform import no_window_flags  # noqa: E402
from lib.i18n import t  # noqa: E402

_AUDIT_SOURCE = "tool:memory-audit"

# ─── Single source of truth: lib/atom_spec.py（規則收束） ────────────────
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.atom_spec import (
    SKIP_DIRS, SKIP_PREFIXES, REQUIRED_METADATA, OPTIONAL_METADATA,
    REQUIRED_SECTIONS, KNOWLEDGE_SECTIONS, VALID_CONFIDENCE,
    INDEX_MAX_LINES, PROJECT_INDEX_MAX_LINES, ATOM_MAX_LINES, TRIGGER_MIN, TRIGGER_MAX,
    MEMORY_INDEX, FILENAME_MAX_BYTES,
    parse_depends, resolve_depends_path, classify_depends_path, depends_base_for_file, depends_warnings, evidence_warning,
    parse_frontmatter,
)
from lib.atom_locations import (
    GLOBAL_MEMORY_DIR, FAILURES_DIR, LEGACY_FAILURES_DIR, LEGACY_LOCAL_ATOMS_DIR, LOCAL_ATOMS_DIR,
    atom_search_roots, failures_atom_stems, iter_atom_files_multi,
)
# 晉升建議照 atom_promote 的判法與門檻（promote_check、promote_usefulness_config：只看效用 Wilson 下界）。
from lib.atom_access import read_access, promote_check, promote_usefulness_config, move_atom_pair, write_access_field
# _atom_index.json 為索引唯一機器源：delete/restore 必同步（含 _ATOM_INDEX.md mirror regen）
from lib.atom_index_json import (
    delete_atom as index_delete_atom,
    find_index_dir,
    load_atom_index_json,
)
# 範疇資料夾硬規則：memory/ 根下散檔須歸入 memory/<範疇>/。gate 由 workflow/config.json
# taxonomy.gate_enabled 控制；模組缺席時視為關閉（不報 layout error）。
from lib.atom_locations import is_flat_core_path
try:
    from lib.atom_taxonomy import gate_enabled
except ImportError:  # pragma: no cover
    def gate_enabled() -> bool:
        return False

def _failures_file_exists(file_name: str) -> bool:
    """失敗家族檔存在性：memory/Failures/ 樹（含 <主題>/ 子夾）優先，再退舊址 _AIDocs/Failures/。"""
    for root in (FAILURES_DIR, LEGACY_FAILURES_DIR):
        if not root.is_dir():
            continue
        if (root / file_name).exists() or any(root.rglob(file_name)):
            return True
    return False


# ─── Audit-specific constants（atom_spec 不需共享的） ────────────────────────

# 遺忘政策只有一套：hooks/wg_atoms 的 selective forget（score = 0.5·recency + 0.5·usage，
# score < self_iteration.archive_score_threshold 且非核心保護 → 候選）。本工具的降級候選與
# --enforce 都委派它，不另設天數門檻。晉升建議也不另設門檻：照 atom_promote 讀的設定與判法（suggest_promotions）。
DISTANT_DIR = "_distant"
VALID_TYPES = {"semantic", "episodic", "procedural"}
VALID_PRIVACY = {"public", "internal", "sensitive"}


def iter_atom_files(mem_dir: Path):
    """yield 合法 atom .md（mem_dir == 全域 memory 時多根掃描：memory/ 含 memory/Failures/、
    舊址 _AIDocs/Failures/、本地根 memory/_local/，相容期另含舊本地根 _AIDocs/_atoms/）。

    判定統一委派 lib.atom_locations.iter_atom_files_multi（內部用 lib.atom_spec.is_atom_file
    + failures_atom_stems 過濾參考文件）。非全域 mem_dir 只掃單根。
    """
    try:
        is_global = mem_dir.resolve() == GLOBAL_MEMORY_DIR.resolve()
    except OSError:
        is_global = False
    if is_global:
        yield from iter_atom_files_multi()
    else:
        yield from iter_atom_files_multi([mem_dir])


# ─── Data Classes ────────────────────────────────────────────────────────────


@dataclass
class AtomMetadata:
    file_path: Path
    layer_name: str
    title: str = ""
    scope: str = ""
    scope_label: str = ""  # dedup 用（frontmatter 優先，缺則由路徑推斷；對齊 lib/atom_spec.VALID_SCOPES）
    confidence: str = ""
    trigger: List[str] = field(default_factory=list)
    last_used: Optional[date] = None
    confirmations: int = 0
    privacy: str = ""
    source: str = ""
    line_count: int = 0
    sections_found: Set[str] = field(default_factory=set)
    has_evolution_log: bool = False
    evolution_entries: int = 0
    raw_metadata: Dict[str, str] = field(default_factory=dict)
    is_claude_native: bool = False    # True if --- YAML frontmatter (Claude auto-memory)
    sidecar_name_bytes: int = 0       # >0：<卡>.access.json 檔名位元組數過長（Linux ENAMETOOLONG），該卡略過使用紀錄相關判斷
    had_bad_eol: bool = False         # Fix B: 原始檔含 \r\r\n（雙CR）損壞行尾 → emit warning
    # Optional fields (all with graceful fallback)
    atom_type: str = "semantic"       # semantic/episodic/procedural
    created: Optional[date] = None
    ttl: Optional[str] = None         # e.g. "30d"
    expires_at: Optional[date] = None
    tags: List[str] = field(default_factory=list)
    related: List[str] = field(default_factory=list)
    supersedes: List[str] = field(default_factory=list)
    quality: Optional[float] = None


@dataclass
class IndexEntry:
    atom_name: str
    path: str
    trigger: str
    confidence: str = ""


@dataclass
class Issue:
    file: str
    level: str  # "error", "warning", "info"
    category: str
    message: str


@dataclass
class Suggestion:
    file: str
    current: str
    suggested: str
    reason: str


@dataclass
class DuplicatePair:
    file_a: str
    file_b: str
    shared_triggers: List[str]
    title_match: bool


@dataclass
class HealthReport:
    scan_date: date = field(default_factory=date.today)
    layers_scanned: List[str] = field(default_factory=list)
    total_atoms: int = 0
    confidence_counts: Dict[str, int] = field(default_factory=dict)
    issues: List[Issue] = field(default_factory=list)
    promotions: List[Suggestion] = field(default_factory=list)
    demotions: List[Suggestion] = field(default_factory=list)
    duplicates: List[DuplicatePair] = field(default_factory=list)
    distant_count: int = 0
    audit_stats: Dict[str, Any] = field(default_factory=dict)
    # 壞滅緣（validity conditions）：path 型 Depends 指向已消失路徑的 atoms
    stale_deps: List[Dict[str, str]] = field(default_factory=list)
    # 他機路徑：path 型 Depends 是別台機器的絕對路徑（本機不可驗，資訊級、不算壞滅緣）
    foreign_deps: List[Dict[str, str]] = field(default_factory=list)


# ─── Parsing ─────────────────────────────────────────────────────────────────

META_PATTERN = re.compile(r"^-\s+([\w-]+):\s*(.+)$")
SECTION_PATTERN = re.compile(r"^##\s+(.+)$")
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TABLE_ROW_PATTERN = re.compile(r"^\|(.+)\|$")
CONFIDENCE_EXTRACT = re.compile(r"\[(固|觀|臨)\]")


def parse_atom_file(path: Path, layer_name: str) -> AtomMetadata:
    """Parse a .md atom file into AtomMetadata.

    Supports two formats:
    1. Atom-style: `- Key: Value` metadata block (project standard)
    2. Claude-native: `---\\nname:...\\n---` YAML frontmatter (auto-memory system)
    """
    atom = AtomMetadata(file_path=path, layer_name=layer_name)
    try:
        # 讀 raw bytes 自行 decode（utf-8-sig 仍處理 BOM）：read_text 會做 universal-newline
        # 翻譯，會在偵測前就把 \r\r\n 吃掉 → Fix B 的雙CR偵測必須看原始位元組。
        text = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return atom

    # Fix B: 偵測並修復 \r\r\n（雙CR）損壞行尾。
    # 不正規化的話 splitlines 會把雙CR拆成假空行 → metadata 迴圈遇假空行 break
    # → 只讀到第一個欄位 → 後續必填欄誤判缺失。先記旗標（emit warning），再正規化。
    atom.had_bad_eol = "\r\r\n" in text
    text = text.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")

    lines = text.splitlines()
    atom.line_count = len(lines)

    # Detect Claude-native YAML frontmatter — skip atom-style validation
    if lines and lines[0].strip() == "---":
        atom.is_claude_native = True
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                break
            m = re.match(r"^([\w-]+):\s*(.*)$", lines[i])
            if m:
                atom.raw_metadata[m.group(1)] = m.group(2).strip().strip('"').strip("'")
        # Use 'name' as title, fall back to file stem
        atom.title = atom.raw_metadata.get("name", path.stem)
        return atom

    # Title (first # heading)
    for line in lines:
        if line.startswith("# ") and not line.startswith("## "):
            atom.title = line[2:].strip()
            break

    # Metadata block (lines starting with "- Key: Value")
    # 空行不結束區塊：conflict-review 核可會在標題下插 `- Decided-by:` 再接原空行，
    # 舊版在此 break 只讀到一欄 → Scope/Confidence/Trigger 全誤報缺失。
    # 區塊終點 = 第一個非空、非 `- Key:` 的行（通常是 `## 知識`）。
    in_meta = False
    for line in lines:
        if line.strip() == "":
            continue
        m = META_PATTERN.match(line) if line.startswith("- ") else None
        if m:
            key, val = m.group(1), m.group(2).strip()
            atom.raw_metadata[key] = val
            in_meta = True
        elif in_meta:
            break  # end of metadata block

    # Extract structured fields
    atom.scope = atom.raw_metadata.get("Scope", "")
    # scope_label — frontmatter 優先，缺則路徑推斷（對齊 tools/migrate-scope-field.py:infer_scope）
    atom.scope_label = atom.scope or _infer_scope_from_path(path)
    raw_conf = atom.raw_metadata.get("Confidence", "")
    cm = CONFIDENCE_EXTRACT.search(raw_conf)
    atom.confidence = f"[{cm.group(1)}]" if cm else raw_conf

    raw_trigger = atom.raw_metadata.get("Trigger", "")
    atom.trigger = [t.strip() for t in re.split(r"[,，]", raw_trigger) if t.strip()]

    # Last-used / Confirmations / ReadHits 從 <atom>.access.json 讀
    # （legacy 過渡：若 .md 仍有 frontmatter 欄則作為 fallback，access 優先）
    try:
        from lib.atom_access import read_access
        acc = read_access(path)
    except OSError as e:
        acc = {}
        if e.errno == errno.ENAMETOOLONG:
            atom.sidecar_name_bytes = len(path.with_suffix(".access.json").name.encode("utf-8"))
    except ImportError:
        acc = {}

    raw_date = acc.get("last_used") or atom.raw_metadata.get("Last-used", "").strip()
    if raw_date and DATE_PATTERN.match(raw_date):
        try:
            atom.last_used = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            pass

    if "confirmations" in acc:
        atom.confirmations = int(acc.get("confirmations") or 0)
    else:
        try:
            atom.confirmations = int(atom.raw_metadata.get("Confirmations", "0"))
        except ValueError:
            atom.confirmations = 0

    atom.privacy = atom.raw_metadata.get("Privacy", "public")
    atom.source = atom.raw_metadata.get("Source", "")

    # Optional fields — graceful fallback to defaults
    atom.atom_type = atom.raw_metadata.get("Type", "semantic").strip().lower()
    if atom.atom_type not in VALID_TYPES:
        atom.atom_type = "semantic"

    raw_created = atom.raw_metadata.get("Created", "").strip()
    if DATE_PATTERN.match(raw_created):
        try:
            atom.created = datetime.strptime(raw_created, "%Y-%m-%d").date()
        except ValueError:
            pass

    atom.ttl = atom.raw_metadata.get("TTL", None)
    if atom.ttl:
        atom.ttl = atom.ttl.strip()

    raw_expires = atom.raw_metadata.get("Expires-at", "").strip()
    if DATE_PATTERN.match(raw_expires):
        try:
            atom.expires_at = datetime.strptime(raw_expires, "%Y-%m-%d").date()
        except ValueError:
            pass

    raw_tags = atom.raw_metadata.get("Tags", "")
    atom.tags = [t.strip() for t in re.split(r"[,，]", raw_tags) if t.strip()]

    raw_related = atom.raw_metadata.get("Related", "")
    atom.related = [r.strip() for r in re.split(r"[,，]", raw_related) if r.strip()]

    raw_supersedes = atom.raw_metadata.get("Supersedes", "")
    atom.supersedes = [s.strip() for s in re.split(r"[,，]", raw_supersedes) if s.strip()]

    raw_quality = atom.raw_metadata.get("Quality", "")
    if raw_quality:
        try:
            atom.quality = float(raw_quality)
        except ValueError:
            pass

    # Sections
    for line in lines:
        sm = SECTION_PATTERN.match(line)
        if sm:
            section_name = sm.group(1).strip()
            atom.sections_found.add(section_name)
            if "演化日誌" in section_name:
                atom.has_evolution_log = True

    # Count evolution log entries
    if atom.has_evolution_log:
        in_log = False
        for line in lines:
            if "演化日誌" in line:
                in_log = True
                continue
            if in_log and TABLE_ROW_PATTERN.match(line):
                cells = [c.strip() for c in line.split("|") if c.strip()]
                if len(cells) >= 2 and DATE_PATTERN.match(cells[0]):
                    atom.evolution_entries += 1

    return atom


def parse_memory_index(path: Path) -> Tuple[List[IndexEntry], int]:
    """Parse MEMORY.md index file. Returns (entries, line_count)."""
    entries: List[IndexEntry] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return entries, 0

    lines = text.splitlines()
    line_count = len(lines)

    # Find the table
    in_table = False
    header_seen = False
    for line in lines:
        stripped = line.strip()
        if not in_table:
            if stripped.startswith("| Atom") or stripped.startswith("|Atom"):
                in_table = True
                header_seen = True
                continue
            # CC 原生 auto-memory 清單格式：`- [標題](檔.md) — 說明`
            # （projects/<slug>/memory/MEMORY.md 用此格式，非 atom 表格）
            m = re.match(r"^- \[[^\]]*\]\(([^)]+\.md)\)", stripped)
            if m:
                rel = m.group(1)
                entries.append(IndexEntry(
                    atom_name=Path(rel).stem, path=rel,
                    trigger="", confidence="",
                ))
                continue
        else:
            if stripped.startswith("|---") or stripped.startswith("| ---"):
                continue  # separator
            if not stripped.startswith("|"):
                break  # end of table
            cells = [c.strip() for c in stripped.split("|")]
            cells = [c for c in cells if c]  # remove empties from leading/trailing |
            if len(cells) >= 3:
                # 3-col format: | Atom | Path | Trigger | [Confidence]
                # 範疇聚合表（| 範疇 | atom 數 | 深入 |）第二欄是數字或 drill 字串、不是 .md
                # → 不是 atom 列，跳過不產 entry（atom 真相由 _atom_index.json 提供）
                if not cells[1].endswith(".md"):
                    continue
                entry = IndexEntry(
                    atom_name=cells[0],
                    path=cells[1],
                    trigger=cells[2],
                    confidence=cells[3] if len(cells) >= 4 else "",
                )
                entries.append(entry)
            elif len(cells) == 2:
                # Compact 2-col format: | Atom | 說明 |
                # Path is inferred from atom name (supports wildcards like "feedback-*")
                name = cells[0]
                entry = IndexEntry(
                    atom_name=name,
                    path=f"{name}.md",
                    trigger="",
                    confidence="",
                )
                entries.append(entry)

    return entries, line_count


# ─── Validation ──────────────────────────────────────────────────────────────


def validate_format(atom: AtomMetadata) -> List[Issue]:
    """Validate atom file format compliance."""
    issues: List[Issue] = []
    rel = _rel_path(atom.file_path)

    # Claude-native YAML frontmatter has its own schema — skip atom-style validation
    if atom.is_claude_native:
        return issues

    if atom.sidecar_name_bytes:
        issues.append(Issue(rel, "warning", "format",
                            t("cli.memory_audit.filename_too_long", name_bytes=atom.sidecar_name_bytes, limit=FILENAME_MAX_BYTES, stem=atom.file_path.stem)))

    # Fix B: 行尾損壞（\r\r\n）— 修而不掩，emit warning 讓使用者知曉並修原始檔
    if atom.had_bad_eol:
        issues.append(Issue(rel, "warning", "format", t("cli.memory_audit.eol_damaged")))

    # Title
    if not atom.title:
        issues.append(Issue(rel, "error", "format", t("cli.memory_audit.missing_title")))

    # Required metadata
    for key in REQUIRED_METADATA:
        if key not in atom.raw_metadata:
            issues.append(Issue(rel, "error", "format", t("cli.memory_audit.missing_field", field=key)))

    # 清單外欄位（拼錯的欄名會被讀取端靜默忽略，這裡浮出）
    for key in atom.raw_metadata:
        if key not in REQUIRED_METADATA and key not in OPTIONAL_METADATA:
            issues.append(Issue(rel, "warning", "format", t("cli.memory_audit.unknown_field", field=key)))

    # Confidence value
    if atom.confidence and atom.confidence not in VALID_CONFIDENCE:
        issues.append(
            Issue(rel, "error", "format", t("cli.memory_audit.bad_confidence", value=atom.confidence))
        )

    # Last-used date
    if "Last-used" in atom.raw_metadata and atom.last_used is None:
        issues.append(
            Issue(rel, "warning", "format", t("cli.memory_audit.bad_last_used", value=atom.raw_metadata['Last-used']))
        )

    # Required sections
    for section in REQUIRED_SECTIONS:
        if section not in atom.sections_found:
            issues.append(Issue(rel, "warning", "format", t("cli.memory_audit.missing_section", section=section)))
    # 知識 / 印象 二選一（指標型 atom 用 ## 印象 取代 ## 知識）
    if not (atom.sections_found & KNOWLEDGE_SECTIONS):
        issues.append(Issue(rel, "warning", "format", t("cli.memory_audit.missing_knowledge_section")))

    # Line count
    if atom.line_count > ATOM_MAX_LINES:
        issues.append(
            Issue(rel, "warning", "size", t("cli.memory_audit.atom_too_long", max=ATOM_MAX_LINES, count=atom.line_count))
        )

    # Trigger count
    trigger_count = len(atom.trigger)
    if trigger_count > 0 and (trigger_count < TRIGGER_MIN or trigger_count > TRIGGER_MAX):
        issues.append(
            Issue(rel, "info", "trigger", t("cli.memory_audit.trigger_count", count=trigger_count, min=TRIGGER_MIN, max=TRIGGER_MAX))
        )

    # Depends / Evidence（皆 optional；缺欄靜默，格式錯誤僅 warning 不 fail）
    if "Depends" in atom.raw_metadata:
        for w in depends_warnings(atom.raw_metadata["Depends"]):
            issues.append(Issue(rel, "warning", "format", w))
    if "Evidence" in atom.raw_metadata:
        ew = evidence_warning(atom.raw_metadata["Evidence"])
        if ew:
            issues.append(Issue(rel, "warning", "format", ew))

    return issues


def _depends_by_level(atom: AtomMetadata) -> Dict[str, List[Dict[str, str]]]:
    """path 型 Depends 分級（atom_spec.classify_depends_path；相對路徑以卡片所在層的根解析）：missing＝壞滅緣、
    foreign＝別台機器的絕對路徑。無 Depends 欄一律靜默（optional，向後相容）；自由文字型條目不可驗、跳過。"""
    out: Dict[str, List[Dict[str, str]]] = {"missing": [], "foreign": []}
    raw = atom.raw_metadata.get("Depends", "")
    if not raw or atom.is_claude_native:
        return out
    base = depends_base_for_file(atom.file_path)
    for e in parse_depends(raw):
        if e["type"] not in ("path", "exists") or not e["value"]:
            continue
        level, resolved = classify_depends_path(e["value"], base=base)
        if level in out:
            out[level].append({"file": _rel_path(atom.file_path), "dep": e["value"], "resolved": str(resolved)})
    return out


def check_stale_deps(atom: AtomMetadata) -> List[Dict[str, str]]:
    """壞滅緣檢查：path 型 Depends 條目指向本機該在卻不在的路徑（warning 級）。他機絕對路徑歸 check_foreign_deps。"""
    return _depends_by_level(atom)["missing"]


def check_foreign_deps(atom: AtomMetadata) -> List[Dict[str, str]]:
    """path 型 Depends 是別台機器的絕對路徑（作者機寫進卡片、跨機共享後本機驗不到）：資訊級，不是壞滅緣。"""
    return _depends_by_level(atom)["foreign"]


def _forget_config() -> Dict[str, Any]:
    """workflow/config.json（selective forget 旋鈕：self_iteration.decay_half_life_days /
    archive_score_threshold / forget.*）。缺檔或壞檔 → 空 dict，各處用預設值。"""
    try:
        return layered_config(CLAUDE_DIR / "workflow" / "config.json")
    except (OSError, ValueError):
        return {}


def _archive_candidate(atom: AtomMetadata, today: date, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """同 hooks/wg_atoms._self_iterate_atoms 的封存判定：archive_score < archive_score_threshold。
    回 wg_atoms.apply_selective_forget 吃的候選 dict（atom/path/score/last_used/confirmations）。"""
    from lib.atom_access import read_access, usefulness_stats
    if atom.sidecar_name_bytes:
        return None
    try:
        from wg_atoms import archive_score
    except ImportError:
        _hooks = Path(__file__).resolve().parent.parent / "hooks"  # 測試會把 CLAUDE_DIR 指到 tmp，hooks 以本檔位置定位
        if str(_hooks) not in sys.path:
            sys.path.insert(0, str(_hooks))
        from wg_atoms import archive_score
    si = config.get("self_iteration", {}) or {}
    half_life = float(si.get("decay_half_life_days", 30))
    threshold = float(si.get("archive_score_threshold", 0.3))
    acc = read_access(atom.file_path)
    has_use = usefulness_stats(acc).get("n", 0) > 0
    sc = archive_score(acc, datetime.combine(today, datetime.min.time()), half_life,
                       has_use_evidence=has_use)
    if sc is None or sc["score"] >= threshold:
        return None
    return {"atom": atom.file_path.stem, "path": str(atom.file_path),
            "score": round(sc["score"], 3), "days_since": sc["days_since"],
            "last_used": acc.get("last_used"), "confirmations": sc["confirmations"],
            "threshold": threshold}


def check_staleness(atom: AtomMetadata, today: date,
                    config: Optional[Dict[str, Any]] = None) -> Optional[Suggestion]:
    """降級候選 = selective forget 的封存候選（與 --enforce 同一判定）。"""
    if not atom.confidence:
        return None
    c = _archive_candidate(atom, today, config if config is not None else _forget_config())
    if c is None:
        return None
    reason = t("cli.memory_audit.archive_reason", score=c['score'], threshold=c['threshold'],
               days=c['days_since'], confirmations=c['confirmations'])
    rel = _rel_path(atom.file_path)
    if atom.confidence == "[固]":
        return Suggestion(rel, atom.confidence, t("cli.memory_audit.suggest_review"), reason)
    return Suggestion(rel, atom.confidence, t("cli.memory_audit.suggest_distant"), reason)


def _num(x: float) -> str:
    """報告裡的數字：最多兩位小數、去掉多餘的 0（衰減過的 α/β 不是整數）。"""
    return f"{round(float(x), 2):g}"


def suggest_promotions(atom: AtomMetadata, usefulness: Optional[Dict[str, Any]] = None) -> Optional[Suggestion]:
    """建議晉升＝atom_promote 會放行（lib.atom_access.promote_check：效用 Wilson 下界 ≥ promote_lb 且 n ≥ min_n，
    [觀]→[固] 的 n 看 fix_min_n；Confirmations、ReadHits 不參與）。usefulness＝門檻設定段，沒給就照資料根讀
    （promote_usefulness_config：含本機覆寫，和 atom_promote、SessionEnd 同一套分層）。"""
    if usefulness is None:
        usefulness = promote_usefulness_config(CLAUDE_DIR / "workflow" / "config.json")
    if atom.sidecar_name_bytes:
        return None
    chk = promote_check(read_access(atom.file_path), atom.confidence, usefulness)
    if chk is None or not chk["eligible"]:
        return None
    reason = t("cli.memory_audit.promote_usefulness",
               lb=f"{chk['lower_bound']:.3f}", promote_lb=_num(chk["promote_lb"]),
               n=_num(chk["n"]), min_n=_num(chk["min_n"]),
               useful=_num(chk["successes"]), failed=_num(chk["failures"]))
    return Suggestion(_rel_path(atom.file_path), atom.confidence, chk["next"], reason)


def _index_json_entries(mem_dir: Path) -> Optional[List[IndexEntry]]:
    """從 mem_dir/_atom_index.json 建 IndexEntry 清單；檔不存在 → None（呼叫端退回 MEMORY.md）。
    檔存在但損壞時 load 回空清單 → 所有 atom 會被報「未在索引中列出」，讓損壞浮出而非靜默。"""
    if not (mem_dir / "_atom_index.json").exists():
        return None
    data = load_atom_index_json(mem_dir)
    entries: List[IndexEntry] = []
    for a in data.get("atoms") or []:
        if not isinstance(a, dict) or not a.get("name") or not a.get("path"):
            continue
        entries.append(IndexEntry(
            atom_name=str(a["name"]),
            path=str(a["path"]),
            trigger=", ".join(a.get("triggers") or []),
            confidence="",
        ))
    return entries


_FLAT_SHARED_RE = re.compile(r"^memory/shared/[^/]+\.md$")


def _has_flat_shared_entries(index_entries: List[IndexEntry]) -> bool:
    """專案 index 是否仍含平鋪 shared atom（memory/shared/<slug>.md，無範疇段）＝尚未遷移。"""
    return any(_FLAT_SHARED_RE.match(e.path.replace("\\", "/")) for e in index_entries)


def validate_index(index_path: Path, memory_dir: Path, index_entries: List[IndexEntry]) -> List[Issue]:
    """Cross-reference index entries with actual files."""
    issues: List[Issue] = []
    rel_index = _rel_path(index_path)

    # 實際 atom 檔（遞迴；與其餘掃描同源）：atom 實體可居子目錄（memory/<範疇>/、
    # memory/Failures/<主題>/、專案 shared/<domain>/）或樹外（舊址 _AIDocs/Failures/、
    # 相容期的舊本地根 _AIDocs/_atoms/）。global=多根、非 global=rglob 單根。以檔名比對；未登記索引的
    # atom 一律 warning「未在索引中列出」。
    actual_files: Set[str] = set()
    tree_stems: Set[str] = set()
    for p in iter_atom_files(memory_dir):
        # Claude-native YAML 檔（`---` 開頭）不是 atom：不進 atom 索引、注入端不讀，不報「未在索引中列出」
        try:
            if p.read_bytes()[:8].lstrip(b"\xef\xbb\xbf").startswith(b"---"):
                continue
        except OSError:
            pass
        actual_files.add(p.name)
        tree_stems.add(p.stem)

    try:
        is_global_mem = memory_dir.resolve() == GLOBAL_MEMORY_DIR.resolve()
    except OSError:
        is_global_mem = False
    layout_gate = bool(gate_enabled())

    # personal/ 在 SKIP_DIRS（掃描報表不計入），但 personal atom 可正式登記於
    # _atom_index.json 且由 wg_atoms 注入——index→file 存在性檢查必須看得到它們，
    # 否則每次健檢固定誤報「索引指向不存在的檔案」。僅補存在性口徑，不進掃描報表。
    personal_root = memory_dir / "personal"
    if personal_root.is_dir():
        tree_stems |= {p.stem for p in personal_root.rglob("*.md") if p.is_file()}

    # Check index → file
    indexed_files: Set[str] = set()
    for entry in index_entries:
        entry_path = Path(entry.path)
        file_name = entry_path.name

        # Wildcard entries (e.g. "feedback-*.md") — expand against actual files
        if "*" in file_name:
            prefix = file_name.split("*")[0].rstrip("-_.")
            matched_any = False
            for fname in actual_files:
                stem = fname[:-3] if fname.endswith(".md") else fname  # strip .md
                if stem == prefix or stem.startswith(f"{prefix}_") or stem.startswith(f"{prefix}-"):
                    indexed_files.add(fname)
                    matched_any = True
            if not matched_any:
                issues.append(
                    Issue(rel_index, "warning", "index", t("cli.memory_audit.wildcard_no_match", name=entry.atom_name))
                )
            continue

        indexed_files.add(file_name)

        # entry.path 相對 memory_dir.parent（memory/x.md、memory/版控/Git/x.md、
        # memory/_local/…、相容期的 _AIDocs/_atoms/…）。依序認：完整相對路徑 → memory_dir 根下同名 → 遞迴 stem 集
        # → 失敗家族（memory/Failures/<主題>/ 或舊址 _AIDocs/Failures/）；全落空才算不存在
        entry_stem = file_name[:-3] if file_name.endswith(".md") else file_name
        exists = (
            (memory_dir.parent / entry.path).exists()
            or (memory_dir / file_name).exists()
            or entry_stem in tree_stems
            or _failures_file_exists(file_name)
        )
        if not exists:
            issues.append(
                Issue(rel_index, "error", "index", t("cli.memory_audit.index_missing_file", path=entry.path))
            )

        # 範疇資料夾硬規則（gate 開啟時才報）：全域 memory/ 根下散檔須歸入 memory/<範疇>/
        if layout_gate and is_global_mem and is_flat_core_path(entry.path):
            issues.append(
                Issue(rel_index, "error", "layout", t("cli.memory_audit.flat_file", path=entry.path))
            )

    # Check file → index
    for fname in actual_files:
        if fname not in indexed_files:
            issues.append(
                Issue(rel_index, "warning", "index", t("cli.memory_audit.not_in_index", name=fname))
            )

    return issues


def detect_duplicates(all_atoms: List[AtomMetadata]) -> List[DuplicatePair]:
    """Detect potential duplicate atoms across layers."""
    pairs: List[DuplicatePair] = []

    for i in range(len(all_atoms)):
        for j in range(i + 1, len(all_atoms)):
            a, b = all_atoms[i], all_atoms[j]
            # Same layer skip
            if a.file_path.parent == b.file_path.parent:
                continue
            # 兩個不同專案層之間不算重複：注入候選池只含「全域 + 當前專案」，
            # 他專案 atom 永遠不會與本專案同時出現在模型眼前
            if a.layer_name != b.layer_name and "global" not in (a.layer_name, b.layer_name):
                continue
            # 一張寫了取代另一張：被取代者照設計留檔不注入，不是重複
            if a.file_path.stem in b.supersedes or b.file_path.stem in a.supersedes:
                continue

            # Title match — 同 (scope_label, normalized title) 才算重複；
            # 跨 scope 同名 atom（如 global/decisions vs shared/decisions）不該誤判
            key_a = (a.scope_label, _normalize(a.title)) if a.title else None
            key_b = (b.scope_label, _normalize(b.title)) if b.title else None
            title_match = bool(key_a and key_b and key_a == key_b)

            # Trigger overlap
            set_a = {t.lower() for t in a.trigger}
            set_b = {t.lower() for t in b.trigger}
            shared = set_a & set_b

            if title_match or len(shared) >= 3:
                pairs.append(
                    DuplicatePair(
                        _rel_path(a.file_path),
                        _rel_path(b.file_path),
                        sorted(shared),
                        title_match,
                    )
                )

    return pairs


# ─── Distant Memory Operations ───────────────────────────────────────────────


def search_distant(memory_dir: Path, keyword: str) -> List[Tuple[Path, str]]:
    """Search every _distant/ under the layer for atoms matching keyword."""
    results: List[Tuple[Path, str]] = []
    kw_lower = keyword.lower()
    if True:
        for md_file in _distant_md_files(memory_dir):
            try:
                text = md_file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            if kw_lower in text.lower() or kw_lower in md_file.stem.lower():
                # Extract title
                title = ""
                for line in text.splitlines():
                    if line.startswith("# ") and not line.startswith("## "):
                        title = line[2:].strip()
                        break
                results.append((md_file, title or md_file.stem))

    return results


def _restore_index_home(dest: Path, fallback_mem: Path) -> Tuple[Path, Path]:
    """還原卡登進哪份索引 (index_dir, index_root)：在資料根下一律全域 memory/_atom_index.json
    （範疇子夾與本地根（memory/_local、相容期 _AIDocs/_atoms）的 _distant 上一層不是索引根，拿它會在子夾生一份假索引）；
    專案層上溯最近的 _atom_index.json；都找不到才退回 _distant 的上一層。"""
    if _is_under(dest, CLAUDE_DIR):
        return GLOBAL_MEMORY_DIR, CLAUDE_DIR
    found = find_index_dir(dest.parent)
    if found is not None:
        return found, found.parent
    return fallback_mem, fallback_mem.parent


# 本工具自己寫進卡尾 `## 演化日誌` 的列：退役（delete_atom）那列，與舊版 --enforce 自動淘汰那列。
# 寫入端與還原端（_strip_tool_log）共用這兩個來源字串：一邊改字，另一邊才不會認不得。
RETIRE_LOG_SOURCE = "memory-audit --delete"
ENFORCE_LOG_SOURCE = "memory-audit --enforce"
_TOOL_LOG_ROW_RE = re.compile(
    r"^\|\s*\d{4}-\d{2}-\d{2}\s*\|.*\|\s*(?:"
    + "|".join(re.escape(s) for s in (RETIRE_LOG_SOURCE, ENFORCE_LOG_SOURCE))
    + r")\s*\|$")
_TABLE_SEP_RE = re.compile(r"^\|(?:\s*:?-+:?\s*\|)+$")


def _strip_tool_log(text: str) -> str:
    """拉回活躍區前，拿掉本工具留在 `## 演化日誌` 的列（_TOOL_LOG_ROW_RE）。這段因此沒有內容了
    （只剩標題、表頭、分隔線；先跑過 atom-date-lint --fix 的卡也是這樣）就整段拿掉，連同段前的空行。
    人寫的歷史列原樣留著，交給還原前的敘事日期閘判。沒有這段、或沒東西可拿就原樣回傳。"""
    lines = text.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.strip() == "## 演化日誌"), None)
    if start is None:
        return text
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    body = [ln for ln in lines[start + 1:end] if not _TOOL_LOG_ROW_RE.match(ln.strip())]
    removed = (end - start - 1) - len(body)
    filled = [ln.strip() for ln in body if ln.strip()]
    if len(filled) >= 2 and _TABLE_SEP_RE.match(filled[1]):
        filled = filled[2:]   # 表頭＋分隔線不算內容
    has_content = any(not _TABLE_SEP_RE.match(ln) for ln in filled)
    if has_content and not removed:
        return text
    if has_content:
        kept = lines[:start + 1] + body + lines[end:]
    else:
        head = lines[:start]
        while head and not head[-1].strip():
            head.pop()
        kept = head + [""] + lines[end:]
    new = "\n".join(kept)
    return new if new.endswith("\n") else new + "\n"


def _sync_catalog(index_dir: Path) -> Optional[str]:
    """重產這個記憶根的目錄（tools/sync-memory-index.py --write --memory-dir <根>）：全域＝MEMORY.md、
    _local_catalog.md、各層 _INDEX.md 與文件計數；專案層＝MEMORY.md 的 atom-catalog 區塊。
    同 MCP 退役之後的那一步（funnel.js syncMemoryIndex）。成功回 None，失敗回原因，由呼叫端照實回報。"""
    cmd = [sys.executable, str(_CODE_ROOT / "tools" / "sync-memory-index.py"),
           "--write", "--memory-dir", str(index_dir)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              cwd=str(_CODE_ROOT), timeout=120, creationflags=no_window_flags(),
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if proc.returncode == 0:
        return None
    return (proc.stderr or proc.stdout).strip()[-300:] or f"rc={proc.returncode}"


def _trigger_vector_reindex() -> bool:
    """請向量服務做增量重索引（best effort：服務不在線屬預期，不算失敗）。回有沒有送到。"""
    import urllib.request
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{vector_service_port()}/index/incremental", data=b"{}",
            headers={"Content-Type": "application/json"}, method="POST",
        )
        urllib.request.urlopen(req, timeout=2)
        return True
    except Exception:  # noqa: BLE001 — 服務不在線屬預期
        return False


def restore_from_distant(atom_path: Path) -> Tuple[bool, str]:
    """退役的反操作：卡從 _distant/ 搬回 _distant 的上一層（退役前的資料夾），照退役前的樣子還原。
    - 先拿掉本工具寫進演化日誌的那列（_strip_tool_log），剩下的整卡再過敘事日期閘；擋下時什麼都不動。
    - Confidence 不動；使用紀錄 .access.json 跟著卡搬回（注入排序讀它），只把 last_used 設成今天，
      免得下一輪遺忘又馬上收走。
    - 索引條目照卡片檔頭重登：觸發詞、Scope、Related、Aka、Entry、Depends（走 write_index，與 atom_write 同一個入口）。
    - 重產目錄與計數（_sync_catalog），再請向量服務增量重索引（退役時刪了它的向量片段）。
    搬回之後的步驟失敗不回滾卡片，但一律寫進回傳訊息（可觀測性鐵律）。"""
    atom_path = Path(atom_path).resolve()   # 命令列常給相對路徑：要算得出卡在索引根底下的相對位置
    if not atom_path.exists():
        return False, t("cli.memory_audit.file_missing", path=atom_path)

    parts = atom_path.parts
    distant_idx = next((i for i, p in enumerate(parts) if p == DISTANT_DIR), None)
    if distant_idx is None:
        return False, t("cli.memory_audit.not_in_distant", path=atom_path)
    memory_dir = Path(*parts[:distant_idx])
    dest = memory_dir / atom_path.name
    if dest.exists():
        return False, t("cli.memory_audit.active_exists", path=dest)

    try:
        original = atom_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        return False, t("cli.memory_audit.read_failed", error=e)
    text = _strip_tool_log(original)

    # _distant 不受 lint 掃，恢復＝整張舊卡重新進索引：先過寫入閘的同一份判式（看整卡，與 lint 掃法相同）
    date_err = narrative_date_error(text.split("\n"))
    if date_err:
        return False, t("cli.memory_audit.date_lint_first", error=date_err, path=atom_path)

    try:
        if text != original:
            # 在 _distant 裡改好再搬：搬之前任一步失敗，卡都還在 _distant，重跑即可
            r = write_raw(atom_path, text, source=_AUDIT_SOURCE, op="audit_restore")
            if not r.ok:
                raise OSError(r.error)
        move_atom_pair(atom_path, dest)   # .md 與 .access.json 一起搬（lib.atom_access 單一來源）
    except OSError as e:
        return False, t("cli.memory_audit.write_failed", error=e)
    try:
        if not any(atom_path.parent.iterdir()):
            atom_path.parent.rmdir()   # 搬空的 _distant/<yyyy_mm>/
    except OSError:
        pass

    notes: List[str] = []
    try:
        write_access_field(dest, field="last_used", value=date.today().isoformat(), source=_AUDIT_SOURCE)
    except (OSError, ValueError) as e:
        notes.append(t("cli.memory_audit.restore_last_used_failed", error=e))

    idx_dir, idx_root = _restore_index_home(dest, memory_dir)
    fm = parse_frontmatter(text)
    triggers = [s.strip() for s in re.split(r"[,，]", fm.get("Trigger", "")) if s.strip()]
    depends = [s.strip() for s in re.split(r"[,，]", fm.get("Depends", "")) if s.strip()]
    try:
        r = write_index(idx_dir, dest.stem, dest.relative_to(idx_root.resolve()).as_posix(), triggers, _AUDIT_SOURCE,
                        scope=fm.get("Scope") or None, depends=depends or None, content=text)
        if not r.ok:
            notes.append(t("cli.memory_audit.index_update_failed", error=r.error))
    except (OSError, ValueError) as e:
        notes.append(t("cli.memory_audit.index_update_failed", error=e))

    err = _sync_catalog(idx_dir)
    if err:
        notes.append(t("cli.memory_audit.restore_catalog_failed", error=err, memory_dir=idx_dir))
    _trigger_vector_reindex()
    return True, t("cli.memory_audit.restored", path=dest, note="".join(notes))


def _append_evolution_entry(atom_path: Path, change: str, source: str = ENFORCE_LOG_SOURCE) -> None:
    """Append an entry to the atom's evolution log."""
    try:
        text = atom_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return
    today_str = date.today().isoformat()
    entry_line = f"| {today_str} | {change} | {source} |"

    if "## 演化日誌" in text:
        # Find the last table row and append after it
        lines = text.splitlines()
        insert_idx = None
        in_log = False
        for i, line in enumerate(lines):
            if "演化日誌" in line:
                in_log = True
                continue
            if in_log:
                if TABLE_ROW_PATTERN.match(line.strip()):
                    insert_idx = i
                elif line.strip().startswith("##"):
                    break
        if insert_idx is not None:
            lines.insert(insert_idx + 1, entry_line)
        else:
            # Table header exists but no data rows; append after separator
            for i, line in enumerate(lines):
                if "演化日誌" in line:
                    # Find separator
                    for j in range(i + 1, min(i + 5, len(lines))):
                        if lines[j].strip().startswith("|---"):
                            lines.insert(j + 1, entry_line)
                            break
                    break
        # 走 funnel
        write_raw(atom_path, "\n".join(lines), source=_AUDIT_SOURCE, op="audit_evolution_insert")
    else:
        # No evolution log section; append one
        text += f"\n\n## 演化日誌\n\n| 日期 | 變更 | 來源 |\n|------|------|------|\n{entry_line}\n"
        # 走 funnel
        write_raw(atom_path, text, source=_AUDIT_SOURCE, op="audit_evolution_create")


def compact_evolution_logs(
    atom_path: Path, max_entries: int = 10, dry_run: bool = False
) -> Optional[str]:
    """Compact evolution log: merge oldest entries into a summary if > max_entries."""
    try:
        text = atom_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None

    if "## 演化日誌" not in text:
        return None

    lines = text.splitlines()
    # Find data rows in evolution log table
    in_log = False
    log_end = len(lines)
    entries: List[Tuple[int, str]] = []  # (line_index, date_str)

    for i, line in enumerate(lines):
        if "演化日誌" in line:
            in_log = True
            continue
        if in_log:
            if line.strip().startswith("##"):
                log_end = i
                break
            stripped = line.strip()
            if TABLE_ROW_PATTERN.match(stripped):
                cells = [c.strip() for c in stripped.split("|") if c.strip()]
                if len(cells) >= 2 and DATE_PATTERN.match(cells[0]):
                    entries.append((i, cells[0]))
                elif len(cells) >= 2 and cells[0].startswith("[合併]"):
                    entries.append((i, cells[0]))  # already-merged line

    if len(entries) <= max_entries:
        return None

    # Merge oldest entries, keep newest (max_entries - 1)
    merge_count = len(entries) - (max_entries - 1)
    to_merge = entries[:merge_count]

    # Extract date range from merge targets
    dates = [d for _, d in to_merge if DATE_PATTERN.match(d)]
    earliest = dates[0] if dates else to_merge[0][1]
    latest = dates[-1] if dates else to_merge[-1][1]
    summary_line = f"| [合併] | {merge_count} 筆歷史記錄 ({earliest}~{latest}) | auto-compact |"

    rel = _rel_path(atom_path)
    if dry_run:
        return f"[DRY-RUN] Would compact {rel}: merge {merge_count} entries ({earliest}~{latest})"

    merged_indices = {idx for idx, _ in to_merge}
    new_lines = []
    summary_inserted = False
    for i, line in enumerate(lines):
        if i in merged_indices:
            if not summary_inserted:
                new_lines.append(summary_line)
                summary_inserted = True
        else:
            new_lines.append(line)

    # 走 funnel
    write_raw(atom_path, "\n".join(new_lines), source=_AUDIT_SOURCE, op="audit_compact")
    return f"COMPACTED: {rel} — merged {merge_count} entries ({earliest}~{latest})"


def _atom_confidence(atom_path: Path) -> Optional[str]:
    """讀 atom 檔頭 `- Confidence: [x]`；無此行回空字串、檔讀不到回 None
    （None ≠ ""：讀不到不能當「非 [固]」放行退役）。"""
    try:
        text = atom_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    m = re.search(r"^- Confidence:\s*(\[(?:固|觀|臨)\])", text, re.MULTILINE)
    return m.group(1) if m else ""


def _scan_references(atom_name: str, layers: List[Tuple[str, Path]],
                     exclude: Path) -> Tuple[List[str], List[str]]:
    """掃所有層（iter_atom_files 含 personal/<user>/）其他 atom 的 Related / Supersedes 引用。
    回 (["<layer>/<stem> (Related)", ...], ["<layer>/<stem>: <err>", ...])；第二項是讀不到的檔
    ——讀不到的檔可能正引用著目標，caller 必須拒而不是當「無引用」。"""
    refs: List[str] = []
    unreadable: List[str] = []
    for layer_name, mdir in layers:
        for md_file in iter_atom_files(mdir):
            if md_file == exclude:
                continue
            try:
                text = md_file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as e:
                unreadable.append(f"{layer_name}/{md_file.stem}: {e}")
                continue
            for field_name in ("Related", "Supersedes"):
                m = re.search(rf"^- {field_name}:\s*(.+)$", text, re.MULTILINE)
                if not m:
                    continue
                names = [r.strip() for r in m.group(1).split(",")]
                if atom_name in names:
                    refs.append(f"{layer_name}/{md_file.stem} ({field_name})")
    return refs, unreadable


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _project_slug_for(mem_dir: Path) -> Optional[str]:
    """專案記憶目錄 → 向量層標籤用的專案 slug（與 indexer 同源：wg_core.discover_all_project_memory_dirs）。"""
    try:
        _hooks = Path(__file__).resolve().parent.parent / "hooks"
        if str(_hooks) not in sys.path:
            sys.path.insert(0, str(_hooks))
        from wg_core import discover_all_project_memory_dirs  # noqa: E402
        for slug, d in discover_all_project_memory_dirs():
            if _is_under(d, mem_dir) and _is_under(mem_dir, d):
                return slug
    except Exception:  # noqa: BLE001 — 判定器不可用 → 無法推導，由 caller 拒
        return None
    return None


def _vector_layer_label(atom_path: Path, layer: str, mem_dir: Path) -> Optional[str]:
    """由定位路徑推導該 atom 在向量庫的 layer 標籤（對拍 tools/memory-vector-service/indexer.py
    discover_layers 與 hooks/wg_core.discover_v4_sublayers 的命名）：
      global 層：memory/_local/（相容期另含舊址 _AIDocs/_atoms/）→ extra:local-atoms；memory/Failures/ 或舊址 _AIDocs/Failures/ →
      extra:failures；memory/personal/<user>/ → personal:global:<user>；其餘 memory/ → global
      專案層：roles/<r>/ → role:<slug>:<r>；personal/<u>/ → personal:<slug>:<u>；其餘（shared/、
      failures/、flat-legacy）→ shared:<slug>
    推導不出（專案未登記／路徑不在層下）回 None。"""
    if layer == "global":
        if _is_under(atom_path, LOCAL_ATOMS_DIR) or _is_under(atom_path, LEGACY_LOCAL_ATOMS_DIR):
            return "extra:local-atoms"
        if _is_under(atom_path, FAILURES_DIR) or _is_under(atom_path, LEGACY_FAILURES_DIR):
            return "extra:failures"
        personal_root = GLOBAL_MEMORY_DIR / "personal"
        if _is_under(atom_path, personal_root):
            rel = atom_path.resolve().relative_to(personal_root.resolve()).parts
            return f"personal:global:{rel[0]}" if len(rel) > 1 else None
        return "global" if _is_under(atom_path, GLOBAL_MEMORY_DIR) else None
    if not _is_under(atom_path, mem_dir):
        return None
    slug = _project_slug_for(mem_dir)
    if slug is None:
        return None
    rel = atom_path.resolve().relative_to(mem_dir.resolve()).parts
    if len(rel) > 2 and rel[0] == "roles":
        return f"role:{slug}:{rel[1]}"
    if len(rel) > 2 and rel[0] == "personal":
        return f"personal:{slug}:{rel[1]}"
    return f"shared:{slug}"


# lancedb open_table 對「表不存在」的兩種訊息開頭（新版 ValueError／舊版 FileNotFoundError）；
# 只有這兩種算冪等成功，其他 FileNotFoundError（庫目錄壞、權限）都是真失敗
_LANCE_TABLE_MISSING_MSG = ("Table 'atom_chunks' was not found", "Table atom_chunks does not exist")


def _vector_delete_chunks(atom_name: str, layer_label: Optional[str]) -> Tuple[bool, str]:
    """LanceDB 直刪該 atom 在**一個** layer 的 chunks（layer_label 由 _vector_layer_label 推導）。
    冪等成功只限：無庫目錄、表不存在（訊息精確比對 _LANCE_TABLE_MISSING_MSG）、無列。
    庫目錄存在但 lancedb import 失敗 → False：庫裡可能真有 chunks，跳過會留下指向已退役 atom 的
    向量殘留。connect／open_table 其他例外、label 推不出、delete 拋例外 → False
    （caller 阻斷後續不可逆步驟）。"""
    vectordb_dir = CLAUDE_DIR / "memory" / "_vectordb"
    if not vectordb_dir.exists():
        return True, "LanceDB: no vectordb (skipped)"
    try:
        import lancedb
    except ImportError as e:
        return False, f"LanceDB: vectordb exists but lancedb import failed ({e}); chunks cannot be deleted"
    if layer_label is None:
        return False, "LanceDB: cannot derive layer label from atom path (project not registered?)"
    try:
        db = lancedb.connect(str(vectordb_dir))
    except Exception as e:  # noqa: BLE001 — 連不上 ≠ 無 chunks
        return False, f"LanceDB connect failed: {e}"
    try:
        table = db.open_table("atom_chunks")
    except Exception as e:  # noqa: BLE001 — 只有 lancedb 自己的「表不存在」訊息是冪等成功
        if str(e).strip().startswith(_LANCE_TABLE_MISSING_MSG):
            return True, f"LanceDB: table not found ({e}) (skipped)"
        return False, f"LanceDB open_table failed: {e}"
    safe_name = atom_name.replace("'", "''")
    safe_layer = layer_label.replace("'", "''")
    try:
        table.delete(f"atom_name = '{safe_name}' AND layer = '{safe_layer}'")
    except Exception as e:  # noqa: BLE001 — 刪除失敗必須阻斷後續不可逆步驟
        return False, f"LanceDB delete failed: {e}"
    return True, f"LanceDB chunks deleted (layer={layer_label})"


def _clean_related_refs(atom_name: str, layers: List[Tuple[str, Path]], exclude: Path) -> Tuple[bool, str]:
    """移除其他 atom `- Related:` 中對 atom_name 的引用（冪等：無引用＝完成）。
    護欄已先拒絕被引用的退役，本步為競態／外部改檔的兜底。"""
    cleaned = 0
    for _layer_name, mdir in layers:
        for md_file in iter_atom_files(mdir):
            if md_file == exclude:
                continue
            try:
                text = md_file.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            new_lines = []
            changed = False
            for line in text.splitlines():
                m = re.match(r"^- Related:\s*(.+)$", line)
                if m:
                    names = [r.strip() for r in m.group(1).split(",")]
                    kept = [r for r in names if r and r != atom_name]
                    if len(kept) != len(names):
                        changed = True
                        if kept:
                            new_lines.append(f"- Related: {', '.join(kept)}")
                        continue
                new_lines.append(line)
            if not changed:
                continue
            r = write_raw(md_file, "\n".join(new_lines), source=_AUDIT_SOURCE, op="audit_related_clean")
            if not r.ok:
                return False, f"Related cleanup failed for {md_file.stem}: {r.error}"
            cleaned += 1
    return True, f"Related references cleaned: {cleaned} atom(s)"


def _same_file(a: Path, b: Path) -> bool:
    """同一實體檔？resolve 後 normcase 比對（Windows 大小寫不敏感），不存在的路徑也能比。"""
    try:
        return os.path.normcase(str(a.resolve(strict=False))) == os.path.normcase(str(b.resolve(strict=False)))
    except OSError:
        return False


_MD_PATH_REF_RE = re.compile(r"[`(]([^`()\s|]+\.md)[`)]")


def _memory_row_removable(line: str, atom_name: str, atom_path: Path, mem_dir: Path,
                          name_unique: bool) -> Optional[bool]:
    """MEMORY.md 一列對這顆 atom 的判定：True=這顆的列、可刪；None=不是它的列、留著；
    False=同名但判不出是誰的（沒 path 又有同名他顆）→ 不猜，caller 拒。
    列裡的 path 參照（`memory/x/a.md`、(../memory/x/a.md)、裸 a.md）相對 MEMORY.md 所在層或
    index root 解析：指到這顆 → True；指到另一個存在的檔 → 是別顆的列 → None；指到不存在的檔
    （陳舊列）或根本沒 path → 只有這顆同名時 True，否則 False。"""
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    if not cells or cells[0] != atom_name:
        return None
    refs = _MD_PATH_REF_RE.findall(line) + [c for c in cells[1:] if c.endswith(".md") and " " not in c]
    points_elsewhere = False
    for ref in refs:
        rel = ref.replace("\\", "/")
        # 保留相對路徑語意（../ 一律相對 MEMORY.md 所在層或 index root 解析），不剝父目錄片段猜歸屬
        for base in (mem_dir, mem_dir.parent):
            if _same_file(base / rel, atom_path):
                return True
            if (base / rel).is_file():
                points_elsewhere = True
    if points_elsewhere:
        return None
    return True if name_unique else False


def _remove_index_entries(mem_dir: Path, atom_name: str, atom_path: Path,
                          *, name_unique: bool) -> Tuple[bool, str]:
    """MEMORY.md 列 + _atom_index.json 條目移除，只動指向 atom_path 這顆的（冪等：無列／無條目＝完成）。

    同名 atom 可跨層共存（shared/dup.md 與 personal/u/dup.md），索引條目與 MEMORY.md 列
    都要拿 path 比對才知道是誰的：path 相符才刪；同名但 path 不符 → 不動；索引條目沒有 path
    欄位、或 MEMORY.md 列沒 path 又有同名他顆（name_unique=False）→ 無法判定，回 False
    由 caller 拒搬檔；MEMORY.md 列的 path 指到別顆 → 那是別顆的列，留著。任一寫入失敗 → False。
    索引 path 相對 index root（mem_dir 上一層）。"""
    notes: List[str] = []
    index_path = mem_dir / "MEMORY.md"
    if index_path.exists():
        try:
            idx_text = index_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            return False, f"MEMORY.md read failed: {e}"
        lines = idx_text.splitlines()
        verdicts = [_memory_row_removable(ln, atom_name, atom_path, mem_dir, name_unique) for ln in lines]
        if any(v is False for v in verdicts):
            return False, (f"MEMORY.md: row '| {atom_name} |' has no path and another same-name atom "
                           f"exists; cannot tell whether it is {atom_path}; refusing")
        kept = [ln for ln, v in zip(lines, verdicts) if v is not True]
        if len(kept) != len(lines):
            r = write_index_full(index_path, "\n".join(kept), source=_AUDIT_SOURCE)
            if not r.ok:
                return False, f"MEMORY.md update failed: {r.error}"
            notes.append("MEMORY.md row removed")
        else:
            notes.append("MEMORY.md: no row (unchanged)")
    idx_file = mem_dir / "_atom_index.json"
    if idx_file.exists():
        try:
            json.loads(idx_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            # 讀不到／壞 JSON 不是「沒有條目」：分不清就不搬檔
            return False, f"_atom_index.json unreadable ({e}); refusing"
    try:
        same_name = [a for a in load_atom_index_json(mem_dir).get("atoms", [])
                     if a.get("name") == atom_name]
        if any(not isinstance(a.get("path"), str) or not a.get("path") for a in same_name):
            return False, f"_atom_index.json: entry '{atom_name}' has no path to compare; refusing"
        mine = [a["path"] for a in same_name if _same_file(mem_dir.parent / a["path"], atom_path)]
        others = len(same_name) - len(mine)
        removed = any([index_delete_atom(mem_dir, atom_name, path=p) for p in mine])
        if removed:
            notes.append("_atom_index.json entry removed")
        else:
            notes.append("_atom_index.json: no entry (unchanged)")
        if others:
            notes.append(f"_atom_index.json: {others} same-name entry(ies) at other path kept")
    except Exception as e:  # noqa: BLE001 — 索引寫入任何例外都算失敗（不可逆步驟前必停）
        return False, f"_atom_index.json update failed: {e}"
    return True, "; ".join(notes)


def delete_atom(
    atom_name: str, layer: str = "global", purge: bool = False, dry_run: bool = False,
    *, project_dir: Optional[Path] = None, reason: str = "", atom_path: Optional[Path] = None,
    confirm_core: bool = False,
) -> Tuple[bool, str, Dict[str, Any]]:
    """退役 atom（移入 _distant/；purge=True 永久刪）。回 (ok, msg, info)。

    info：{atom, layer, old_path, new_path, index_ok, steps_done, steps_failed, references}。
    layer="project" 須給 project_dir（該專案 .claude/memory/），一路傳到 discover_layers。
    atom_path：caller（atom_io_cli retire）已用 locate_atom 定位時直接傳入，不再遍歷整層取
    第一個同名檔——shared 與 personal/<u> 同名時遍歷會退役錯顆。給了就驗：存在、stem==atom_name、
    落在該層根之下（global 層根 = atom_search_roots()；project 層根 = project_dir），不符即拒。

    順序固定（不可逆步驟放最後；①–④ 冪等，目標不存在視為已完成；任一步失敗即停、不搬檔）：
      ① 全部護欄：找不到拒；Confidence 讀不到拒；[固] 拒（改用 Supersedes 取代）；根層核心卡
         （layer=global、核心保護名、不在 personal/<user>/）沒帶 confirm_core 拒——個人層、專案層、公司層的卡不看名字；
         清單沒載入一律拒；confirm_core 只由 atom_retire 明帶，自動流程不帶；被其他 atom Related/Supersedes 引用拒
         （掃所有層含 personal；任一檔讀不到也拒並列出）
      ② 向量 chunks 刪除
      ③ 其他 atom 的 Related 清理
      ④ MEMORY.md 列 + _atom_index.json 條目移除
      ⑤ 搬檔到 _distant/<yyyy_mm>/（或 purge）→ 演化日誌寫 reason → 觸發增量重索引 → audit.log
    失敗時檔案仍在原位、定位走檔案系統 → 重跑同一退役可從頭成功。
    """
    info: Dict[str, Any] = {
        "atom": atom_name, "layer": layer, "old_path": None, "new_path": None,
        "index_ok": None, "steps_done": [], "steps_failed": [], "references": [],
    }
    done: List[str] = info["steps_done"]
    failed: List[str] = info["steps_failed"]

    def _fail(step: str, msg: str) -> Tuple[bool, str, Dict[str, Any]]:
        failed.append(f"{step}: {msg}")
        return False, msg, info

    # ① 護欄（全部在任何異動之前）
    layers = discover_layers(project_dir=project_dir)
    mem_dir: Optional[Path] = next((mdir for name, mdir in layers if name == layer), None)
    if mem_dir is None and layer == "project" and atom_path is not None and project_dir and Path(project_dir).is_dir():
        # caller 已定位到檔（atom_io_cli retire）：專案記憶層只有 hook 自動寫的卡、還沒生 MEMORY.md 時 discover_layers
        # 不認它是一層；atom_path 要落在 project_dir 之下的檢查照做，所以直接拿 project_dir 當這一層
        mem_dir = Path(project_dir)
    if mem_dir is None:
        hint = " (layer=project requires project_dir)" if layer == "project" and not project_dir else ""
        return _fail("locate", f"Atom '{atom_name}' not found in layer '{layer}'{hint}")
    layer_roots = atom_search_roots() if layer == "global" else [mem_dir]
    if atom_path is not None:
        atom_path = Path(atom_path)
        if atom_path.stem != atom_name:
            return _fail("locate", f"atom_path stem {atom_path.stem!r} != atom_name {atom_name!r}; refusing")
        if not atom_path.is_file():
            return _fail("locate", f"atom_path does not exist: {atom_path}")
        if not any(_is_under(atom_path, r) for r in layer_roots):
            return _fail("locate", f"atom_path {atom_path} is not under layer '{layer}' roots; refusing")
    else:
        # 無定位路徑（CLI --delete）：atom 住在範疇資料夾（memory/<範疇>/…），以 stem 遍歷整層找
        atom_path = next((c for c in iter_atom_files(mem_dir) if c.stem == atom_name), None)
        if atom_path is None:
            return _fail("locate", f"Atom '{atom_name}' not found in layer '{layer}'")
    info["old_path"] = str(atom_path)

    confidence = _atom_confidence(atom_path)
    if confidence is None:
        return _fail("guard", f"cannot read {atom_path} to check Confidence; refusing to retire")
    if confidence == "[固]":
        return _fail("guard", t("cli.memory_audit.guard_firm", name=atom_name))
    try:
        from lib.atom_locations import core_protected_source, is_core_protected_atom
    except ImportError as e:
        return _fail("guard", f"core-protected list unavailable ({e}); refusing to retire")
    if core_protected_source() != "json":
        return _fail("guard", "core-protected list not loaded (realm-lexicon.json missing or invalid) "
                              "— refusing to retire; fix the JSON first")
    # 核心保護只管根層全域層、不在個人層的卡；專案層、公司層（layer=project）的卡名字再像核心規則也歸該層自己決定
    core = layer == "global" and is_core_protected_atom(atom_name, atom_path, memory_dir=mem_dir)
    if core and not confirm_core:
        return _fail("guard", t("cli.memory_audit.guard_core", name=atom_name))
    refs, unreadable = _scan_references(atom_name, layers, atom_path)
    info["references"] = refs
    if unreadable:
        return _fail("guard", "reference scan incomplete — unreadable atom files: "
                              + ", ".join(unreadable) + " — fix them first")
    if refs:
        return _fail("guard", f"Atom '{atom_name}' is referenced by: " + ", ".join(refs)
                              + " — remove those references first (atom_edit_meta related)")
    done.append("guards")

    mode = "purge" if purge else "retire"
    if dry_run:
        plan = [f"[DRY-RUN] Would {mode} atom: {atom_name} (layer: {layer})",
                f"  from: {atom_path}",
                "  steps: vector delete → Related cleanup → index removal → "
                + ("permanent delete" if purge else "move to _distant/<yyyy_mm>/")]
        return True, "\n".join(plan), info

    actions = [f"[{mode.upper()}] {atom_name} (layer: {layer})"]

    # ② 向量（只刪該 atom 在定位路徑所屬那一個 layer 的 chunks）
    ok, msg = _vector_delete_chunks(atom_name, _vector_layer_label(atom_path, layer, mem_dir))
    actions.append(f"  {msg}")
    if not ok:
        return _fail("vector", "\n".join(actions))
    done.append("vector")

    # ③ Related 清理
    ok, msg = _clean_related_refs(atom_name, layers, atom_path)
    actions.append(f"  {msg}")
    if not ok:
        return _fail("related", "\n".join(actions))
    done.append("related")

    # ④ 索引（帶實體 path：同名跨層只清這顆的條目；name_unique 給 MEMORY.md 無 path 列用）
    name_unique = sum(1 for r in layer_roots for c in iter_atom_files(r) if c.stem == atom_name) <= 1
    ok, msg = _remove_index_entries(mem_dir, atom_name, atom_path, name_unique=name_unique)
    actions.append(f"  {msg}")
    info["index_ok"] = ok
    if not ok:
        return _fail("index", "\n".join(actions))
    done.append("index")

    # ⑤ 搬檔／永久刪（不可逆，最後）
    if purge:
        try:
            sidecar = atom_path.with_suffix(".access.json")
            os.remove(str(atom_path))
            if sidecar.exists():
                os.remove(str(sidecar))
            actions.append(f"  File permanently deleted: {atom_path.name}")
        except OSError as e:
            actions.append(f"  File delete failed: {e}")
            return _fail("move", "\n".join(actions))
    else:
        ok, msg = move_to_distant(atom_path)
        actions.append(f"  {msg}")
        if not ok:
            return _fail("move", "\n".join(actions))
        new_path = _distant_dest(atom_path)
        info["new_path"] = str(new_path)
        # 理由攤成一行：多行會把表格列拆斷，還原時就認不出這是本工具寫的列
        _append_evolution_entry(new_path, f"退役移入 _distant/：{' '.join((reason or '').split()) or '(no reason)'}",
                                RETIRE_LOG_SOURCE)
    done.append("move")

    # 增量重索引（best effort；向量已在 ② 刪，服務離線不算失敗）
    actions.append("  Incremental re-index triggered" if _trigger_vector_reindex()
                   else "  Incremental re-index: service not available (skipped)")

    _write_audit_entry({"action": mode, "atom": atom_name, "layer": layer,
                        "reason": reason, "old_path": info["old_path"], "new_path": info["new_path"],
                        **({"confirm_core": True} if core else {})})
    actions.append("  Audit log entry written")
    return True, "\n".join(actions), info


def _project_dir_from_args(args: argparse.Namespace) -> Optional[Path]:
    """Helper: extract project_dir from parsed args."""
    val = getattr(args, "project_dir", None)
    return Path(val) if val else None


def enforce_decay(args: argparse.Namespace) -> None:
    """--enforce：呼叫 hooks/wg_atoms.apply_selective_forget（唯一遺忘機制）。
    候選 = 封存分數 < archive_score_threshold 且不在核心保護清單；隔離到原範疇資料夾下的
    _distant/（含 .access.json sidecar），索引條目按 path 刪（同名跨層不誤刪）、該記憶根
    catalog 重產。逐檔結果走 moved（src_path 身分），不按名字對照。--dry-run 只列候選不搬。"""
    today = date.today()
    dry_run = bool(args.dry_run)
    config = _forget_config()
    try:
        from wg_atoms import apply_selective_forget
    except ImportError:
        _hooks = Path(__file__).resolve().parent.parent / "hooks"  # 測試會把 CLAUDE_DIR 指到 tmp，hooks 以本檔位置定位
        if str(_hooks) not in sys.path:
            sys.path.insert(0, str(_hooks))
        from wg_atoms import apply_selective_forget
    # CLI 明示 --enforce = 操作者要求真隔離；config 的 enabled/dry_run 是 SessionEnd 自動跑的預設
    run_cfg = dict(config)
    run_cfg["self_iteration"] = dict(config.get("self_iteration", {}) or {})
    run_cfg["self_iteration"]["forget"] = {
        **(run_cfg["self_iteration"].get("forget") or {}),
        "enabled": True, "dry_run": dry_run,
    }
    index_lines = {
        "removed": "  _atom_index.json entry removed: {name}",
        "none": "  _atom_index.json: no entry for {name} (unchanged)",
    }

    layers = discover_layers(global_only=args.global_only, project_filter=args.project,
                             project_dir=_project_dir_from_args(args))
    actions: List[str] = []
    for layer_name, mem_dir in layers:
        cands = []
        for md_file in iter_atom_files(mem_dir):
            atom = parse_atom_file(md_file, layer_name)
            c = _archive_candidate(atom, today, config)
            if c is not None:
                cands.append(c)
        if not cands:
            continue
        fr = apply_selective_forget(cands, run_cfg, atoms_dir=mem_dir, staging_dir=None)
        selected = set(fr["candidates"])
        by_path = {c["path"]: c for c in cands}
        if fr["mode"] == "dry_run":
            for c in cands:
                if c["atom"] in selected:
                    actions.append(f"[DRY-RUN] Would isolate {_rel_path(Path(c['path']))} "
                                   f"(score {c['score']} < {c['threshold']}, {c['days_since']}d)")
            continue
        for m in fr["moved"]:
            c = by_path[m["src_path"]]
            src = Path(m["src_path"])
            if not m["ok"]:
                actions.append(f"SKIP: {_rel_path(src)}（{m['error']}）")
                continue
            actions.append(t("cli.memory_audit.quarantined", path=_rel_path(src), parent=src.parent.name, score=c['score'], days=c['days_since']))
            idx = m.get("index", "none")
            if idx == "error":
                actions.append(f"  _atom_index.json update FAILED: {m['atom']} — {m.get('index_error', '')}")
            else:
                actions.append(index_lines[idx].format(name=m["atom"]))
            _write_audit_entry({"action": "decay", "atom": m["atom"], "layer": layer_name,
                                "path": _rel_path(src), "score": c["score"], "days_stale": c["days_since"]})
        for c in cands:
            if c["atom"] not in selected:
                actions.append(t("cli.memory_audit.protected", path=_rel_path(Path(c['path']))))

    if actions:
        print("\n".join(actions))
    else:
        print("No archive candidates (score >= threshold or no activity signal).")


def _distant_dest(atom_path: Path) -> Path:
    """退役落點：原範疇資料夾下 _distant/{year}_{month}/<name>（move_to_distant 與 delete_atom 共用）。"""
    today = date.today()
    return atom_path.parent / DISTANT_DIR / f"{today.year}_{today.month:02d}" / atom_path.name


def move_to_distant(atom_path: Path) -> Tuple[bool, str]:
    """Move an active atom to _distant/{year}_{month}/."""
    if not atom_path.exists():
        return False, t("cli.memory_audit.file_missing", path=atom_path)

    dest = _distant_dest(atom_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if dest.exists():
        return False, t("cli.memory_audit.distant_exists", path=dest)

    try:
        # .md + .access.json sidecar 原子搬移（lib.atom_access 單一來源；
        # 只搬 .md 會讓計數 sidecar 變孤兒）
        moved_sidecar = move_atom_pair(atom_path, dest)
        note = t("cli.memory_audit.with_sidecar") if moved_sidecar else ""
        return True, t("cli.memory_audit.moved_distant", path=dest, note=note)
    except OSError as e:
        return False, t("cli.memory_audit.move_failed", error=e)


def move_to_distant_with_index(atom_path: Path) -> Tuple[bool, str]:
    """--move-distant：搬進 _distant/ 並和退役（delete_atom）一樣清索引條目與 MEMORY.md 列、重產目錄與計數
    （_remove_index_entries、_sync_catalog），並刪向量片段（_vector_delete_chunks；失敗不擋搬檔、訊息帶一行訊號），再請向量服務增量重索引。順序同退役：索引先清、搬檔（不可逆）在後，
    索引清不掉或落點已有同名檔就不搬；搬完才重產目錄，失敗不回滾卡片但寫進回傳訊息。--restore 是它的反操作。"""
    atom_path = Path(atom_path).resolve()
    if not atom_path.exists():
        return False, t("cli.memory_audit.file_missing", path=atom_path)
    if _distant_dest(atom_path).exists():
        return False, t("cli.memory_audit.distant_exists", path=_distant_dest(atom_path))
    idx_dir, _idx_root = _restore_index_home(atom_path, atom_path.parent)
    name = atom_path.stem
    name_unique = sum(1 for c in iter_atom_files(idx_dir) if c.stem == name) <= 1
    ok, msg = _remove_index_entries(idx_dir, name, atom_path, name_unique=name_unique)
    if not ok:
        return False, msg
    # 向量片段：搬進封存的卡不該再被檢索到。與退役不同，這步失敗不擋搬檔，只留一行訊號（可重跑修復）
    layer = "global" if _is_under(atom_path, CLAUDE_DIR) else "project"
    v_ok, v_msg = _vector_delete_chunks(name, _vector_layer_label(atom_path, layer, idx_dir))
    ok, moved = move_to_distant(atom_path)
    if not ok:
        return False, moved
    notes = [moved]
    if not v_ok:
        notes.append("; " + v_msg + " (chunks not deleted; the card was moved anyway)")
    err = _sync_catalog(idx_dir)
    if err:
        notes.append(t("cli.memory_audit.restore_catalog_failed", error=err, memory_dir=idx_dir))
    _trigger_vector_reindex()
    return True, "".join(n for n in notes if n)


# ─── Layer Discovery ─────────────────────────────────────────────────────────

from lib.project_root import claude_data_dir  # noqa: E402

CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法
AUDIT_LOG_PATH = CLAUDE_DIR / "memory" / "_vectordb" / "audit.log"


def _write_audit_entry(entry: Dict[str, Any]) -> None:
    """Append a JSONL entry to audit.log."""
    entry["ts"] = datetime.now().isoformat(timespec="seconds")
    AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def parse_audit_log() -> Dict[str, Any]:
    """Parse audit.log JSONL and aggregate statistics."""
    stats: Dict[str, Any] = {
        "total_entries": 0,
        "by_action": {},
        "conflicts": 0,
        "deletes": 0,
        "purges": 0,
        "adds": 0,
        "skips": 0,
        "decays": 0,
    }
    if not AUDIT_LOG_PATH.exists():
        return stats

    try:
        with open(AUDIT_LOG_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                action = entry.get("action", "unknown")
                stats["total_entries"] += 1
                stats["by_action"][action] = stats["by_action"].get(action, 0) + 1
                if "conflict" in action:
                    stats["conflicts"] += 1
                elif action == "delete":
                    stats["deletes"] += 1
                elif action == "purge":
                    stats["purges"] += 1
                elif action == "add":
                    stats["adds"] += 1
                elif action == "skip":
                    stats["skips"] += 1
                elif action in ("decay", "enforce"):
                    stats["decays"] += 1
    except OSError:
        pass

    return stats


def discover_layers(
    global_only: bool = False,
    project_filter: Optional[str] = None,
    project_dir: Optional[Path] = None,
) -> List[Tuple[str, Path]]:
    """Discover all memory layers.

    project_dir 若提供，優先列在 global 之前（專案層優先）。
    """
    layers: List[Tuple[str, Path]] = []

    # 專案自治層（{project_root}/.claude/memory/）
    # global_only=True 時跳過專案層
    if not global_only and project_dir and project_dir.is_dir() and (project_dir / MEMORY_INDEX).exists():
        layers.append(("project", project_dir))

    # Global layer
    global_mem = CLAUDE_DIR / "memory"
    if global_mem.is_dir():
        layers.append(("global", global_mem))

    if global_only:
        return layers

    # 專案層：與執行期同一套判定（hooks/wg_core.discover_all_project_memory_dirs：
    # registry 優先 + projects/ 舊址須有 atom 索引標記）。自掃 projects/*/memory 會把
    # CC harness 原生 auto-memory 目錄（grok / hermes / Temp 測試夾）誤當記憶層。
    try:
        _hooks = Path(__file__).resolve().parent.parent / "hooks"  # 測試會把 CLAUDE_DIR 指到 tmp，hooks 以本檔位置定位
        if str(_hooks) not in sys.path:
            sys.path.insert(0, str(_hooks))
        from wg_core import discover_all_project_memory_dirs  # noqa: E402
        for slug, mem_dir in discover_all_project_memory_dirs():
            if project_filter and project_filter not in slug:
                continue
            if project_dir is not None and mem_dir.resolve() == Path(project_dir).resolve():
                continue  # 已以 "project" 身分列在最前
            layers.append((slug, mem_dir))
    except Exception as e:  # noqa: BLE001 — 判定器不可用時退回舊址掃描（並告知）
        print(f"[memory-audit] wg_core discovery unavailable ({e!r}); fallback to projects/ scan",
              file=sys.stderr)
        projects_dir = CLAUDE_DIR / "projects"
        if projects_dir.is_dir():
            for proj_dir in sorted(projects_dir.iterdir()):
                if not proj_dir.is_dir():
                    continue
                if project_filter and project_filter not in proj_dir.name:
                    continue
                mem_dir = proj_dir / "memory"
                if mem_dir.is_dir() and (mem_dir / "_atom_index.json").exists():
                    layers.append((proj_dir.name, mem_dir))

    return layers


# ─── Report Generation ───────────────────────────────────────────────────────


def generate_markdown_report(report: HealthReport) -> str:
    """Generate a Markdown health report."""
    lines: List[str] = []
    lines.append("# Atomic Memory Health Report")
    lines.append(f"> Generated: {report.scan_date.isoformat()}")
    lines.append("")

    # Summary
    errors = sum(1 for i in report.issues if i.level == "error")
    warnings = sum(1 for i in report.issues if i.level == "warning")
    conf_str = " | ".join(f"{k}: {v}" for k, v in sorted(report.confidence_counts.items()))

    lines.append("## Summary")
    lines.append(f"- Layers: {len(report.layers_scanned)} ({', '.join(report.layers_scanned)})")
    lines.append(f"- Active atoms: {report.total_atoms} | Distant: {report.distant_count}")
    lines.append(f"- {conf_str}" if conf_str else "- (no atoms)")
    lines.append(f"- Errors: {errors} | Warnings: {warnings}")
    lines.append(f"- Promotion candidates: {len(report.promotions)} | Demotion candidates: {len(report.demotions)}")
    if report.duplicates:
        lines.append(f"- Duplicate suspects: {len(report.duplicates)}")
    if report.stale_deps:
        lines.append(t("cli.memory_audit.summary_stale_deps", count=len(report.stale_deps)))
    if report.foreign_deps:
        lines.append(t("cli.memory_audit.summary_foreign_deps", count=len(report.foreign_deps)))
    lines.append("")

    # Issues
    if report.issues:
        lines.append("## Issues")
        lines.append("")
        lines.append("| Level | File | Category | Message |")
        lines.append("|-------|------|----------|---------|")
        for i in report.issues:
            lines.append(f"| {i.level} | {i.file} | {i.category} | {i.message} |")
        lines.append("")

    # Staleness / Demotions
    if report.demotions:
        lines.append("## Staleness / Demotion Suggestions")
        lines.append("")
        lines.append("| File | Current | Suggested | Reason |")
        lines.append("|------|---------|-----------|--------|")
        for s in report.demotions:
            lines.append(f"| {s.file} | {s.current} | {s.suggested} | {s.reason} |")
        lines.append("")

    # Promotions
    if report.promotions:
        lines.append("## Promotion Suggestions")
        lines.append("")
        lines.append("| File | Current → Suggested | Reason |")
        lines.append("|------|---------------------|--------|")
        for s in report.promotions:
            lines.append(f"| {s.file} | {s.current}→{s.suggested} | {s.reason} |")
        lines.append("")

    # Duplicates
    if report.duplicates:
        lines.append("## Duplicate Suspects")
        lines.append("")
        lines.append("| File A | File B | Shared Triggers | Title Match |")
        lines.append("|--------|--------|-----------------|-------------|")
        for d in report.duplicates:
            triggers = ", ".join(d.shared_triggers[:5])
            lines.append(f"| {d.file_a} | {d.file_b} | {triggers} | {'Yes' if d.title_match else 'No'} |")
        lines.append("")

    # 壞滅緣（validity conditions）— 有觸發才出現
    if report.stale_deps:
        lines.append(t("cli.memory_audit.stale_section"))
        lines.append("")
        for d in report.stale_deps:
            lines.append(t("cli.memory_audit.stale_hit", file=d['file'], dep=d['dep']))
        lines.append("")

    # Audit Trail Summary
    if report.audit_stats and report.audit_stats.get("total_entries", 0) > 0:
        stats = report.audit_stats
        lines.append("## Audit Trail Summary")
        lines.append("")
        lines.append(f"- Total log entries: {stats['total_entries']}")
        lines.append(f"- Write Gate adds: {stats.get('adds', 0)} | skips: {stats.get('skips', 0)}")
        lines.append(f"- Deletes: {stats.get('deletes', 0)} | Purges: {stats.get('purges', 0)}")
        lines.append(f"- Conflicts detected: {stats.get('conflicts', 0)}")
        lines.append(f"- Decay actions: {stats.get('decays', 0)}")
        lines.append("")

    return "\n".join(lines)


def generate_json_report(report: HealthReport) -> str:
    """Generate a JSON health report."""
    data = {
        "scan_date": report.scan_date.isoformat(),
        "layers": report.layers_scanned,
        "total_atoms": report.total_atoms,
        "distant_count": report.distant_count,
        "confidence_counts": report.confidence_counts,
        "issues": [
            {"file": i.file, "level": i.level, "category": i.category, "message": i.message}
            for i in report.issues
        ],
        "promotions": [
            {"file": s.file, "current": s.current, "suggested": s.suggested, "reason": s.reason}
            for s in report.promotions
        ],
        "demotions": [
            {"file": s.file, "current": s.current, "suggested": s.suggested, "reason": s.reason}
            for s in report.demotions
        ],
        "duplicates": [
            {
                "file_a": d.file_a,
                "file_b": d.file_b,
                "shared_triggers": d.shared_triggers,
                "title_match": d.title_match,
            }
            for d in report.duplicates
        ],
        "audit_stats": report.audit_stats,
        "stale_deps": report.stale_deps,
        "foreign_deps": report.foreign_deps,
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _rel_path(p: Path) -> str:
    """Return a short relative path for display."""
    try:
        return str(p.relative_to(CLAUDE_DIR))
    except ValueError:
        return str(p)


def _normalize(s: str) -> str:
    """Normalize string for comparison."""
    return re.sub(r"\s+", " ", s.strip().lower())


def _infer_scope_from_path(atom_path: Path) -> str:
    """由路徑推斷 scope（fallback when frontmatter 缺 Scope:）。

    對齊 tools/migrate-scope-field.py:infer_scope 與 lib/atom_spec.VALID_SCOPES。
    支援 ~/.claude/memory/ 與 {project}/.claude/memory/ 兩種根層。
    """
    parts = atom_path.parts
    # 找 memory/ 在 parts 的位置（global / project 共用此規則）
    for i, p in enumerate(parts):
        if p == "memory" and i + 1 < len(parts):
            sub_parts = parts[i + 1:]  # memory/ 之下的 rel parts
            if sub_parts and sub_parts[0] == "shared":
                return "shared"
            if len(sub_parts) >= 2 and sub_parts[0] == "roles":
                return "role"
            if len(sub_parts) >= 2 and sub_parts[0] == "personal":
                return "personal"
            return "global"
    return "global"


def _distant_dirs(memory_dir: Path) -> List[Path]:
    """該層所有 `_distant/` 目錄：move_to_distant 把 atom 移到「原範疇資料夾」下的 _distant/，
    所以 memory/<範疇>/_distant/ 與 memory/_distant/ 都可能存在；本地卡新址（memory/_local/**）在 memory 樹內，
    rglob 已涵蓋；全域層另掛相容期的舊本地根（在 memory 樹外，不會與新址重複）。"""
    roots = [memory_dir]
    try:
        if memory_dir.resolve() == GLOBAL_MEMORY_DIR.resolve():
            roots.append(LEGACY_LOCAL_ATOMS_DIR)
    except OSError:
        pass
    found: List[Path] = []
    for root in roots:
        if root.is_dir():
            found.extend(p for p in root.rglob(DISTANT_DIR) if p.is_dir())
    return found


def _distant_md_files(memory_dir: Path) -> List[Path]:
    """該層 _distant/ 內所有 atom .md：直接放在 _distant/ 下（selective forget）或
    _distant/<year_month>/ 下（舊版 move_to_distant）兩種布局都算。"""
    files: List[Path] = []
    for distant_dir in _distant_dirs(memory_dir):
        files.extend(distant_dir.glob("*.md"))
        for ym_dir in distant_dir.iterdir():
            if ym_dir.is_dir():
                files.extend(ym_dir.glob("*.md"))
    return sorted(files)


def _count_distant(memory_dir: Path) -> int:
    """Count atoms isolated under the layer's _distant/ dirs."""
    return len(_distant_md_files(memory_dir))


# ─── Main ────────────────────────────────────────────────────────────────────


def run_audit(args: argparse.Namespace) -> HealthReport:
    """Run the full audit and return a HealthReport."""
    today = date.today()
    report = HealthReport(scan_date=today)

    layers = discover_layers(
        global_only=args.global_only,
        project_filter=args.project,
        project_dir=Path(args.project_dir) if getattr(args, "project_dir", None) else None,
    )

    all_atoms: List[AtomMetadata] = []
    promote_u = promote_usefulness_config(CLAUDE_DIR / "workflow" / "config.json")   # 晉升門檻整輪讀一次

    for layer_name, mem_dir in layers:
        report.layers_scanned.append(layer_name)
        report.distant_count += _count_distant(mem_dir)

        # Parse index
        index_path = mem_dir / MEMORY_INDEX
        if index_path.exists():
            index_entries, idx_lines = parse_memory_index(index_path)
            # _atom_index.json 是唯一機器真相；存在時 entries 由它建，MEMORY.md 只作
            # 人讀索引（僅取行數做上限檢查）。缺 json 才退回 MEMORY.md 表格解析。
            json_entries = _index_json_entries(mem_dir)
            if json_entries is not None:
                index_entries = json_entries

            # Check index line count。專案層 index 仍含平鋪 shared atom（memory/shared/<slug>.md，
            # 尚未跑 atom-categorize 遷移）→ 只報 info：手寫分區規則＋逐顆列表本來就超 40 行，
            # 遷移完成（index 無平鋪 shared 路徑）才套上限報 warning。
            # 全域 40（各範疇有 _INDEX.md 可 drill）；專案層 150（逐顆列表就住在 MEMORY.md）
            max_lines = INDEX_MAX_LINES if layer_name == "global" else PROJECT_INDEX_MAX_LINES
            if idx_lines > max_lines:
                level, note = "warning", ""
                if layer_name != "global" and _has_flat_shared_entries(index_entries):
                    level = "info"
                    note = t("cli.memory_audit.flat_shared_note")
                report.issues.append(
                    Issue(
                        _rel_path(index_path),
                        level,
                        "size",
                        t("cli.memory_audit.memory_md_too_long", lines=idx_lines, max=max_lines, note=note),
                    )
                )

            # Validate index ↔ files
            report.issues.extend(validate_index(index_path, mem_dir, index_entries))
        else:
            # Skip "missing MEMORY.md" error if directory has no atom files anywhere
            # in its tree (orphan/empty memory dir from deleted project — harmless)
            has_atoms = any(True for _ in iter_atom_files(mem_dir))
            if has_atoms:
                report.issues.append(
                    Issue(str(mem_dir), "error", "index", t("cli.memory_audit.no_memory_md"))
                )

        # Parse all atom files
        for md_file in iter_atom_files(mem_dir):
            atom = parse_atom_file(md_file, layer_name)
            all_atoms.append(atom)
            report.total_atoms += 1

            # Count confidence
            if atom.confidence in VALID_CONFIDENCE:
                report.confidence_counts[atom.confidence] = (
                    report.confidence_counts.get(atom.confidence, 0) + 1
                )

            # Validate format
            report.issues.extend(validate_format(atom))

            # Check staleness
            stale = check_staleness(atom, today)
            if stale:
                report.demotions.append(stale)

            # Check promotions
            promo = suggest_promotions(atom, promote_u)
            if promo:
                report.promotions.append(promo)

            # 壞滅緣（path 型 Depends 存在性）
            report.stale_deps.extend(check_stale_deps(atom))
            report.foreign_deps.extend(check_foreign_deps(atom))

    # Detect cross-layer duplicates
    report.duplicates.extend(detect_duplicates(all_atoms))

    # Audit trail statistics
    report.audit_stats = parse_audit_log()

    return report


def main():
    parser = argparse.ArgumentParser(
        description="Atomic Memory System Health Checker",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Scan options
    parser.add_argument("--global-only", action="store_true", help=t("cli.memory_audit.global_only"))
    parser.add_argument("--project", type=str, default=None, help=t("cli.memory_audit.project"))
    parser.add_argument("--project-dir", type=str, default=None,
                        help=t("cli.memory_audit.project_dir"))
    parser.add_argument("--json", action="store_true", help=t("cli.memory_audit.json"))
    parser.add_argument("--verbose", action="store_true", help=t("cli.memory_audit.verbose"))

    # Decay enforce
    parser.add_argument("--enforce", action="store_true",
                        help=t("cli.memory_audit.enforce"))
    parser.add_argument("--dry-run", action="store_true",
                        help=t("cli.memory_audit.dry_run"))

    # Evolution log compaction
    parser.add_argument("--compact-logs", action="store_true",
                        help=t("cli.memory_audit.compact_logs"))

    # Delete propagation
    parser.add_argument("--delete", type=str, metavar="ATOM_NAME",
                        help=t("cli.memory_audit.delete"))
    parser.add_argument("--purge", type=str, metavar="ATOM_NAME",
                        help=t("cli.memory_audit.purge"))
    parser.add_argument("--reason", type=str, default="",
                        help=t("cli.memory_audit.reason"))
    parser.add_argument("--layer", type=str, default="global",
                        help=t("cli.memory_audit.layer"))

    # Distant memory operations
    parser.add_argument("--search-distant", type=str, metavar="KEYWORD", help=t("cli.memory_audit.search_distant"))
    parser.add_argument("--restore", type=str, metavar="PATH", help=t("cli.memory_audit.restore"))
    parser.add_argument("--move-distant", type=str, metavar="PATH", help=t("cli.memory_audit.move_distant"))

    args = parser.parse_args()

    # Handle delete/purge
    if args.delete or args.purge:
        atom_name = args.delete or args.purge
        purge = bool(args.purge)
        ok, msg, info = delete_atom(atom_name, args.layer, purge=purge, dry_run=args.dry_run,
                                    project_dir=_project_dir_from_args(args), reason=args.reason or "")
        print(msg)
        if not ok and (info.get("steps_done") or info.get("steps_failed")):
            print(f"steps done: {info['steps_done']}; failed: {info['steps_failed']}")
        sys.exit(0 if ok else 1)

    # Handle distant memory operations
    if args.search_distant:
        keyword = args.search_distant
        layers = discover_layers(global_only=args.global_only, project_filter=args.project,
                                 project_dir=_project_dir_from_args(args))
        found_any = False
        for layer_name, mem_dir in layers:
            results = search_distant(mem_dir, keyword)
            if results:
                found_any = True
                print("\n" + t("cli.memory_audit.distant_results", layer=layer_name))
                for path, title in results:
                    print(f"  {title}")
                    print(t("cli.memory_audit.result_path", path=path))
        if not found_any:
            print(t("cli.memory_audit.distant_not_found", keyword=keyword))
        return

    if args.restore:
        path = Path(args.restore)
        ok, msg = restore_from_distant(path)
        print(msg)
        sys.exit(0 if ok else 1)

    if args.move_distant:
        path = Path(args.move_distant)
        ok, msg = move_to_distant_with_index(path)
        print(msg)
        sys.exit(0 if ok else 1)

    # Enforce decay
    if args.enforce:
        enforce_decay(args)
        return

    # Compact evolution logs
    if args.compact_logs:
        layers = discover_layers(global_only=args.global_only, project_filter=args.project,
                                 project_dir=_project_dir_from_args(args))
        actions: List[str] = []
        for layer_name, mem_dir in layers:
            for md_file in iter_atom_files(mem_dir):
                result = compact_evolution_logs(md_file, dry_run=args.dry_run)
                if result:
                    actions.append(result)
        if actions:
            print("\n".join(actions))
        else:
            print("No evolution logs require compaction.")
        return

    # Run audit
    report = run_audit(args)

    if args.json:
        print(generate_json_report(report))
    else:
        print(generate_markdown_report(report))

    # Exit code: 1 if any errors
    has_errors = any(i.level == "error" for i in report.issues)
    sys.exit(1 if has_errors else 0)


if __name__ == "__main__":
    main()
