"""memory_scope.py — 範圍宣告檔（<工作區根>/.claude/MemoryAtomsScope.json）的讀、驗、寫與判定。

做什麼：每個工作區在宣告檔寫「我是哪一層（root／org／project／personal）、屬於哪個組織、叫什麼名字」；
寫卡端、提交閘與記憶伺服器都呼叫這支定層。沒有宣告的資料夾一律當私人（personal）。
舊的專案邊界檔 project-tree.json 讀取端也認：它沒有範圍欄，讀成 personal、subs 清單轉成 {路徑: {}}。
怎麼跑：程式 import 本模組；人用 `python tools/memory-scope.py show [<目錄>]`。

這裡的 scope 是「工作區的層」，跟協定裡卡的範圍枚舉（global／local／org／project／personal）是兩套東西。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCOPE_FILE = "MemoryAtomsScope.json"
LEGACY_FILE = "project-tree.json"
WORKSPACE_SCOPES = ("root", "org", "project", "personal")
PERSONAL = "personal"
ALL_SUBS = "*"

# 每個 scope 允許的欄（subs 是共用的選填欄，另外驗）與必填欄
ALLOWED_FIELDS: Dict[str, Tuple[str, ...]] = {
    "root": (),
    "org": ("name",),
    "project": ("org", "name"),
    "personal": ("name",),
}
REQUIRED_FIELDS: Dict[str, Tuple[str, ...]] = {
    "root": (),
    "org": ("name",),
    "project": ("org", "name"),
    "personal": (),
}
FIELD_ORDER = ("scope", "org", "name", "subs")
LEGACY_FIELDS = ("root", "root_abs", "subs", "standalone")

STATUS_DECLARED = "declared"
STATUS_INHERITED = "inherited"
STATUS_ASK_PARENT = "ask_parent"
STATUS_ASK_NEW = "ask_new"
STATUS_BROKEN = "broken"



def t(key: str, /, **values: object) -> str:
    """語言表取字（用到才載：project_root 會在 hook 熱路徑載本模組，不在頂層匯入 i18n）。"""
    try:
        from . import i18n
    except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
        import i18n
    return i18n.t(key, **values)


def status_words(status: str) -> str:
    """判定狀態的白話說明（依目前語言）。"""
    words = {STATUS_DECLARED: t("hook.memory_scope.status_declared"),
             STATUS_INHERITED: t("hook.memory_scope.status_inherited"),
             STATUS_ASK_PARENT: t("hook.memory_scope.status_ask_parent"),
             STATUS_ASK_NEW: t("hook.memory_scope.status_ask_new"),
             STATUS_BROKEN: t("hook.memory_scope.status_broken")}
    return words.get(status, status)


class ScopeError(ValueError):
    """宣告內容不合規則；field＝壞在哪一欄（subs 內的寫成 subs.<路徑>.<欄>）。"""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


@dataclass(frozen=True)
class ScopeDecl:
    scope: str
    org: Optional[str]
    name: Optional[str]
    subs: Dict[str, dict]
    path: Path
    legacy: bool


@dataclass(frozen=True)
class Resolution:
    status: str
    decl: Optional[ScopeDecl]
    workspace_root: Optional[Path]
    effective_scope: str
    error: Optional[str]


# ─── 驗證 ─────────────────────────────────────────────────────────────────────


def _clean_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScopeError(field, t("hook.memory_scope.err_nonempty_str"))
    return value.strip()


def _norm_sub_key(key: object) -> str:
    """subs 的鍵：'*' 或相對本層的子路徑（統一成 / 分隔、去頭尾 / 與 ./）；絕對路徑或含 .. 回空字串。"""
    if not isinstance(key, str):
        return ""
    k = key.strip().replace("\\", "/")
    if k == ALL_SUBS:
        return k
    while k.startswith("./"):
        k = k[2:]
    k = k.strip("/")
    if not k or os.path.isabs(key.strip()) or (len(k) > 1 and k[1] == ":"):
        return ""
    parts = [p for p in k.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return ""
    return "/".join(parts)


def _validate_fields(data: dict, prefix: str) -> dict:
    """scope 與它允許的 org／name；subs 以外的欄。prefix 用在錯誤訊息指名欄位。"""
    if "scope" not in data:
        raise ScopeError(prefix + "scope", t("hook.memory_scope.err_missing_required"))
    scope = data["scope"]
    if scope not in WORKSPACE_SCOPES:
        raise ScopeError(prefix + "scope", t("hook.memory_scope.err_scope_value", value=repr(scope),
                                             allowed="/".join(WORKSPACE_SCOPES)))
    allowed = ALLOWED_FIELDS[scope]
    out: dict = {"scope": scope}
    for key in data:
        if key in ("scope", "subs"):
            continue
        if key not in allowed:
            raise ScopeError(prefix + key, t("hook.memory_scope.err_field_not_allowed", scope=scope))
    for key in allowed:
        if key in data and data[key] is not None:
            out[key] = _clean_str(data[key], prefix + key)
    for key in REQUIRED_FIELDS[scope]:
        if key not in out:
            raise ScopeError(prefix + key, t("hook.memory_scope.err_field_required", scope=scope))
    return out


def _validate_sub(key: str, value: object) -> dict:
    prefix = f"subs.{key}."
    if not isinstance(value, dict):
        raise ScopeError(f"subs.{key}", t("hook.memory_scope.err_sub_not_object"))
    if not value:
        return {}
    if "subs" in value:
        raise ScopeError(prefix + "subs", t("hook.memory_scope.err_sub_nested_subs"))
    return _validate_fields(value, prefix)


def validate(data: dict) -> dict:
    """驗一份新格式宣告，回正規化後的 dict（欄序 scope、org、name、subs；字串去空白；subs 鍵統一成 / 分隔）。"""
    if not isinstance(data, dict):
        raise ScopeError(t("hook.memory_scope.field_whole"), t("hook.memory_scope.err_not_object"))
    out = _validate_fields(data, "")
    if "subs" not in data or data["subs"] is None:
        return out
    subs = data["subs"]
    if not isinstance(subs, dict):
        raise ScopeError("subs", t("hook.memory_scope.err_subs_not_object"))
    norm: Dict[str, dict] = {}
    for key, value in subs.items():
        k = _norm_sub_key(key)
        if not k:
            raise ScopeError(f"subs.{key}", t("hook.memory_scope.err_sub_key"))
        norm[k] = _validate_sub(k, value)
    out["subs"] = norm
    return out


def legacy_subs(raw: dict, path: Path) -> Dict[str, dict]:
    subs = raw.get("subs")
    if subs is None:
        return {}
    if not isinstance(subs, list):
        raise ScopeError("subs", t("hook.memory_scope.err_legacy_subs_list", file=path.name))
    out: Dict[str, dict] = {}
    for item in subs:
        k = _norm_sub_key(item)
        if not k:
            print(f"[memory_scope] {path}: subs item {item!r} is not a relative path, skipped", file=sys.stderr)
            continue
        out[k] = {}
    return out


# ─── 讀檔 ─────────────────────────────────────────────────────────────────────


def scope_path(workspace_root: Path) -> Path:
    return Path(workspace_root) / ".claude" / SCOPE_FILE


def legacy_path(workspace_root: Path) -> Path:
    return Path(workspace_root) / ".claude" / LEGACY_FILE


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as e:
        raise ScopeError(t("hook.memory_scope.field_file"), t("hook.memory_scope.err_read", path=path, error=e))
    except ValueError as e:
        raise ScopeError("(JSON)", t("hook.memory_scope.err_bad_json", path=path, error=e))


def load_legacy_raw(workspace_root: Path) -> Optional[dict]:
    p = legacy_path(workspace_root)
    if not p.is_file():
        return None
    raw = _read_json(p)
    if not isinstance(raw, dict):
        raise ScopeError(t("hook.memory_scope.field_whole"), t("hook.memory_scope.err_path_not_object", path=p))
    return raw


def load_decl(workspace_root: Path) -> Optional[ScopeDecl]:
    """讀這一層的宣告：先新檔，沒有再讀舊檔；兩份都在以新檔為準。沒檔回 None，壞檔 raise ScopeError。"""
    new = scope_path(workspace_root)
    if new.is_file():
        data = validate(_read_json(new))
        return ScopeDecl(scope=data["scope"], org=data.get("org"), name=data.get("name"),
                         subs=data.get("subs", {}), path=new, legacy=False)
    raw = load_legacy_raw(workspace_root)
    if raw is None:
        return None
    return ScopeDecl(scope=PERSONAL, org=None, name=None, subs=legacy_subs(raw, legacy_path(workspace_root)),
                     path=legacy_path(workspace_root), legacy=True)


def both_files_present(workspace_root: Path) -> bool:
    """同一層新舊兩份都在（讀取端以新檔為準，呼叫端該浮一行警告）。"""
    return scope_path(workspace_root).is_file() and legacy_path(workspace_root).is_file()


def is_vcs_root(p: Path) -> bool:
    return (Path(p) / ".git").exists() or (Path(p) / ".svn").exists()


# ─── 判定 ─────────────────────────────────────────────────────────────────────


def _literal(p: Path) -> Path:
    return Path(os.path.normpath(os.path.abspath(str(p))))


def _key(p: Path) -> str:
    try:
        q = Path(p).resolve()
    except OSError:
        q = Path(p)
    return os.path.normcase(str(q))


def _rel_parts(child: Path, parent: Path) -> List[str]:
    rel = os.path.relpath(_key(child), _key(parent))
    return [] if rel == "." else rel.replace("\\", "/").split("/")


def _matching_sub(decl: ScopeDecl, rel_parts: List[str]) -> Optional[str]:
    """subs 裡寫到這個子資料夾的那個鍵：最長的路徑前綴優先，沒有再看 '*'。"""
    best: Optional[str] = None
    best_len = 0
    for key in decl.subs:
        if key == ALL_SUBS:
            continue
        parts = [os.path.normcase(part) for part in key.split("/")]
        if len(parts) <= len(rel_parts) and rel_parts[:len(parts)] == parts and len(parts) > best_len:
            best, best_len = key, len(parts)
    if best is None and ALL_SUBS in decl.subs and rel_parts:
        return ALL_SUBS
    return best


def _apply_sub(decl: ScopeDecl, sub: dict) -> ScopeDecl:
    if not sub:
        return decl
    return replace(decl, scope=sub["scope"], org=sub.get("org"), name=sub.get("name"))


def _legacy_points_up(workspace_root: Path) -> bool:
    """舊檔沒有新檔、且寫了 root／root_abs（子層指向上層）：這一層不算自立，往上找。"""
    if scope_path(workspace_root).is_file():
        return False
    try:
        raw = load_legacy_raw(workspace_root)
    except ScopeError:
        return False
    return bool(raw and (raw.get("root") or raw.get("root_abs")))


def inside_vcs(p: Path, data_root: Optional[Path] = None) -> bool:
    """p 或它的上層有版控根（.git／.svn）；往上的停止規則同 resolve（家目錄、磁碟根不查，資料根查完就停）。"""
    data_root_key = _key(_literal(data_root) if data_root is not None else _default_data_root())
    home_key = _key(Path.home())
    q = _literal(p)
    while True:
        k = _key(q)
        if k == home_key or q.parent == q:
            return False
        if is_vcs_root(q):
            return True
        if k == data_root_key:
            return False
        q = q.parent


def _default_data_root() -> Path:
    try:
        from . import project_root
    except ImportError:
        import project_root
    return project_root.claude_data_dir()


def _ask(status: str, cwd: Path, decl: Optional[ScopeDecl] = None, error: Optional[str] = None) -> Resolution:
    return Resolution(status=status, decl=decl, workspace_root=cwd, effective_scope=PERSONAL, error=error)


def _names_crossed_root(decl: ScopeDecl, sub_key: str, layer: Path, crossed_vcs: Path) -> bool:
    """跨過版控根時，上層 subs 要明寫到那個版控根：'*'，或鍵本身就是那個版控根或它底下的路徑。"""
    if sub_key == ALL_SUBS:
        return True
    return len(sub_key.split("/")) >= len(_rel_parts(crossed_vcs, layer))


def _found(cwd: Path, layer: Path, decl: ScopeDecl, data_root_key: str, crossed_vcs: Optional[Path]) -> Resolution:
    """往上找到最近一份宣告後的判定。資料根那份（根層）涵蓋資料根底下全部子資料夾，subs 只用來寫例外。
    只有舊檔 project-tree.json（只宣告邊界、沒宣告範圍）不算宣告：一律 ask_new，decl 帶那份舊檔讓呼叫端知道可併入。
    跨過版控根（crossed_vcs＝最靠近 cwd 的那個）時只認 subs 明寫到它的；沒寫到＝版控根已擋，回 ask_new。"""
    if decl.legacy:
        return Resolution(status=STATUS_ASK_NEW, decl=decl, workspace_root=layer, effective_scope=PERSONAL, error=None)
    if _key(layer) == _key(cwd):
        return Resolution(status=STATUS_DECLARED, decl=decl, workspace_root=layer,
                          effective_scope=decl.scope, error=None)
    sub_key = _matching_sub(decl, _rel_parts(cwd, layer))
    if crossed_vcs is not None:
        if sub_key is None or not _names_crossed_root(decl, sub_key, layer, crossed_vcs):
            return _ask(STATUS_ASK_NEW, cwd)
    if sub_key is not None:
        eff = _apply_sub(decl, decl.subs[sub_key])
        return Resolution(status=STATUS_INHERITED, decl=eff, workspace_root=layer,
                          effective_scope=eff.scope, error=None)
    if _key(layer) == data_root_key:
        return Resolution(status=STATUS_INHERITED, decl=decl, workspace_root=layer,
                          effective_scope=decl.scope, error=None)
    return _ask(STATUS_ASK_PARENT, cwd, decl)


def resolve(cwd: Path, data_root: Optional[Path] = None) -> Resolution:
    """從 cwd 這層開始找宣告：這層有就照它；沒有才往上，找到最近一份就停。
    停止：資料根（視為工作區，查完才停）、家目錄與磁碟根（不查、直接停）。
    版控根（.git／.svn 所在）不是硬停：跨過它之後找到的上層宣告，只有 subs 明寫到它才採用，否則 ask_new。
    跨過版控根後遇到壞檔也當版控根已擋（ask_new），不算這裡壞。"""
    start = _literal(cwd)
    data_root_key = _key(_literal(data_root) if data_root is not None else _default_data_root())
    home_key = _key(Path.home())
    crossed_vcs: Optional[Path] = None
    p = start
    while True:
        k = _key(p)
        if k == home_key or p.parent == p:
            return _ask(STATUS_ASK_NEW, start)
        try:
            decl = None if _legacy_points_up(p) else load_decl(p)
        except ScopeError as e:
            if crossed_vcs is not None:
                return _ask(STATUS_ASK_NEW, start)
            return _ask(STATUS_BROKEN, start, None, f"{e.field}：{e.message}")
        if decl is not None:
            return _found(start, p, decl, data_root_key, crossed_vcs)
        if k == data_root_key:
            return _ask(STATUS_ASK_NEW, start)
        if crossed_vcs is None and is_vcs_root(p):
            crossed_vcs = p
        p = p.parent


def find_upper_decl(cwd: Path, data_root: Optional[Path] = None) -> Optional[ScopeDecl]:
    """cwd 上層最近一份宣告（不含 cwd 自己），給使用者明示的 claim-up 用：不理版控根停點，
    家目錄、磁碟根照停（不查），資料根查完就停。壞檔 raise ScopeError；舊檔照回（legacy=True）。"""
    data_root_key = _key(_literal(data_root) if data_root is not None else _default_data_root())
    home_key = _key(Path.home())
    start = _literal(cwd)
    if _key(start) == data_root_key:
        return None
    p = start.parent
    while True:
        k = _key(p)
        if k == home_key or p.parent == p:
            return None
        decl = None if _legacy_points_up(p) else load_decl(p)
        if decl is not None:
            return decl
        if k == data_root_key:
            return None
        p = p.parent


def describe(res: Resolution, cwd: Path) -> List[str]:
    """人看的判定摘要（CLI show 用）。"""
    lines = [t("hook.memory_scope.desc_dir", path=cwd),
             t("hook.memory_scope.desc_status", status=res.status, why=status_words(res.status)),
             t("hook.memory_scope.desc_effective", scope=res.effective_scope),
             t("hook.memory_scope.desc_workspace", path=res.workspace_root)]
    if res.decl is not None:
        legacy_note = t("hook.memory_scope.desc_file_legacy") if res.decl.legacy else ""
        lines.append(t("hook.memory_scope.desc_file", path=res.decl.path) + legacy_note)
        lines.append(t("hook.memory_scope.desc_decl", scope=res.decl.scope, org=res.decl.org, name=res.decl.name))
        if res.decl.subs:
            lines.append("subs       : " + json.dumps(res.decl.subs, ensure_ascii=False))
    if res.error:
        lines.append(t("hook.memory_scope.desc_error", error=res.error))
    return lines


# ─── 寫檔 ─────────────────────────────────────────────────────────────────────


def project_hash(org: str, name: str) -> str:
    return hashlib.sha1(f"{org}/{name}".lower().encode()).hexdigest()[:8]


def dump_text(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def write_decl(workspace_root: Path, data: dict) -> Path:
    """驗過才寫 <工作區根>/.claude/MemoryAtomsScope.json（LF、縮排 2、不轉義中文），回寫入路徑。"""
    clean = validate(data)
    path = scope_path(workspace_root)
    _write_text(path, dump_text(clean))
    return path


# ─── 提交閘用：範圍欄指紋、確認紀錄、改回 ─────────────────────────────────────


def _scope_view(data: object) -> dict:
    """只留範圍相關欄：頂層 scope、subs 每個鍵與它的 scope（{} 記成 None）。"""
    if not isinstance(data, dict):
        return {"invalid": True}
    subs = data.get("subs")
    view_subs: Dict[str, Optional[str]] = {}
    if isinstance(subs, dict):
        for key, value in subs.items():
            view_subs[_norm_sub_key(key) or str(key)] = value.get("scope") if isinstance(value, dict) else None
    return {"scope": data.get("scope"), "subs": view_subs}


def scope_fingerprint(text: str) -> str:
    """宣告檔內容的範圍欄指紋：只隨 scope、subs 的鍵與各 subs 的 scope 變；壞 JSON 以原文算。"""
    try:
        view = _scope_view(json.loads(text))
        basis = json.dumps(view, sort_keys=True, ensure_ascii=False)
    except ValueError:
        basis = "invalid-json:" + text.strip()
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


def confirm_store_path(data_root: Path) -> Path:
    return Path(data_root) / "workflow" / "state" / "scope-confirmed.json"


def _read_confirmed(path: Path) -> List[str]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"[memory_scope] scope confirmation record {path} unreadable, treated as empty: {e}", file=sys.stderr)
        return []
    items = data.get("confirmed") if isinstance(data, dict) else None
    return [x for x in items if isinstance(x, str)] if isinstance(items, list) else []


def record_confirmed(data_root: Path, fingerprint: str) -> None:
    path = confirm_store_path(data_root)
    items = _read_confirmed(path)
    if fingerprint in items:
        return
    items.append(fingerprint)
    _write_text(path, json.dumps({"confirmed": items}, indent=2) + "\n")


def is_confirmed(data_root: Path, fingerprint: str) -> bool:
    return fingerprint in _read_confirmed(confirm_store_path(data_root))


def _fit_fields(entry: dict, scope: str, head_entry: dict) -> dict:
    """scope 換成 head 的值後：拿掉新 scope 不允許的欄，缺的必填欄從 head 補；其他欄照 current。"""
    out = {"scope": scope}
    for key, value in entry.items():
        if key in ALLOWED_FIELDS[scope] or key == "subs":
            out[key] = value
    for key in REQUIRED_FIELDS[scope]:
        if key not in out and key in head_entry:
            out[key] = head_entry[key]
    return out


def _restore_sub(current: object, head: dict) -> object:
    if not isinstance(current, dict) or current.get("scope") == head.get("scope"):
        return current
    if not head.get("scope"):
        return {}
    return _fit_fields(current, head["scope"], head)


def restore_scope_fields(current_text: str, head_text: str) -> str:
    """把 current 的範圍欄（頂層 scope、subs 的鍵與各項 scope）改回 head 的值，其他欄原樣；回新文字（LF、縮排 2）。
    為了改回後仍是合法宣告：scope 改回時一併拿掉新 scope 不允許的欄、從 head 補缺的必填欄。"""
    current = json.loads(current_text)
    head = json.loads(head_text)
    if not isinstance(current, dict) or not isinstance(head, dict):
        raise ScopeError(t("hook.memory_scope.field_whole"), t("hook.memory_scope.err_not_object"))
    out = dict(current)
    if current.get("scope") != head.get("scope"):
        out = _fit_fields(current, head.get("scope"), head) if head.get("scope") in WORKSPACE_SCOPES else dict(current, scope=head.get("scope"))
    head_subs = head.get("subs") if isinstance(head.get("subs"), dict) else {}
    cur_subs = current.get("subs") if isinstance(current.get("subs"), dict) else {}
    head_by_key = {_norm_sub_key(k) or k: (k, v) for k, v in head_subs.items()}
    new_subs: Dict[str, object] = {}
    for key, value in cur_subs.items():
        hit = head_by_key.get(_norm_sub_key(key) or key)
        if hit is None:
            continue
        new_subs[key] = _restore_sub(value, hit[1] if isinstance(hit[1], dict) else {})
    cur_keys = {_norm_sub_key(k) or k for k in cur_subs}
    for norm_key, (key, value) in head_by_key.items():
        if norm_key not in cur_keys:
            new_subs[key] = value
    if new_subs or "subs" in head:
        out["subs"] = new_subs
    else:
        out.pop("subs", None)
    ordered = {k: out[k] for k in FIELD_ORDER if k in out}
    ordered.update({k: v for k, v in out.items() if k not in ordered})
    return dump_text(ordered)
