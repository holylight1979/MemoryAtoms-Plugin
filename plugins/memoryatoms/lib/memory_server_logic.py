"""memory_server_logic.py — 晉升相關的純邏輯：伺服器與本機（LocalServer）共用同一支。

做什麼：
  - 卡鍵字串 atom_key_str / parse_atom_key_str：{scope, project?, project_hash?, user?, path} ↔ "scope:project:project_hash:user:path"。
  - repo 卡鍵 repo_card_atom_key（repo 裡某層的卡片相對路徑 → 卡鍵）、遠端 URL 正規化 normalize_remote_url 與雜湊 remote_hash
    （同一個 repo 的 https／ssh／帶帳號／大小寫主機寫法算出同一個 project_hash）、專案名 repo_name_from_url。
    客端、伺服器、匯出工具都用這幾支。
  - 計數：stored_to_counts（今天 access.json 含先驗值的數字 → 純次數）、use_delta（一筆 use 事件依權重加到 α 或 β）、
    aggregate（同卡相加）。
  - Wilson 下界 wilson_lb、慢衰減 decay、晉升判定 decide_promotions、卡片目前等級 card_level。
  - 套用等級寫入 apply_level / apply_level_text：先改知識行，全部同級後才改檔頭 Confidence。
  - 折票 fold_vote_steps（逐票判定）、fold_vote_deltas（每張卡該加的 α／β）。
  純模組：吃資料、回結果；不碰檔案、不碰 HTTP、不 import hooks。檔案讀寫留在呼叫端
  （本機：hooks/wg_atoms_iterate.py、lib/atom_feedback.py；伺服器端）。

  α／β 一律是純次數（不含先驗值）。今天的 lib/atom_access.py 存的是含先驗值 1 的數字，
  進來前先過 stored_to_counts。門檻鍵名沿用 workflow/config.json 的 usefulness 段。

怎麼跑：被 import 用，不單獨執行。
  自測（行為保持，預期值取舊碼）：python -X utf8 -m pytest hooks/verify/verify_memory_server_logic.py -q
"""

from __future__ import annotations

import hashlib
import math
import re
from urllib.parse import urlsplit
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

# ── 預設門檻（usefulness 段缺鍵時用；數值與 lib/atom_access.py 同名常數相同，verify 會比對） ──
USEFULNESS_PRIOR = 1          # 今天 access.json 的 α、β 起點（成功、失敗各 1）
WILSON_Z_DEFAULT = 1.28
PROMOTE_LB_DEFAULT = 0.6
MIN_N_DEFAULT = 3
FIX_MIN_N_DEFAULT = 10
DECAY_LAMBDA_DEFAULT = 0.97

# ── 等級 ───────────────────────────────────────────────────
LEVEL_TEMP = "[臨]"
LEVEL_OBSERVED = "[觀]"
LEVEL_FIXED = "[固]"

METHOD_USEFULNESS = "usefulness"   # [臨]→[觀]：效用達標自動升
METHOD_MANUAL = "manual"           # [觀]→[固]：只在手動請求時升

_KNOWLEDGE_LEVEL_RE = re.compile(r"^- \[([臨觀固])\]")
_HEADER_LEVEL_RE = re.compile(r"^- Confidence:\s*(\[[臨觀固]\])\s*$")

# ── 票 ─────────────────────────────────────────────────────
VERDICTS = ("helpful", "misleading")
VERDICT_DELTA = {"helpful": (1.0, 0.0), "misleading": (0.0, 1.0)}   # 一票加到 (α, β) 的量
# 逐票判定的結果；字串與 lib/atom_feedback.fold_votes 回傳的計數鍵相同
VOTE_APPLY = "applied"
VOTE_SKIPPED = "skipped"       # 已折過（id 在已套清單）
VOTE_MISSING = "missing"       # 卡不存在：不算已套，下次再試
VOTE_BAD = "bad_lines"         # 欄位缺、格式壞、verdict 不認得


