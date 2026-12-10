"""memory_layout.py — 記憶目錄根（某一層的 memory/ 這一層）可以放什麼：允許清單只在這裡。

做什麼：
  - allowed_root_names(layer, mem_root)：根層（資料根 memory/）或專案層（<專案>/.claude/memory/，組織層同）根下准放的名字（小寫）。
    根層＝taxonomy.json 的範疇資料夾＋ROOT_ONLY_*＋COMMON_*；專案層＝COMMON_*＋該專案 `<記憶根>/_meta/layout-allow.json`
    的 `{"names": [...]}`（只屬該專案的系統資料夾；根層不讀；檔不存在不出聲，壞檔 stderr 一行且不放行）。
  - memory_root_of(path)：path 落在哪一層的記憶根底下 → (記憶根, layer)；不在任何記憶樹裡回 None。
  - stray_entry(path)：path 在記憶根下、但它在根下那一段（第一段）不在允許清單 → 回那一段的名字，否則 None。
  - assert_memory_path_allowed(path)：程式自己寫檔前呼叫；不合法 stderr 一行、回 False（呼叫端就不寫）。
  - list_strays(mem_root, layer)：根下現有、不在清單的項目（健檢列紅用）。
  - pending_dir(mem_root, user)：人工待審類檔案的家（personal/auto/<user>/；本機萃取候選、併卡提案都放這）。
誰叫它：hooks/wg_core.check_memory_root_layout（PreToolUse）、lib/server_proxy、hooks/user-extract-worker（寫檔前）、
  tools/atom-health-check.py（報告）→ tools/health-weekly.py（列紅）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

try:
    from .project_root import claude_data_dir
except ImportError:  # 頂層模組載入（wg_core / CLI sys.path.insert）
    from project_root import claude_data_dir

LAYER_ROOT = "root"         # 資料根 memory/
LAYER_PROJECT = "project"   # <專案或組織層>/.claude/memory/

# 兩層都准放的（名字比對不分大小寫：Windows 檔名不分大小寫，專案層慣用小寫 failures/）
COMMON_DIRS = frozenset({
    "failures", "personal", "shared", "roles", "projects",
    "_meta", "_staging", "_distant", "_drafts", "_votes", "_pending_review", "_rejected", "_archived", "episodic",
})
COMMON_FILES = frozenset({"memory.md", "_atom_index.md", "_atom_index.json", "_atom_index.json.lock", ".gitignore", "_roles.md", "_merge_history.log"})   # .lock＝索引的寫鎖旁檔（lib/atom_index_json.index_lock），寫完可能留著、不進版控；_merge_history.log＝併卡紀錄（SPEC §10），tools/workflow-guardian-mcp/lib/funnel.js、tools/conflict-review.py、heal-review.py、atom-heal.py、memory-conflict-detector.py 往各層記憶根 append
# 只有根層准放的（範疇資料夾另由 taxonomy.json 給）。本地區 _local/ 與它的目錄檔 _local_catalog.md 已退場、不在清單：
# 沒有的機器建不出來（PreToolUse 閘），還留著的由健檢列紅追到搬走（開場另有一行怎麼搬）。
ROOT_ONLY_DIRS = frozenset({"_reference", "_vectordb", "_by_language", "templates", "wisdom",
                            "_heal_review"})   # 記憶自癒（tools/atom-heal.py）修不好、等人裁決的卡；只寫資料根
ROOT_ONLY_FILES = frozenset({"_index.md", "_promotion_audit.jsonl", "project-registry.json",
                             "_machine_index.json"})   # 不推根層的複本自己寫的卡的登記（lib/atom_index_json），不進版控

LAYOUT_ALLOW_REL = ("_meta", "layout-allow.json")   # 專案層自己的額外允許名單

PENDING_HOME = "personal/auto/<user>/"   # 給人看的訊息用


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def data_memory_dir() -> Path:
    return claude_data_dir() / "memory"


def _categories() -> List[str]:
    try:
        try:
            from .atom_taxonomy import core_categories
        except ImportError:
            from atom_taxonomy import core_categories
        return list(core_categories())
    except Exception as e:   # taxonomy 缺或壞：範疇資料夾判不出，照不在清單算（健檢會一起列紅，不靜默）
        _warn(f"taxonomy unavailable, category folders not on the allowlist: {type(e).__name__}: {e}")
        return []


def _project_extra_names(mem_root) -> set:
    """專案層記憶根的 _meta/layout-allow.json 的 names（小寫）；檔不存在回空；讀不到／壞檔／形狀不對 → _warn 一行、回空。"""
    f = Path(mem_root).joinpath(*LAYOUT_ALLOW_REL)
    if not f.is_file():
        return set()
    try:
        data = json.loads(f.read_text(encoding="utf-8-sig"))
        names = data["names"] if isinstance(data, dict) else None
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError('expected {"names": [str, ...]}')
        return {n.lower() for n in names if n}
    except (OSError, ValueError, KeyError) as e:
        _warn(f"ignored {f}: {type(e).__name__}: {e}")
        return set()


def allowed_root_names(layer: str, mem_root=None) -> frozenset:
    """layer 根下准放的名字（全小寫）。專案層給了 mem_root 就再加該專案 layout-allow.json 的名字；根層不讀。"""
    names = set(COMMON_DIRS | COMMON_FILES)
    if layer == LAYER_ROOT:
        names |= ROOT_ONLY_DIRS | ROOT_ONLY_FILES
        names |= {c.lower() for c in _categories()}
    elif mem_root is not None:
        names |= _project_extra_names(mem_root)
    return frozenset(names)


def memory_root_of(path) -> Optional[Tuple[Path, str]]:
    """path 落在哪一層的記憶根底下（含根本身）→ (記憶根, layer)；不在記憶樹裡回 None。
    根層＝資料根 memory/（插件版資料根不叫 .claude 也認）；其餘任一 `.claude/memory` 段＝專案層（組織層 repo 同）。"""
    p = Path(os.path.abspath(str(path)))
    data_mem = data_memory_dir()
    dn = _norm(data_mem)
    pn = _norm(p)
    if pn == dn or pn.startswith(dn + os.sep):
        return data_mem, LAYER_ROOT
    parts = p.parts
    low = [x.lower() for x in parts]
    for i in range(len(low) - 1):
        if low[i] == ".claude" and low[i + 1] == "memory":
            return Path(*parts[:i + 2]), LAYER_PROJECT
    return None


def stray_entry(path) -> Optional[str]:
    """path 在記憶根底下、根下那一段不在允許清單 → 回那一段；path 就是記憶根本身、或不在記憶樹 → None。"""
    hit = memory_root_of(path)
    if hit is None:
        return None
    root, layer = hit
    try:
        rel = Path(os.path.abspath(str(path))).relative_to(Path(os.path.abspath(str(root))))
    except ValueError:   # 大小寫或 8.3 短名不同：退回按段數切
        rel_parts = Path(os.path.abspath(str(path))).parts[len(Path(os.path.abspath(str(root))).parts):]
        rel = Path(*rel_parts) if rel_parts else Path()
    if not rel.parts:
        return None
    top = rel.parts[0]
    return None if top.lower() in allowed_root_names(layer, root) else top


def _warn(text: str) -> None:
    try:
        if sys.stderr:
            sys.stderr.write(f"[memory-layout] {text}\n")
    except (OSError, ValueError):
        pass


def assert_memory_path_allowed(path) -> bool:
    """程式寫檔前的閘：path 在記憶根底下但不在允許清單 → stderr 一行、回 False（呼叫端不寫）；其餘回 True。"""
    top = stray_entry(path)
    if top is None:
        return True
    _warn(f"refused to write {path}: '{top}' is not allowed in the memory root "
          f"(memory root holds only card folders and indexes; pending-review files go to {PENDING_HOME})")
    return False


def list_strays(mem_root, layer: Optional[str] = None) -> List[str]:
    """mem_root 底下現有、不在允許清單的項目名（排序）；目錄不在回 []。layer 沒給就照 memory_root_of 判。"""
    root = Path(mem_root)
    if not root.is_dir():
        return []
    if layer is None:
        hit = memory_root_of(root)
        layer = hit[1] if hit else LAYER_PROJECT
    allowed = allowed_root_names(layer, root)
    return sorted(e.name for e in root.iterdir() if e.name.lower() not in allowed)


def pending_dir(mem_root, user: str) -> Path:
    """人工待審類檔案（_pending.*.md）的家：<記憶根>/personal/auto/<user>/。"""
    return Path(mem_root) / "personal" / "auto" / user
