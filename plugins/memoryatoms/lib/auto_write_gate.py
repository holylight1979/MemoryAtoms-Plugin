"""auto_write_gate.py — 程式自動寫卡的寫入閘：落點層在不在、觸發詞乾不乾淨，一處判、各寫入點共用。

「程式自動寫的卡」＝來源是 hook:*／tool:*／server:*（lib/atom_spec.is_auto_write_source）：背景萃取、工具批量產卡、
記憶伺服器回信照做。手寫（mcp：對話裡的 atom_write）不經這裡。

做什麼：
  - auto_write_layer(cwd)：這個 cwd 的自動產物能落哪一層。
      LAYER_ROOT：cwd 在資料根、程式碼根或根層 worktree 底下（lib/realm_gate.is_core_root）→ 根層。
      LAYER_PROJECT：專案已有記憶層——<根>/.claude/memory/ 有 MEMORY.md、_atom_index.json 或 shared／roles／personal 其一
        （has_memory_layer），或根是宣告認領的（記憶層可能還沒同步下來）。
      LAYER_NONE：沒有（家目錄、沒專案標記的資料夾、還沒初始化記憶的專案）→ 自動路徑不寫，也不退回根層。
  - check(source, ...)：自動來源的 create 先過兩道，replace 只過觸發詞那道：
      落點層要在（沒有 → blocked=BLOCKED_NO_LAYER，stderr 印 no_layer_line 一行）；
      觸發詞過 lib/atom_spec.screen_auto_triggers（日常字、別張卡名拿掉，stderr 一行列出；全被拿掉 → blocked=BLOCKED_TRIGGERS）。
    非自動來源、其餘 mode 原樣放行。
誰叫它：lib/atom_io.write_atom（每一筆寫卡都問；手寫原樣放行）、hooks/extract-worker.py（失敗紀錄不經 write_atom、收尾萃取先判再寫）、
  hooks/user-extract-worker.py（定位、分類之前先判層）、lib/server_proxy.py（候選卡照做，先判再寫）。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, List, Optional, Set, Tuple

try:
    from .atom_spec import ATOM_INDEX_JSON, MEMORY_INDEX, SCOPE_DIR_NAMES, is_auto_write_source, screen_auto_triggers
    from .project_root import DECLARED_KINDS, claude_data_dir, resolve_project_root
    from . import i18n
except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
    from atom_spec import ATOM_INDEX_JSON, MEMORY_INDEX, SCOPE_DIR_NAMES, is_auto_write_source, screen_auto_triggers
    from project_root import DECLARED_KINDS, claude_data_dir, resolve_project_root
    import i18n

LAYER_ROOT = "root"
LAYER_PROJECT = "project"
LAYER_NONE = "none"

BLOCKED_NO_LAYER = "no_project_memory"   # WriteResult.extra["blocked"] 同字
BLOCKED_TRIGGERS = "auto_triggers"


@dataclass
class Verdict:
    ok: bool
    triggers: List[str]                                   # 篩過的觸發詞：ok 時拿這份寫
    dropped: List[Tuple[str, str]] = field(default_factory=list)
    blocked: str = ""                                     # "" | BLOCKED_NO_LAYER | BLOCKED_TRIGGERS
    error: str = ""


_CODE_ROOT = Path(__file__).resolve().parents[1]   # 程式碼根（本檔所在的樹）


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _under(p: Path, root: Path) -> bool:
    try:
        r = root.resolve()
    except OSError:
        return False
    return p == r or r in p.parents


def _is_core(path: Path) -> bool:
    """path（已 resolve）在根層：資料根（呼叫當下的 WG_CLAUDE_DIR／~/.claude）或程式碼根底下，或資料根 repo 的 worktree（lib/realm_gate.is_core_root）。"""
    if _under(path, claude_data_dir()) or _under(path, _CODE_ROOT):
        return True
    try:
        from .realm_gate import is_core_root
    except ImportError:
        from realm_gate import is_core_root
    return is_core_root(path)


def has_memory_layer(root: Path) -> bool:
    """<root>/.claude/memory/ 算不算建好的記憶層：有 MEMORY.md 或 _atom_index.json，或 shared／roles／personal 其一
    （同 hooks/wg_core.get_project_memory_dir 的認法，另認索引檔）。空的 .claude/memory/ 不算。
    注意：定位卡片（lib/atom_io.locate_atom）會沿路建 shared／personal 這些資料夾——自動路徑要在定位之前判層。"""
    mem = Path(root) / ".claude" / "memory"
    try:
        return ((mem / MEMORY_INDEX).is_file() or (mem / ATOM_INDEX_JSON).is_file()
                or any((mem / d).is_dir() for d in SCOPE_DIR_NAMES))
    except OSError:
        return False


def auto_write_layer(cwd: Optional[str]) -> Tuple[str, Optional[Path]]:
    """→ (LAYER_ROOT | LAYER_PROJECT | LAYER_NONE, 專案根)；根層回 (LAYER_ROOT, None)，沒專案可指回 (LAYER_NONE, None)。"""
    if not cwd:
        return LAYER_NONE, None
    try:
        here = Path(cwd).resolve()
    except (OSError, ValueError):
        return LAYER_NONE, None
    if _is_core(here):
        return LAYER_ROOT, None
    try:
        res = resolve_project_root(str(here))
    except OSError:
        return LAYER_NONE, None
    try:
        root = Path(res.path).resolve() if res.path else here
    except OSError:
        return LAYER_NONE, None
    if _is_core(root):
        return LAYER_ROOT, None
    # 家目錄底下的 .claude/memory 是資料根那一層，不是專案層；家目錄本身也不是專案
    if _same(root, Path.home()) or _same(root / ".claude" / "memory", claude_data_dir() / "memory"):
        return LAYER_NONE, root
    if res.claimed_by in DECLARED_KINDS or has_memory_layer(root):
        return LAYER_PROJECT, root
    return LAYER_NONE, root


def no_layer_line(source: str, where: Any) -> str:
    """沒記憶層、自動產物不寫時給人看的那一行。"""
    return i18n.t("hook.auto_write_gate.no_project_memory", source=source, where=where or "?")


def layer_card_names(project_cwd: Optional[str]) -> Set[str]:
    """這次寫卡看得到的卡名：根層索引＋（cwd 在有記憶層的專案時）專案層索引。讀不到的索引當空。"""
    try:
        from .atom_index_json import load_atom_index_json
    except ImportError:
        from atom_index_json import load_atom_index_json
    dirs = [claude_data_dir() / "memory"]
    kind, root = auto_write_layer(project_cwd)
    if kind == LAYER_PROJECT and root is not None:
        dirs.append(root / ".claude" / "memory")
    names: Set[str] = set()
    for d in dirs:
        for row in load_atom_index_json(Path(d)).get("atoms") or []:
            if isinstance(row, dict) and row.get("name"):
                names.add(str(row["name"]))
    return names


def check(source: str, *, mode: str, title: str, triggers: Iterable[Any],
          project_cwd: Optional[str], scope: Optional[str] = None,
          card_names: Optional[Iterable[str]] = None) -> Verdict:
    """自動來源寫卡前的閘。card_names 沒給就讀索引（layer_card_names）。擋下時 stderr 已印一行。
    沒給 project_cwd 又指名 scope=global：呼叫端明寫根層（沒有 session 的工具，例如掃表工具的根層卡），不判層；
    其餘沒給 project_cwd 的 create 判不出是哪個專案 → 當沒有記憶層。"""
    trig = [str(t) for t in (triggers or [])]
    if not is_auto_write_source(source) or mode not in ("create", "replace"):
        return Verdict(ok=True, triggers=trig)
    if mode == "create" and (project_cwd or scope != "global"):
        kind, root = auto_write_layer(project_cwd)
        if kind == LAYER_NONE:
            line = no_layer_line(source, root or project_cwd)
            print(line, file=sys.stderr)
            return Verdict(ok=False, triggers=trig, blocked=BLOCKED_NO_LAYER, error=line)
    names = layer_card_names(project_cwd) if card_names is None else card_names
    kept, dropped = screen_auto_triggers(trig, title=title, card_names=names)
    if dropped:
        sep = i18n.t("hook.sensitive_gate.list_sep")
        print(i18n.t("hook.auto_write_gate.triggers_dropped", source=source, title=title,
                     terms=sep.join(t for t, _why in dropped)), file=sys.stderr)
    if not kept:
        err = i18n.t("hook.auto_write_gate.no_triggers_left", source=source, title=title)
        return Verdict(ok=False, triggers=kept, dropped=dropped, blocked=BLOCKED_TRIGGERS, error=err)
    return Verdict(ok=True, triggers=kept, dropped=dropped)