# ── 卡鍵 ───────────────────────────────────────────────────

# 卡鍵字串的段落順序；path 放最後（路徑可含冒號，只切前面幾段）
ATOM_KEY_FIELDS = ("scope", "project", "project_hash", "user", "path")
_ATOM_KEY_OPTIONAL = ("project", "project_hash", "user")   # 沒有就留空段；必填與否由 lib/memory_server_protocol 驗


def atom_key_str(atom_key: Mapping[str, Any]) -> str:
    """卡鍵物件 {scope, project?, project_hash?, user?, path} → "scope:project:project_hash:user:path"
    （沒有的欄位留空段）。只當 dict 鍵用；同鍵＝五段都相同。"""
    return ":".join(str(atom_key.get(f) or "") for f in ATOM_KEY_FIELDS)


def parse_atom_key_str(key: str) -> Dict[str, str]:
    """atom_key_str 的反向；空段的選填欄位不帶。path 可含冒號（只切前四個）。"""
    parts = key.split(":", len(ATOM_KEY_FIELDS) - 1)
    if len(parts) != len(ATOM_KEY_FIELDS) or not parts[0] or not parts[-1]:
        raise ValueError(f"bad atom key string: {key!r}")
    fields = dict(zip(ATOM_KEY_FIELDS, parts))
    return {f: v for f, v in fields.items() if v or f not in _ATOM_KEY_OPTIONAL}


# 卡住哪一層 → 卡鍵的 scope；personal/<人>/ 底下的卡算那個人的 personal 層（根層與專案層才有，組織層不分人）
LOCAL_DIR = "_local"                 # 根層 memory/_local/：本地卡（同 lib/atom_spec.LOCAL_DIR_NAME）
PERSONAL_DIR = "personal"            # 層根底下 personal/<人>/（同 lib/atom_spec.PERSONAL_DIR_NAME）
_LAYERS_WITH_PERSONAL = ("global", "project")
_REPO_LAYERS = ("global", "local", "org", "project")


def repo_card_atom_key(layer_scope: str, project: Optional[str], project_hash: Optional[str], rel_path: str,
                       user_from_path: bool = True) -> Dict[str, str]:
    """repo 裡某一層的卡片相對路徑（相對該層根：根層 memory/、本地 memory/_local/、組織層與專案層 .claude/memory/）→ 卡鍵。
    layer_scope：global／local／org／project。根層路徑開頭是 _local/ 的算 local；user_from_path 時，根層與專案層
    personal/<u>/... 算 u 的 personal 卡（專案層的帶 project）。project、project_hash 只在專案層用；project_hash 空就不帶。"""
    if layer_scope not in _REPO_LAYERS:
        raise ValueError(f"unknown layer scope: {layer_scope!r}; expected one of {_REPO_LAYERS}")
    rel = rel_path.replace("\\", "/")
    if layer_scope == "global" and rel.startswith(f"{LOCAL_DIR}/"):
        return {"scope": "local", "path": rel[len(LOCAL_DIR) + 1:]}
    fields: Dict[str, str] = {}
    if layer_scope == "project":
        if not project:
            raise ValueError("project layer needs project")
        fields["project"] = project
        if project_hash:
            fields["project_hash"] = project_hash
    if user_from_path and layer_scope in _LAYERS_WITH_PERSONAL \
            and rel.lower().startswith(f"{PERSONAL_DIR}/") and rel.count("/") >= 2:
        user, rest = rel[len(PERSONAL_DIR) + 1:].split("/", 1)
        return {"scope": "personal", **fields, "user": user, "path": rest}
    return {"scope": layer_scope, **fields, "path": rel}


_SCP_LIKE_RE = re.compile(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.+)$")   # git@host:team/x.git（沒有 ://）
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")                      # Windows 本機路徑 C:\repos\x


