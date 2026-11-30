"""memory_server_stats_merge.py — 一台機器的本機使用統計怎麼匯出、怎麼讀、怎麼換成純次數、怎麼加進伺服器彙總表。

做什麼：
  plan(data_root, user, project_roots, exclude, include_private) → (layers, 排除略過的, 私人略過的)：這台各層要帶走的統計檔
      （每張卡的 .access.json、已折入票清單 _meta/feedback-votes-applied.json；不含卡片內容）。專案只收公開工作區
      （memory_scope.resolve 生效層是 project／org），exclude 名單裡的專案不匯；根層、組織層照匯。
  write_export(dest_me, layers, user, mid, version) → manifest：照「範圍／專案／原始相對路徑」複製到 <dest>/<user>@<machine_id>，
      寫 manifest.json。registered_projects(data_root)：project-registry.json 登記過、資料夾還在的專案根。
      客端套 job/stats_export（lib/server_proxy）與伺服器端的離線匯出工具都叫這三支。
  parse_export(machine_dir, votes) → ExportBundle：讀一台的 manifest.json＋各層 .access.json＋已套票清單，
      成一筆筆 record {layer, project?, remote_hash?, user?, rel_path, alpha_raw, beta_raw, votes_applied:{helpful, misleading}}。
      layer＝卡鍵的 scope（根層與專案層底下 personal/<u>/ 的卡、personal 層的卡都轉成 personal 並帶 user）；
      project＝匯出時的專案名（可能帶 @n／~n）；votes_applied＝這台已折進這張卡的票數（票 id → 卡的對照由呼叫端給）。
      本支唯一做 I/O 的函式；讀到的警告放 bundle.warnings。
  pure_counts(record) → (α, β)：檔裡的數字 − 先驗值 1 − 已折的票（helpful 扣 α、misleading 扣 β），負數夾 0。
  to_atom_key(record, project_map) → 卡鍵：專案名去掉 @n／~n；project_map {舊名: (新名, 新雜湊)} 對得到就換新鍵，
      對不到（或沒給）照原名與 manifest 的 remote_hash。
  merge_rows(rows, bundle, already_merged, project_map) → (新 rows, MergeReport)：把一台的純次數加進彙總表的 rows
      {atom_key_str: {atom_key?, alpha, beta, n_machines, last_event_at?}}。
      同鍵 alpha／beta 相加；n_machines 以「這台有貢獻的鍵」算：同台多筆落在同一鍵（Brace 與 Brace@2）只加 1；
      每台只會被加一次靠 already_merged（bundle.ident＝<user>@<machine_id>，在裡面就整台跳過、report.skipped=True）。
      沒有的鍵新增一列（帶 atom_key，n_machines=1）。不改傳入的 rows；last_event_at 等其他欄位不動。
  ExportBundle.to_json／from_json：伺服器收客端上傳的同形 bundle 時用同一支 merge_rows。

怎麼跑：被 import 用（客端 job/stats_export、伺服器端彙整）。
  自測：python -X utf8 -m pytest hooks/verify/verify_memory_server_stats_export.py -q
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from lib import memory_scope
from lib.atom_access import USEFULNESS_PRIOR, _normalize
from lib.memory_server_logic import aggregate, atom_key_str, remote_hash, repo_name_from_url
from lib.wg_platform import no_window_flags

BUNDLE_VERSION = 1
STAT_SUFFIX = ".access.json"
VOTES_APPLIED = Path("_meta") / "feedback-votes-applied.json"
_SUFFIXED_NAME = re.compile(r"^(.+?)[@~]\d+$")                   # plan 給同名專案加的 @n／~n
_PERSONAL_UNDER_LAYER = re.compile(r"^personal/([^/]+)/(.+)$")   # 層根底下 personal/<user>/ 的卡（票的 path_rel、舊版匯出）
_BUNDLE_FIELDS = ("user", "machine_id", "source_manifest_sha", "records")

ProjectMap = Mapping[str, Tuple[str, str]]   # 舊專案名 → (新名, 新 project_hash)


@dataclass
class ExportBundle:
    user: str
    machine_id: str
    source_manifest_sha: str
    records: List[Dict[str, Any]]
    warnings: List[str] = field(default_factory=list)

    @property
    def ident(self) -> str:
        return f"{self.user}@{self.machine_id}"

    def to_json(self) -> str:
        return json.dumps({"version": BUNDLE_VERSION, **asdict(self)}, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "ExportBundle":
        """版本不對、缺欄、records 不是物件清單丟 ValueError。"""
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("version") != BUNDLE_VERSION:
            raise ValueError(f"unsupported bundle version {data.get('version') if isinstance(data, dict) else '?'}")
        missing = [f for f in _BUNDLE_FIELDS if f not in data]
        if missing:
            raise ValueError(f"bundle missing fields: {missing}")
        records = data["records"]
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise ValueError("bundle records must be a list of objects")
        return cls(user=str(data["user"]), machine_id=str(data["machine_id"]),
                   source_manifest_sha=str(data["source_manifest_sha"]), records=records,
                   warnings=list(data.get("warnings") or []))


@dataclass
class MergeReport:
    ident: str
    skipped: bool = False
    cards: int = 0          # 這台貢獻了幾個鍵
    added_alpha: float = 0.0
    added_beta: float = 0.0
    new_keys: int = 0
    projects: Dict[str, str] = field(default_factory=dict)   # 舊名 → "新名:新雜湊"（有對照到的）
    unmapped: List[str] = field(default_factory=list)        # 給了對照表卻對不到、照原名的專案


def base_name(project: str) -> str:
    m = _SUFFIXED_NAME.match(project)
    return m.group(1) if m else project


def num(x: float) -> Any:
    """存檔用：整數就存整數，小數留 6 位（衰減過的卡會有小數）。"""
    r = round(x, 6)
    return int(r) if r == int(r) else r


def card_ref(scope: str, project: Optional[str], rel: str, dir_user: str) -> Tuple[str, Optional[str], Optional[str], str]:
    """層內路徑 → (卡鍵 scope, 匯出時的專案名, user, 卡鍵 path)。根層與專案層底下 personal/<u>/ 的卡算 u 的 personal 層
    （根層的票、專案層的票、舊版匯出的專案個人卡都是這個長相）；personal 層本身的卡屬匯出那個人。"""
    m = _PERSONAL_UNDER_LAYER.match(rel)
    if m and scope in ("global", "project"):
        return ("personal", project, m.group(1), m.group(2))
    if scope == "personal":
        return ("personal", project, dir_user, rel)
    return (scope, project, None, rel)


def _read_json(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8"))


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def parse_export(machine_dir: Path, votes: Optional[Mapping[str, Tuple[str, str]]] = None) -> ExportBundle:
    """一台的匯出資料夾（<user>@<machine_id>）→ ExportBundle。votes：票 id → (path_rel, verdict)，用來數這台已折的票；
    不給就當沒折過票。manifest 讀不了或沒 machine_id 丟 ValueError。"""
    machine_dir = Path(machine_dir)
    votes = votes or {}
    raw_manifest = (machine_dir / "manifest.json").read_bytes()
    manifest = json.loads(raw_manifest.decode("utf-8"))
    machine_id = str(manifest.get("machine_id") or "")
    if not machine_id:
        raise ValueError(f"{machine_dir.name}: manifest has no machine_id")
    dir_user = machine_dir.name.rsplit("@", 1)[0]
    warnings: List[str] = []

    layers: List[Tuple[str, Optional[str], Path]] = []   # (scope, 匯出時的專案名, 資料夾)
    project_hash: Dict[str, str] = {}
    for layer in manifest.get("layers") or []:
        scope, project = layer.get("scope"), layer.get("project")
        if any(s == scope and p == project for s, p, _ in layers):   # 多個組織層 root 匯到同一個 org 資料夾，只讀一次
            continue
        layers.append((scope, project, machine_dir / scope / project if project else machine_dir / scope))
        if project:
            project_hash[project] = layer.get("remote_hash") or ""

    folded: Dict[Tuple, List[int]] = {}   # card_ref → [helpful 數, misleading 數]
    for scope, project, ldir in layers:
        ap = ldir / VOTES_APPLIED
        if not ap.is_file():
            continue
        try:
            applied = _read_json(ap)
        except (OSError, ValueError) as e:
            warnings.append(f"{machine_dir.name} {scope}/{project or ''} 已套票清單讀不了，票沒扣（{e}）")
            continue
        unknown = 0
        for vid in applied:
            if vid not in votes:
                unknown += 1
                continue
            rel, verdict = votes[vid]
            slot = 0 if verdict == "helpful" else 1
            folded.setdefault(card_ref(scope, project, rel, dir_user), [0, 0])[slot] += 1
        if unknown:
            warnings.append(f"{machine_dir.name} {scope}/{project or ''} 有 {unknown} 張已套的票在票目錄找不到，沒扣（可能算重）")

    records: List[Dict[str, Any]] = []
    for scope, project, ldir in layers:
        if not ldir.is_dir():
            continue
        for f in sorted(ldir.rglob("*" + STAT_SUFFIX)):
            rel = f.relative_to(ldir).as_posix()[: -len(STAT_SUFFIX)] + ".md"
            ref = card_ref(scope, project, rel, dir_user)
            where = f"{machine_dir.name} {scope}/{project + '/' if project else ''}{rel}"
            try:
                data, _ = _normalize(_read_json(f))
            except (OSError, ValueError, TypeError, AttributeError) as e:
                warnings.append(f"{where} 讀不了，略過（{e}）")
                continue
            raw_a, raw_b = data.get("useful_hits"), data.get("used_fail")
            if not (_is_number(raw_a) and _is_number(raw_b)):
                warnings.append(f"{where} α／β 不是數字，略過")
                continue
            h, m = folded.get(ref, (0, 0))
            rec: Dict[str, Any] = {"layer": ref[0], "rel_path": ref[3], "alpha_raw": raw_a, "beta_raw": raw_b,
                                   "votes_applied": {"helpful": h, "misleading": m}}
            if ref[2]:
                rec["user"] = ref[2]
            if ref[1]:
                rec["project"] = ref[1]
                rec["remote_hash"] = project_hash.get(ref[1], "")
            alpha, beta = raw_a - USEFULNESS_PRIOR - h, raw_b - USEFULNESS_PRIOR - m
            if alpha < 0 or beta < 0:
                warnings.append(f"{where} 減完先驗值與已折票為負（α={num(alpha)} β={num(beta)}），夾 0")
            records.append(rec)
    return ExportBundle(user=dir_user, machine_id=machine_id,
                        source_manifest_sha=hashlib.sha256(raw_manifest).hexdigest(),
                        records=records, warnings=warnings)


def pure_counts(record: Mapping[str, Any]) -> Tuple[float, float]:
    """record → 純次數 (α, β)：減先驗值、減已折的票，負數夾 0。"""
    applied = record.get("votes_applied") or {}
    alpha = float(record["alpha_raw"]) - USEFULNESS_PRIOR - float(applied.get("helpful") or 0)
    beta = float(record["beta_raw"]) - USEFULNESS_PRIOR - float(applied.get("misleading") or 0)
    return max(alpha, 0.0), max(beta, 0.0)


def to_atom_key(record: Mapping[str, Any], project_map: Optional[ProjectMap] = None) -> Dict[str, Any]:
    """record → 卡鍵 {scope, path, user?, project?, project_hash?}。"""
    key: Dict[str, Any] = {"scope": record["layer"], "path": record["rel_path"]}
    if record.get("user"):
        key["user"] = record["user"]
    if record.get("project"):
        name = base_name(record["project"])
        new = (project_map or {}).get(name)
        if new:
            key["project"], key["project_hash"] = new[0], new[1]
        else:
            key["project"], key["project_hash"] = name, record.get("remote_hash") or ""
    return key


def merge_rows(rows: Mapping[str, Dict[str, Any]], bundle: ExportBundle, already_merged: Set[str],
               project_map: Optional[ProjectMap] = None) -> Tuple[Dict[str, Dict[str, Any]], MergeReport]:
    """把一台的純次數加進彙總表 rows；回 (新 rows, 報告)。已合併過的機器原樣回、report.skipped=True。"""
    report = MergeReport(ident=bundle.ident)
    out = dict(rows)
    if bundle.ident in already_merged:
        report.skipped = True
        return out, report
    triples = []
    keys_obj: Dict[str, Dict[str, Any]] = {}
    unmapped: Set[str] = set()
    for rec in bundle.records:
        key = to_atom_key(rec, project_map)
        if rec.get("project"):
            name = base_name(rec["project"])
            if key["project"] != name or key["project_hash"] != (rec.get("remote_hash") or ""):
                report.projects[name] = f"{key['project']}:{key['project_hash']}"
            elif project_map is not None:
                unmapped.add(name)
        keys_obj[atom_key_str(key)] = key
        triples.append((key, *pure_counts(rec)))
    for key_str, (d_alpha, d_beta) in aggregate(triples).items():
        old = out.get(key_str)
        if old is None:
            out[key_str] = {"atom_key": keys_obj[key_str], "alpha": num(d_alpha), "beta": num(d_beta), "n_machines": 1}
            report.new_keys += 1
        else:
            out[key_str] = {**old,
                            "alpha": num(float(old.get("alpha") or 0) + d_alpha),
                            "beta": num(float(old.get("beta") or 0) + d_beta),
                            "n_machines": int(old.get("n_machines") or 0) + 1}
        report.cards += 1
        report.added_alpha += d_alpha
        report.added_beta += d_beta
    report.unmapped = sorted(unmapped - set(report.projects))
    return out, report


# ── 匯出端：這台各層的統計檔怎麼掃、怎麼寫成一台的匯出（客端 job/stats_export 與伺服器端的離線匯出工具共用）──
PUBLIC_SCOPES = ("project", "org")   # 生效層是這兩種的專案根才匯；personal、沒宣告、宣告壞都不匯
EXCLUDE_ALL = "*"   # 排除名單裡有它＝所有專案都不匯

Layer = Tuple[str, Optional[str], Path, List[Path], str]


def _read_json_or_empty(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def is_excluded(name: str, names: Iterable[str]) -> bool:
    """專案名在排除名單裡（不分大小寫）或名單有 "*"（同 lib/server_proxy.project_excluded）。"""
    names = list(names)
    return EXCLUDE_ALL in names or name.casefold() in {n.casefold() for n in names}


def remote_url(root: Path) -> str:
    """版控遠端：git 的 origin，再退 svn 的 repo 根；都沒有回空字串。"""
    try:
        url = subprocess.run(["git", "-C", str(root), "config", "--get", "remote.origin.url"],
                             capture_output=True, text=True, timeout=10, creationflags=no_window_flags()).stdout.strip()
    except Exception:
        url = ""
    if not url:
        try:
            url = subprocess.run(["svn", "info", "--show-item", "repos-root-url", str(root)],
                                 capture_output=True, text=True, timeout=10, creationflags=no_window_flags()).stdout.strip()
        except Exception:
            url = ""
    return url


def repo_key(root: Path, url: str) -> str:
    """專案鍵：遠端 URL 的最後一段（去 .git）；拿不到就用資料夾名（算法同客端卡鍵 memory_server_logic.repo_name_from_url）。"""
    return repo_name_from_url(url) or root.name


def stat_files(layer_root: Path, skip_dirs: Iterable[Path] = ()) -> List[Path]:
    """這一層要帶走的檔：所有 .access.json ＋ _meta/feedback-votes-applied.json。"""
    skip = [s.resolve() for s in skip_dirs]
    out: List[Path] = []
    if not layer_root.is_dir():
        return out
    for p in layer_root.rglob("*" + STAT_SUFFIX):
        rp = p.resolve()
        if any(str(rp).startswith(str(s) + os.sep) for s in skip):
            continue
        out.append(p)
    va = layer_root / VOTES_APPLIED
    if va.is_file():
        out.append(va)
    return out


def registered_projects(data_root: Path) -> List[Path]:
    reg = _read_json_or_empty(data_root / "memory" / "project-registry.json").get("projects") or {}
    roots: List[Path] = []
    for _, info in (reg.items() if isinstance(reg, dict) else []):
        r = (info or {}).get("root")
        if r and Path(r).is_dir():
            roots.append(Path(r))
    return roots


def org_roots(data_root: Path) -> List[Path]:
    cfg = _read_json_or_empty(data_root / "workflow" / "org-memory.local.json")
    out: List[Path] = []
    for r in cfg.get("roots") or []:
        p = (r or {}).get("root")
        if p and Path(p).is_dir():
            out.append(Path(p))
    return out


def workspace_is_public(root: Path, data_root: Path) -> bool:
    """這個專案根是不是公開工作區：memory_scope.resolve 的 effective_scope 是 project 或 org 才算。
    私人（personal）、沒宣告（ask_new／ask_parent）、宣告壞（broken）都不是；判斷炸掉也當不是（判不出就往不匯那邊退）。"""
    try:
        return memory_scope.resolve(Path(root), Path(data_root)).effective_scope in PUBLIC_SCOPES
    except Exception as e:  # noqa: BLE001  宣告檔讀不了、路徑怪：這個專案不匯，說一聲
        print(f"WARN: {root} scope unresolved ({type(e).__name__}: {e}); treated as private, not exported",
              file=sys.stderr)
        return False


def plan(data_root: Path, user: str, project_roots: List[Path],
         exclude: Iterable[str] = (), include_private: bool = False) -> Tuple[List[Layer], List[str], List[str]]:
    """回 ([(scope, project, layer_root, files, remote_hash)], 被排除名單略過的專案名, 私人或沒宣告略過的專案名)。
    exclude 比的是專案鍵（repo 名，不含同名加的 @n／~n）。專案根要是公開工作區（workspace_is_public）才匯；
    include_private=True（管理者明示）才放行私人與沒宣告的。根層、組織層照匯。"""
    exclude = list(exclude)
    skipped: List[str] = []
    private: List[str] = []
    mem = data_root / "memory"
    local = mem / "_local"
    personal = mem / "personal" / user
    layers: List[Layer] = []
    layers.append(("global", None, mem, stat_files(mem, skip_dirs=[local, mem / "personal"]), ""))
    layers.append(("local", None, local, stat_files(local), ""))
    layers.append(("personal", None, personal, stat_files(personal), ""))
    orgs = [o.resolve() for o in org_roots(data_root)]
    for o in orgs:
        root = o / ".claude" / "memory"
        layers.append(("org", None, root, stat_files(root), ""))
    seen_roots: set = set()
    used_keys: Dict[str, str] = {}   # 專案鍵 → 遠端雜湊，判同名撞鍵
    for pr in project_roots:
        if pr.resolve() in orgs or pr.resolve() in seen_roots:
            continue   # 組織層 repo 不算專案；同一個根只匯一次
        seen_roots.add(pr.resolve())
        root = pr / ".claude" / "memory"
        if not root.is_dir():
            continue
        url = remote_url(pr)
        key, h = repo_key(pr, url), remote_hash(url)
        if is_excluded(key, exclude):
            if key not in skipped:   # 同一個 repo 的另一份 checkout 只列一次
                skipped.append(key)
            continue
        if not include_private and not workspace_is_public(pr, data_root):
            if key not in private:
                private.append(key)
            continue
        if key in used_keys:
            # 同名：同一個 repo 的另一份 checkout 用 @2，不同 repo 用 ~2；伺服器照 remote_hash 分
            n = 2
            while f"{key}@{n}" in used_keys or f"{key}~{n}" in used_keys:
                n += 1
            key = f"{key}@{n}" if used_keys[key] == h else f"{key}~{n}"
        used_keys[key] = h
        # 專案裡的個人卡（personal/<user>/）另算 scope=personal 加 project，跟伺服器卡鍵的枚舉一致
        proj_personal = root / "personal" / user
        layers.append(("project", key, root, stat_files(root, skip_dirs=[root / "personal"]), h))
        layers.append(("personal", key, proj_personal, stat_files(proj_personal), h))
    return [l for l in layers if l[3]], skipped, private


def write_export(dest_me: Path, layers: List[Layer], user: str, mid: str, version: str,
                 dry_run: bool = False) -> Dict[str, object]:
    """把 plan 的各層統計檔照「範圍／專案／原始相對路徑」複製到 dest_me（<dest>/<user>@<machine_id>），寫 manifest.json；
    回 manifest（layers 每列 {scope, project, files, remote_hash?}）。dry_run 只算不寫。
    lib/server_proxy 套 job/stats_export 時也叫這支（寫到暫存目錄，再交給 parse_export）。"""
    manifest: Dict[str, object] = {
        "user": user, "machine_id": mid,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "version": version,
        "layers": [],
    }
    for scope, project, layer_root, files, rhash in layers:
        target = dest_me / scope / project if project else dest_me / scope
        for f in files:
            out = target / f.relative_to(layer_root)
            if not dry_run:
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, out)
        row = {"scope": scope, "project": project, "files": len(files)}
        if rhash:
            row["remote_hash"] = rhash
        manifest["layers"].append(row)  # type: ignore[union-attr]
    if not dry_run:
        dest_me.mkdir(parents=True, exist_ok=True)
        (dest_me / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
                                               newline="\n")
    return manifest
