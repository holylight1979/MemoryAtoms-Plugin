#!/usr/bin/env python3
"""atom-set-realm.py — 把還沒搬走的舊本地卡搬回核心範疇（本地區 realm=local 已退場，只出不進）

根層的卡只有兩個家：跨專案知識住 `memory/<範疇>/`，本人的住 personal。舊本地卡（`memory/_local/<domain>/`，
更早的舊位置 `_AIDocs/_atoms/<domain>/`）索引仍 global、Scope 仍 global，realm 由 index path 前綴推導、不存欄位。
開場遇到還有舊本地卡會印一行提示，照下面的指令一張一張搬，搬完跑 `sync-atom-index.py --rebuild`。

  set <slug> --to-core [--category Lv1[/Lv2]]  local → core（落 memory/<範疇>/；範疇經 core_write_target；
                                                `Failures/<主題>` 走失敗家族；寫入閘開後 --category 必填）
  set <slug> ... --dry-run                     只算路徑、不落檔、不建資料夾
  set <slug> --domain <路徑>                    拒絕：搬進本地區（core → local）已退場，回 retired=True 與正向通道說明

為何不用 atom-move.py：atom-move 刻意拒絕本地樹下的卡（守門導回本工具），本地樹 index path 只由本工具改，
防兩個寫者競爭翻轉 realm。本工具只搬實體檔（含 `.access.json` sidecar）+ 改 index path，Scope 一律不動。
搬移是純 path 搬移（slug 不變），Related 反向連結用 slug 引用，不斷。

sidecar 隨 .md 原子性搬：先搬 .md，sidecar 搬失敗則 rollback .md，
避免 confirmations/usefulness 計數歸零、晉升歷史飄移。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_CODE_ROOT = Path(__file__).resolve().parent.parent   # 程式碼根：lib.* 從本樹載
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

# CLAUDE_DIR＝使用者資料根（index path 的基準），和 lib 同一份；_CLAUDE_ROOT 是同一個值，搬移落點算相對路徑用
from lib.atom_locations import (  # noqa: E402
    CLAUDE_DIR, CLAUDE_DIR as _CLAUDE_ROOT, FAILURES_ROOT_NAME,
    GLOBAL_MEMORY_DIR, LOCAL_ATOMS_DIR, LEGACY_LOCAL_ATOMS_DIR,
    core_write_target, failures_write_target, is_local_realm_path, unclassified_error,
)
from lib.i18n import t  # noqa: E402
try:
    from lib.atom_taxonomy import core_categories as _core_categories  # noqa: E402
    from lib.atom_taxonomy import gate_enabled as _gate_enabled  # noqa: E402
except Exception:  # taxonomy 缺 → 閘視為關（flat 落點仍可用）
    _core_categories = None
    _gate_enabled = None
from lib.atom_io import write_index, _audit_log, _gen_audit_id  # noqa: E402
from lib.atom_index_json import load_atom_index_json  # noqa: E402
from lib.atom_access import access_sidecar_path, move_atom_pair, prune_empty_parents  # noqa: E402

_SOURCE = "tool:atom-set-realm"


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _find_index_entry(slug: str) -> Optional[Dict[str, Any]]:
    data = load_atom_index_json(GLOBAL_MEMORY_DIR)
    for a in data.get("atoms", []):
        if a.get("name") == slug:
            return a
    return None


def _locate_md(slug: str, index_path: str) -> Optional[Path]:
    """以 index path（相對 CLAUDE_DIR）優先定位；落空則 rglob memory/（含新本地樹）+ 舊本地樹 _AIDocs/_atoms/。"""
    if index_path:
        p = CLAUDE_DIR / index_path
        if p.exists():
            return p
    for root in (GLOBAL_MEMORY_DIR, LEGACY_LOCAL_ATOMS_DIR):
        if root.is_dir():
            for hit in root.rglob(f"{slug}.md"):
                return hit
    return None


def _local_root_of(md: Path) -> Path:
    """md 所在的本地樹根（舊位置 _AIDocs/_atoms 或新位置 memory/_local）：搬離後清空資料夾止於這一層。"""
    try:
        if LEGACY_LOCAL_ATOMS_DIR.resolve() in Path(md).resolve().parents:
            return LEGACY_LOCAL_ATOMS_DIR
    except OSError:
        pass
    return LOCAL_ATOMS_DIR


# sidecar-aware 原子搬移 helper 已上移到 lib.atom_access（atom-move / atom-set-realm 共用單一來源）：
#   access_sidecar_path / move_atom_pair / prune_empty_parents（行為不變，prune 的 stop 由 _local_root_of 決定）


def _read_scope(md: Path) -> str:
    """讀 .md frontmatter 的 Scope（搬移不改它，僅供回報/驗證 scope 仍 global）。"""
    try:
        text = md.read_text(encoding="utf-8-sig")
    except OSError:
        return "?"
    import re
    m = re.search(r"^-\s*Scope:\s*(.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else "?"


# ─── Core operation ───────────────────────────────────────────────────────────


def _core_landing(slug: str, category: Optional[str]) -> tuple:
    """--to-core 的落點：(dst_md, new_rel, error)。

    `category` 給了 → 經 core_write_target（Lv1 閉合清單、別名 snap、Lv2 自由）落
    memory/<Lv1>[/<Lv2>]/；`Failures/<主題>` 走 failures_write_target。沒給 → 寫入閘
    （taxonomy.gate_enabled）開時拒、關時落 memory/ 根（遷移期相容）。
    """
    raw = (category or "").strip().replace("\\", "/")
    if raw:
        head, _, rest = raw.partition("/")
        if head.casefold() == FAILURES_ROOT_NAME.casefold():
            t = failures_write_target(rest or None)
        else:
            t, err = core_write_target(raw, allow_new=False)
            if err:
                return (None, "", err)
        dst = Path(t["dir"]) / f"{slug}.md"
        return (dst, dst.relative_to(_CLAUDE_ROOT).as_posix(), None)
    gate_on = False
    if _gate_enabled is not None:
        try:
            gate_on = bool(_gate_enabled())
        except Exception:
            gate_on = False
    if gate_on:
        cats: List[str] = []
        if _core_categories is not None:
            try:
                cats = list(_core_categories())
            except Exception:
                cats = []
        return (None, "", unclassified_error(category, cats) + " (pass --category <Lv1[/Lv2]>)")
    dst = GLOBAL_MEMORY_DIR / f"{slug}.md"
    return (dst, f"memory/{slug}.md", None)


def set_realm(
    slug: str, *, domain: Optional[str] = None, to_core: bool = False,
    dry_run: bool = False, category: Optional[str] = None,
) -> Dict[str, Any]:
    """把舊本地卡搬回 core（to_core=True [category]）。回 {ok, ...}；已在 core 回 {ok:True, noop:True}。

    to_core=False（舊的 --domain：core → local，或本地區內換子分類）一律拒：回 {ok:False, retired:True, error}，
    error 是正向通道說明（記憶系統自身的知識 → memory/<cc-memory 範疇>，開發歷程 → _AIDocs/DevHistory/）。
    `domain` 留著收舊呼叫端（記憶伺服器回信的 realm_move）的參數，不再有作用。
    Scope 一律保持原值（必為 global），不修改 .md 的 Scope 行。範疇落點見 _core_landing。
    """
    if not to_core:
        return {"ok": False, "retired": True, "error": t("cli.atom_set_realm.domain_retired", slug=slug)}
    entry = _find_index_entry(slug)
    if not entry:
        return {"ok": False, "error": f"atom not in index: {slug}"}
    cur_path = entry.get("path", "")
    triggers: List[str] = entry.get("triggers", [])
    scope = entry.get("scope", "global")

    src_md = _locate_md(slug, cur_path)
    if not src_md or not src_md.exists():
        return {"ok": False, "error": f"atom .md not found on disk: {slug} (index path={cur_path})"}

    if not is_local_realm_path(cur_path):
        return {"ok": True, "noop": True, "msg": f"{slug} already core ({cur_path})"}
    dst_md, new_rel, err = _core_landing(slug, category)
    if err:
        return {"ok": False, "error": err}

    if dst_md.resolve() == src_md.resolve():
        return {"ok": True, "noop": True, "msg": f"{slug} already at {new_rel}"}
    if dst_md.exists():
        return {"ok": False, "error": f"target already exists: {dst_md}"}

    cur_scope_field = _read_scope(src_md)

    if dry_run:   # 落點只算路徑（core_write_target 不建資料夾）：預覽零副作用
        return {
            "ok": True, "dry_run": True, "slug": slug,
            "from": cur_path, "to": new_rel,
            "from_realm": "local", "to_realm": "core",
            "scope": scope, "scope_field": cur_scope_field,
            "sidecar": access_sidecar_path(src_md).exists(),
        }

    # 1) 實體檔 + sidecar 原子搬（move_atom_pair 落檔那一刻才建目的資料夾）
    try:
        sidecar_moved = move_atom_pair(src_md, dst_md)
    except OSError as e:
        return {"ok": False, "error": f"move failed: {e}"}

    # 2) 更新 index path（write_index → upsert，scope 強制 global、走 audit）
    res = write_index(GLOBAL_MEMORY_DIR, slug, new_rel, triggers, _SOURCE)
    if not res.ok:
        # rollback：.md + sidecar 搬回原處
        try:
            dst_md.rename(src_md)
            if sidecar_moved:
                access_sidecar_path(dst_md).rename(access_sidecar_path(src_md))
        except OSError:
            pass
        return {"ok": False, "error": f"index update failed: {res.error}"}

    # 3) 專屬 realm_move audit（可追溯 + 反向 undo 依據）
    _audit_log({
        "audit_id": _gen_audit_id(),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "op": "realm_move", "source": _SOURCE, "slug": slug,
        "from_path": cur_path, "to_path": new_rel,
        "from_realm": "local", "to_realm": "core",
        "sidecar_moved": sidecar_moved,
    })

    # 4) 搬離本地子夾後清空的階層目錄（best-effort，止於卡原本所在的本地樹根：memory/_local 或 _AIDocs/_atoms）
    prune_empty_parents(src_md.parent, _local_root_of(src_md))

    return {
        "ok": True, "slug": slug, "from": cur_path, "to": new_rel,
        "to_realm": "core", "scope": scope, "scope_field": cur_scope_field,
        "sidecar_moved": sidecar_moved, "md_path": str(dst_md),
    }


# ─── CLI ──────────────────────────────────────────────────────────────────────


def main() -> int:
    for stream in (sys.stdout, sys.stderr):   # 卡名多是中文：Windows 主控台預設編碼印不出來
        if hasattr(stream, "reconfigure") and (stream.encoding or "").lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Move a leftover local card (memory/_local/, retired) back to a core category")
    sub = p.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("set", help="Move a leftover local card to a core category (--to-core --category Lv1[/Lv2])")
    st.add_argument("atom", help="atom slug")
    st.add_argument("--domain", default=None, help=t("cli.atom_set_realm.domain_help"))
    st.add_argument("--to-core", action="store_true", help="move the leftover local card to memory/<category>/")
    st.add_argument("--category", default=None,
                    help=t("cli.atom_set_realm.category"))
    st.add_argument("--dry-run", action="store_true")
    st.set_defaults(func=lambda a: set_realm(
        a.atom, domain=a.domain, to_core=a.to_core, dry_run=a.dry_run, category=a.category,
    ))

    args = p.parse_args()
    result = args.func(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
