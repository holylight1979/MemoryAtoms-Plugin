"""memory_server_protocol.py — 記憶伺服器的訊息格式與派送表，全系統只在這裡定義一次。

做什麼：
  - 範圍枚舉 scope（global／local／org／project／personal）與「要不要帶 project」的規則；who 與卡鍵 atom_key 共用。
  - 信封 {id, ts, who, type, kind, msg} 的欄位定義；事件（客端→伺服器）與回信（伺服器→客端）兩張 (type, kind) 表的機器版。
  - 派送表 {(type, kind): 處理函式名}：伺服器、LocalServer、客端套用回信三處都查它；表只放名字，函式本體在各宿主。
  - validate(envelope) 驗一筆、dispatch(table, envelope) 查表、example(type, kind) 給範例、all_kinds() 列全部小類。
  - reply_matches(item_who, client) 判一筆 job 回信該不該給這個客端：伺服器組回信與客端套用前都叫它，只定義在這裡。
  - merge_owner(a, b)／merge_who(a, b) 併卡提案（job/merge_proposal）由哪張卡定層、寄給誰：伺服器出提案定收件條件、
    客端照做時定待審檔落在哪一層，兩邊叫同一支。
  - 管理者發的工作（ADMIN_JOBS：job/probe 探測、job/survey 問一題、job/stats_export 上傳本機歷史統計）不分 mode 都派、都套；
    探測白名單 PROBE_NAMES；admin_who(project, user, project_hash) 組發題的收件條件（伺服器 /admin/* 與測試共用）；
    machine_who(user, machine_id) 是「只給這一台」的收件條件（stats_export 一台發一筆）。
  - 常駐代理程式（agent）登記 register_agent：本檔出廠不登記任何代理。代理（每台常駐、不是 session 的背景程式）
    只有它做的工作型（AGENT_JOBS，收件條件一律帶 who.agent＝它的名字）、它回報的事件型、hello 的專屬欄（只准跟
    agent＝它一起帶）都由宿主自己的模組在 import 時登記；伺服器與該代理都要 import 那個模組。
    hello 選填 agent（代理帶自己的名字，session 不帶）、health_numbers（宣告 personal 的工作區那場的
    記憶健檢數字；只有 session 帶；每列要嘛數字齊、要嘛只有 project／measured_at／error）、roles（這個人的職能清單）。
    validate 對 msg 裡沒列的欄照收：新客端帶新選填欄打到舊伺服器、舊客端不帶打到新伺服器都不會被退。
    hook 客端（agent 為空）收到收件條件帶了別的 agent 的工作一律當「不是給我的」略過、不告警（lib/server_proxy.apply）。
  - 嵌入模型指紋 fingerprint／split_fingerprint／fingerprint_differs：格式 <模型名>@<digest 前 12 碼>，客端組、伺服器拆與比。
  純模組：不碰 HTTP、不碰檔案、不 import hooks。錯誤訊息用英文短句（之後進語言表）。
  欄位定義的正本是記憶伺服器的設計文件；兩邊不一致時以文件為準，先改文件再改這裡。

怎麼跑：被 import 用，不單獨執行。
  自測：python -X utf8 -m pytest hooks/verify/verify_memory_server_protocol.py -q
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Optional, Tuple

# ── 範圍枚舉 ────────────────────────────────────────────────
# 每個範圍對三個附帶欄位的規則：必帶／不准帶／選帶／有帶 project 才能帶
FIELD_REQUIRED = "required"
FIELD_FORBIDDEN = "forbidden"
FIELD_OPTIONAL = "optional"
FIELD_WITH_PROJECT = "with_project"

# project：專案 repo 名。project_hash：專案遠端 URL 的 sha1 前 8 碼，分「同名不同 repo」（同 memory_server_logic.remote_hash）。
# user：卡主人，只用在 atom_key（不同人的個人卡相對路徑會一樣）；who 的 user 是頂層必填欄，不歸這張表管。
SCOPE_FIELD_RULES: Dict[str, Dict[str, str]] = {
    # 根層 memory/；工作目錄在 ~/.claude 的 session
    "global": {"project": FIELD_FORBIDDEN, "project_hash": FIELD_FORBIDDEN, "user": FIELD_FORBIDDEN},
    # 根層 memory/_local/，只在 ~/.claude 內注入
    "local": {"project": FIELD_FORBIDDEN, "project_hash": FIELD_FORBIDDEN, "user": FIELD_FORBIDDEN},
    # 組織層 repo
    "org": {"project": FIELD_FORBIDDEN, "project_hash": FIELD_FORBIDDEN, "user": FIELD_FORBIDDEN},
    # 某專案 repo 的 shared 卡；在專案裡工作的 session
    "project": {"project": FIELD_REQUIRED, "project_hash": FIELD_WITH_PROJECT, "user": FIELD_FORBIDDEN},
    # 個人卡：住專案裡的帶 project（可再帶 project_hash），跨專案的不帶；一律帶卡主人 user
    "personal": {"project": FIELD_OPTIONAL, "project_hash": FIELD_WITH_PROJECT, "user": FIELD_REQUIRED},
}
SCOPES: Tuple[str, ...] = tuple(SCOPE_FIELD_RULES)

# ── 欄位型別代號 ────────────────────────────────────────────
# 字串代號＝單值；tuple＝枚舉（值只能是其中之一）；dict＝物件（每個鍵都必填）；[x]＝每項都是 x 的清單
TEXT = "text"            # 任意字串，可空
NAME = "name"            # 非空字串（編號、名稱）
COUNT = "count"          # 非負整數（次數、張數）
NUMBER = "number"        # 非負數字，整數或小數（毫秒）
TIME = "time"            # ISO 8601 時間字串
BOOL = "bool"            # true／false
HASH8 = "hash8"          # 8 碼小寫十六進位（sha1 前 8 碼）
SNIPPET = "snippet"      # 字串，最多 SNIPPET_MAX 字（摘要裡的短引文）
FRACTION = "fraction"    # 0 到 1 的數字，含兩端（權重）
ATOM_KEY = "atom_key"    # 卡鍵物件 {scope, project?, project_hash?, user?, path}
LABEL = "label"          # 非空字串，最多 LABEL_MAX 字（給人看的短名）
NAME_OR_NULL = "name_or_null"   # 非空字串或 null（取不到的值）
SNIPPET_MAX = 200
LABEL_MAX = 64            # LABEL 的字數上限


@dataclass(frozen=True)
class OrNull:
    """可以是 null 的欄位：值是 null 照收，不是 null 就照 spec 驗（spec 可以是上面任一種型別代號、枚舉或物件）。"""
    spec: Any


TYPES: Tuple[str, ...] = ("use", "health", "control", "job")

# ── 信封 ───────────────────────────────────────────────────
# who 依方向分兩種：事件的 who 說「誰送的」，回信的 who 是收件條件
ENVELOPE: Dict[str, Any] = {"id": NAME, "ts": TIME, "type": TYPES, "kind": NAME}
WHO_EVENT_REQUIRED: Dict[str, Any] = {"user": NAME, "machine_id": NAME, "scope": SCOPES}
WHO_REPLY_REQUIRED: Dict[str, Any] = {"user": NAME}
# 回信 who.user 的萬用值：第一個來同步的客端套用（全域、組織層、本地卡的等級變更用）；事件不准用
ANY_USER = "*"
# hello 的 vector_model_fingerprint：<模型名>@<Ollama digest 前 12 碼>；拿不到 digest 時只有模型名
FINGERPRINT_SEP = "@"
FINGERPRINT_DIGEST_LEN = 12
WHO_EVENT_OPTIONAL: Dict[str, Any] = {"project": NAME, "project_hash": HASH8}
# 誰來執行：登記過的常駐代理程式（register_agent）帶自己的名字；不帶＝session。回信 who 帶了 agent 的只給同 agent 的 hello。
# 出廠沒有登記任何代理（空枚舉：帶了 agent 的信封驗不過）；register_agent 會把名字加進來，並同步改下面兩張表引用的枚舉
AGENTS: Tuple[str, ...] = ()
WHO_REPLY_OPTIONAL: Dict[str, Any] = {"machine_id": NAME, "scope": SCOPES, "project": NAME, "project_hash": HASH8,
                                      "agent": AGENTS}
ATOM_KEY_REQUIRED: Dict[str, Any] = {"scope": SCOPES, "path": NAME}
ATOM_KEY_OPTIONAL: Dict[str, Any] = {"project": NAME, "project_hash": HASH8, "user": NAME}

# ── (type, kind) 常數 ───────────────────────────────────────
# 事件（客端→伺服器）
USE_SUCCESS = ("use", "success")
USE_FAIL = ("use", "fail")
HEALTH_REPORT = ("health", "report")
CONTROL_HELLO = ("control", "hello")
CONTROL_PROMOTE_REQUEST = ("control", "promote_request")
CONTROL_DEGRADED = ("control", "degraded")
JOB_EXTRACT_HINT = ("job", "extract_hint")
CONTROL_PROBE_RESULT = ("control", "probe_result")
CONTROL_SURVEY_ANSWER = ("control", "survey_answer")
CONTROL_STATS_BUNDLE = ("control", "stats_bundle")
# 回信（伺服器→客端）
CONTROL_ACK = ("control", "ack")
CONTROL_BASELINE = ("control", "baseline")
CONTROL_RED = ("control", "red")
CONTROL_REBUILD_VECTOR = ("control", "rebuild_vector")
JOB_LEVEL_CHANGE = ("job", "level_change")
JOB_INDEX_FIX = ("job", "index_fix")
JOB_HEAL_L1 = ("job", "heal_l1")
JOB_REALM_MOVE = ("job", "realm_move")
JOB_CANDIDATE_ATOM = ("job", "candidate_atom")
JOB_CANDIDATE_REVIEW = ("job", "candidate_review")
JOB_HEAL_PROPOSAL = ("job", "heal_proposal")
JOB_MERGE_PROPOSAL = ("job", "merge_proposal")
JOB_PROBE = ("job", "probe")
JOB_SURVEY = ("job", "survey")
JOB_STATS_EXPORT = ("job", "stats_export")
JOB_CANDIDATE_STAGING = ("job", "candidate_staging")

# 管理者從伺服器發的工作（POST /admin/probe、/admin/survey、/admin/stats-export）：不分 mode 都派、都套（不改卡、不靠大模型）。
# register_agent(admin=True) 會把代理的工作併進來（重新綁定這個名字：讀它一律寫 protocol.ADMIN_JOBS，不要 from-import 留舊值）
ADMIN_JOBS = frozenset({JOB_PROBE, JOB_SURVEY, JOB_STATS_EXPORT})
# 只有某個代理做的工作 → 代理名：validate 要求收件條件 who.agent 是它（session 永遠對不上、不會照做）。出廠是空的
AGENT_JOBS: Dict[Tuple[str, str], str] = {}
# 某個代理回報的事件 → 代理名（只記誰登記的，驗法同一般事件）。出廠是空的
AGENT_EVENTS: Dict[Tuple[str, str], str] = {}
# hello 的代理專屬欄 → 代理名：只准跟 agent＝它一起帶。出廠是空的
AGENT_HELLO_FIELDS: Dict[str, str] = {}
# 探測白名單（job/probe 的 msg.probes 只准這幾個；各項怎麼跑在 lib/memory_server_probe.py）。不執行任意指令
PROBE_NAMES: Tuple[str, ...] = ("env_claude", "platform", "edition", "hooks_version", "ui_hint")
# 管理者發的工作的期限：伺服器建工作時補 msg.expires_at＝建立時間加這麼久；過了伺服器標 expired 不再寄、客端不再跑不再問。
# 指名帳號的人一直沒上線，工作就一直留 ready 等他下一批 hello，直到過期
ADMIN_JOB_EXPIRE_DAYS = 7
# control/stats_bundle 一個事件的 bundle 字串最多幾位元組（UTF-8）；整包超過就切成好幾段（msg.part／of），伺服器收齊再合併。
# 選切段不選壓縮：段數沒有上限問題、伺服器存的是可直接讀的原文；壓縮只是把上限往後推，超過還是要切
STATS_BUNDLE_PART_MAX_BYTES = 2 * 1024 * 1024

# msg 規格：dict＝必填欄位與型別（多出的欄位照收，health/report 明定「欄位可增不可改名」）；
# None＝這個小類沒有內容，msg 要省略；{}＝msg 必須是物件，內欄位由該工具自己的格式定，這裡不驗
NO_MSG = None
TOOL_FORMAT: Dict[str, Any] = {}

BASELINE_ROW: Dict[str, Any] = {"atom_key": ATOM_KEY, "alpha": NUMBER, "beta": NUMBER}   # 衰減後會有小數
REJECTED_ROW: Dict[str, Any] = {"id": NAME, "reason": TEXT}

EVENTS: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {
    USE_SUCCESS: {"atom_key": ATOM_KEY},
    USE_FAIL: {"atom_key": ATOM_KEY},
    HEALTH_REPORT: {},                   # 欄位全選填（見 MSG_OPTIONAL）；msg 仍要是物件，可以是空物件
    CONTROL_HELLO: {
        "version": NAME,
        "edition": NAME,
        "vector_model_fingerprint": NAME,
        "applied_job_ids": [NAME],
    },
    CONTROL_PROMOTE_REQUEST: {"atom_key": ATOM_KEY, "to": ("[固]",)},
    CONTROL_DEGRADED: {"feature": NAME, "reason": TEXT, "state": ("on", "off")},
    JOB_EXTRACT_HINT: {"turn": COUNT, "sentences": [TEXT]},
    # 探測結果：job_id 是那筆 job/probe 的編號（伺服器照它去重）；results＝{探測名: 結果物件}，內欄位見 lib/memory_server_probe.py
    CONTROL_PROBE_RESULT: {"job_id": NAME, "results": TOOL_FORMAT},
    # 問卷回答：job_id 是那筆 job/survey 的編號（伺服器照它去重），answer 是使用者選的那一項（或自己打的字）
    CONTROL_SURVEY_ANSWER: {"job_id": NAME, "survey_id": NAME, "answer": NAME},
    # 本機歷史統計：job_id 是那筆 job/stats_export 的編號；bundle 是 lib/memory_server_stats_merge.ExportBundle.to_json()
    # 的字串（不含卡片內容），整包超過 STATS_BUNDLE_PART_MAX_BYTES 時是第 part 段（共 of 段，1 起算）的那一截
    CONTROL_STATS_BUNDLE: {"job_id": NAME, "part": COUNT, "of": COUNT, "bundle": NAME},
}

# 個人工作區的記憶健檢數字（hello 的 health_numbers 每列，只有 session 帶）。每列都要 project、measured_at；
# 量到的那列另要 HEALTH_ROW_NUMBERS 全部、不准帶 error；量不到的那列只帶 error（非空），HEALTH_ROW_NUMBERS 一個都不准帶
HEALTH_ROW_REQUIRED: Dict[str, Any] = {"project": NAME, "measured_at": TIME}
HEALTH_ROW_NUMBERS: Dict[str, Any] = {
    "project_hash": HASH8,
    "cards": COUNT,           # 卡數
    "duplicates": COUNT,      # 疑似重複的對數（至少一張在這個工作區）
    "broken_refs": COUNT,     # Related 指到不存在的卡
    "index_drift": COUNT,     # 索引與卡片對不上的項數
    "raw_ratio": FRACTION,    # [臨] 卡佔全部卡的比例
}

# job/extract_hint 的 evidence：萃取策略的階段證據（lib/extract_policy 的 evidence_stage 結果）
EXTRACT_EVIDENCE: Dict[str, Any] = {"stage": ("planned", "confirmed"), "path": NAME}

# 選填的 msg 欄位：有寫才驗型別，沒寫照收
MSG_OPTIONAL: Dict[Tuple[str, str], Dict[str, Any]] = {
    CONTROL_RED: {"red_id": NAME},   # 伺服器端固定 id，客端去重用；沒帶就用 level+text

    # 這次算幾次（加到 α 或 β 的量）；沒帶＝1。回合成敗不明但卡確定被用到的 use/success 帶 0.5（算半次）
    USE_SUCCESS: {"weight": FRACTION},
    USE_FAIL: {"weight": FRACTION},

    # 向量服務沒開或還沒有統計檔時算不出的欄位就不寫，整筆照收
    HEALTH_REPORT: {
        "vector_cards": COUNT,
        "vector_index_error": TEXT,      # 空字串＝沒有錯
        "hook_p50_ms": NUMBER,
        "embed_p95_ms": NUMBER,
        "embed_fallbacks": COUNT,
        "breaker_trips": COUNT,
        "inject_full": COUNT,
        "inject_oneline": COUNT,
        "token_tax_cards": COUNT,
        "recall_misses": COUNT,
        "embed_calls": COUNT,            # 這場嵌入呼叫總次數；退 BM25 比例＝embed_fallbacks ÷ embed_calls
    },
    CONTROL_HELLO: {
        "app_commit": NAME_OR_NULL,          # 這台程式樹的 git 短雜湊（取不到 null）
        "app_branch": NAME_OR_NULL,          # 這台程式樹的 git 分支（取不到 null）
        "has_org": BOOL,                     # 這台有沒有接組織層
        "failed_job_ids": [NAME],            # 上次回信套用失敗的 job id：伺服器退回 ready 下一輪再送
        "session_id": NAME,                  # 這批是哪一場送的（Claude Code 的 session 編號）
        "started_at": TIME,                  # 那場開場的時間（客端時鐘，只供顯示；計數照伺服器收到的時間）
        "ended": BOOL,                       # 這批是那場結束時送的（SessionEnd、或下一場開場補送沒收尾的上一場）
        "name": LABEL,                       # 那場在本機 Claude Code 的名字（--name 起的軌名，沒取的是系統配的名字）；
                                             # 名字會換（VS Code 重載），每批照當下的送；取不到就不帶，伺服器留著上次的
        "agent": AGENTS,                     # 登記過的代理帶自己的名字；session 不帶（回信 who.agent 照它分）
        "roles": [NAME],                     # 這個人的職能（同候選池的 user_identity.roles，排序去重）；查不到職能就不帶。
                                             # 伺服器記進 session 與機器表，產候選卡時照萃取策略收窄落層
        "health_numbers": [HEALTH_ROW_REQUIRED],   # 宣告 personal 的工作區那場的健檢數字；代理不帶（每列的兩種形狀見 HEALTH_ROW_*）
        # 代理的專屬欄由 register_agent(hello_fields=...) 加在這裡
    },
    # assistant_prev：那回合之前助手最後一則文字（去程式碼圍欄，前 SNIPPET_MAX 字）；
    # evidence：受管職能（萃取策略）那場動過的證據檔，客端算好；stage 是 planned／confirmed，path 相對專案根。沒有就不帶
    # staging_topics：受管職能本人既有的發想主題檔名（新→舊，客端最多帶 20 個），伺服器餵進 L2 讓同一串發想沿用同名；沒有就不帶
    JOB_EXTRACT_HINT: {"assistant_prev": SNIPPET, "evidence": EXTRACT_EVIDENCE, "staging_topics": [NAME]},
    CONTROL_ACK: {"duplicates": COUNT},      # 這批重複 id 略過幾筆（含在 accepted 裡）
    CONTROL_SURVEY_ANSWER: {"question": TEXT},   # 問的是哪一題（原文照帶，工作刪了之後伺服器仍看得懂這筆）
    # render_lines：問之前要 AI 在回覆裡原樣印出的幾行（測介面看不看得到）；expires_at：過了就不再問
    JOB_SURVEY: {"render_lines": [TEXT], "expires_at": TIME},
    JOB_PROBE: {"expires_at": TIME},
    JOB_STATS_EXPORT: {"expires_at": TIME},
}

REPLIES: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {
    CONTROL_ACK: {"server_time": TIME, "accepted": COUNT, "rejected": [REJECTED_ROW]},
    CONTROL_BASELINE: {"rows": [BASELINE_ROW]},
    CONTROL_RED: {"level": ("system", "env", "promote"), "text": TEXT},
    CONTROL_REBUILD_VECTOR: NO_MSG,
    JOB_LEVEL_CHANGE: {"atom_key": ATOM_KEY, "to": ("[觀]", "[固]"), "decided_at": TIME},
    JOB_INDEX_FIX: TOOL_FORMAT,          # 索引修正工具今天的輸入格式
    JOB_HEAL_L1: TOOL_FORMAT,            # heal L1 今天的輸入格式
    JOB_REALM_MOVE: TOOL_FORMAT,         # 規則歸類搬移（atom_move）今天的輸入格式
    JOB_CANDIDATE_ATOM: TOOL_FORMAT,     # atom_write 的參數
    # 中等把握的候選卡（今天 worker 寫進人工待審檔那一段）：其餘欄位同 candidate_atom；conf 是 L2 把握度
    # （不叫 confidence：那個鍵在 atom_write 參數裡是卡的等級 [臨]）
    JOB_CANDIDATE_REVIEW: {"conf": NUMBER, "reason": TEXT},
    JOB_HEAL_PROPOSAL: TOOL_FORMAT,      # heal 的提案格式
    # 併卡提案：衝突偵測判成雙胞（同一件事寫成兩張卡）的一對；客端不改卡，只寫進那一層的人工待審檔
    # a、b 同 conflicts.json 那一對的卡鍵（依卡鍵排序），fact_a／fact_b 是被判成同一件事的那兩句，score 是向量相似度
    JOB_MERGE_PROPOSAL: {"a": ATOM_KEY, "b": ATOM_KEY, "fact_a": TEXT, "fact_b": TEXT, "score": NUMBER},
    # 探測：客端照白名單跑那幾項、結果排成事件 control/probe_result 送回；不問人
    JOB_PROBE: {"probes": [PROBE_NAMES]},
    # 問一題：客端寫進本機待問檔，開場請 AI 用 AskUserQuestion 問；答案排成事件 control/survey_answer 送回
    JOB_SURVEY: {"survey_id": NAME, "question": NAME, "options": [NAME]},
    # 上傳本機歷史統計：客端用 export_stats 同一套掃描組 ExportBundle、排成 control/stats_bundle 送回；不問人、不改卡
    JOB_STATS_EXPORT: {},
    # 發想階段的候選（萃取策略判 ideation、落點 staging）：不寫卡，客端追加一行到本人暫存主題檔
    # <那一層記憶目錄>/personal/<user>/<staging_dir>/<topic 檔名>.md；只給 user 本人套。收件條件同 candidate_atom
    JOB_CANDIDATE_STAGING: {"user": NAME, "staging_dir": NAME, "topic": TEXT, "statement": TEXT, "src": NAME},
    # 代理的工作由 register_agent(jobs=...) 加在這裡（AGENT_JOBS 記誰做）
}

# ── 派送表 ─────────────────────────────────────────────────
# 宿主把名字對到自己的函式；宿主沒實作的名字由宿主自己決定怎麼處理。
# 客端（lib/server_proxy.RemoteServer）control 照名，job 的 handle_job_<小類> 換成照做器 _apply_job_<小類>；
# 伺服器只用事件那幾列。回信裡 job 的小類依 mode 送不送由伺服器端決定。register_agent 登記的小類也加進這張表。
DISPATCH: Dict[Tuple[str, str], str] = {
    USE_SUCCESS: "handle_use_success",
    USE_FAIL: "handle_use_fail",
    HEALTH_REPORT: "handle_health_report",
    CONTROL_HELLO: "handle_control_hello",
    CONTROL_PROMOTE_REQUEST: "handle_control_promote_request",
    CONTROL_DEGRADED: "handle_control_degraded",
    JOB_EXTRACT_HINT: "handle_job_extract_hint",
    CONTROL_PROBE_RESULT: "handle_control_probe_result",
    CONTROL_SURVEY_ANSWER: "handle_control_survey_answer",
    CONTROL_STATS_BUNDLE: "handle_control_stats_bundle",
    CONTROL_ACK: "handle_control_ack",
    CONTROL_BASELINE: "handle_control_baseline",
    CONTROL_RED: "handle_control_red",
    CONTROL_REBUILD_VECTOR: "handle_control_rebuild_vector",
    JOB_LEVEL_CHANGE: "handle_job_level_change",
    JOB_INDEX_FIX: "handle_job_index_fix",
    JOB_HEAL_L1: "handle_job_heal_l1",
    JOB_REALM_MOVE: "handle_job_realm_move",
    JOB_CANDIDATE_ATOM: "handle_job_candidate_atom",
    JOB_CANDIDATE_REVIEW: "handle_job_candidate_review",
    JOB_HEAL_PROPOSAL: "handle_job_heal_proposal",
    JOB_MERGE_PROPOSAL: "handle_job_merge_proposal",
    JOB_PROBE: "handle_job_probe",
    JOB_SURVEY: "handle_job_survey",
    JOB_STATS_EXPORT: "handle_job_stats_export",
    JOB_CANDIDATE_STAGING: "handle_job_candidate_staging",
}


def all_kinds() -> List[Tuple[str, str]]:
    """全部 (type, kind)，先事件後回信，順序同文件兩張表。"""
    return [*EVENTS, *REPLIES]


# ── 驗證 ───────────────────────────────────────────────────
def _is_time(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_hash8(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 8 and all(c in "0123456789abcdef" for c in value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _is_fraction(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1


_SCALAR_CHECKS = {
    TEXT: lambda v: isinstance(v, str),
    NAME: lambda v: isinstance(v, str) and v != "",
    NAME_OR_NULL: lambda v: v is None or (isinstance(v, str) and v != ""),
    COUNT: _is_count,
    NUMBER: _is_number,
    TIME: _is_time,
    BOOL: lambda v: isinstance(v, bool),
    HASH8: _is_hash8,
    SNIPPET: lambda v: isinstance(v, str) and len(v) <= SNIPPET_MAX,
    FRACTION: _is_fraction,
    LABEL: lambda v: isinstance(v, str) and 0 < len(v) <= LABEL_MAX,
}


def _value_errors(spec: Any, value: Any, where: str) -> List[str]:
    """照型別代號驗一個值；清單與物件往下一層驗（規格最多三層，深度有界）。"""
    if isinstance(spec, OrNull):
        return [] if value is None else _value_errors(spec.spec, value, where)
    if isinstance(spec, tuple):
        return [] if value in spec else [f"{where}: must be one of {', '.join(spec)}"]
    if isinstance(spec, list):
        if not isinstance(value, list):
            return [f"{where}: must be a list"]
        errors: List[str] = []
        for i, item in enumerate(value):
            errors += _value_errors(spec[0], item, f"{where}[{i}]")
        return errors
    if isinstance(spec, dict):
        return _fields_errors(spec, value, where)
    if spec == ATOM_KEY:
        return atom_key_errors(value, where)
    return [] if _SCALAR_CHECKS[spec](value) else [f"{where}: must be {spec}"]


def _fields_errors(required: Dict[str, Any], obj: Any, where: str,
                   optional: Optional[Dict[str, Any]] = None) -> List[str]:
    """驗一個物件：必填的要在、型別要對；選填的有寫才驗。多出的鍵照收。"""
    if not isinstance(obj, dict):
        return [f"{where}: must be an object"]
    errors: List[str] = []
    for name, spec in required.items():
        if name not in obj:
            errors.append(f"{where}.{name}: missing")
            continue
        errors += _value_errors(spec, obj[name], f"{where}.{name}")
    for name, spec in (optional or {}).items():
        if name in obj:
            errors += _value_errors(spec, obj[name], f"{where}.{name}")
    return errors


def _scope_field_errors(obj: Dict[str, Any], where: str, fields: Tuple[str, ...],
                        required_may_omit: bool = False) -> List[str]:
    """照 SCOPE_FIELD_RULES 驗 fields 裡每個附帶欄位帶得對不對；scope 已先驗過是枚舉值。
    required_may_omit：回信的收件條件每欄都選填，「必帶」的沒帶也算合法。"""
    scope = obj["scope"]
    rules = SCOPE_FIELD_RULES[scope]
    errors: List[str] = []
    for field in fields:
        rule, present = rules[field], field in obj
        if rule == FIELD_FORBIDDEN and present:
            errors.append(f"{where}.{field}: not allowed when scope is {scope}")
        elif rule == FIELD_REQUIRED and not present and not required_may_omit:
            errors.append(f"{where}.{field}: required when scope is {scope}")
        elif rule == FIELD_WITH_PROJECT and present and "project" not in obj:
            errors.append(f"{where}.{field}: requires project")
    return errors


def atom_key_errors(value: Any, where: str = "atom_key") -> List[str]:
    """驗卡鍵 {scope, project?, project_hash?, user?, path}；path 是相對該層根目錄、用斜線的路徑。空清單＝合法。"""
    errors = _fields_errors(ATOM_KEY_REQUIRED, value, where, optional=ATOM_KEY_OPTIONAL)
    if errors:
        return errors
    path = value["path"]
    if "\\" in path or PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive:
        errors.append(f"{where}.path: must be a relative path with forward slashes")
    return errors + _scope_field_errors(value, where, ("project", "project_hash", "user"))


def _who_errors(who: Any, is_reply: bool) -> List[str]:
    if is_reply:
        errors = _fields_errors(WHO_REPLY_REQUIRED, who, "who", optional=WHO_REPLY_OPTIONAL)
    else:
        errors = _fields_errors(WHO_EVENT_REQUIRED, who, "who", optional=WHO_EVENT_OPTIONAL)
        if not errors and who["user"] == ANY_USER:
            errors.append(f"who.user: {ANY_USER} is only allowed in replies")
    if errors:
        return errors
    if "scope" not in who:                       # 回信的收件條件可以不寫 scope；這時 project_hash 仍要跟著 project
        return ["who.project_hash: requires project"] if "project_hash" in who and "project" not in who else []
    return _scope_field_errors(who, "who", ("project", "project_hash"), required_may_omit=is_reply)


def _stats_part_errors(msg: Dict[str, Any]) -> List[str]:
    """本機歷史統計的分段：1 ≤ part ≤ of。"""
    if not 1 <= msg["part"] <= msg["of"]:
        return ["msg.part: must be between 1 and msg.of"]
    return []


def _health_row_errors(row: Dict[str, Any], where: str) -> List[str]:
    """健檢數字一列的兩種形狀：量到＝HEALTH_ROW_NUMBERS 全部、不帶 error；量不到＝只帶非空 error，數字一個都不帶。"""
    if "error" not in row:
        return _fields_errors(HEALTH_ROW_NUMBERS, row, where)
    errors = _value_errors(NAME, row["error"], f"{where}.error")
    return errors + [f"{where}.{field}: not allowed with error" for field in HEALTH_ROW_NUMBERS if field in row]


def _hello_errors(msg: Dict[str, Any]) -> List[str]:
    """hello 的欄位搭配：代理專屬欄只准跟 agent＝登記它的代理一起帶；帶了 agent 的不帶 health_numbers（只有 session 帶）；
    健檢數字每列照兩種形狀之一。agent 已先驗過是登記過的名字。"""
    agent = msg.get("agent")
    errors: List[str] = []
    for field, owner in AGENT_HELLO_FIELDS.items():
        if field in msg and agent != owner:
            errors.append(f"msg.{field}: requires agent {owner}")
    if "health_numbers" in msg and agent:
        errors.append(f"msg.health_numbers: not allowed with agent {agent}")
    for i, row in enumerate(msg.get("health_numbers") or []):
        errors += _health_row_errors(row, f"msg.health_numbers[{i}]")
    return errors


def _agent_job_errors(envelope: Dict[str, Any], owner: str) -> List[str]:
    """只有某個代理做的工作：收件條件要帶 agent＝它（沒帶＝會寄給 session，session 不會做）。"""
    if (envelope.get("who") or {}).get("agent") != owner:
        return [f"who.agent: must be {owner} for this kind"]
    return []


def _red_recipient_errors(envelope: Dict[str, Any]) -> List[str]:
    """紅字的收件條件：system 只寄 scope global、env 必帶 machine_id。"""
    level = (envelope.get("msg") or {}).get("level")
    who = envelope.get("who") or {}
    if level == "system" and who.get("scope") != "global":
        return ["who.scope: must be global for red level system"]
    if level == "env" and "machine_id" not in who:
        return ["who.machine_id: required for red level env"]
    return []


def validate(envelope: Any) -> List[str]:
    """驗一筆信封；回錯誤清單，空清單＝合法。只驗單筆，整批怎麼處置由宿主決定。"""
    errors = _fields_errors(ENVELOPE, envelope, "envelope")
    if not isinstance(envelope, dict):
        return errors
    key = (envelope.get("type"), envelope.get("kind"))
    if not all(isinstance(part, str) for part in key):   # 型別錯已記在上面；非字串不能拿去查表
        return errors
    is_reply = key in REPLIES
    if key not in EVENTS and not is_reply:
        return errors + [f"unknown type/kind: {key[0]}/{key[1]}"]
    errors += _who_errors(envelope.get("who"), is_reply)
    spec = REPLIES[key] if is_reply else EVENTS[key]
    if spec is NO_MSG:
        if "msg" in envelope:
            errors.append("msg: must be omitted for this kind")
        return errors
    if "msg" not in envelope:
        return errors + ["msg: missing"]
    errors += _fields_errors(spec, envelope["msg"], "msg", optional=MSG_OPTIONAL.get(key))
    if key == CONTROL_RED and not errors:
        errors += _red_recipient_errors(envelope)
    if key == CONTROL_STATS_BUNDLE and not errors:
        errors += _stats_part_errors(envelope["msg"])
    if key == CONTROL_HELLO and not errors:
        errors += _hello_errors(envelope["msg"])
    if key in AGENT_JOBS and not errors:
        errors += _agent_job_errors(envelope, AGENT_JOBS[key])
    return errors


def dispatch(table: Dict[Tuple[str, str], str], envelope: Any) -> Optional[str]:
    """查派送表：回這筆信封該叫的處理函式名；表裡沒有就回 None。"""
    if not isinstance(envelope, dict):
        return None
    key = (envelope.get("type"), envelope.get("kind"))
    if not all(isinstance(part, str) for part in key):
        return None
    return table.get(key)


# ── 嵌入模型指紋 ───────────────────────────────────────────
def fingerprint(model: str, digest: str = "") -> str:
    """組指紋：<模型名>@<digest 前 12 碼>；digest 空就只有模型名。"""
    return f"{model}{FINGERPRINT_SEP}{digest[:FINGERPRINT_DIGEST_LEN]}" if digest else model


def split_fingerprint(value: str) -> Tuple[str, str]:
    """指紋 → (模型名, digest 前 12 碼或空字串)。模型名去掉 :latest（Ollama 對沒寫標籤的模型名補的）。"""
    model, _, digest = str(value or "").partition(FINGERPRINT_SEP)
    return (model[:-len(":latest")] if model.endswith(":latest") else model), digest


def fingerprint_differs(client: str, server: str) -> bool:
    """客端向量庫要不要重建：模型名不同、或兩邊都有 digest 且不同。客端只送模型名（拿不到 digest）時只比模型名。"""
    c_model, c_digest = split_fingerprint(client)
    s_model, s_digest = split_fingerprint(server)
    return c_model != s_model or bool(c_digest and s_digest and c_digest != s_digest)


# ── 收件條件 ───────────────────────────────────────────────
def _same_fields(item_who: Dict[str, Any], client: Dict[str, Any], fields: Tuple[str, ...]) -> bool:
    """項目有寫的這幾欄都要跟客端相符。"""
    return all(client.get(f) == item_who[f] for f in fields if f in item_who)


def reply_matches(item_who: Dict[str, Any], client: Dict[str, Any]) -> bool:
    """job 回信該不該給這個客端：伺服器組回信（digest）與客端套用前（server_proxy）都只叫這一支。
    client 是那批 hello 的 who（user、machine_id、scope、project?、project_hash?）再加 has_org（hello 的 msg 欄；沒帶當有接）。
    user 寫 ANY_USER 的不比人、其餘要同 user；machine_id 有寫要同一台。item 的 scope 是「卡住哪一層」，比的是這場看不看得到：
    global 任何 session；org 要 has_org 不是 False；local 只給工作目錄在 ~/.claude 的（client scope global）；
    project 要在同 project（與 project_hash）工作；personal 同 user，帶 project 時才限在那個專案工作。
    沒 scope 的照欄位比（project、project_hash）。紅字不走這裡（走 red_matches）。"""
    if item_who.get("user") != ANY_USER and client.get("user") != item_who.get("user"):
        return False
    if not _same_fields(item_who, client, ("machine_id",)):
        return False
    scope = item_who.get("scope")
    if scope is None:
        return _same_fields(item_who, client, ("project", "project_hash"))
    if scope == "global":
        return True
    if scope == "org":
        return client.get("has_org") is not False
    if scope == "local":
        return client.get("scope") == "global"
    if scope == "personal" and "project" not in item_who:
        return True
    if scope in ("project", "personal"):
        return client.get("scope") == "project" and _same_fields(item_who, client, ("project", "project_hash"))
    return False



def merge_owner(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    """併卡提案由哪張卡定層：有個人卡就是它（卡主人兩層都看得到、也只有他能動自己的個人卡），否則 a。"""
    return a if a.get("scope") == "personal" or b.get("scope") != "personal" else b


def merge_who(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    """併卡提案的收件條件：寄給能寫那一層的人，第一個符合的客端拿走（user ANY_USER；個人卡寄卡主人）。
    全域、本地卡寄 scope local＝只給工作目錄在根層的 session（接得上伺服器的客端都接了組織層，has_org 不必另比）；
    專案卡寄在那個專案工作的 session；組織層卡寄接了組織層的；個人卡寄卡主人（帶 project 時限在那個專案）。"""
    owner = merge_owner(a, b)
    scope = owner["scope"]
    if scope in ("global", "local"):
        return {"scope": "local", "user": ANY_USER}
    place = {k: owner[k] for k in ("project", "project_hash") if k in owner}
    return {"scope": scope, "user": owner["user"] if scope == "personal" else ANY_USER, **place}


def admin_who(project: str = "", user: str = "", project_hash: str = "") -> Optional[Dict[str, Any]]:
    """管理者發題（job/probe、job/survey）的收件條件：指名帳號 user → 個人層 {scope personal, user}，那個人在任何 session
    都收得到（reply_matches 對不帶 project 的 personal 只比 user）；給了 project 再限在那個專案。沒指名 → 那個專案任一人
    {scope project, project, user ANY_USER}（第一個來同步的那場拿走）。project 與 user 都沒給回 None（不知道寄給誰）。"""
    place = {"project": project, **({"project_hash": project_hash} if project_hash else {})} if project else {}
    if user:
        return {"scope": "personal", "user": user, **place}
    if not project:
        return None
    return {"scope": "project", "user": ANY_USER, **place}


def machine_who(user: str, machine_id: str) -> Dict[str, Any]:
    """只給這一台這個人的收件條件：scope global（reply_matches 對 global 不比工作目錄，那台任何一場都收得到）
    加 user 與 machine_id。stats_export 一台一筆用（伺服器 /admin/stats-export 與測試共用）。"""
    return {"scope": "global", "user": user, "machine_id": machine_id}


def red_matches(item_who: Dict[str, Any], client: Dict[str, Any]) -> bool:
    """紅字該不該給這個客端：只比人與機器（user 同人或寫 ANY_USER、machine_id 有寫要同一台），不比 scope／project。
    伺服器組回信（digest）與客端存 digest.json 前（server_proxy）都只叫這一支；system 級給不給「這一場」看，
    由客端開場依工作目錄判（hooks/wg_memory_server_start）。"""
    if item_who.get("user") not in (ANY_USER, client.get("user")):
        return False
    return _same_fields(item_who, client, ("machine_id",))

# ── 範例訊息 ───────────────────────────────────────────────
_EXAMPLE_TS = "2026-11-20T08:00:00+00:00"
_EXAMPLE_PROJECT_CARD = {"scope": "project", "project": "demo-game", "project_hash": "5f0c2a91", "path": "決策/背包上限.md"}
_EXAMPLE_GLOBAL_CARD = {"scope": "global", "path": "版控/commit-先看diff.md"}
_EXAMPLE_PERSONAL_CARD = {"scope": "personal", "user": "alice", "path": "偏好/回覆要短.md"}
_EXAMPLE_EVENT_WHO = {"user": "alice", "machine_id": "m-3f9a2c", "scope": "project", "project": "demo-game",
                      "project_hash": "5f0c2a91"}
_EXAMPLE_REPLY_WHO = {"user": "alice", "machine_id": "m-3f9a2c"}

_EXAMPLE_MSG: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {
    USE_SUCCESS: {"atom_key": _EXAMPLE_PROJECT_CARD, "weight": 0.5},
    USE_FAIL: {"atom_key": _EXAMPLE_GLOBAL_CARD},
    HEALTH_REPORT: {
        "vector_cards": 812, "vector_index_error": "", "hook_p50_ms": 42.5, "embed_p95_ms": 180,
        "embed_fallbacks": 3, "breaker_trips": 0, "inject_full": 57, "inject_oneline": 120,
        "token_tax_cards": 9, "recall_misses": 2, "embed_calls": 64,
    },
    CONTROL_HELLO: {
        "version": "6.7.4", "edition": "productivity", "vector_model_fingerprint": "bge-m3@0a1b2c3d4e5f",
        "applied_job_ids": ["ex-job-7", "ex-job-8"], "has_org": True, "failed_job_ids": ["ex-job-6"],
        "session_id": "0b7c9e2a-5d41-4f6e-9a3b-1c2d3e4f5a6b", "started_at": _EXAMPLE_TS, "ended": False,
        "name": "session-1", "app_commit": "f8da9be", "app_branch": "main", "roles": ["planner"],
    },
    CONTROL_PROMOTE_REQUEST: {"atom_key": _EXAMPLE_PROJECT_CARD, "to": "[固]"},
    CONTROL_DEGRADED: {"feature": "event_queue", "reason": "queue over 5000, oldest dropped", "state": "on"},
    JOB_EXTRACT_HINT: {"turn": 14, "sentences": ["背包上限改成 40 格，之後不再調"],
                       "assistant_prev": "背包目前上限 30 格，要調整嗎？",
                       "evidence": {"stage": "planned", "path": "docs/plan/inventory.md"},
                       "staging_topics": ["inventory-redesign", "daily-reset-time"]},
    CONTROL_PROBE_RESULT: {"job_id": "job-0a1b2c3d4e5f",
                           "results": {"platform": {"system": "Windows", "release": "11", "python": "3.12.4"}}},
    CONTROL_SURVEY_ANSWER: {"job_id": "job-0a1b2c3d4e5f", "survey_id": "sv-ui-check", "answer": "看得到",
                            "question": "上面那兩行你看得到嗎？"},
    CONTROL_STATS_BUNDLE: {"job_id": "job-0a1b2c3d4e5f", "part": 1, "of": 1,
                           "bundle": '{"machine_id": "m-3f9a2c", "records": [], "source_manifest_sha": "", "user": "alice", '
                                     '"version": 1, "warnings": []}'},
    CONTROL_ACK: {"server_time": _EXAMPLE_TS, "accepted": 41,
                  "rejected": [{"id": "ev-0042", "reason": "unknown type/kind: use/maybe"}]},
    CONTROL_BASELINE: {"rows": [{"atom_key": _EXAMPLE_GLOBAL_CARD, "alpha": 12.5, "beta": 2},
                                {"atom_key": _EXAMPLE_PERSONAL_CARD, "alpha": 4, "beta": 0}]},
    CONTROL_RED: {"level": "env", "text": "Ollama not reachable on this machine"},
    CONTROL_REBUILD_VECTOR: NO_MSG,
    JOB_LEVEL_CHANGE: {"atom_key": _EXAMPLE_PROJECT_CARD, "to": "[觀]", "decided_at": _EXAMPLE_TS},
    # 以下五種的內欄位由各工具自己的格式定（文件未列欄位），範例只示範「msg 是物件」
    JOB_INDEX_FIX: {},
    JOB_HEAL_L1: {},
    JOB_REALM_MOVE: {},
    JOB_CANDIDATE_ATOM: {},
    JOB_HEAL_PROPOSAL: {},
    JOB_CANDIDATE_REVIEW: {"conf": 0.81, "reason": "conf 0.81 < 0.92"},
    JOB_MERGE_PROPOSAL: {"a": _EXAMPLE_PROJECT_CARD,
                         "b": {**_EXAMPLE_PROJECT_CARD, "path": "決策/背包格數.md"},
                         "fact_a": "背包上限固定 40 格", "fact_b": "背包最多放 40 格，之後不再調", "score": 0.91},
    JOB_PROBE: {"probes": list(PROBE_NAMES), "expires_at": "2026-11-27T08:00:00+00:00"},
    JOB_SURVEY: {"survey_id": "sv-ui-check", "question": "上面那兩行你看得到嗎？", "options": ["看得到", "看不到"],
                 "render_lines": ["┌ 測試框 ┐", "└ 第二行 ┘"], "expires_at": "2026-11-27T08:00:00+00:00"},
    JOB_STATS_EXPORT: {"expires_at": "2026-11-27T08:00:00+00:00"},
    JOB_CANDIDATE_STAGING: {"user": "alice", "staging_dir": "_staging", "topic": "背包改版發想",
                            "statement": "背包也許可以分兩頁", "src": "turn-14"},
}

# 等級變更只寄該卡的專案；併卡提案寄在那個專案工作的任一 session
_EXAMPLE_WHO_OVERRIDE: Dict[Tuple[str, str], Dict[str, Any]] = {
    JOB_LEVEL_CHANGE: {"user": "alice", "scope": "project", "project": "demo-game", "project_hash": "5f0c2a91"},
    JOB_MERGE_PROPOSAL: {"user": ANY_USER, "scope": "project", "project": "demo-game", "project_hash": "5f0c2a91"},
    # 管理者發題：指名帳號＝個人層收件條件（那個人任何 session 都收得到）；沒指名＝那個專案任一人
    JOB_PROBE: {"user": ANY_USER, "scope": "project", "project": "demo-game"},
    JOB_SURVEY: {"user": "alice", "scope": "personal"},
    JOB_STATS_EXPORT: {"user": "alice", "scope": "global", "machine_id": "m-3f9a2c"},   # 一台一筆（machine_who）
    # 暫存候選同 candidate_atom：寄原事件的人與專案
    JOB_CANDIDATE_STAGING: {"user": "alice", "scope": "project", "project": "demo-game", "project_hash": "5f0c2a91"},
}


def example(type_: str, kind: str) -> Dict[str, Any]:
    """回一筆合法的範例信封（每次回新的複本，改了不影響下一次）。不認的 (type, kind) 丟 KeyError。"""
    key = (type_, kind)
    if key not in _EXAMPLE_MSG:
        raise KeyError(f"unknown type/kind: {type_}/{kind}")
    who = _EXAMPLE_WHO_OVERRIDE.get(key) or (_EXAMPLE_REPLY_WHO if key in REPLIES else _EXAMPLE_EVENT_WHO)
    envelope: Dict[str, Any] = {"id": f"ex-{type_}-{kind}", "ts": _EXAMPLE_TS, "who": who, "type": type_, "kind": kind}
    msg = _EXAMPLE_MSG[key]
    if msg is not NO_MSG:
        envelope["msg"] = msg
    return copy.deepcopy(envelope)


# ── 常駐代理程式登記 ───────────────────────────────────────
@dataclass(frozen=True)
class KindSpec:
    """register_agent 登記一個小類用：msg＝必填欄（同 EVENTS／REPLIES 的值，NO_MSG＝沒有 msg）；optional＝選填欄
    （同 MSG_OPTIONAL 的值）；example＝example() 回的範例 msg；example_who＝範例的 who（None＝事件用預設寄件人、
    工作用 {預設收件人, agent: 代理名}）。"""
    msg: Any
    optional: Optional[Dict[str, Any]] = None
    example: Any = None
    example_who: Optional[Dict[str, Any]] = None


def _kind_taken(key: Tuple[str, str], owners: Dict[Tuple[str, str], str], agent: str) -> bool:
    """這個小類已有人用（核心的事件或回信、別的代理、或同一個代理登記成另一種）；同一個代理同一種重登不算。"""
    return key in DISPATCH and owners.get(key) != agent


def _register_kind(key: Tuple[str, str], spec: KindSpec, table: Dict[Tuple[str, str], Any],
                   owners: Dict[Tuple[str, str], str], agent: str) -> None:
    """一個小類寫進格式表、派送表、選填表、範例表（衝突已先檢查過）。"""
    table[key] = spec.msg
    owners[key] = agent
    DISPATCH[key] = f"handle_{key[0]}_{key[1]}"
    if spec.optional:
        MSG_OPTIONAL[key] = dict(spec.optional)
    _EXAMPLE_MSG[key] = spec.example
    if spec.example_who is not None:
        _EXAMPLE_WHO_OVERRIDE[key] = spec.example_who


def register_agent(name: str, *, jobs: Optional[Dict[Tuple[str, str], KindSpec]] = None,
                   events: Optional[Dict[Tuple[str, str], KindSpec]] = None,
                   hello_fields: Optional[Dict[str, Any]] = None, admin: bool = True) -> None:
    """登記一個常駐代理程式（不是 session 的背景程式）。本檔出廠不登記任何代理；宿主自己的模組在 import 時叫這支，
    伺服器與該代理都要 import 那個模組（同一個行程裡登記一次就全域生效，重複登記同樣的內容無害）。
      name         代理名：hello 的 msg.agent、工作收件條件的 who.agent 用它（加進 AGENTS 枚舉）
      jobs         只給它做的工作 {("job", 小類): KindSpec}：進 REPLIES、AGENT_JOBS（validate 要求 who.agent＝name）
      events       它回報的事件 {(type, 小類): KindSpec}：進 EVENTS（驗法同一般事件）
      hello_fields hello 的專屬欄 {欄名: 型別規格}：進 MSG_OPTIONAL[CONTROL_HELLO]，只准跟 agent＝name 一起帶
      admin        True＝jobs 也算管理者發的工作（ADMIN_JOBS：不分 mode 都派、都套）
    小類或 hello 欄跟核心或別的代理撞名 → ValueError，什麼都不改。
    hook 客端（agent 為空）收到收件條件帶了別的 agent 的工作，在 lib/server_proxy.apply 一律當「不是給我的」略過、不告警。"""
    global AGENTS, ADMIN_JOBS
    if not name:
        raise ValueError("agent name must not be empty")
    hello_optional = MSG_OPTIONAL[CONTROL_HELLO]
    taken = [f"{k[0]}/{k[1]}" for k in (events or {}) if _kind_taken(k, AGENT_EVENTS, name)]
    taken += [f"{k[0]}/{k[1]}" for k in (jobs or {}) if _kind_taken(k, AGENT_JOBS, name)]
    taken += [f"hello.{f}" for f in (hello_fields or {})
              if AGENT_HELLO_FIELDS.get(f, name) != name or (f in hello_optional and f not in AGENT_HELLO_FIELDS)]
    if taken:
        raise ValueError(f"already defined: {', '.join(taken)}")
    if name not in AGENTS:
        AGENTS = AGENTS + (name,)
        WHO_REPLY_OPTIONAL["agent"] = AGENTS
        hello_optional["agent"] = AGENTS
    for key, spec in (events or {}).items():
        _register_kind(key, spec, EVENTS, AGENT_EVENTS, name)
    for key, spec in (jobs or {}).items():
        if spec.example_who is None:
            spec = KindSpec(spec.msg, spec.optional, spec.example, {**_EXAMPLE_REPLY_WHO, "agent": name})
        _register_kind(key, spec, REPLIES, AGENT_JOBS, name)
    if admin and jobs:
        ADMIN_JOBS = ADMIN_JOBS | frozenset(jobs)
    for field, field_spec in (hello_fields or {}).items():
        hello_optional[field] = field_spec
        AGENT_HELLO_FIELDS[field] = name


# ── 伺服器統計頁的觀看者簽章（客端產連結、伺服器驗，兩邊叫同一支）──────────
VIEWER_SIG_LEN = 32


def viewer_sig(token: str, user: str) -> str:
    """統計頁觀看者簽章：HMAC-SHA256(key=組織 token, msg="viewer:"+user) 的 hex 前 32 碼。"""
    import hmac, hashlib
    return hmac.new(token.encode("utf-8"), f"viewer:{user}".encode("utf-8"), hashlib.sha256).hexdigest()[:VIEWER_SIG_LEN]


def viewer_url(host: str, port: int, token: str, user: str) -> str:
    """http://{host}:{port}/dashboard?me={urlquote(user)}&sig={viewer_sig(token,user)}"""
    from urllib.parse import quote
    return f"http://{host}:{port}/dashboard?me={quote(user, safe='')}&sig={viewer_sig(token, user)}"