def normalize_remote_url(url: str) -> str:
    """遠端 URL → 只留「主機/路徑」：去協定、帳號密碼、埠、結尾 .git 與斜線，主機小寫，路徑大小寫照留；
    git@host:path 轉成 host/path；本機路徑只把反斜線換斜線、去結尾斜線。空字串回空字串。
    埠也去掉：同一台 git 主機的 https（無埠）與 ssh（常見 2222）是同一個 repo。"""
    url = (url or "").strip()
    if not url:
        return ""
    if _DRIVE_RE.match(url):
        return url.replace("\\", "/").rstrip("/")
    if "://" in url:
        parts = urlsplit(url)
        host, path = (parts.hostname or "").lower(), parts.path
    else:
        m = _SCP_LIKE_RE.match(url)
        if not m:
            return url.replace("\\", "/").rstrip("/")
        host, path = m.group(1).lower(), m.group(2)
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")
    return f"{host}/{path}" if host else path


def remote_hash(url: str) -> str:
    """專案的 project_hash：正規化後遠端 URL 的 sha1 前 8 碼（分同名不同 repo）；沒有遠端回空字串。"""
    norm = normalize_remote_url(url)
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:8] if norm else ""


def repo_name_from_url(url: str) -> str:
    """專案名（卡鍵與 who 的 project）：遠端 URL 的最後一段去掉 .git；拿不到回空字串，呼叫端改用資料夾名。"""
    if not url:
        return ""
    last = url.rstrip("/").split("/")[-1].split(":")[-1]
    return last[:-4] if last.endswith(".git") else last


# ── 計數 ───────────────────────────────────────────────────

def stored_to_counts(useful_hits: Any, used_fail: Any, prior: float = USEFULNESS_PRIOR) -> Tuple[float, float]:
    """今天 access.json 的 (useful_hits, used_fail)（含先驗值）→ 純次數 (成功, 失敗)。
    缺值或 0 當作先驗值；扣完小於 0 當 0。算式同 lib/atom_access.usefulness_stats。"""
    alpha = float(useful_hits or prior)
    beta = float(used_fail or prior)
    return max(0.0, alpha - prior), max(0.0, beta - prior)


USE_WEIGHT_FULL = 1.0   # use 事件沒帶 weight＝算一整次（成敗明確的回合、舊客端）


def use_weight(msg: Optional[Mapping[str, Any]]) -> float:
    """use/success、use/fail 的 msg 帶的權重；沒帶＝一整次。範圍 0～1 由 lib/memory_server_protocol 驗。"""
    if not msg or "weight" not in msg:
        return USE_WEIGHT_FULL
    return float(msg["weight"])


def use_delta(success: bool, weight: float = USE_WEIGHT_FULL) -> Tuple[float, float]:
    """一筆 use 事件加到 (α, β) 的量：成功加在 α、失敗加在 β，加的是 weight 不是 1
    （回合成敗不明但卡確定被用到＝半次，見 usefulness.unknown_used_weight）。
    伺服器端與本機（lib/atom_access.record_usefulness）都用這支。"""
    w = float(weight)
    return (w, 0.0) if success else (0.0, w)


def aggregate(rows: Iterable[Tuple[Mapping[str, Any], float, float]]) -> Dict[str, Tuple[float, float]]:
    """rows 每筆 (atom_key 物件, α, β) 純次數；同鍵相加，回 {atom_key_str: (α, β)}，鍵排序。
    用 math.fsum：小數次數（衰減過的）相加結果不受輸入順序影響。"""
    alphas: Dict[str, List[float]] = {}
    betas: Dict[str, List[float]] = {}
    for atom_key, alpha, beta in rows:
        key = atom_key_str(atom_key)
        alphas.setdefault(key, []).append(float(alpha))
        betas.setdefault(key, []).append(float(beta))
    return {key: (math.fsum(alphas[key]), math.fsum(betas[key])) for key in sorted(alphas)}


