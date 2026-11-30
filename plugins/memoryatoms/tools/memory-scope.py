#!/usr/bin/env python3
"""memory-scope.py — 範圍宣告檔（<工作區根>/.claude/MemoryAtomsScope.json）的查看與寫入。

做什麼：每個工作區用宣告檔說自己屬於哪一層（root／org／project／personal）；寫入一律走本工具，不手寫 JSON。
怎麼跑（--dir 省略用目前目錄）：
  set --scope X [--org O] [--name N] [--dir D]   寫這一層的宣告（保留既有 subs、只有舊檔就併入它的 subs；org／project 要在版控裡）
  claim-up [--dir D]                             把這一層加進上層宣告檔的 subs（值 {}）
  show [D]                                       印這個目錄最後判成哪層、依據哪份檔
  migrate [D] [--scope X --org O --name N]       project-tree.json 轉新檔（subs 清單轉物件、standalone 丟棄、舊檔保留）
  restore-scope <檔路徑>                          範圍欄改回 git HEAD 的值，其他欄不動（提交閘選「否」時用）
  confirm-scope <檔路徑>                          記下這份範圍內容已確認（提交閘選「是」時用）
完整參數以 --help 為準。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(CODE_DIR / "lib"))

import memory_scope as ms  # noqa: E402
from project_root import claude_data_dir  # noqa: E402
from i18n import t  # noqa: E402
from wg_platform import no_window_flags  # noqa: E402


class CliError(Exception):
    """要回非 0 的白話錯誤。"""


def _dir(value: Optional[str]) -> Path:
    return Path(os.path.normpath(os.path.abspath(value or os.getcwd())))


def _existing_subs(layer: Path) -> dict:
    """這一層既有的 subs：有新檔用新檔的；只有舊檔 project-tree.json 就把它的 subs 併進來（舊檔保留）；壞檔直接報錯。"""
    try:
        decl = ms.load_decl(layer)
    except ms.ScopeError as e:
        raise CliError(t("cli.memory_scope.existing_broken", layer=layer, field=e.field, message=e.message))
    return dict(decl.subs) if decl is not None else {}


def _write(layer: Path, data: dict) -> Path:
    try:
        path = ms.write_decl(layer, data)
    except ms.ScopeError as e:
        raise CliError(t("cli.memory_scope.write_failed", field=e.field, message=e.message))
    print(t("cli.memory_scope.written", path=path))
    return path


def _base_fields(scope: str, org: Optional[str], name: Optional[str]) -> dict:
    data = {"scope": scope}
    if org is not None:
        data["org"] = org
    if name is not None:
        data["name"] = name
    return data


PUBLIC_SCOPES_NEED_VCS = ("org", "project")


def cmd_set(args) -> None:
    layer = _dir(args.dir)
    if args.scope in PUBLIC_SCOPES_NEED_VCS and not ms.inside_vcs(layer, claude_data_dir()):
        raise CliError(t("cli.memory_scope.need_vcs"))
    data = _base_fields(args.scope, args.org, args.name)
    subs = _existing_subs(layer)
    if subs:
        data["subs"] = subs
    _write(layer, data)


def cmd_claim_up(args) -> None:
    layer = _dir(args.dir)
    data_root = claude_data_dir()
    res = ms.resolve(layer, data_root)
    if res.status == ms.STATUS_INHERITED:
        print(t("cli.memory_scope.upper_covers", path=res.decl.path))
        return
    if res.status == ms.STATUS_DECLARED:
        raise CliError(t("cli.memory_scope.has_own", path=res.decl.path))
    try:
        upper_decl = ms.find_upper_decl(layer, data_root)
    except ms.ScopeError as e:
        raise CliError(t("cli.memory_scope.upper_broken", field=e.field, message=e.message))
    if upper_decl is None:
        raise CliError(t("cli.memory_scope.no_upper"))
    upper = upper_decl.path.parent.parent
    if upper_decl.legacy:
        raise CliError(t("cli.memory_scope.upper_legacy", path=upper_decl.path, upper=upper))
    rel = Path(os.path.relpath(str(layer), str(upper))).as_posix()
    raw = json.loads(upper_decl.path.read_text(encoding="utf-8-sig"))
    subs = dict(raw.get("subs") or {})
    subs.setdefault(rel, {})
    raw["subs"] = subs
    _write(upper, raw)


def cmd_show(args) -> None:
    layer = _dir(args.path)
    res = ms.resolve(layer, claude_data_dir())
    for line in ms.describe(res, layer):
        print(line)
    if res.workspace_root is not None and ms.both_files_present(res.workspace_root):
        print(t("cli.memory_scope.both_files", root=res.workspace_root, new=ms.SCOPE_FILE, legacy=ms.LEGACY_FILE))


def _legacy_target(layer: Path, raw: dict) -> Path:
    root_abs = raw.get("root_abs")
    if isinstance(root_abs, str) and root_abs.strip() and Path(root_abs.strip()).is_dir():
        return Path(os.path.normpath(root_abs.strip()))
    return Path(os.path.normpath(str(layer / str(raw.get("root")))))


def _migrate_points_up(layer: Path, raw: dict) -> None:
    """舊檔是子層指向上層（root）：不在這層寫新檔，改把這層加進上層新檔的 subs。"""
    target = _legacy_target(layer, raw)
    if not ms.scope_path(target).is_file():
        raise CliError(t("cli.memory_scope.migrate_upper_missing", legacy=ms.legacy_path(layer), target=target, new=ms.SCOPE_FILE))
    upper = ms.load_decl(target)
    rel = Path(os.path.relpath(str(layer), str(target))).as_posix()
    data = json.loads(upper.path.read_text(encoding="utf-8-sig"))
    subs = dict(data.get("subs") or {})
    subs.setdefault(rel, {})
    data["subs"] = subs
    _write(target, data)
    print(t("cli.memory_scope.migrate_joined_upper", layer=layer, legacy=ms.legacy_path(layer)))


def cmd_migrate(args) -> None:
    layer = _dir(args.path)
    legacy = ms.legacy_path(layer)
    if not legacy.is_file():
        raise CliError(t("cli.memory_scope.migrate_nothing", legacy=legacy))
    if ms.scope_path(layer).is_file():
        raise CliError(t("cli.memory_scope.migrate_exists", path=ms.scope_path(layer)))
    try:
        raw = ms.load_legacy_raw(layer)
        if raw.get("root") or raw.get("root_abs"):
            _migrate_points_up(layer, raw)
            return
        subs = ms.legacy_subs(raw, legacy)
    except ms.ScopeError as e:
        raise CliError(t("cli.memory_scope.migrate_unreadable", legacy=legacy, field=e.field, message=e.message))
    data = _base_fields(args.scope, args.org, args.name)
    if subs:
        data["subs"] = subs
    _write(layer, data)
    print(t("cli.memory_scope.migrate_done", legacy=legacy))


def _git(cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *argv], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                          creationflags=no_window_flags())


def _head_text(path: Path) -> str:
    top = _git(path.parent, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise CliError(t("cli.memory_scope.not_in_git", path=path, error=top.stderr.strip()))
    toplevel = Path(top.stdout.strip())
    rel = Path(os.path.relpath(str(path.resolve()), str(toplevel.resolve()))).as_posix()
    shown = _git(toplevel, "show", f"HEAD:{rel}")
    if shown.returncode != 0:
        raise CliError(t("cli.memory_scope.head_missing", rel=rel))
    return shown.stdout


def cmd_restore_scope(args) -> None:
    path = _dir(args.path)
    if not path.is_file():
        raise CliError(t("cli.memory_scope.not_found", path=path))
    head = _head_text(path)
    try:
        text = ms.restore_scope_fields(path.read_text(encoding="utf-8-sig"), head)
    except (ValueError, ms.ScopeError) as e:
        raise CliError(t("cli.memory_scope.restore_failed", error=e))
    path.write_text(text, encoding="utf-8", newline="\n")
    print(t("cli.memory_scope.restored", path=path))


def cmd_confirm_scope(args) -> None:
    path = _dir(args.path)
    if not path.is_file():
        raise CliError(t("cli.memory_scope.not_found", path=path))
    fp = ms.scope_fingerprint(path.read_text(encoding="utf-8-sig"))
    data_root = claude_data_dir()
    ms.record_confirmed(data_root, fp)
    print(t("cli.memory_scope.confirmed", path=path, fp=fp[:12], store=ms.confirm_store_path(data_root)))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="memory-scope.py", description=t("cli.memory_scope.description"),
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    p = sp.add_parser("set", help=t("cli.memory_scope.help_set"))
    p.add_argument("--scope", required=True, choices=ms.WORKSPACE_SCOPES)
    p.add_argument("--org")
    p.add_argument("--name")
    p.add_argument("--dir")
    p.set_defaults(fn=cmd_set)

    p = sp.add_parser("claim-up", help=t("cli.memory_scope.help_claim_up"))
    p.add_argument("--dir")
    p.set_defaults(fn=cmd_claim_up)

    p = sp.add_parser("show", help=t("cli.memory_scope.help_show"))
    p.add_argument("path", nargs="?")
    p.set_defaults(fn=cmd_show)

    p = sp.add_parser("migrate", help=t("cli.memory_scope.help_migrate"))
    p.add_argument("path", nargs="?")
    p.add_argument("--scope", default=ms.PERSONAL, choices=ms.WORKSPACE_SCOPES)
    p.add_argument("--org")
    p.add_argument("--name")
    p.set_defaults(fn=cmd_migrate)

    p = sp.add_parser("restore-scope", help=t("cli.memory_scope.help_restore"))
    p.add_argument("path")
    p.set_defaults(fn=cmd_restore_scope)

    p = sp.add_parser("confirm-scope", help=t("cli.memory_scope.help_confirm"))
    p.add_argument("path")
    p.set_defaults(fn=cmd_confirm_scope)

    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except CliError as e:
        print(f"memory-scope: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
