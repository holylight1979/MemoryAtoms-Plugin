#!/usr/bin/env python3
"""atom-move.py — 原子搬遷工具（V5 SoT-correct：動 _atom_index.json + 搬 sidecar）

子命令：
  move      — 把 atom 搬到目標資料夾（同 index-root 改分類 / 跨 root 換層級），完整同步 JSON SoT
  reconcile — atom 已被手動搬到 --at，掃描修正 JSON 索引與跨層反向連結

契約：
  - 唯一機器索引源是各 memory-root 的 `_atom_index.json`（非 per-folder `_ATOM_INDEX.md`）。
    改 path 一律走 lib.atom_index_json.upsert_atom/delete_atom（自動重生 `_ATOM_INDEX.md` 鏡像）。
  - `.md` 與 `.access.json` sidecar 原子性同搬（lib.atom_access.move_atom_pair；計數不歸零）。
  - 子資料夾不再被誤當 memory root：以 find_index_dir 上溯到擁有 `_atom_index.json` 的根，
    JSON path 一律相對 index_dir.parent（對拍 atom_io 的 index_root=base.parent）。
  - 落本地樹（local realm：`memory/_local/`、相容期舊位置 `_AIDocs/_atoms/`）/ 舊址 `_AIDocs/Failures/`
    （feedback，title 路由）的 atom 由專屬路由器管，本工具拒絕搬移（來源與目標都查）、導引到 atom-set-realm.py / title 前綴路由。
    `memory/Failures/<主題>/` 與 `memory/<範疇>/` 在 memory 樹內，是合法的搬移目標；
    全域 memory/ 下的目標資料夾經 core_target_gate（taxonomy Lv1 閉合清單、別名 snap；
    `memory/` 根平鋪只在 taxonomy.gate_enabled=false 時放行）。
  - 搬移後跑 validate_index 自驗；有 error → exit 2。

層序規則（跨 root inbound ref）：
  global (最高) > project (子層)
  - up-ref  (project → global): 合法保留
  - down-ref (global  → project): 違規移除
  - sibling  (projectA → projectB): 警告回報，不自動處理
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_CODE_ROOT = Path(__file__).resolve().parent.parent   # 程式碼根：lib.* 與兄弟工具從本樹載
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))
from lib.project_root import claude_data_dir, vector_service_port  # noqa: E402
from lib.wg_platform import no_window_flags  # noqa: E402
from lib.i18n import t  # noqa: E402

CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法
GLOBAL_MEMORY = CLAUDE_DIR / "memory"
REGISTRY_PATH = GLOBAL_MEMORY / "project-registry.json"
ATOM_INDEX_JSON = "_atom_index.json"
SKIP_PREFIXES = ("_",)

from lib.atom_index_json import (  # noqa: E402
    load_atom_index_json, upsert_atom, delete_atom, validate_index,
    find_index_dir as _lib_find_index_dir,
)
from lib.atom_access import (  # noqa: E402
    move_atom_pair, access_sidecar_path, prune_empty_parents,
)
from lib.atom_io import write_raw, edit_metadata, emit_written, _audit_log, _gen_audit_id, same_user  # noqa: E402
from lib.identity import current_user  # noqa: E402
from lib.realm_gate import check_global_write  # noqa: E402
from lib.sensitive_gate import SECRET_DIR_NAME  # noqa: E402
from lib.atom_spec import find_aka_line, find_related_line, slugify, split_related  # noqa: E402
from lib.atom_locations import (  # noqa: E402
    FAILURES_ROOT_NAME, core_write_target, unclassified_error, validate_category_path,
)
try:
    from lib.atom_taxonomy import core_categories, gate_enabled  # noqa: E402
except Exception:  # taxonomy 缺 → 閘視為關
    def gate_enabled() -> bool:  # type: ignore[misc]
        return False

    def core_categories():  # type: ignore[misc]
        return []

_SOURCE = "tool:atom-move"


def _fail(msg: str):
    print(f"ERROR {msg}", file=sys.stderr)
    sys.exit(1)


def _audit(op: str, **extra: Any) -> None:
    entry = {
        "audit_id": _gen_audit_id(),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "op": op, "source": _SOURCE,
    }
    entry.update(extra)
    _audit_log(entry)


# ─── frontmatter / Related 解析（跨 root reconcile 用） ───────────────────────


def parse_frontmatter(path: Path) -> Dict[str, str]:
    text = path.read_text(encoding="utf-8")
    fm: Dict[str, str] = {}
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end > 0:
            for line in text[4:end].splitlines():
                m = re.match(r"([A-Za-z_-]+):\s*(.*)", line)
                if m:
                    fm[m.group(1)] = m.group(2).strip()
            return fm
    for line in text.splitlines():
        m = re.match(r"^- ([A-Za-z_-]+):\s*(.*)", line)
        if m:
            fm[m.group(1)] = m.group(2).strip()
        elif line.startswith("## "):
            break
    return fm


def get_related(fm: Dict[str, str]) -> List[str]:
    raw = fm.get("Related", "") or fm.get("related", "")
    if not raw or raw.strip() in ("(none)", "—", ""):
        return []
    return [r.strip() for r in raw.split(",") if r.strip()]


def triggers_from_md(md: Path) -> List[str]:
    fm = parse_frontmatter(md)
    raw = fm.get("Trigger", "") or fm.get("trigger", "")
    return [t.strip() for t in raw.split(",") if t.strip()]


def iter_atoms(root: Path):
    if not root.is_dir():
        return
    for p in root.rglob("*.md"):
        if p.name.startswith(SKIP_PREFIXES) or p.name in ("MEMORY.md",):
            continue
        yield p


# ─── index-root / path 解析（修「子夾誤當 root」） ────────────────────────────


def find_index_dir(path: Path) -> Optional[Path]:
    """上溯最近含 `_atom_index.json` 的祖先 = index_dir（單一實作在 lib.atom_index_json）。

    子夾沒有自己的索引，須上溯到擁有 `_atom_index.json` 的 memory-root
    （global=~/.claude/memory；project=專案/.claude/memory）。
    """
    return _lib_find_index_dir(path)


def rel_path_for(moved_md: Path, index_dir: Path) -> str:
    """JSON path 欄位 = 檔案相對 index_dir.parent（global→相對 ~/.claude；project→相對 專案/.claude）。

    對拍 lib.atom_io._resolve_target 的 index_root=base.parent 慣例（純路徑運算，不需檔已存在）。
    """
    return Path(moved_md).resolve(strict=False).relative_to(
        Path(index_dir).parent.resolve()
    ).as_posix()


def is_global_index(index_dir: Path) -> bool:
    try:
        return Path(index_dir).resolve() == GLOBAL_MEMORY.resolve()
    except OSError:
        return False


# 受管區：本地樹（新位置 memory/_local 在 memory 樹內、相容期舊位置 _AIDocs/_atoms）由 atom-set-realm 獨佔，
# 不擋的話本地卡會被直接搬進核心範疇、不留 realm_move 帳；舊址 _AIDocs/Failures 由 title 前綴路由。
# memory/Failures/<主題>/ 不是受管區，由本工具正常搬（改分類）。
_SPECIAL_REALM_MARKERS = (
    ("memory/_local", t("cli.atom_move.marker_local_realm")),
    ("_AIDocs/_atoms", t("cli.atom_move.marker_local_realm")),
    ("_AIDocs/Failures", t("cli.atom_move.marker_old_failures")),
)


def special_realm_reason(p: Path) -> Optional[str]:
    """p 落在 local-realm / failures 受管目錄 → 回拒絕原因字串，否則 None。"""
    s = Path(p).resolve(strict=False).as_posix() + "/"
    for marker, reason in _SPECIAL_REALM_MARKERS:
        if f"/{marker}/" in s:
            return reason
    return None


def personal_owner(to_dir: Path, memory_root: Path) -> Optional[str]:
    """目標在某記憶根的 personal/<u>/（或 personal/auto/<u>/）底下 → 回 u；不在 personal 樹回 None。"""
    try:
        rel = Path(to_dir).resolve(strict=False).relative_to(Path(memory_root).resolve(strict=False))
    except ValueError:
        return None
    segs = [s for s in rel.as_posix().split("/") if s and s != "."]
    if segs[:1] != ["personal"] or len(segs) < 2:
        return None
    if segs[1] == "auto":
        return segs[2] if len(segs) >= 3 else None
    return segs[1]


def realm_gate_for_move(src_md: Path, scope_reason: Optional[str]) -> None:
    """搬進根層（global 範疇樹、本人跨專案 personal）前跑寫卡同一道專案名掃描（lib/realm_gate.check_global_write）；
    專名以來源卡所在專案推導。命中就 _fail；scope_reason 對字面「此專案」的放行規則同 atom_write。"""
    try:
        text = src_md.read_text(encoding="utf-8-sig")
    except OSError as e:
        _fail(f"cannot read source for realm gate: {e}")
    # 跟 atom_write 掃同一批欄位：標題、Trigger、正文段落；檔頭其他欄（Source、Quote、Related…）不掃
    header, _sep, body = text.partition("\n## ")
    title = next((ln[2:].strip() for ln in header.splitlines() if ln.startswith("# ")), src_md.stem)
    trigger = next((ln.split(":", 1)[1].strip() for ln in header.splitlines() if ln.startswith("- Trigger:")), "")
    err = check_global_write(str(src_md.parent), title=title, triggers=[trigger], knowledge=[body],
                             scope_reason=scope_reason)
    if err:
        _fail(err)


def core_target_gate(to_dir: Path, dst_index: Path, *, dry_run: bool,
                     src_md: Optional[Path] = None, scope_reason: Optional[str] = None) -> tuple:
    """全域 memory/ 樹內的目標資料夾必須是合法範疇：回 (canon_to_dir, note)。

    - `memory/Failures[/<主題>]`：失敗家族 Lv1，名稱經 validate_category_path 放行。
    - `memory/<Lv1>[/<Lv2>]`：經 core_write_target（taxonomy Lv1 閉合清單、別名／大小寫 snap
      回正名、Lv2 對既有兄弟 snap）；snap 後的資料夾可能與輸入不同，以回傳值為準。
    - `memory/personal/<user>[/secret]`：個人層沒有範疇清單，直接放行（寫錯地方的卡要搬得進 secret/）。
    - `memory/` 根（無範疇段）：寫入閘（taxonomy.gate_enabled）開 → 拒；關 → 放行（遷移期）。
    專案層 index（非全域）不在本閘範圍，原樣回傳。
    兩道跟 atom_write 同判法的閘（任何 index 都跑第一道）：
    - 目標是 personal/<u>/ 而 u 不是本人 → 拒（personal 只給本人注入）。
    - 全域樹內、不是 secret/ 的目標 → 來源卡過專案名掃描（src_md 給了才跑）。
    """
    owner = personal_owner(to_dir, dst_index)
    if owner is not None and not same_user(owner, current_user()):
        _fail(t("hook.atom_io.personal_not_self", current=current_user(), user=owner))
    if not is_global_index(dst_index):
        return to_dir, None
    try:
        rel = Path(to_dir).resolve(strict=False).relative_to(GLOBAL_MEMORY.resolve())
    except ValueError:
        return to_dir, None
    segs = [s for s in rel.as_posix().split("/") if s and s != "."]
    into_secret = segs[:1] == ["personal"] and segs[2:3] == [SECRET_DIR_NAME]
    if src_md is not None and not into_secret:
        realm_gate_for_move(src_md, scope_reason)
    if segs[:1] == ["personal"] and len(segs) >= 2:
        if not dry_run:
            Path(to_dir).mkdir(parents=True, exist_ok=True)
        return to_dir, None
    if not segs:
        if gate_enabled():
            try:
                cats = core_categories()
            except Exception:
                cats = []
            _fail(unclassified_error(None, cats) + t("cli.atom_move.to_hint"))
        return to_dir, t("cli.atom_move.flat_root_allowed")
    if segs[0].casefold() == FAILURES_ROOT_NAME.casefold():
        ok_segs, err = validate_category_path("/".join(segs))
        if err or not ok_segs or ok_segs[0] != FAILURES_ROOT_NAME:
            _fail(t("cli.atom_move.failures_target_invalid", detail=repr(err or rel.as_posix()), root=FAILURES_ROOT_NAME))
        return GLOBAL_MEMORY.joinpath(*ok_segs), None
    target, err = core_write_target("/".join(segs), allow_new=False)
    if err:
        _fail(f"target category rejected: {err}")
    canon_dir = Path(target["dir"])   # core_write_target 只算路徑、不建資料夾（真搬時 move_atom_pair 才建）：dry-run 零副作用
    note = None
    if canon_dir.resolve(strict=False) != Path(to_dir).resolve(strict=False):
        note = f"target snapped to canonical category dir: {canon_dir}"
    return canon_dir, note


# ─── 搬移後的同步：檔頭 Scope / 目錄重生 / 既有錯誤分離 ───────────────────────

_SCOPE_LINE_RE = re.compile(r"^- Scope:\s*(.+?)\s*$", re.MULTILINE)


def sync_scope_header(md: Path, scope: str) -> bool:
    """atom 檔頭 `- Scope:` 與索引 scope 對齊（走 write_raw funnel）。回是否實際改動。"""
    try:
        text = md.read_text(encoding="utf-8-sig")
    except OSError:
        return False
    m = _SCOPE_LINE_RE.search(text)
    if not m or m.group(1) == scope:
        return False
    new_text = text[:m.start()] + f"- Scope: {scope}" + text[m.end():]
    res = write_raw(md, new_text, source=_SOURCE, op="atom_move_scope")
    return bool(getattr(res, "ok", False))


def catalog_sync(index_dir: Path) -> Dict[str, Any]:
    """重生成該 memory root 的目錄：全域 → MEMORY.md + 各層 _INDEX.md；專案 → MEMORY.md
    的 atom-catalog 區塊（tools/sync-memory-index.py --write）。回 {ok, error?}。"""
    script = _CODE_ROOT / "tools" / "sync-memory-index.py"
    if not script.exists():
        return {"ok": False, "error": f"missing {script}"}
    argv = [sys.executable, str(script), "--write"]
    if not is_global_index(index_dir):
        argv += ["--memory-dir", str(index_dir)]
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", cwd=str(_CODE_ROOT), timeout=120,
                            creationflags=no_window_flags())
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}
    if cp.returncode != 0:
        return {"ok": False, "error": (cp.stderr or cp.stdout).strip()[-300:]}
    return {"ok": True}


def split_validate(baseline: List[str], after: List[str]) -> tuple:
    """(本次新增的錯誤, 搬移前就存在的錯誤)。exit code 只看前者。"""
    base = set(baseline)
    return [e for e in after if e not in base], [e for e in after if e in base]


def find_entry(index_dir: Path, slug: str) -> Optional[Dict[str, Any]]:
    for a in load_atom_index_json(index_dir).get("atoms", []):
        if a.get("name") == slug:
            return a
    return None


def locate_md(index_dir: Path, slug: str, entry: Optional[Dict[str, Any]]) -> Optional[Path]:
    """以 JSON path（相對 index_dir.parent）優先定位；落空則 rglob index_dir。"""
    if entry and entry.get("path"):
        p = Path(index_dir).parent / entry["path"]
        if p.exists():
            return p
    for hit in Path(index_dir).rglob(f"{slug}.md"):
        return hit
    return None


def discover_project_roots() -> List[Path]:
    roots: set = set()
    if REGISTRY_PATH.exists():
        try:
            reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
            for _, info in reg.get("projects", {}).items():
                pr = Path(info.get("root", ""))
                mem = pr / ".claude" / "memory"
                if mem.is_dir():
                    roots.add(mem.resolve())
        except (json.JSONDecodeError, OSError):
            pass
    legacy = CLAUDE_DIR / "projects"
    if legacy.is_dir():
        for pd in legacy.iterdir():
            mem = pd / "memory"
            if mem.is_dir():
                try:
                    roots.add(mem.resolve())
                except OSError:
                    pass
    return [Path(r) for r in roots]


def all_index_dirs() -> List[Path]:
    out, seen = [], set()
    for d in [GLOBAL_MEMORY, *discover_project_roots()]:
        try:
            key = d.resolve()
        except OSError:
            key = d
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


# ─── 跨 root 反向連結層序 ─────────────────────────────────────────────────────


def remove_inbound_ref(atom_path: Path, slug: str) -> bool:
    """從 atom_path 的 `- Related:` 移除 slug（走 write_raw funnel）。回是否實際改動。"""
    text = atom_path.read_text(encoding="utf-8")
    m = find_related_line(text)
    if not m:
        return False
    items = split_related(m.group(1))
    new_items = [i for i in items if i != slug]
    if len(new_items) == len(items):
        return False
    new_line = f"- Related: {', '.join(new_items) if new_items else '(none)'}"
    text = text[:m.start()] + new_line + text[m.end():]
    res = write_raw(atom_path, text, source=_SOURCE, op="atom_move_related")
    return bool(getattr(res, "ok", False))


def reconcile_inbound_refs(slug: str, target_index: Path, dry_run: bool) -> List[str]:
    """跨 root 搬移後：清其他 root 的 stale JSON 條目 + 套 Related 反向連結層序規則。

    V5 single-index：atom 只該住一處索引；其他 root 若有同 slug 條目即 stale，清除。
    Related 用 slug 引用（非 path）→ slug 不變、連結不斷；只需處理 down-ref 違規與 sibling 警告。
    """
    warnings: List[str] = []
    target_is_global = is_global_index(target_index)
    try:
        target_resolved = Path(target_index).resolve()
    except OSError:
        target_resolved = Path(target_index)
    for root in all_index_dirs():
        try:
            if root.resolve() == target_resolved:
                continue
        except OSError:
            continue
        if not root.is_dir():
            continue
        if find_entry(root, slug):
            if not dry_run:
                delete_atom(root, slug)
            warnings.append(f"stale index entry {'would be ' if dry_run else ''}removed: {root / ATOM_INDEX_JSON}")
        root_is_global = is_global_index(root)
        for hit in iter_atoms(root):
            if slug not in get_related(parse_frontmatter(hit)):
                continue
            if root_is_global and not target_is_global:
                if dry_run:
                    warnings.append(f"down-ref would remove: {hit}")
                elif remove_inbound_ref(hit, slug):
                    warnings.append(f"down-ref removed: {hit}")
            elif not root_is_global and not target_is_global:
                warnings.append(f"sibling ref (manual review): {hit} → {slug}")
            # up-ref / same-layer：合法保留，不回報
    return warnings


# ─── 子命令 ───────────────────────────────────────────────────────────────────


def reindex_local_vector() -> None:
    """搬完請本機向量服務做一次增量重建，向量庫裡那張卡的層標籤才跟著新位置。
    本機向量關著（接記憶伺服器的機器）或服務沒在跑（沒有 workflow/vector_ready.flag）→ 什麼都不做；
    失敗 fail-open：stderr 一行，不影響搬卡結果。判法同 hooks/wg_atoms_vector.local_vector_on。"""
    try:
        workflow = CLAUDE_DIR / "workflow"
        vs: Dict[str, Any] = {}
        for name in ("config.json", "config.local.json"):   # 本機檔同鍵蓋過
            try:
                section = json.loads((workflow / name).read_text(encoding="utf-8")).get("vector_search")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(section, dict):
                vs.update(section)
        from lib.server_config import client_vector_on, server_configured
        if server_configured():
            from lib.server_proxy import ServerProxy
            on = ServerProxy.from_config().local_vector_on(vs)
        else:
            on = client_vector_on(vs, True)
        if not on or not (workflow / "vector_ready.flag").exists():
            return
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{vector_service_port()}/index/incremental",
            data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=3).close()
    except Exception as e:  # noqa: BLE001 — 重建是搬卡的附帶動作，失敗不翻搬卡結果
        print(f"[atom-move] vector reindex skipped: {e}", file=sys.stderr)


def cmd_move(args):
    slug = args.atom
    from_dir = Path(args.src)
    to_dir = Path(args.to)

    src_index = find_index_dir(from_dir)
    if not src_index:
        _fail(f"no {ATOM_INDEX_JSON} at/above --from: {from_dir}")
    dst_index = find_index_dir(to_dir)
    if not dst_index:
        _fail(f"no {ATOM_INDEX_JSON} at/above --to: {to_dir}")

    entry = find_entry(src_index, slug)
    src_md = locate_md(src_index, slug, entry)
    if not src_md or not src_md.exists():
        _fail(f"atom '{slug}' not found under {src_index}")

    for p, lbl in ((src_md, "source"), (to_dir, "target")):
        reason = special_realm_reason(p)
        if reason:
            _fail(t("cli.atom_move.managed_dir_target", lbl=lbl, reason=reason))

    to_dir, gate_note = core_target_gate(to_dir, dst_index, dry_run=args.dry_run,
                                         src_md=src_md, scope_reason=args.scope_reason)

    dst_md = to_dir / src_md.name
    if dst_md.resolve(strict=False) == src_md.resolve():
        print(json.dumps({"ok": True, "noop": True, "msg": t("cli.atom_move.already_there", slug=slug, dir=to_dir)}, ensure_ascii=False))
        return
    if dst_md.exists():
        _fail(f"target already exists: {dst_md}")

    triggers = (entry or {}).get("triggers") or triggers_from_md(src_md)
    cur_scope = (entry or {}).get("scope", "global")
    same_root = src_index.resolve() == dst_index.resolve()
    # scope 一律沿用索引既有值（含 cross-root）；變更須呼叫端以 --scope 明確指定。
    new_scope = args.scope or cur_scope
    new_rel = rel_path_for(dst_md, dst_index)
    # 搬移前的索引錯誤基線：搬完只對「新增的錯誤」exit 2，既有的另欄回報（不混談）。
    baseline_errs = validate_index(dst_index) + ([] if same_root else validate_index(src_index))

    if args.dry_run:
        report = {
            "mode": "DRY-RUN", "slug": slug, "same_root": same_root,
            "from": str(src_md), "to": str(dst_md), "new_rel": new_rel,
            "scope": new_scope, "scope_changed": new_scope != cur_scope,
            "sidecar": access_sidecar_path(src_md).exists(),
        }
        if not same_root and not args.scope:
            report["warn_scope"] = t("cli.atom_move.warn_scope", scope=cur_scope)
        if gate_note:
            report["note"] = gate_note
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    # 1) 實體搬（.md + sidecar 原子）
    try:
        sidecar_moved = move_atom_pair(src_md, dst_md)
    except OSError as e:
        _fail(f"move failed: {e}")

    # 2) JSON SoT（失敗 → rollback 實體檔）
    try:
        if same_root:
            upsert_atom(dst_index, slug, new_rel, triggers, scope=new_scope)
        else:
            delete_atom(src_index, slug)
            upsert_atom(dst_index, slug, new_rel, triggers, scope=new_scope)
    except Exception as e:  # noqa: BLE001 — 任何索引失敗都要 rollback 實體
        try:
            shutil.move(str(dst_md), str(src_md))   # shutil.move：跨磁碟機也能搬（Path.rename 跨碟會 WinError 17）
            if sidecar_moved:
                shutil.move(str(access_sidecar_path(dst_md)), str(access_sidecar_path(src_md)))
        except OSError:
            pass
        _fail(t("cli.atom_move.index_update_failed", error=e))

    _audit("atom_move", slug=slug, from_path=str(src_md), to_path=new_rel,
           same_root=same_root, scope=new_scope, sidecar_moved=sidecar_moved)
    emit_written("move", dst_md, scope=new_scope)   # 插件點 AtomIo.written：實體檔與索引都搬好了

    warnings = reconcile_inbound_refs(slug, dst_index, dry_run=False) if not same_root else []

    prune_empty_parents(src_md.parent, src_index)

    # 檔頭 `- Scope:` 跟索引 scope 對齊（跨 root 換層時檔頭常還是舊層）
    header_synced = sync_scope_header(dst_md, new_scope)

    # 目錄重生：目的 root 一定跑；跨 root 時來源 root 也跑（計數 / _INDEX.md 都變了）
    sync: Dict[str, Any] = {"dst": catalog_sync(dst_index)}
    if not same_root:
        sync["src"] = catalog_sync(src_index)

    after = validate_index(dst_index) + ([] if same_root else validate_index(src_index))
    new_errs, preexisting = split_validate(baseline_errs, after)

    report = {
        "mode": "APPLIED", "slug": slug, "same_root": same_root,
        "from": str(src_md), "to_rel": new_rel, "scope": new_scope,
        "scope_changed": new_scope != cur_scope,
        "scope_header_synced": header_synced,
        "sidecar_moved": sidecar_moved, "warnings": warnings,
        "catalog_sync": sync,
        "validate_errors": new_errs,                 # 本次搬移造成的（exit 2）
        "index_preexisting_issues": preexisting,     # 搬移前就有的（只回報）
    }
    if gate_note:
        report["note"] = gate_note
    print(json.dumps(report, ensure_ascii=False, indent=2))
    reindex_local_vector()
    if new_errs:
        sys.exit(2)


def cmd_reconcile(args):
    slug = args.atom
    at_dir = Path(args.at)
    index_dir = find_index_dir(at_dir)
    if not index_dir:
        _fail(f"no {ATOM_INDEX_JSON} at/above --at: {at_dir}")

    md = None
    if at_dir.is_dir():
        for hit in at_dir.rglob(f"{slug}.md"):
            md = hit
            break
    if md is None:
        md = locate_md(index_dir, slug, find_entry(index_dir, slug))
    if not md or not md.exists():
        _fail(f"atom '{slug}' not found at {at_dir}")

    reason = special_realm_reason(md)
    if reason:
        _fail(t("cli.atom_move.managed_dir_atom", reason=reason))

    entry = find_entry(index_dir, slug)
    triggers = (entry or {}).get("triggers") or triggers_from_md(md)
    scope = (entry or {}).get("scope") or ("global" if is_global_index(index_dir) else "shared")
    new_rel = rel_path_for(md, index_dir)
    baseline_errs = validate_index(index_dir)

    header_synced = False
    sync: Dict[str, Any] = {}
    if not args.dry_run:
        upsert_atom(index_dir, slug, new_rel, triggers, scope=scope)
        _audit("atom_reconcile", slug=slug, to_path=new_rel, scope=scope)
        header_synced = sync_scope_header(md, scope)
        sync = {"dst": catalog_sync(index_dir)}

    warnings = reconcile_inbound_refs(slug, index_dir, dry_run=args.dry_run)
    new_errs, preexisting = ([], []) if args.dry_run else split_validate(
        baseline_errs, validate_index(index_dir))

    report = {
        "mode": "DRY-RUN" if args.dry_run else "APPLIED", "slug": slug,
        "index": str(index_dir / ATOM_INDEX_JSON), "rel": new_rel, "scope": scope,
        "scope_header_synced": header_synced, "catalog_sync": sync,
        "warnings": warnings, "validate_errors": new_errs,
        "index_preexisting_issues": preexisting,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if new_errs:
        sys.exit(2)


def cmd_rename(args):
    """改名：檔名換掉、舊名寫進自己的 `- Aka:`、索引換條目。**不碰任何別的檔。**

    連結以檔名為鍵，所以改名本來要去改每一顆連進來的 atom——那些是別人的檔，
    多人共用同一個版控庫時必衝突。改成別名之後，連進來的舊名在建索引時解析回現名，
    連結照樣走得到，正名的成本只剩自己這一顆。
    """
    slug, new_slug = args.atom, args.to
    if new_slug == slug:
        _fail("new name is the same as the old one")
    if new_slug != slugify(new_slug):
        _fail(t("cli.atom_move.invalid_name", name=repr(new_slug), expected=repr(slugify(new_slug))))

    index_dir = find_index_dir(Path(args.src)) if args.src else None
    if not index_dir:
        _fail(f"no {ATOM_INDEX_JSON} at/above --from: {args.src}")
    entry = find_entry(index_dir, slug)
    src_md = locate_md(index_dir, slug, entry)
    if not src_md or not src_md.exists():
        _fail(f"atom '{slug}' not found under {index_dir}")
    if find_entry(index_dir, new_slug):
        _fail(f"'{new_slug}' already exists in the index")
    dst_md = src_md.with_name(f"{new_slug}.md")
    if dst_md.exists():
        _fail(f"target file already exists: {dst_md}")

    text = src_md.read_text(encoding="utf-8-sig")
    am = find_aka_line(text)
    aka = split_related(am.group(1)) if am else []
    if slug not in aka:
        aka.append(slug)          # 連鎖改名：每個用過的名字都留著

    report = {"action": "rename", "atom": slug, "to": new_slug,
              "file": str(src_md), "aka": aka, "index_dir": str(index_dir)}
    if args.dry_run:
        report["dry_run"] = True
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    res = edit_metadata(src_md, aka=aka, source=_SOURCE)
    if not getattr(res, "ok", False):
        _fail(f"failed to write Aka: {getattr(res, 'error', '')}")
    shutil.move(str(src_md), str(dst_md))   # 跨磁碟機（例：C: 根層 → D: 專案）也要能搬
    src_side = access_sidecar_path(src_md)
    if src_side.exists():
        shutil.move(str(src_side), str(access_sidecar_path(dst_md)))

    claude_root = index_dir.parent
    new_rel = str(dst_md.relative_to(claude_root)).replace("\\", "/")
    triggers = (entry or {}).get("triggers", [])
    upsert_atom(index_dir, new_slug, new_rel, triggers,
                scope=(entry or {}).get("scope", "global"),
                related=list((entry or {}).get("related", [])), aka=aka)
    delete_atom(index_dir, slug)
    report["new_path"] = new_rel
    report["index_errors"] = validate_index(index_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    p = argparse.ArgumentParser(description="V5 SoT-correct atom move (JSON index + sidecar)")
    sub = p.add_subparsers(dest="cmd", required=True)

    mv = sub.add_parser("move", help="Move atom to target folder and sync _atom_index.json + sidecar")
    mv.add_argument("atom")
    mv.add_argument("--from", dest="src", required=True, help="source dir (atom located via index/slug)")
    mv.add_argument("--to", required=True, help="target folder (subfolder under a memory-root is OK)")
    mv.add_argument("--scope", default=None,
                    help="explicitly set index scope (default: preserve existing)")
    mv.add_argument("--scope-reason", default=None,
                    help="one sentence why a literal project reference is cross-project (same as atom_write scope_reason)")
    mv.add_argument("--dry-run", action="store_true")
    mv.set_defaults(func=cmd_move)

    rn = sub.add_parser("rename", help="Rename atom in place: file + `- Aka:` + index (touches no other file)")
    rn.add_argument("atom")
    rn.add_argument("--to", required=True, help="new slug (filename stem)")
    rn.add_argument("--from", dest="src", required=True, help="dir at/under the memory root")
    rn.add_argument("--dry-run", action="store_true")
    rn.set_defaults(func=cmd_rename)

    rc = sub.add_parser("reconcile", help="Atom already moved to --at; fix JSON index + inbound refs")
    rc.add_argument("atom")
    rc.add_argument("--at", required=True)
    rc.add_argument("--dry-run", action="store_true")
    rc.set_defaults(func=cmd_reconcile)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