def _wilson_lower_bound(successes: float, n: float, z: float) -> float:
    """二項比例的 Wilson score 下界；n≤0 回 0.0。算式同 lib/atom_access.wilson_lower_bound。"""
    if n <= 0:
        return 0.0
    phat = successes / n
    denom = 1.0 + (z * z) / n
    centre = phat + (z * z) / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + (z * z) / (4.0 * n)) / n)
    lb = (centre - margin) / denom
    return max(0.0, min(1.0, lb))


def wilson_lb(alpha: float, beta: float, z: float, prior: float = 1.0) -> Tuple[float, float]:
    """純次數 (α 成功, β 失敗) → (Wilson 下界, n=α+β)。負數當 0。

    prior 不進公式：今天的下界就是在扣掉先驗值後的純次數上算（lib/atom_access.usefulness_stats），
    把先驗值加回去會讓每張卡的下界都跟今天不同、本機晉升結果不再逐位元相同。先驗值只活在
    今天的存檔格式裡，轉換用 stored_to_counts。參數留著只為對齊已定的簽名，傳什麼結果都一樣。"""
    successes = max(0.0, float(alpha))
    failures = max(0.0, float(beta))
    n = successes + failures
    return _wilson_lower_bound(successes, n, z), n


def decay(alpha: float, beta: float, lam: float, days: float) -> Tuple[float, float]:
    """慢衰減：純次數各乘 lam**days（每衰減一次把證據往先驗值拉 1−lam）。
    今天的本機 SessionEnd 每天至多衰減一次，等於 days=1：α←1+λ(α−1) 換成純次數就是 α_純←λ·α_純。"""
    factor = lam ** days
    return alpha * factor, beta * factor


# ── 晉升判定 ───────────────────────────────────────────────

def _threshold_values(thresholds: Mapping[str, Any]) -> Tuple[float, int, int, float]:
    """usefulness 段 → (promote_lb, min_n, fix_min_n, wilson_z)；缺鍵用預設，轉型同 wg_atoms_iterate。"""
    return (
        float(thresholds.get("promote_lb", PROMOTE_LB_DEFAULT)),
        int(thresholds.get("min_n", MIN_N_DEFAULT)),
        int(thresholds.get("fix_min_n", FIX_MIN_N_DEFAULT)),
        float(thresholds.get("wilson_z", WILSON_Z_DEFAULT)),
    )


