"""realm_gate.py — 「專案專屬內容不得落 global」寫入閘（單一來源）。

呼叫端：`atom_io.write_atom`（py funnel）、`atom_io_cli` action=realm_check（MCP js 端
atom_write 對 scope=global 的 create/append/replace 一律先問這裡，`skip_gate` 只跳
品質/去重閘、跳不過本閘）。

判定：呼叫端 cwd（`project_cwd`，缺則 MCP 進程 cwd）上溯到專案 root；root 不存在或
就是 ~/.claude → 本閘不啟動。啟動後掃 title / triggers / knowledge / actions，命中任何
「專案專名」→ 拒寫，回訊附可直接重呼叫的 `scope=shared, project_cwd=<root>` 與落點。

專名來源（全部機械化推導，不寫死任何專案名）：
  1. 專案 root 的頂層資料夾名（含 `_` 前綴者）
  2. 專案 CLAUDE.md 與 _AIDocs/Workspace_Map.md 表格首欄的 `` `name/` `` 成員
  3. 專案 repo-paths atom 內的 `{code}` 路徑代號
  4. 以專案 root 為前綴的絕對路徑（drive-letter 路徑，pattern 比對、非清單）
  5. 字面「此專案」「本專案」「這個專案」「這專案」，及英文 "this project"／"our project"／"this repo" 等（整詞、不分大小寫）

  6. 本機已登記專案的名字（`memory/project-registry.json`：專案根資料夾名＋ASCII 別名＋
     `project_names` 手列名單）。registry 不進版控，根層版控檔因此不必寫任何專案名。
     登記的根已不存在、或根是核心環境（資料根 repo 的 git worktree 等，同 is_core_root）的項不推導名字與路徑：
     刪掉的工作樹與專案不再當專名，根層自己的工作樹名也不是專案名。

啟動條件：
  - cwd 在專案內 → 1–6 全掃。
  - cwd 在 ~/.claude（或沒有 cwd）→ 只掃 6 與「已登記專案根底下的絕對路徑」。根層 session
    寫全域卡片時最容易把別的專案名帶進來，這條路以前完全不檢查。

排除規則（避免泛詞誤殺）：與資料根或程式碼根頂層同名者（`_AIDocs`、`tools`… 全域也有，不具
辨識力；區分大小寫，故 `Tools` 仍算專名）；`.` 開頭；純小寫 ASCII 且短於 4 字（web 之類）。

比對規則：ASCII 專名 → 區分大小寫 + 字邊界（前後皆非 [A-Za-z0-9_]）；含 CJK 或非 ASCII
的專名與字面片語 → 子字串。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from .project_root import claude_data_dir
    from .overview_hub import is_root_git_worktree
    from . import i18n
    from .edition import layered_config
except ImportError:  # 頂層模組載入
    from project_root import claude_data_dir
    from edition import layered_config
    from overview_hub import is_root_git_worktree
    import i18n

CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法
_CODE_ROOT = Path(__file__).resolve().parents[1]   # 程式碼根（本檔所在的樹）：頂層資料夾名和資料根一起當泛詞排除；也算核心根

# 字面「專案指涉」片語（泛用，非專案名）。只是提示（規則 PROJECT_LITERAL_IS_HINT）：命中的只有這類字樣時，
# AI 帶 scope_reason 說明為什麼是跨專案的就照寫並留帳；專名、專案路徑是查得到的事實，照擋。
PROJECT_LITERALS = ("此專案", "本專案", "這個專案", "這專案",
                    "this project", "our project", "this repo", "this repository", "this codebase")
LITERAL_SOURCE = "字面專案指涉"


def __getattr__(name: str) -> str:
    """LITERAL_HINT 依目前語言取字（模組屬性，用到才取）。"""
    if name == "LITERAL_HINT":
        return i18n.t("hook.realm_gate.literal_hint")
    raise AttributeError(name)


def _literal_in(lit: str, text: str) -> bool:
    """字面指涉比對：中文子字串；英文整詞、不分大小寫（"this project" 不中 "this projection"）。"""
    return _contains_term(text.lower(), lit) if lit.isascii() else lit in text


def _src_label(source: str) -> str:
    """命中來源的顯示字：LITERAL_SOURCE 是比對用的識別字，顯示時換成目前語言。"""
    return i18n.t("hook.realm_gate.src_literal") if source == LITERAL_SOURCE else source

_MEMBER_CELL_RE = re.compile(r"`([^`\s|]+?)/`")          # 表格內 `name/`
_REPO_CODE_RE = re.compile(r"\{([A-Za-z0-9_\-]+)\}")     # {game_server}
_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`|<>)\]]*")
_WORD_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")

REGISTRY_PATH = CLAUDE_DIR / "memory" / "project-registry.json"

# 資料夾名或別名是這些泛詞時不當專名（tmp、Projects、Client 這類容器資料夾）
_GENERIC_NAMES = {
    "projects", "project", "client", "server", "tools", "tool", "tmp", "temp", "office",
    "docs", "doc", "game", "games", "src", "dev", "test", "tests", "data", "app", "apps",
    "web", "common", "shared", "work", "code", "repo", "main", "home", "users",
}

# 掃描欄位順序（訊息用）
_FIELDS = ("title", "triggers", "knowledge", "actions")


def project_root_of(cwd: Optional[str]) -> Optional[Path]:
    """cwd 上溯專案 root（對拍 atom_io._find_project_root；lazy import 避免循環）。"""
    if not cwd:
        return None
    try:
        from .atom_io import _find_project_root
    except ImportError:  # 頂層模組載入
        from atom_io import _find_project_root  # type: ignore
    return _find_project_root(cwd)


def is_core_root(root: Optional[Path]) -> bool:
    """root 是核心環境 → 本閘不啟動：資料根或程式碼根本身或其子樹，或資料根這個 repo 的 git worktree
    （live 的 MCP／hook 在 cwd＝worktree 時，程式碼根是 live，要靠最後這條認出 worktree）。"""
    if root is None:
        return True
    try:
        r = root.resolve()
        cores = (CLAUDE_DIR.resolve(), _CODE_ROOT.resolve())
    except OSError:
        return False
    return any(r == c or c in r.parents for c in cores) or is_root_git_worktree(r, CLAUDE_DIR)


def _is_ascii(s: str) -> bool:
    return all(ord(ch) < 128 for ch in s)


def _claude_top_names() -> set:
    names: set = set()
    for root in (CLAUDE_DIR, _CODE_ROOT):
        try:
            names.update(p.name for p in root.iterdir())
        except OSError:
            pass
    return names


def _accept_term(name: str, claude_names: set) -> bool:
    name = name.strip().rstrip("/\\")
    if not name or name.startswith(".") or len(name) < 2 or "://" in name:
        return False
    if name in claude_names:                       # 全域也有 → 不具辨識力（區分大小寫）
        return False
    if _is_ascii(name) and name.islower() and len(name) < 4:   # web / src 類泛詞
        return False
    return True


def _member_names_from_tables(path: Path) -> List[str]:
    """markdown 表格列（`|` 開頭）內的 `` `name/` `` 成員名。"""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    out: List[str] = []
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        out.extend(_MEMBER_CELL_RE.findall(line))
    return out


def _repo_paths_atom(root: Path) -> Optional[Path]:
    """專案 memory 內的 repo-paths atom（索引 path 優先，其次 rglob）。"""
    mem = root / ".claude" / "memory"
    if not mem.is_dir():
        return None
    try:
        import json
        data = json.loads((mem / "_atom_index.json").read_text(encoding="utf-8-sig"))
        for a in data.get("atoms", []):
            if a.get("name") == "repo-paths" and a.get("path"):
                p = mem.parent / a["path"]
                if p.exists():
                    return p
    except (OSError, ValueError):
        pass
    for hit in mem.rglob("repo-paths.md"):
        return hit
    return None


def project_terms(root: Path) -> Dict[str, str]:
    """專名 → 來源說明。root 必須是專案 root（非 ~/.claude）。"""
    claude_names = _claude_top_names()
    terms: Dict[str, str] = {}

    def add(name: str, source: str) -> None:
        name = name.strip().rstrip("/\\")
        if _accept_term(name, claude_names) and name not in terms:
            terms[name] = source

    # 1. 頂層資料夾
    try:
        for p in root.iterdir():
            if p.is_dir():
                add(p.name, i18n.t("hook.realm_gate.src_top_folder"))
    except OSError:
        pass
    # 2. CLAUDE.md / Workspace_Map.md 表格成員
    for rel in ("CLAUDE.md", "_AIDocs/Workspace_Map.md"):
        for name in _member_names_from_tables(root / rel):
            add(name, i18n.t("hook.realm_gate.src_member_table", file=rel))
    # 3. repo-paths atom 的 {code} 代號
    rp = _repo_paths_atom(root)
    if rp is not None:
        try:
            for code in _REPO_CODE_RE.findall(rp.read_text(encoding="utf-8-sig")):
                terms.setdefault("{" + code + "}", i18n.t("hook.realm_gate.src_path_code"))
        except OSError:
            pass
    return terms


def _load_registry() -> Dict[str, Any]:
    try:
        import json
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _org_root_names() -> set:
    """組織層 repo 的資料夾名：它是記憶系統的設定對象，不是專案，根層文件可以提。"""
    names = {"CompanyAtomsMem"}
    try:
        import json
        cfg = layered_config(CLAUDE_DIR / "workflow" / "config.json")
        org = cfg.get("org_memory") or {}
        for r in [org.get("default_root", "")] + list(org.get("roots") or []):
            if r:
                names.add(Path(str(r).replace("~", str(Path.home()))).name)
    except (OSError, ValueError, AttributeError):
        pass
    return names


def _registry_name_ok(name: str) -> bool:
    """registry 推導的候選名是否夠具辨識力。CJK 別名多半是路由用泛詞（遊戲後端、辦公），不收。"""
    if not name or name.startswith(".") or not _is_ascii(name) or len(name) < 3:
        return False
    return name.lower() not in _GENERIC_NAMES


def _registry_root_live(root: str) -> bool:
    """登記表的這個根還算專案：資料夾還在，而且不是核心環境（is_core_root：資料根／程式碼根本身或子樹、資料根 repo 的 git worktree）。
    網路路徑不碰檔案系統（伺服器不在時 stat 會卡好幾秒），一律當還在。"""
    if not root:
        return False
    if root.startswith(("\\\\", "//")):
        return True
    p = Path(root)
    try:
        if not p.is_dir():
            return False
    except OSError:
        return False
    return not is_core_root(p)


def known_project_names() -> List[Tuple[str, str, bool]]:
    """本機已登記專案的名字 → [(名字, 來源, 是否不分大小寫)]。

    registry 推導的名字不分大小寫比對（別名常是小寫，例 abc 要擋到 ABC）；
    `project_names` 手列名單照寫法比對（例 名單寫 Qux 只擋 Qux，不擋同字母的泛稱 QUX）。"""
    reg = _load_registry()
    skip = _org_root_names()
    out: List[Tuple[str, str, bool]] = []
    seen = set()

    def add(name: str, source: str, ci: bool) -> None:
        name = (name or "").strip().rstrip("/\\")
        key = name.lower() if ci else name
        if not name or name in skip or key in seen:
            return
        seen.add(key)
        out.append((name, source, ci))

    for entry in (reg.get("projects") or {}).values():
        if not isinstance(entry, dict):
            continue
        root = str(entry.get("root") or "")
        if root and not _registry_root_live(root):
            continue   # 死根、根層自己的 worktree：名字與別名都不推導
        cands = [Path(root).name] if root else []
        cands += [str(a) for a in (entry.get("aliases") or [])]
        for c in cands:
            if _registry_name_ok(c.strip()):
                add(c, i18n.t("hook.realm_gate.src_registered"), True)
    for name in reg.get("project_names") or []:
        name = str(name).strip()
        if not name or name.lower() in _GENERIC_NAMES:
            continue   # 泛詞（Game／Server／Tool…）完全不參與：擋了會變死路（scrub 不動、再送仍擋）
        # 非泛詞手列名不分大小寫整詞比對；短名（≤4，如 Qux）維持既有：整詞、原大小寫
        add(name, i18n.t("hook.realm_gate.src_local_list"), len(name) > 4)
    return out


def known_project_roots() -> List[str]:
    """已登記專案根（正規化），給「專案根底下的絕對路徑」比對用。死根與根層自己的 worktree 不算；
    容器根（底下還有別的登記根，例 tmp、Projects 這類放很多專案的資料夾）也不算：它底下的專案各自有根會比到，
    容器本身的路徑（C:/tmp/x.py 這類範例）不是哪個專案的事實。只有自己一個專案的資料夾照算。名字與別名不受影響。"""
    reg = _load_registry()
    skip = {n.lower() for n in _org_root_names()}
    roots = []
    for entry in (reg.get("projects") or {}).values():
        if not isinstance(entry, dict):
            continue
        root = str(entry.get("root") or "")
        if root and Path(root).name.lower() not in skip and _registry_root_live(root):
            roots.append(_norm_path(root))
    return [r for r in roots if not any(o.startswith(r + "/") for o in roots)]


def anonymize_projects(text: str) -> str:
    """把已登記專案根底下的絕對路徑換成「<專案路徑>」、專案名換成「某專案」。
    給自動抄錄進根層卡片的欄位用（例：Quote 抄的是使用者原話，原話常帶專案名與路徑）。"""
    if not text:
        return text
    roots = known_project_roots()

    def _path(m: "re.Match") -> str:
        cand = _norm_path(m.group(0))
        return "<專案路徑>" if any(cand == r or cand.startswith(r + "/") for r in roots) else m.group(0)

    out = _ABS_PATH_RE.sub(_path, text)
    for name, _src, ci in sorted(known_project_names(), key=lambda t: -len(t[0])):
        out = _name_pattern(name, ci).sub("某專案", out)
    return out


# 已登記專案名的字邊界不含底線：專案名常當前綴出現（`Abc_Hotfix`、`abc_server`），也要算命中
_NAME_BOUNDARY = r"(?<![A-Za-z0-9]){}(?![A-Za-z0-9])"


def _name_pattern(name: str, ci: bool) -> "re.Pattern":
    if not _is_ascii(name):
        return re.compile(re.escape(name))
    return re.compile(_NAME_BOUNDARY.format(re.escape(name)), re.IGNORECASE if ci else 0)


def _contains_name(text: str, name: str, ci: bool) -> bool:
    return bool(_name_pattern(name, ci).search(text))


def _contains_term(text: str, term: str) -> bool:
    if not _is_ascii(term):
        return term in text
    start = 0
    while True:
        i = text.find(term, start)
        if i < 0:
            return False
        before = text[i - 1] if i > 0 else ""
        after = text[i + len(term)] if i + len(term) < len(text) else ""
        if before not in _WORD_CHARS and after not in _WORD_CHARS:
            return True
        start = i + 1


def _norm_path(s: str) -> str:
    return s.replace("\\", "/").rstrip("/").lower()


def _iter_field_texts(fields: Dict[str, Any]):
    for field_name in _FIELDS:
        raw = fields.get(field_name)
        if raw is None:
            continue
        items: Iterable[str] = [raw] if isinstance(raw, str) else [str(x) for x in raw]
        for text in items:
            if text:
                yield field_name, text


def scan_known_projects(fields: Dict[str, Any]) -> List[Dict[str, str]]:
    """只掃本機已登記專案的名字與專案根底下的絕對路徑（根層 cwd 也適用）。"""
    names = known_project_names()
    roots = known_project_roots()
    hits: List[Dict[str, str]] = []
    seen = set()
    for field_name, text in _iter_field_texts(fields):
        for name, source, ci in names:
            if (field_name, name.lower()) not in seen and _contains_name(text, name, ci):
                seen.add((field_name, name.lower()))
                hits.append({"field": field_name, "term": name, "source": source,
                             "excerpt": text.strip()[:80]})
        for m in _ABS_PATH_RE.finditer(text):
            cand = _norm_path(m.group(0))
            if (field_name, cand) in seen:
                continue
            if any(cand == r or cand.startswith(r + "/") for r in roots):
                seen.add((field_name, cand))
                hits.append({"field": field_name, "term": m.group(0), "source": "已登記專案路徑",
                             "excerpt": text.strip()[:80]})
    return hits


def scan_texts(root: Path, fields: Dict[str, Any], terms: Optional[Dict[str, str]] = None) -> List[Dict[str, str]]:
    """掃描各欄位文字，回命中清單 [{field, term, source, excerpt}]。"""
    if terms is None:
        terms = project_terms(root)
    root_norm = _norm_path(str(root))
    hits: List[Dict[str, str]] = []
    seen = set()

    def push(field_name: str, term: str, source: str, text: str) -> None:
        key = (field_name, term)
        if key in seen:
            return
        seen.add(key)
        hits.append({"field": field_name, "term": term, "source": source,
                     "excerpt": text.strip()[:80]})

    for field_name in _FIELDS:
        raw = fields.get(field_name)
        if raw is None:
            continue
        items: Iterable[str] = [raw] if isinstance(raw, str) else [str(x) for x in raw]
        for text in items:
            if not text:
                continue
            for term, source in terms.items():
                if _contains_term(text, term):
                    push(field_name, term, source, text)
            for lit in PROJECT_LITERALS:
                if _literal_in(lit, text):
                    push(field_name, lit, LITERAL_SOURCE, text)
            for m in _ABS_PATH_RE.finditer(text):
                cand = _norm_path(m.group(0))
                if cand == root_norm or cand.startswith(root_norm + "/"):
                    push(field_name, m.group(0), i18n.t("hook.realm_gate.src_abs_path"), text)
    return hits


def _suggest_landing(root: Path, title: str, domain: Optional[str]) -> str:
    try:
        from .atom_spec import slugify
    except ImportError:
        from atom_spec import slugify  # type: ignore
    slug = slugify(title or "")
    dom = domain or "<Lv1>[/<Lv2>]"
    base = root / ".claude" / "memory"
    if slug.startswith("feedback-"):
        return str(base / "failures" / dom / f"{slug}.md")
    return str(base / "shared" / dom / f"{slug}.md")


def _hooks_module(name: str):
    """hooks/ 底下的模組（wg_release_rules＝判式正本、wg_core＝留帳）：把 hooks/ 加進 sys.path 再 import。"""
    import sys
    hooks = str(_CODE_ROOT / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    return __import__(name)


def literal_declared(hits: List[Dict[str, str]], scope_reason: Optional[str], gate: str, title: str) -> bool:
    """規則 PROJECT_LITERAL_IS_HINT：命中的只有字面專案指涉、AI 帶了有理由的 scope_reason（不是空白、佔位、純標點）→ True 並留帳
    guard-realm_declared；判式或留帳載不起來 → 浮 stderr、回 False（照擋，不因依賴缺失放行）。"""
    if not hits or scope_reason is None or any(h["source"] != LITERAL_SOURCE for h in hits):
        return False
    import sys
    try:
        if not _hooks_module("wg_release_rules").reason_present(scope_reason):
            return False
        _hooks_module("wg_core").append_guard_log("realm_declared", {
            "event": "declared", "gate": gate, "title": str(title or "")[:120], "terms": sorted({h["term"] for h in hits}),
            "reason": str(scope_reason)[:200]})
    except Exception as e:  # noqa: BLE001
        print(i18n.t("hook.realm_gate.reason_check_failed", error=f"{type(e).__name__}: {e}"), file=sys.stderr)
        return False
    return True


def check_global_write(
    project_cwd: Optional[str],
    *,
    title: str,
    triggers: Optional[Iterable[str]] = None,
    knowledge: Optional[Iterable[str]] = None,
    actions: Optional[Iterable[str]] = None,
    domain: Optional[str] = None,
    scope_reason: Optional[str] = None,
) -> Optional[str]:
    """根層（scope=global、本人跨專案 personal）寫入前的範疇閘。回 None=放行；回字串=拒寫理由。
    scope_reason：AI 對字面專案指涉的範疇宣告（規則 PROJECT_LITERAL_IS_HINT，見 literal_declared）。"""
    root = project_root_of(project_cwd)
    fields = {"title": title, "triggers": list(triggers or []),
              "knowledge": list(knowledge or []), "actions": list(actions or [])}
    core = is_core_root(root)
    hits = [] if core else scan_texts(root, fields)
    have = {(h["field"], h["term"].lower()) for h in hits}
    hits += [h for h in scan_known_projects(fields) if (h["field"], h["term"].lower()) not in have]
    if not hits or literal_declared(hits, scope_reason, "global", title):
        return None
    shown = hits[:6]
    where = i18n.t("hook.realm_gate.where_root") if core else i18n.t("hook.realm_gate.where_project", name=root.name)
    lines = [
        i18n.t("hook.realm_gate.global_rejected", where=where),
        i18n.t("hook.realm_gate.hits_label") + i18n.t("hook.realm_gate.hit_sep").join(
            i18n.t("hook.realm_gate.hit_item", field=h['field'], term=h['term'], source=_src_label(h['source'])) for h in shown)
        + ("…" if len(hits) > len(shown) else ""),
        i18n.t("hook.realm_gate.global_rewrite_rules"),
    ]
    if core:
        lines.append(i18n.t("hook.realm_gate.global_move_core"))
    else:
        lines.append(i18n.t("hook.realm_gate.global_move_project", root=root, landing=_suggest_landing(root, title, domain)))
    if all(h["source"] == LITERAL_SOURCE for h in hits):
        lines.append(i18n.t("hook.realm_gate.literal_hint"))
    lines += [i18n.t("hook.realm_gate.skip_gate_note"),
              f"[gate cwd={project_cwd}]"]
    return "\n".join(lines)


def _looks_like_project_root(d: Path) -> bool:
    """資料夾本身像一個專案根：底下有 .git／.svn／.hg、.claude、CLAUDE.md，或 .sln／package.json／pyproject.toml／*.csproj。"""
    try:
        if any((d / m).exists() for m in (".git", ".svn", ".hg", ".claude", "CLAUDE.md", "package.json", "pyproject.toml")):
            return True
        return any(d.glob("*.sln")) or any(d.glob("*.csproj"))
    except OSError:
        return False


def project_name_terms(root: Path) -> set:
    """Quote 去識別「替換用」的專案專名（比 project_terms 窄）。收：registry 的 known_project_names()、
    CLAUDE.md／Workspace_Map 成員表的名字、repo-paths 代號（人明確宣告為專案的）；頂層資料夾名只在該資料夾
    本身像專案根（_looks_like_project_root）時才收。純程式碼目錄（Server、scripts、docs…）不收，
    免得把原話裡的一般目錄名換成「某專案」讓事實走樣。仍套 _accept_term 與 _GENERIC_NAMES 排除。root 須為專案根。"""
    claude_names = _claude_top_names()
    out: set = set()

    def add(name: str) -> None:
        name = name.strip().rstrip("/\\")
        if _accept_term(name, claude_names) and name.lower() not in _GENERIC_NAMES:
            out.add(name)

    for name, _src, _ci in known_project_names():
        out.add(name)
    for rel in ("CLAUDE.md", "_AIDocs/Workspace_Map.md"):
        for name in _member_names_from_tables(root / rel):
            add(name)
    rp = _repo_paths_atom(root)
    if rp is not None:
        try:
            for code in _REPO_CODE_RE.findall(rp.read_text(encoding="utf-8-sig")):
                out.add("{" + code + "}")
        except OSError:
            pass
    try:
        for d in root.iterdir():
            if d.is_dir() and _looks_like_project_root(d):
                add(d.name)
    except OSError:
        pass
    return out


# 絕對路徑比對字串的尾巴：從第一個全形標點（，。、；：「」（）等）起、或句尾英文標點，都不算路徑
_PATH_TAIL_RE = re.compile(r"[\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65].*$|[.,;:!?]+$")


def deidentify_quote(text: str, *, cwd: Optional[str], layer: str) -> Tuple[Optional[str], str]:
    """去識別原話（Quote 自動／手動回填進根層 global 或組織層 org 卡片前用）。純函式：不印、不寫檔、不呼叫 degraded。

    回 (去識別後文字, "ok")，或 (None, 原因)；原因固定集合：
    - "bad_layer"：layer 不是 "global" 或 "org"
    - "empty"：輸入空，或去完只剩替換記號／不到 2 個字
    - "residual"：去完用 realm 閘同一套掃描器再掃一次仍命中（專案名／專案路徑／字面專案指涉）→ 寧可不填

    名單：registry（known_project_names／known_project_roots）＋ cwd 有專案根時的 project_name_terms
    （成員表、repo-paths 代號、像專案根的頂層資料夾；純程式碼目錄不收）與專案根底下的絕對路徑 ＋ PROJECT_LITERALS。
    替換與去完再掃都用這份，比 realm 閘的全頂層資料夾名單窄，避免把 Server 這類目錄名換掉讓原話走樣。
    泛詞排除沿用 _accept_term／_GENERIC_NAMES。
    替換：專案根底下絕對路徑 → 「<專案路徑>」，專案名與專案專名 → 「某專案」（不分大小寫、含連字號名、
    包在反引號或斜線裡也換），字面指涉 → 「某專案」。"""
    if layer not in ("global", "org"):
        return None, "bad_layer"
    if not text or not text.strip():
        return None, "empty"
    root = project_root_of(cwd)
    core = is_core_root(root)
    terms: Dict[str, str] = {} if core else {t: "" for t in project_name_terms(root)}
    roots = known_project_roots()
    if not core:
        roots = roots + [_norm_path(str(root))]
    # 名字 → 是否不分大小寫：registry 推導照它自己的旗標（手列短名只換原寫法），專案專名一律不分大小寫
    names: Dict[str, bool] = {n: ci for n, _s, ci in known_project_names()}
    for t in terms:
        names.setdefault(t, True)

    def _path(m: "re.Match") -> str:
        # 路徑後面緊接的全形標點與句尾英文標點不算路徑（「…/a.py，所以要改」只換路徑，後半句留著）
        raw = m.group(0)
        cut = _PATH_TAIL_RE.search(raw)
        path, tail = (raw[:cut.start()], raw[cut.start():]) if cut else (raw, "")
        cand = _norm_path(path)
        head = "<專案路徑>" if any(cand == r or cand.startswith(r + "/") for r in roots) else path
        return head + (_ABS_PATH_RE.sub(_path, tail) if tail else "")   # 尾巴裡還有路徑（「…，D:/…」）照樣處理

    out = _ABS_PATH_RE.sub(_path, text)
    for name in sorted(names, key=lambda n: -len(n)):
        out = _name_pattern(name, names[name]).sub("某專案", out)
    # 字面指涉：邊界與 _literal_in 同一套（英文前後不是英數底線；長的先換，"this repository" 不被 "this repo" 切開）
    for lit in sorted(PROJECT_LITERALS, key=lambda x: -len(x)):
        out = (re.sub(r"(?<![A-Za-z0-9_])" + re.escape(lit) + r"(?![A-Za-z0-9_])", "某專案", out, flags=re.IGNORECASE)
               if lit.isascii() else out.replace(lit, "某專案"))

    fields = {"knowledge": [out]}
    hits = [] if core else scan_texts(root, fields, terms)
    hits += scan_known_projects(fields)
    hits += [lit for lit in PROJECT_LITERALS if _literal_in(lit, out)]
    if hits:
        return None, "residual"
    rest = re.sub(r"某專案|<專案路徑>|\s", "", out)
    if len(rest) < 2:
        return None, "empty"
    return out, "ok"


# ─── 組織層（org）寫入閘與去專案細節─────────────────────────────────

def scrub_project_details(text: str) -> str:
    """去專案細節：已登記專案根底下的絕對路徑 → 「<專案路徑>」、專案名 → 「某專案」（包 anonymize_projects），
    再把字面「此專案／本專案／這個專案／這專案」改成「某專案」。給 candidate_global／org 改寫用。"""
    if not text:
        return text
    out = anonymize_projects(text)
    for lit in PROJECT_LITERALS:
        out = re.sub(r"\b" + re.escape(lit) + r"\b", "某專案", out, flags=re.IGNORECASE) if lit.isascii() else out.replace(lit, "某專案")
    return out


def check_org_write(text_or_fields, scope_reason: Optional[str] = None) -> List[str]:
    """組織層（scope=org）寫入前的範疇閘：內容含本機已登記專案名／專案根底下絕對路徑／字面專案指涉 → 回錯誤列
    （空列＝放行）。組織層給所有專案共用，專案細節要先 scrub（atom_io_cli action=scrub）再寫。
    接受純文字或 {title, triggers, knowledge, actions} 欄位 dict。scope_reason 見 literal_declared（規則 PROJECT_LITERAL_IS_HINT）。"""
    if isinstance(text_or_fields, dict):
        fields = text_or_fields
    else:
        fields = {"knowledge": [str(text_or_fields or "")]}
    hits = scan_known_projects(fields)
    for field_name, text in _iter_field_texts(fields):
        for lit in PROJECT_LITERALS:
            if _literal_in(lit, text):
                hits.append({"field": field_name, "term": lit, "source": LITERAL_SOURCE,
                             "excerpt": text.strip()[:80]})
    if not hits or literal_declared(hits, scope_reason, "org", str(fields.get("title") or "")):
        return []
    errors = [
        i18n.t("hook.realm_gate.org_rejected"),
    ]
    errors += [i18n.t("hook.realm_gate.org_hit", field=h['field'], term=h['term'], source=_src_label(h['source'])) for h in hits[:6]]
    errors.append(i18n.t("hook.realm_gate.org_rewrite"))
    if all(h["source"] == LITERAL_SOURCE for h in hits):
        errors.append(i18n.t("hook.realm_gate.literal_hint"))
    return errors
