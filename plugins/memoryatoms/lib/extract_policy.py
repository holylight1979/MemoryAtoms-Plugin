"""extract_policy.py — 自動萃取的落點策略：讀組織層與專案層的策略檔，依使用者職能與證據決定卡片落在哪一層。

做什麼：組織層 <組織層 repo>/config/extract-policy.json 宣告「哪些職能受管、預設收窄到哪個 scope、各階段落點」；
專案層 <專案記憶目錄>/_meta/extract-policy.json 宣告「碰到哪些檔算 planned／confirmed 的證據」，也可以改暫存資料夾名。
兩檔合併成 Policy；檔裡的問題（未知鍵、放錯層、非法值）都不致命，合法部分照用，問題放進 Policy.problems 讓呼叫端印一行。
意圖偵測：受管職能的口語（發想、試做、寫企劃、定案）不像程式人員的決策句，職能可帶自己的階段詞 signal_cues（字串陣列）
與門檻 signal_threshold（沒寫用 DEFAULT_SIGNAL_CUES／DEFAULT_SIGNAL_THRESHOLD）；UserPromptSubmit 前置閘拿 RoleView 的這兩項
給 wg_extraction.detect_role_signal（階段詞＋目標物兩訊號組合），受管職能的話才進得了候選佇列。
路由：effective_for 挑出這位使用者受管的職能 → evidence_stage 看動到的檔有沒有命中證據樣式 → resolve_stage 定階段
→ route 回落點（staging／personal／shared／global）：每個階段的目標取組織層 stage_targets（沒寫用預設；trial 沒寫跟職能的
default_scope），再跟現行分層判出的 scope 取窄，所以任何階段都不會比今天寬。全是純函式：不讀環境變數、不碰狀態檔。

怎麼叫：使用者端 hooks/user-extract-worker.py 與伺服器端的萃取工作直接 import 本模組，
先 load_policy(組織層根, 專案記憶目錄)，再 effective_for → evidence_stage → resolve_stage → route；
L2 樣板要的職能提示句用 role_hint_for（受管職能一定非空）；要讓模型沿用既有發想主題名時用 role_hint_with_topics。
檢查一份策略檔：python -X utf8 lib/extract_policy.py --check <檔> --layer org|project
（乾淨印一行 OK、exit 0；有問題每條一行、exit 1；檔不存在或壞 JSON 也 exit 1）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    from . import i18n
except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
    import i18n

STAGES = ("ideation", "trial", "planned", "confirmed")
SCOPES_ALLOWED = ("personal", "shared")
DEFAULT_STAGE_TARGETS = {"ideation": "staging", "trial": "personal", "planned": "personal", "confirmed": "shared"}
DEFAULT_STAGING_DIR = "_staging"
ORG_FILE_REL = Path("config") / "extract-policy.json"      # 相對組織層 repo 根
PROJECT_FILE_REL = Path("_meta") / "extract-policy.json"   # 相對專案記憶目錄

LAYERS = ("org", "project")
_SUPPORTED_VERSION = 1
_IDEATION_TARGETS = ("staging",) + SCOPES_ALLOWED           # stage_targets：只有 ideation 准 staging，其餘只收 SCOPES_ALLOWED
_EVIDENCE_STAGES = ("planned", "confirmed")                 # stage_evidence 只收這兩階段
_LAYER_KEYS = {"org": ("version", "roles", "stage_targets", "staging_dir"),
               "project": ("version", "stage_evidence", "staging_dir")}
_ROLE_KEYS = ("default_scope", "l2_hint", "signal_cues", "signal_threshold")
DEFAULT_SIGNAL_THRESHOLD = 0.4                              # 同 wg_extraction 的預設門檻
# 受管職能（企劃等）的預設階段詞，涵蓋四階段口語。只是兩訊號裡的一個：wg_extraction.detect_role_signal 要再配上
# 目標物（講的是哪個東西）才過門檻，所以收常見口語也不會讓閒聊過關。
DEFAULT_SIGNAL_CUES: Tuple[str, ...] = (
    # 發想
    "在想", "想法", "發想", "先記著", "還沒定", "構想", "點子", "要不要", "會不會", "如果",
    # 嘗試
    "試試", "試看看", "先改", "還沒看效果", "改成",
    # 規劃
    "企劃書", "寫進", "排期", "規劃", "文件",
    # 確認
    "確認過", "定了", "定稿", "照這樣", "完工", "做完了",
    # 通則
    "一律", "都先", "以後",
)
_CUE_ALLOWED = "list of words"
_THRESHOLD_ALLOWED = "number > 0"
_SLUG_MAX = 60
_SLUG_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class RolePolicy:
    default_scope: str
    l2_hint: str = ""
    signal_cues: Tuple[str, ...] = DEFAULT_SIGNAL_CUES
    signal_threshold: float = DEFAULT_SIGNAL_THRESHOLD


@dataclass(frozen=True)
class Policy:
    roles: Mapping[str, RolePolicy]
    stage_targets: Mapping[str, str]          # 預設疊組織層；trial 只在組織層明寫時才有（沒寫由 effective_for 用職能的 default_scope 補）
    stage_evidence: Mapping[str, Tuple[str, ...]]
    staging_dir: str
    sources: Tuple[str, ...]
    problems: Tuple[str, ...]

    @staticmethod
    def empty() -> "Policy":
        return Policy(MappingProxyType({}), MappingProxyType(_base_stage_targets()), MappingProxyType({}),
                      DEFAULT_STAGING_DIR, (), ())

    def is_empty(self) -> bool:
        return not self.roles


@dataclass(frozen=True)
class RoleView:
    role: str
    default_scope: str
    l2_hint: str
    stage_targets: Mapping[str, str]          # 四個階段都有：預設疊組織層，trial 沒明寫＝default_scope
    stage_evidence: Mapping[str, Tuple[str, ...]]
    staging_dir: str
    signal_cues: Tuple[str, ...] = DEFAULT_SIGNAL_CUES                    # 受管職能的意圖偵測階段詞（多職能取聯集）
    signal_threshold: float = DEFAULT_SIGNAL_THRESHOLD                     # 多職能取最低


@dataclass(frozen=True)
class Route:
    target: str                      # "staging" | "personal" | "shared" | "global"
    depends: Tuple[str, ...] = ()


def _base_stage_targets() -> Dict[str, str]:
    """預設落點去掉 trial：trial 沒被組織層明寫時跟職能的 default_scope 走，不在這裡定死。"""
    return {stage: target for stage, target in DEFAULT_STAGE_TARGETS.items() if stage != "trial"}


# ── 讀檔與驗證 ──────────────────────────────────────────────

def load_json(path: Path) -> Tuple[Optional[dict], List[str]]:
    """不存在 → (None, [])；讀不到、壞 JSON、最外層不是物件 → (None, ["<path>: <原因>"])。"""
    path = Path(path)
    if not path.is_file():
        return None, []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as e:
        return None, [i18n.t("hook.extract_policy.read_failed", path=path, error=e)]
    except ValueError as e:
        return None, [i18n.t("hook.extract_policy.bad_json", path=path, error=e)]
    if not isinstance(data, dict):
        return None, [i18n.t("hook.extract_policy.not_object", path=path)]
    return data, []


def _staging_dir_ok(value: object) -> bool:
    """單層資料夾名：非空字串、不含路徑分隔、不是 . 或 ..。"""
    return (isinstance(value, str) and value.strip() == value and value not in ("", ".", "..")
            and not _SLUG_ILLEGAL_RE.search(value))


def _clean(data: object, layer: str) -> Tuple[dict, List[str]]:
    """把一層的 dict 篩成只剩合法部分 → (乾淨 dict, 問題清單)。validate 與 merge 共用這一份判斷。"""
    if layer not in LAYERS:
        raise ValueError(f"layer must be one of {LAYERS}: {layer!r}")
    problems: List[str] = []
    clean: dict = {}
    if not isinstance(data, dict):
        return clean, [i18n.t("hook.extract_policy.layer_not_object", layer=layer)]
    allowed = _LAYER_KEYS[layer]
    for name in data:
        if name in allowed:
            continue
        if layer == "org" and name == "stage_evidence":
            problems.append(i18n.t("hook.extract_policy.org_has_evidence", field=name))
        elif layer == "project" and name == "roles":
            problems.append(i18n.t("hook.extract_policy.project_has_roles", field=name))
        else:
            problems.append(i18n.t("hook.extract_policy.unknown_key", field=name))

    if "version" in data and data["version"] != _SUPPORTED_VERSION:
        problems.append(i18n.t("hook.extract_policy.bad_version", field="version", value=data["version"],
                               supported=_SUPPORTED_VERSION))

    if layer == "org":
        if "roles" not in data:
            problems.append(i18n.t("hook.extract_policy.roles_missing", field="roles"))
        else:
            clean["roles"] = _clean_roles(data["roles"], problems)
        if "stage_targets" in data:
            clean["stage_targets"] = _clean_stage_targets(data["stage_targets"], problems)
    else:
        if "stage_evidence" in data:
            clean["stage_evidence"] = _clean_stage_evidence(data["stage_evidence"], problems)

    if "staging_dir" in data:
        if _staging_dir_ok(data["staging_dir"]):
            clean["staging_dir"] = data["staging_dir"]
        else:
            problems.append(i18n.t("hook.extract_policy.bad_staging_dir", field="staging_dir", value=data["staging_dir"]))
    return clean, problems


def _clean_roles(raw: object, problems: List[str]) -> Dict[str, RolePolicy]:
    if not isinstance(raw, dict):
        problems.append(i18n.t("hook.extract_policy.not_dict", field="roles"))
        return {}
    roles: Dict[str, RolePolicy] = {}
    for name, spec in raw.items():
        field = f"roles.{name}"
        if not isinstance(spec, dict):
            problems.append(i18n.t("hook.extract_policy.not_dict", field=field))
            continue
        for extra in spec:
            if extra not in _ROLE_KEYS:
                problems.append(i18n.t("hook.extract_policy.unknown_key", field=f"{field}.{extra}"))
        scope = spec.get("default_scope")
        if scope not in SCOPES_ALLOWED:
            problems.append(i18n.t("hook.extract_policy.bad_scope", field=f"{field}.default_scope", value=scope,
                                   allowed="/".join(SCOPES_ALLOWED)))
            continue
        hint = spec.get("l2_hint", "")
        if not isinstance(hint, str):
            problems.append(i18n.t("hook.extract_policy.not_string", field=f"{field}.l2_hint"))
            hint = ""
        cues = DEFAULT_SIGNAL_CUES
        if "signal_cues" in spec:
            cues = _clean_cues(spec["signal_cues"], f"{field}.signal_cues", problems)
        threshold = spec.get("signal_threshold", DEFAULT_SIGNAL_THRESHOLD)
        if not _is_number(threshold) or threshold <= 0:
            problems.append(i18n.t("hook.extract_policy.bad_target", field=f"{field}.signal_threshold", value=threshold,
                                   allowed=_THRESHOLD_ALLOWED))
            threshold = DEFAULT_SIGNAL_THRESHOLD
        roles[name] = RolePolicy(default_scope=scope, l2_hint=hint.strip(), signal_cues=cues,
                                 signal_threshold=float(threshold))
    return roles


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clean_cues(raw: object, field: str, problems: List[str]) -> Tuple[str, ...]:
    """signal_cues：字串陣列（階段詞）；不是陣列 → 用預設；不是字串或空字串的元素略過。"""
    if not isinstance(raw, list):
        problems.append(i18n.t("hook.extract_policy.bad_target", field=field, value=raw, allowed=_CUE_ALLOWED))
        return DEFAULT_SIGNAL_CUES
    cues: List[str] = []
    for i, item in enumerate(raw):
        if not (isinstance(item, str) and item.strip()):
            problems.append(i18n.t("hook.extract_policy.not_string", field=f"{field}[{i}]"))
            continue
        cues.append(item.strip())
    return tuple(cues)


def _clean_stage_targets(raw: object, problems: List[str]) -> Dict[str, str]:
    if not isinstance(raw, dict):
        problems.append(i18n.t("hook.extract_policy.not_dict", field="stage_targets"))
        return {}
    targets: Dict[str, str] = {}
    for stage, target in raw.items():
        field = f"stage_targets.{stage}"
        if stage not in STAGES:
            problems.append(i18n.t("hook.extract_policy.bad_stage", field=field, allowed="/".join(STAGES)))
            continue
        allowed = _IDEATION_TARGETS if stage == "ideation" else SCOPES_ALLOWED
        if target not in allowed:
            problems.append(i18n.t("hook.extract_policy.bad_target", field=field, value=target, allowed="/".join(allowed)))
        else:
            targets[stage] = target
    return targets


def _clean_stage_evidence(raw: object, problems: List[str]) -> Dict[str, Tuple[str, ...]]:
    if not isinstance(raw, dict):
        problems.append(i18n.t("hook.extract_policy.not_dict", field="stage_evidence"))
        return {}
    evidence: Dict[str, Tuple[str, ...]] = {}
    for stage, globs in raw.items():
        field = f"stage_evidence.{stage}"
        if stage not in _EVIDENCE_STAGES:
            problems.append(i18n.t("hook.extract_policy.bad_stage", field=field, allowed="/".join(_EVIDENCE_STAGES)))
            continue
        if not isinstance(globs, list):
            problems.append(i18n.t("hook.extract_policy.not_glob_list", field=field))
            continue
        kept = tuple(g.strip() for g in globs if isinstance(g, str) and g.strip())
        if len(kept) != len(globs):
            problems.append(i18n.t("hook.extract_policy.not_glob_list", field=field))
        evidence[stage] = kept
    return evidence


def validate(data: dict, layer: str) -> List[str]:
    """layer "org"|"project"；回問題清單（每條以鍵名開頭），空清單＝乾淨。"""
    return _clean(data, layer)[1]


def merge(org: Optional[dict], project: Optional[dict], *, sources: Sequence[str] = ()) -> Policy:
    """兩層合併成 Policy：職能與階段落點取組織層、證據樣式取專案層、staging_dir 專案層蓋組織層；不合法的部分略過、問題記進 problems。"""
    problems: List[str] = []
    org_clean: dict = {}
    project_clean: dict = {}
    if org is not None:
        org_clean, found = _clean(org, "org")
        problems += [f"org: {p}" for p in found]
    if project is not None:
        project_clean, found = _clean(project, "project")
        problems += [f"project: {p}" for p in found]
    targets = _base_stage_targets()
    targets.update(org_clean.get("stage_targets", {}))
    staging_dir = project_clean.get("staging_dir") or org_clean.get("staging_dir") or DEFAULT_STAGING_DIR
    return Policy(roles=MappingProxyType(dict(org_clean.get("roles", {}))),
                  stage_targets=MappingProxyType(targets),
                  stage_evidence=MappingProxyType(dict(project_clean.get("stage_evidence", {}))),
                  staging_dir=staging_dir, sources=tuple(str(s) for s in sources), problems=tuple(problems))


def load_policy(org_root: Optional[Path], project_memory_dir: Optional[Path]) -> Policy:
    """讀組織層與專案層策略檔（任一 None 或不存在就跳過）→ 驗證 → 合併；problems 含讀檔與驗證問題，驗證問題前面標檔案路徑。"""
    problems: List[str] = []
    sources: List[str] = []
    loaded: Dict[str, Optional[dict]] = {"org": None, "project": None}
    for layer, base, rel in (("org", org_root, ORG_FILE_REL), ("project", project_memory_dir, PROJECT_FILE_REL)):
        if base is None:
            continue
        path = Path(base) / rel
        data, read_problems = load_json(path)
        problems += read_problems
        if data is None:
            continue
        sources.append(str(path))
        problems += [f"{path}: {p}" for p in validate(data, layer)]
        loaded[layer] = data
    if not sources and not problems:
        return Policy.empty()
    policy = merge(loaded["org"], loaded["project"], sources=sources)
    return replace(policy, problems=tuple(problems))


# ── 路由 ────────────────────────────────────────────────────

def effective_for(policy: Policy, roles: Sequence[str]) -> Optional[RoleView]:
    """None＝不受管（roles 空或都沒列）；多個受管職能：default_scope 取最窄（personal 優先），role 取 roles 順序第一個受管的，
    signal_cues 取聯集（照出現順序去重）、signal_threshold 取最低。stage_targets 四階段補齊：trial 沒被組織層明寫＝這裡定出的 default_scope。"""
    managed = [r for r in roles if r in policy.roles]
    if not managed:
        return None
    first = policy.roles[managed[0]]
    scope = "personal" if any(policy.roles[r].default_scope == "personal" for r in managed) else "shared"
    targets = {**DEFAULT_STAGE_TARGETS, "trial": scope, **policy.stage_targets}
    cues = dict.fromkeys(word for r in managed for word in policy.roles[r].signal_cues)
    return RoleView(role=managed[0], default_scope=scope, l2_hint=first.l2_hint,
                    stage_targets=MappingProxyType(targets), stage_evidence=policy.stage_evidence,
                    staging_dir=policy.staging_dir, signal_cues=tuple(cues),
                    signal_threshold=min(policy.roles[r].signal_threshold for r in managed))


def role_hint_for(view: RoleView) -> str:
    """L2 樣板用的職能提示句：組織層有寫 l2_hint 就用它，沒寫給一句預設；受管職能一定非空。"""
    return view.l2_hint or i18n.t("hook.extract_policy.role_hint_default", role=view.role)


# 接在職能提示句後面的一行：既有發想主題（L2 提示詞是中文，跟樣板同語言，不走語言表）
STAGING_TOPICS_LINE = "既有發想主題：{topics}（同一串發想沿用同名，新主題才另取）"


def role_hint_with_topics(view: RoleView, topics: Sequence[str]) -> str:
    """role_hint_for(view)，有既有主題（lib/extract_staging.list_topics）就再接一行讓 L2 挑同名；topics 空＝role_hint_for(view)。"""
    hint = role_hint_for(view)
    names = [t for t in topics if t]
    if not names:
        return hint
    return f"{hint}\n{STAGING_TOPICS_LINE.format(topics='、'.join(names))}"


def narrow(scope_today: str, default_scope: str) -> str:
    """只收窄不放寬：兩邊有一個是 personal 就 personal；"global"（根層）原樣回。"""
    if scope_today == "global":
        return scope_today
    if "personal" in (scope_today, default_scope):
        return "personal"
    return default_scope


def _normalize_rel(path: str) -> str:
    path = str(path).replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _glob_regex(pattern: str) -> "re.Pattern[str]":
    """glob → 整段比對的 regex：**/ 跨零到多層、結尾 ** 吃剩下全部、* 與 ? 不跨 /；不分大小寫。"""
    pattern = _normalize_rel(pattern)
    out: List[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
            else:
                out.append(".*")
                i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


def evidence_stage(view: RoleView, touched_rel_paths: Iterable[str]) -> Tuple[Optional[str], Optional[str]]:
    """動到的檔（相對專案根）有沒有命中證據樣式 → (stage, 命中的路徑)；confirmed 優先於 planned；沒命中 (None, None)。"""
    paths = [_normalize_rel(p) for p in touched_rel_paths if p]
    for stage in ("confirmed", "planned"):
        regexes = [_glob_regex(g) for g in view.stage_evidence.get(stage, ())]
        for path in paths:
            if any(rx.match(path) for rx in regexes):
                return stage, path
    return None, None


def resolve_stage(evidence: Optional[str], l2_stage: Optional[str]) -> str:
    """有證據就照證據；否則 L2 判的 ideation／trial 才收；其餘一律 trial。"""
    if evidence:
        return evidence
    if l2_stage in ("ideation", "trial"):
        return l2_stage
    return "trial"


def route(view: RoleView, stage: str, scope_today: str, evidence_rel: Optional[str] = None) -> Route:
    """依階段給落點：目標取 view.stage_targets[stage]，staging（只有 ideation 准）直接落暫存，其餘跟 scope_today 取窄；
    scope_today 是現行分層判出的 scope，"global"（根層）原樣回；planned 有證據路徑就帶 depends=("path:<路徑>",)。"""
    if scope_today == "global":
        return Route("global")
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}; expected one of {STAGES}")
    target = view.stage_targets[stage]
    if target == "staging":
        return Route("staging")
    depends = ("path:" + evidence_rel,) if stage == "planned" and evidence_rel else ()
    return Route(narrow(scope_today, target), depends)


# ── 暫存檔落點 ──────────────────────────────────────────────

def topic_slug(topic: str, fallback: str) -> str:
    """檔名用：去頭尾空白、空白轉 "-"、去掉 Windows 檔名非法字元與 /\\、最長 60 字元；清完是空的回 fallback。"""
    slug = re.sub(r"\s+", "-", (topic or "").strip())
    slug = _SLUG_ILLEGAL_RE.sub("", slug)[:_SLUG_MAX]
    return slug or fallback


def staging_file(memory_dir: Path, user: str, staging_dir: str, slug: str) -> Path:
    """<memory_dir>/personal/<user>/<staging_dir>/<slug>.md"""
    return Path(memory_dir) / "personal" / user / staging_dir / f"{slug}.md"


# ── 命令列 ──────────────────────────────────────────────────

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=i18n.t("cli.extract_policy.description"))
    parser.add_argument("--check", required=True, type=Path, help=i18n.t("cli.extract_policy.arg_check"))
    parser.add_argument("--layer", required=True, choices=LAYERS, help=i18n.t("cli.extract_policy.arg_layer"))
    args = parser.parse_args(argv)
    data, problems = load_json(args.check)
    if data is None and not problems:
        problems = [i18n.t("cli.extract_policy.not_found", path=args.check)]
    if data is not None:
        problems = validate(data, args.layer)
    if problems:
        for p in problems:
            print(p)
        return 1
    print(i18n.t("cli.extract_policy.ok", path=args.check, layer=args.layer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