def decide_promotions(
    stats: Mapping[str, Tuple[float, float]],
    current_levels: Mapping[str, str],
    thresholds: Mapping[str, Any],
    manual_requests: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """哪些卡該升級。stats：{atom_key_str: (α, β)} 純次數；current_levels：{atom_key_str: "[臨]"／"[觀]"／"[固]"}；
    thresholds：usefulness 段；manual_requests：有手動請求升 [固] 的 atom_key_str。

    規則（同今天）：[臨]→[觀] 下界 ≥ promote_lb 且 n ≥ min_n，自動；[觀]→[固] 只在手動請求、
    下界 ≥ promote_lb 且 n ≥ fix_min_n。沒有等級的卡不判。
    回 [{atom_key_str, from, to, lb, n, method}]，依 atom_key_str 排序（輸入順序不影響結果）。
    未確認的自動萃取碎片不得自動升，這道卡片內文的閘在持有卡片全文的呼叫端（hooks/wg_atoms_realm
    _autocapture_unconfirmed_from_text）。"""
    promote_lb, min_n, fix_min_n, z = _threshold_values(thresholds)
    manual = set(manual_requests)
    decided: List[Dict[str, Any]] = []
    for key in sorted(stats):
        level = current_levels.get(key)
        if level == LEVEL_TEMP:
            to, need_n, method = LEVEL_OBSERVED, min_n, METHOD_USEFULNESS
        elif level == LEVEL_OBSERVED and key in manual:
            to, need_n, method = LEVEL_FIXED, fix_min_n, METHOD_MANUAL
        else:
            continue
        alpha, beta = stats[key]
        lb, n = wilson_lb(alpha, beta, z)
        if n >= need_n and lb >= promote_lb:
            decided.append({"atom_key_str": key, "from": level, "to": to, "lb": lb, "n": n, "method": method})
    return decided


def card_level(md_text: str) -> str:
    """卡片拿去判晉升的等級：有任何 `- [臨]` 知識行就是 [臨]（今天的本機掃描只要有 [臨] 行就會升），
    否則看檔頭 Confidence；都沒有回空字串。"""
    header = ""
    for line in md_text.split("\n"):
        m = _KNOWLEDGE_LEVEL_RE.match(line)
        if m and m.group(1) == "臨":
            return LEVEL_TEMP
        h = _HEADER_LEVEL_RE.match(line)
        if h and not header:
            header = h.group(1)
    return header


# ── 套用等級寫入 ───────────────────────────────────────────
# [臨]→[觀] 照本機 SessionEnd（hooks/wg_atoms_iterate）的寫法；[觀]→[固] 照手動晉升
# （tools/workflow-guardian-mcp/lib/atom-tools.js toolAtomPromote）的寫法。兩條規則不同，各自逐位元照舊。

# js 的行尾字元（`.`、`^`、`$` 以它們分行）與 `\s` 的字元集；Python 的 `\s`、`$` 定義不同，所以寫明
_JS_LINE_END = "\n\r\u2028\u2029"
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
# js：content.replace(/^- Confidence:[ \t]*.+$/m, "- Confidence: [固]")——第一個 Confidence 行整行換掉
_FIXED_HEADER_RE = re.compile(
    "(?:^|(?<=[" + _JS_LINE_END + "]))- Confidence:[ \t]*[^" + _JS_LINE_END + "]+")
# js：new RegExp("^(\\s*- )\\[觀\\]")——行首（可縮排）的 [觀] 條目
_FIXED_LINE_RE = re.compile("^([" + _JS_SPACE + r"]*- )\[觀\]")


def _apply_observed(md_text: str) -> Tuple[str, List[str], bool]:
    """[臨]→[觀]（本機 SessionEnd 規則）：全文行首 `- [臨]` 改 `- [觀]`；改完後全卡的等級標記都是 [觀]，
    才把檔頭 `- Confidence: [臨]` 改成 [觀]。沒有可改的行就原文照回。換行只認 LF（CR 留在行尾）。"""
    lines = md_text.split("\n")
    items: List[str] = []
    for i, line in enumerate(lines):
        if line.startswith("- [臨]"):
            lines[i] = line.replace("- [臨]", "- [觀]", 1)
            items.append(line.split("[臨]", 1)[-1].strip()[:60])
    if not items:
        return md_text, [], False

    marks = set()
    for line in lines:
        m = _KNOWLEDGE_LEVEL_RE.match(line)
        if m:
            marks.add(m.group(1))
    header_changed = False
    if marks == {"觀"}:
        for i, line in enumerate(lines):
            hm = re.match(r"^(- Confidence:\s*)\[臨\]\s*$", line)
            if hm:
                lines[i] = f"{hm.group(1)}[觀]"
                header_changed = True
                break
    return "\n".join(lines), items, header_changed


def _apply_fixed(md_text: str) -> Tuple[str, List[str], bool]:
    """[觀]→[固]（手動晉升規則）：去掉開頭 BOM；第一個 `- Confidence:` 行不論原值整行換成 [固]；
    再只在「## 知識」開頭的段落內（到下一個 `## ` 標題為止），把行首可縮排的 `- [觀]` 改成 `- [固]`。"""
    text = md_text[1:] if md_text.startswith("\ufeff") else md_text
    text, header_count = _FIXED_HEADER_RE.subn(lambda _m: f"- Confidence: {LEVEL_FIXED}", text, count=1)
    lines = text.split("\n")
    items: List[str] = []
    in_knowledge = False
    for i, line in enumerate(lines):
        if line.startswith("## "):
            in_knowledge = line.startswith("## 知識")
            continue
        m = _FIXED_LINE_RE.match(line) if in_knowledge else None
        if m:
            rest = line[m.end():]
            lines[i] = m.group(1) + LEVEL_FIXED + rest
            items.append(rest.strip()[:60])
    return "\n".join(lines), items, header_count > 0


_APPLY_BY_LEVEL = {LEVEL_OBSERVED: _apply_observed, LEVEL_FIXED: _apply_fixed}


def apply_level(md_text: str, to: str) -> Tuple[str, List[str], bool]:
    """對卡片全文套用等級 to（"[觀]" 或 "[固]"），回 (新全文, 每條被改的知識行摘要（前 60 字）, 檔頭改了沒)。
    [觀] 與本機 SessionEnd 晉升、[固] 與手動 atom_promote 的寫入結果逐字元相同（規則見兩支私有函式）。
    呼叫端讀卡的方式也要照舊：[觀] 用 Path.read_text（CRLF 已變 LF），[固] 照原樣讀（js 不轉換行）。"""
    if to not in _APPLY_BY_LEVEL:
        raise ValueError(f"cannot promote to {to!r}; expected one of {sorted(_APPLY_BY_LEVEL)}")
    return _APPLY_BY_LEVEL[to](md_text)


def apply_level_text(md_text: str, to: str) -> str:
    """apply_level 只要新全文的版本（客端照回信套用等級用）。"""
    return apply_level(md_text, to)[0]


# ── 折票 ───────────────────────────────────────────────────

def fold_vote_steps(
    votes: Iterable[Any], applied_ids: Iterable[str],
    exists: Optional[Callable[[str], bool]] = None,
) -> Iterator[Tuple[str, Any]]:
    """逐票判定，依輸入順序一票吐一步 (結果, 內容)：
      (VOTE_APPLY, (id, path_rel, verdict))：該折；(VOTE_SKIPPED, id)：已折過；
      (VOTE_MISSING, path_rel)：卡不存在，不算已折；(VOTE_BAD, None)：壞票（解析失敗的行傳 None 進來）。
    applied_ids 是已折清單（不會被改）；同一批裡重複的 id 只折第一張。
    exists(path_rel)：卡在不在；None＝都當存在。一步一步吐，呼叫端可以邊判邊寫（判定順序與今天的折票迴圈相同）。"""
    seen = set(applied_ids)
    for v in votes:
        try:
            vid, rel, verdict = v["id"], v["path_rel"], v["verdict"]
        except (KeyError, TypeError):
            yield VOTE_BAD, None
            continue
        if verdict not in VERDICTS:
            yield VOTE_BAD, None
            continue
        if vid in seen:
            yield VOTE_SKIPPED, vid
            continue
        if exists is not None and not exists(rel):
            yield VOTE_MISSING, rel
            continue
        seen.add(vid)
        yield VOTE_APPLY, (vid, rel, verdict)


def fold_vote_deltas(
    votes: Iterable[Any], applied_ids: Iterable[str],
    exists: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Tuple[float, float]]:
    """每張卡該加的 (α, β) 增量，鍵是票上的 path_rel（相對該層根目錄；換成 atom_key 由知道是哪一層的呼叫端做）。
    helpful 加 α、misleading 加 β；判定同 fold_vote_steps。不寫檔。"""
    deltas: Dict[str, Tuple[float, float]] = {}
    for step, value in fold_vote_steps(votes, applied_ids, exists):
        if step != VOTE_APPLY:
            continue
        _vid, rel, verdict = value
        da, db = VERDICT_DELTA[verdict]
        a, b = deltas.get(rel, (0.0, 0.0))
        deltas[rel] = (a + da, b + db)
    return deltas
