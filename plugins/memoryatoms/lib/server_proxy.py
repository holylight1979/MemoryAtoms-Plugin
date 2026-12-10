"""server_proxy.py — 客端跟記憶伺服器講話的唯一介面 ServerProxy，與它的兩個實作。

做什麼：
  - ServerProxy.from_config(資料根) 只在這裡判一次：組織層 repo 的 config/memory-server.json 有 host → RemoteServer；
    檔不在或沒有 host → LocalServer（＝今天的程式，結果逐位元相同）。有設定但連不上是 Remote 自己的降級，不換回 Local。
    有設定、而這場的專案在本機 workflow/config.local.json 的 memory_server.exclude_projects（repo 名清單；"*"＝所有專案）
    → ExcludedServer：這場完全不連伺服器（不排事件、不送批、不套回信、手動晉升照本機），排序照 Remote 讀快取。
    根層、組織層 repo 照常回報。沒設名單＝不排除任何已宣告的專案。
    這場的層由工作區的 .claude/MemoryAtomsScope.json 定（lib/memory_scope.resolve）；沒宣告、宣告壞、宣告的 org 跟這台接的不同
    ＝同樣走 ExcludedServer（excluded_project 為 PLACE_PRIVATE）。
    宣告了 personal（自己的工作區）→ PersonalServer：其餘同 ExcludedServer，只多一件事——每場開場送一批 hello，
    帶 health_numbers（這個工作區記憶的卡數、重複、壞連結、索引漂移、[臨] 比例；不帶卡名與內文）；名單排除了它就照 ExcludedServer。
    這批 hello 只收 ack（記 alive.json、被拒的印一行），回信其餘項目不套。數字由三支現有工具的 JSON 輸出算
    （atom-health-check --report、sync-atom-index --plan-json、memory-audit --project-dir），存
    workflow/memory-server/personal-health-cache.json，記憶目錄沒動、一天內就用快取（算在背景送批那支，不拖開場）。
  - 常駐代理程式（protocol.register_agent 登記過的）也走 RemoteServer：子類可設 agent（代理名）、_hello_extra 補 hello 欄，
    hello 就帶 agent 與那幾欄；回信收件條件帶了 agent 的只給同 agent 的那一方（apply 先比 who.agent，hook 客端遇到別的 agent 的工作略過、不告警）。
  - 方法（名字照 work-breakdown〈ServerProxy 介面〉）：enqueue、submit、wilson、request_promote、apply、alive_at、mode；
    另有 submit_later（派背景送批）、submit_if_due（Stop 收尾用：該送才派）、atom_key／use_envelope／event（組信封的共用小工具）。
  - 每場送批的時機（都派 hooks/memory-server-worker.py 脫離背景送，hook 本身零網路）：SessionStart 一次（phase start，
    順便補送這台上一場沒收尾的 session）、Stop 收尾時到時間或筆數才送（phase stop，flush_due 判）、PreCompact 一次
    （phase compact）、SessionEnd 一次（phase end，hello 的 ended=true）。
  - RemoteServer 的本機檔都在 <資料根>/workflow/memory-server/（不進版控）：
      queue.jsonl   事件佇列，一行一筆信封，上限 QUEUE_MAX 筆，超過丟最舊並排一筆 control/degraded（feature event_queue）
      delta.json    本機增量 {卡鍵字串: {"alpha": 成功次數, "beta": 失敗次數}}＝佇列裡還沒被基準算進去的 use 事件
      baseline.json 上次回信的排序基準 {"received_at", "rows": {卡鍵字串: {"alpha", "beta"}}}（純次數，不含先驗值）
      digest.json   上次回信 {"received_at", "items": [信封...], "reds": [{"id", "level", "text", "who"}]}；開場只讀它，零網路。
      reds-shown.json 開場印過的紅字鍵 {"keys": [[紅字 id 或文字 hash, level], ...]}：同一條不重印，直到伺服器不再送它。
                    reds 只先篩這個人這台（protocol.red_matches）；給不給「這一場」看由開場那場判（hooks/wg_memory_server_start）。
                    存新回信時，上一份裡開場還沒印過（reds-shown.json 沒有它的鍵）的紅字併進新的 reds，看過的才丟
      reds-shown.json 開場已印過的紅字鍵（開場那支寫；鍵的算法 red_shown_key）
      alive.json    伺服器上次回應 {"server_time", "received_at"}
      flush-at.json 每場上次派送批的時間 {session_id: ISO 時間}（Stop 去抖動用；SessionEnd 拿掉那場、超過一天的丟掉）
      applied.json  上次回信套用成功的 job id 清單（下一批 hello 的 applied_job_ids；apply 填）
      failed.json   上次回信套用失敗（照做器回 False）的 job id 清單（下一批 hello 的 failed_job_ids，伺服器退回 ready 再送；apply 填）
      embed-stats-sent.json 上次送批成功時 embed-stats.json 的累計次數 {calls, fallbacks, breaker_trips}
      degraded.json 這一批已排過的 control/degraded {功能: on|off}（同一缺口一批只報一次；送批成功清空）
      pending-survey.json  管理者發的問卷還沒答的（job/survey 套用時寫）{"surveys": [{job_id, survey_id, question, options[],
                    render_lines[], expires_at, received_at}]}；開場每場都問（hooks/wg_memory_server_start.survey_lines），
                    答了（伺服器端附的問卷回答腳本 → answer_survey）或過了 expires_at 才拿掉。survey.lock 是它的鎖
      rebuild-vector.flag  回信要重建本機向量庫（SessionStart 的向量重建看到就排）
      queue.lock／submit.lock  佇列讀寫鎖／同時只一支背景行程送批（別場的 worker 排隊等，不跳過）
      submit-<session>.lock    同一場同時只跑一支 worker（重複觸發直接退出）
  - 訊息格式只 import lib/memory_server_protocol；卡鍵字串、Wilson 算法、套用等級只 import lib/memory_server_logic。
  - 照做器（RemoteServer._apply_job_*，回信的 job/* 一種一支）都走今天的寫入管道，不另寫一套：
      level_change   [觀] 同 SessionEnd 本機晉升的寫回（hooks/wg_atoms_iterate）、[固] 同手動晉升的寫回（atom_promote：write_raw）
      index_fix      在這台那一層跑 tools/sync-atom-index.py <args>
      heal_l1        op=link 同上跑 --add-from-frontmatter；op=provenance → lib.atom_io.edit_metadata（同 atom-provenance-backfill --apply）
      realm_move     tools/atom-set-realm.py 的 set_realm，再重產目錄檔；搬進本地區（已退場）的這筆收掉不重試
      candidate_atom 先過自動寫卡閘（lib/auto_write_gate：專案沒記憶層不寫、觸發詞去日常字與別張卡名）再 lib.atom_io.write_atom
                     （全域、shared 卡沒帶 domain 走決策萃取寫卡同一個範疇閘）
      candidate_review 本機萃取寫中等把握候選的同一支（hooks/user-extract-worker._write_pending_candidate）→ 同一個待審檔
      candidate_staging 不寫卡：lib/extract_staging.append_staging_line 追加一行進本人暫存主題檔（只給 msg.user 本人）
      heal_proposal  tools/atom-heal.py 的 heal_L2 套用段（模型那一步換成照念伺服器的提案）
      merge_proposal 不改卡：兩張卡都在這台、層對，就加一行進那一層的人工待審檔
                     <那層記憶目錄>/personal/auto/<人>/_pending.merge-proposals.md（lib/memory_layout.pending_dir；
                     層由 protocol.merge_owner 定；<人>＝個人卡的卡主，其餘是這台的使用者），同一對已在檔裡不重複加
      probe          管理者發的探測：照 lib/memory_server_probe 白名單跑（不執行任意指令），結果排成 control/probe_result
      survey         管理者發的一題：寫進 pending-survey.json（同 job 不重複、已過期當套過不寫），開場請 AI 問；不改卡
      stats_export   上傳這台的本機歷史統計：memory_server_stats_merge.plan／write_export 同一套掃描（只收公開工作區＝宣告 project／org 的專案，
                     私人與沒宣告的不帶；再守 exclude_projects）寫到暫存目錄，
                     memory_server_stats_merge.parse_export 讀成 ExportBundle，to_json 後切成 ≤ 2 MB 的段排成
                     control/stats_bundle（part／of）；整包超過 STATS_BUNDLE_TOTAL_MAX_BYTES 不送、回失敗。不改卡
    probe／survey／stats_export 不分 mode 都套（protocol.ADMIN_JOBS）。
    卡要在這台、層要對（卡鍵換算回來相同）才套；同值重套不改檔、回 True。失敗回 False 並 stderr 一行，不丟例外。
  - 向量：local_vector_on 判本機向量開不開（vector_search.client_vector：
    "auto"＝沒設伺服器開、設了伺服器關；true／false 強制）。本機向量關著時 vector_search（每句搜尋，客端等 3.0 秒）、
    vector_similar（寫卡查重、衝突偵測）改問伺服器 /vector/search、/vector/similar：送本機層名換成的伺服器層名（專案段換專案代碼、
    組織層叫 org、根層本地卡叫 local），回應只有卡名、層、分數（＋伺服器沒收的層 unindexed_layers），層名換回本機的，包成 VectorAnswer。
    每句搜尋有短熔斷（連 2 次失敗停 15 秒，vector-breaker.json）；伺服器說沒收這場的專案就記進 vector-unindexed.json（開場那行用）。
    LocalServer 沒有伺服器可問、Excluded／Personal 整場不連，都回原因不打網路；vector_blind_reason 給開場說這場為什麼沒語意搜尋。
      vector-breaker.json   每句向量搜尋的短熔斷 {"fails", "until"}（各 hook 行程共用）
      vector-unindexed.json 伺服器沒收的專案 {專案代碼: 最後看到的時間}
  方法體內不判「是不是伺服器」：要分歧就是兩個實作類各一個方法。

怎麼跑：被 import 用。手動送一次批（除錯用）：python -m lib.server_proxy submit [--cwd 目錄] [--session 編號]
  自測：python -X utf8 -m pytest hooks/verify/verify_server_proxy.py -q
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

try:
    from . import identity
    from . import memory_scope
    from . import memory_server_protocol as protocol
    from .memory_server_logic import (LEVEL_FIXED, LEVEL_OBSERVED, USE_WEIGHT_FULL, apply_level, atom_key_str,
                                      card_level, repo_name_from_url, use_delta, use_weight, wilson_lb)
    from .project_root import claude_data_dir
    from .memory_layout import assert_memory_path_allowed, pending_dir
    from . import memory_server_probe as probe
    from .sensitive_gate import is_secret_path
    from .server_config import (MACHINE_CONFIG_REL, ORG_LOCAL_REL, SERVER_CONFIG_REL, TAG, org_entry as _org_entry,
                                org_root as _org_root, read_json as _read_json, read_server_config, warn as _warn,
                                CLIENT_VECTOR_AUTO, CLIENT_VECTOR_KEY, VECTOR_NO_SERVER, client_vector_on)
except ImportError:  # 頂層模組載入（把 lib 加進 sys.path 的舊寫法）：相依一樣從 lib 套件載，同一行程只有一份協定模組（register_agent 的登記表）
    if str(Path(__file__).resolve().parents[1]) not in sys.path:
        sys.path.append(str(Path(__file__).resolve().parents[1]))
    from lib import identity
    from lib import memory_scope
    from lib import memory_server_protocol as protocol
    from lib.memory_server_logic import (LEVEL_FIXED, LEVEL_OBSERVED, USE_WEIGHT_FULL, apply_level, atom_key_str,
                                         card_level, repo_name_from_url, use_delta, use_weight, wilson_lb)
    from lib.project_root import claude_data_dir
    from lib.memory_layout import assert_memory_path_allowed, pending_dir
    from lib import memory_server_probe as probe
    from lib.sensitive_gate import is_secret_path
    from lib.server_config import (MACHINE_CONFIG_REL, ORG_LOCAL_REL, SERVER_CONFIG_REL, TAG, org_entry as _org_entry,
                                   org_root as _org_root, read_json as _read_json, read_server_config, warn as _warn,
                                   CLIENT_VECTOR_AUTO, CLIENT_VECTOR_KEY, VECTOR_NO_SERVER, client_vector_on)

CODE_ROOT = Path(__file__).resolve().parents[1]

# ── 設定與常數 ──────────────────────────────────────────────
# SERVER_CONFIG_REL、ORG_LOCAL_REL、MACHINE_CONFIG_REL、TAG 與設定檔的讀法在 lib/server_config（輕量判法同一份）
OLLAMA_PROXY_PREFIX = "/ollama"   # 記憶伺服器把 <這段>/api/embed、<這段>/api/tags 轉給它那台的 Ollama（伺服器端）
LOCAL_SECTION = "memory_server"     # config.local.json 裡的段名
EXCLUDE_KEY = "exclude_projects"    # 這台不回報的專案名（repo 名）清單；同 memory_server_stats_merge.plan 的 exclude
EXCLUDE_ALL = "*"                   # 名單裡有它＝所有專案都不回報
STATE_DIR_REL = Path("workflow") / "memory-server"
PLACE_PRIVATE = "private"           # Identity._place 的標記：這場是私人（沒宣告、宣告壞、org 對不上）＝不連伺服器
PLACE_PERSONAL = "personal"         # Identity._place 的標記：這場的工作區宣告了 personal＝只送一批 hello 帶健檢數字（PersonalServer）
DECLARED_STATUSES = (memory_scope.STATUS_DECLARED, memory_scope.STATUS_INHERITED)   # 真的有宣告（不是找不到、要問、壞檔）

QUEUE_MAX = 5000            # 本機事件佇列上限（估：一台一個月的量）
POST_TIMEOUT_S = 5.0        # 送批逾時；背景行程用，沒人在等
STATUS_TIMEOUT_S = 1.0      # 向量服務 /status、Ollama /api/tags 逾時
LOCK_WAIT_S = 2.0           # 佇列鎖最多等多久；拿不到就放棄這一筆並 stderr 一行
USE_SOURCE = "hook:usefulness"   # LocalServer 寫 access.json 的來源標記，與今天 Stop hook 相同
MANUAL_PROMOTE_TO = "[固]"       # 手動晉升請求只收這一級（[臨]→[觀] 由伺服器照效用自動判）

# 送批時機（README〈客端等待契約與體感〉、work-breakdown〈每場送批的時機〉）
PHASE_START = "start"       # SessionStart：hello 帶 started_at，順便把上一場殘留的佇列帶走、補送沒收尾的上一場
PHASE_STOP = "stop"         # Stop 收尾，到時間或筆數才派（flush_due）
PHASE_COMPACT = "compact"   # PreCompact：長 session 壓縮前帶走
PHASE_END = "end"           # SessionEnd：hello 的 ended=true
PHASES = (PHASE_START, PHASE_STOP, PHASE_COMPACT, PHASE_END)
FLUSH_EVERY_S_DEFAULT = 300       # memory_server.flush_every_s：Stop 距這場上次派送批至少這麼久才再送（也是心跳間隔）
FLUSH_EVERY_EVENTS_DEFAULT = 50   # memory_server.flush_every_events：佇列累積到這麼多筆，時間沒到也送
FLUSH_AT_NAME = "flush-at.json"   # {session_id: 上次派送批的 ISO 時間}
FLUSH_RECORD_KEEP_S = 24 * 3600   # flush-at.json 裡超過這麼久沒更新的場次丟掉（那場再 Stop 就當沒送過、立刻送，無害）
SUBMIT_LOCK_WAIT_S = 3 * POST_TIMEOUT_S   # worker 等別場的 worker 送完（背景行程沒人在等；排隊不跳過，別場的心跳才不會丟）

MODES = ("observe", "decide", "full")
MODE_DEFAULT = "observe"    # 有伺服器但讀不到 mode
EXCLUDED_MODE = "observe"   # 排除的專案那場：沒有照做項、萃取照本機（不交給伺服器）
REDS_SHOWN_NAME = "reds-shown.json"   # 開場已印過的紅字鍵（hooks/wg_memory_server_start 寫、存回信時讀）
LOCAL_MODE = "decide"       # 沒有伺服器：沒有大模型工作，本機晉升照今天

# 回信的照做項依 mode 套不套（README〈運行模式與切換前檢查〉客端三模式小表）
MECHANICAL_JOBS = frozenset({protocol.JOB_LEVEL_CHANGE, protocol.JOB_INDEX_FIX,
                             protocol.JOB_HEAL_L1, protocol.JOB_REALM_MOVE})
LLM_JOBS = frozenset({protocol.JOB_CANDIDATE_ATOM, protocol.JOB_CANDIDATE_REVIEW, protocol.JOB_HEAL_PROPOSAL,
                      protocol.JOB_MERGE_PROPOSAL, protocol.JOB_CANDIDATE_STAGING})
JOBS_BY_MODE = {   # 管理者發的探測與問卷（protocol.ADMIN_JOBS）不改卡、不靠大模型：每個模式都套（apply 另照 ADMIN_JOBS 現值補）
    "observe": protocol.ADMIN_JOBS,
    "decide": MECHANICAL_JOBS | protocol.ADMIN_JOBS,
    "full": MECHANICAL_JOBS | LLM_JOBS | protocol.ADMIN_JOBS,
}

EDITION_PLUGIN = "plugin"
EDITION_FULL = "full"
EDITION_PRODUCTIVITY = "productivity"


# 照做器
TOOL_TIMEOUT_S = 120                      # 子行程跑索引工具的上限（背景行程，沒人在等）
SYNC_INDEX_TOOL = "sync-atom-index"       # index_fix、heal_l1(link) 只准叫這支
PY_TRACEBACK_MARK = "Traceback (most recent call last)"   # 子行程 stderr 有這行＝工具丟了未預期例外
SYNC_INDEX_FIX_ARGS = frozenset({"--add-from-frontmatter", "--fix-scope-from-path", "--sync-depends"})
HEAL_L1_LINK = "link"
HEAL_L1_PROVENANCE = "provenance"
PROVENANCE_SOURCE = "tool:provenance-backfill"   # 同 tools/atom-provenance-backfill.py 寫入的稽核來源
PROMOTE_SOURCE = "server:promote"         # [固] 寫回走手動晉升同一條（write_raw＋record_promotion），稽核來源標「照伺服器回信」
PROMOTE_OP = "atom_promote"
PROMOTION_AUDIT_REL = Path("memory") / "_promotion_audit.jsonl"   # 同 hooks/wg_core.log_promotion_audit
ALREADY_EXISTS = "already exists"         # write_atom 拒寫重複卡的錯誤字樣
SURVEY_PENDING_NAME = "pending-survey.json"   # 還沒答的問卷（RemoteServer.dir 底下）
SURVEY_LOCK_NAME = "survey.lock"
# 問卷回答腳本（伺服器端附的；路徑固定：已發出去的問卷照這個路徑叫）。這棵程式樹沒有它＝問了也回報不了，問卷不收
SURVEY_CLI = CODE_ROOT / "tools" / "memory-server" / "survey-answer.py"
SURVEY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")   # survey_id 會拼進要 AI 跑的指令：只收這幾種字元
GIT_TIMEOUT_S = 5                         # 探測 edition 問 git 分支的上限（背景行程）
MERGE_PENDING_FILE = "_pending.merge-proposals.md"   # 併卡提案的人工待審檔（那一層的 personal/auto/<人>/；「_」開頭不被當卡注入）
VOTES_DIR_NAME = "_votes"                 # 各層根底下的票目錄（同 lib/atom_feedback）
VOTE_VERDICTS = ("helpful", "misleading")
# 一次 stats_export 整包上限：整包隨一批 POST 送，伺服器一批最多收 16 MB（server.MAX_BODY_BYTES），留餘裕給同批別的事件。
# 超過就不送、回套用失敗（伺服器滿 3 次放棄並記 rejected），那台改走伺服器端的離線匯出與合併
STATS_BUNDLE_TOTAL_MAX_BYTES = 12 * 1024 * 1024
UTF8_CONTINUATION_MASK = 0xC0             # UTF-8 續位元組的高兩位是 10：切段時往前退到字元開頭
UTF8_CONTINUATION = 0x80

# 向量查詢（CLIENT_VECTOR_KEY、CLIENT_VECTOR_AUTO、VECTOR_NO_SERVER 與開關判法在 lib/server_config）
VECTOR_SEARCH_PATH = "/vector/search"     # 每句語意搜尋
VECTOR_SIMILAR_PATH = "/vector/similar"   # 寫卡查重、衝突偵測
VECTOR_SEARCH_TIMEOUT_S = 3.0             # 每句搜尋客端等多久（伺服器對向量服務 2.5 秒，比客端短一截，先回乾淨的錯）
VECTOR_TOP_K_MAX = 20                     # 伺服器 top_k 上限（客端要 2×top_k，本機可見池濾掉沒有的再截回 top_k）
VECTOR_QUERY_MAX_BYTES = 8 * 1024         # 查詢句送出前截到這麼長（UTF-8 位元組；伺服器同一個上限，超過截了照查）
VECTOR_PURPOSE_DEDUP = "dedup"            # /vector/similar 的 purpose：寫卡查重（伺服器期限 7 秒，客端等 8 秒）
VECTOR_PURPOSE_CONFLICT = "conflict"      # 衝突偵測（伺服器期限 4.5 秒，客端等 5 秒）
VECTOR_EXCLUDED = "this session does not connect to the memory server"  # 沒問：排除名單上的專案、私人、personal 工作區
VECTOR_NO_LAYER = "none of the layers is on the memory server"         # 沒問：送的層全換不成伺服器層名
VECTOR_NOT_ASKED = (VECTOR_NO_SERVER, VECTOR_EXCLUDED, VECTOR_NO_LAYER)  # 這三種沒打網路：不算一次退路
VECTOR_UNINDEXED = "the memory server has not indexed this project yet"  # 開場：上次問伺服器時這個專案的層它沒收
# 每句搜尋的短熔斷（同 tools/ollama_client 對記憶伺服器嵌入後端的 short：連 2 次失敗停 15 秒，冷卻後再失敗仍只停 15 秒，一次成功就重算）
VECTOR_BREAKER_FAILS = 2
VECTOR_BREAKER_COOLDOWN_S = 15.0
VECTOR_BREAKER_OPEN = f"memory server search paused for {VECTOR_BREAKER_COOLDOWN_S:g}s after repeated failures"
VECTOR_BREAKER_NAME = "vector-breaker.json"       # {"fails": 連續失敗次數, "until": 停到哪一秒（epoch）}；各 hook 行程共用
VECTOR_UNINDEXED_NAME = "vector-unindexed.json"   # {專案代碼: 最後一次看到伺服器沒收它的時間}：開場那行用
LOCAL_LAYER_LOCAL = "extra:local-atoms"           # 本機的根層本地卡層（indexer LOCAL_ATOMS_LAYER_LABEL）
SERVER_LAYER_LOCAL = "local"                      # 伺服器那邊叫 local（根層 memory/_local/）


class VectorAnswer(NamedTuple):
    """向伺服器問一次向量的結果：hits [{atom_name, layer（本機層名）, server_layer, score}，vector_similar 再多 file_path]
    依分數高到低；reason＝沒問到或失敗的原因一句（成功是空字串）；unindexed＝送去的層裡伺服器說沒收的（本機層名）。"""
    hits: List[Dict[str, Any]]
    reason: str = ""
    unindexed: List[str] = []


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utf8_char_start(data: bytes, end: int) -> int:
    """位置 end 往前退到字元開頭：切在這裡不會把一個多位元組字（中文字）切兩半。"""
    while end < len(data) and (data[end] & UTF8_CONTINUATION_MASK) == UTF8_CONTINUATION:
        end -= 1
    return end


def clip_query(text: str, limit: int = VECTOR_QUERY_MAX_BYTES) -> str:
    """送伺服器的查詢句截到 UTF-8 編碼 ≤ limit 位元組（切在字元邊界）；沒超過原樣回。伺服器超過也是截了照查。"""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:_utf8_char_start(data, limit)].decode("utf-8")


def _write_json(path: Path, data: Any) -> None:
    """原子寫：先寫同目錄暫存檔再換名。寫或換名失敗（別支行程正開著目標檔等）先刪掉暫存檔、錯照丟給呼叫端，不留 .tmp 殘檔。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _lock_byte(fh, unlock: bool = False) -> None:
    """鎖檔第 0 個位元組，不等待；拿不到丟 OSError（同 lib/atom_io._lock_byte 的做法）。"""
    if sys.platform == "win32":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def _locked(lock_path: Path, wait_s: float = LOCK_WAIT_S) -> Iterator[None]:
    """跨行程鎖（旁檔，不刪）。每 10ms 試一次到 wait_s；拿不到丟 TimeoutError。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                _lock_byte(fh)
                break
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"lock busy: {lock_path.name}")
            time.sleep(0.01)
        try:
            yield
        finally:
            try:
                _lock_byte(fh, unlock=True)
            except OSError:
                pass
    finally:
        fh.close()


def _parse_ts(value: Any) -> Optional[float]:
    """ISO 時間字串 → epoch 秒；不是合法時間回 None。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def flush_due(now_s: float, last_flush_s: Optional[float], queue_n: int, answered_since_flush: bool,
              every_s: float, every_events: int) -> str:
    """Stop 收尾要不要派送批：回原因 "time"／"events"，不用送回 ""。
    - 這場還沒派過，或距上次派 ≥ every_s → "time"（佇列空也送：只有 hello＋health＝心跳，讓伺服器知道這場還活著）
    - 佇列 ≥ every_events 筆，且上次派之後伺服器回過話 → "events"；伺服器沒回（還在送或連不上）就等時間到，
      不然連不上時每次 Stop 都起一支注定失敗的行程"""
    if last_flush_s is None or now_s - last_flush_s >= every_s:
        return "time"
    if queue_n >= every_events and answered_since_flush:
        return "events"
    return ""


def session_lock_name(session_id: str) -> str:
    """同一場一支 worker 的鎖檔名；session 編號只留英數與 -_（拿來當檔名）。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "", session_id)[:64] or "nosession"
    return f"submit-{safe}.lock"


# ── 這台機器是誰、卡鍵怎麼算 ───────────────────────────────────

def _org_identity(data_root: Path) -> str:
    """這台接上的組織身份：組織層 repo 根自己宣告檔（scope=org）的 name；組織層沒宣告檔、壞檔、不是 org 宣告，
    退回 workflow/org-memory.local.json 的 roots[0].id 並 stderr 一行；都沒有回空字串。"""
    entry = _org_entry(data_root)
    root = entry.get("root")
    reason = "no org root connected"
    if root:
        try:
            decl = memory_scope.load_decl(Path(root))
        except Exception as e:
            decl, reason = None, f"declaration unreadable ({e})"
        else:
            reason = "no org declaration"
        if decl is not None and decl.scope == "org" and decl.name:
            return decl.name
    fallback = str(entry.get("id") or "")
    if root:
        _warn(f"org identity: {reason} at {root}; falling back to org-memory.local.json id {fallback!r}")
    return fallback


def server_ollama_url(host: str, port: Any, embed_port: Any = None) -> str:
    """客端打記憶伺服器那台 Ollama 的網址：組織層設定寫了 embed_port（且不等於 port）就直連那個埠；
    沒寫就走伺服器轉發 http://host:port/ollama，客端只要連得到伺服器那一個埠。嵌入後端與 hello 指紋都用這支。"""
    netloc = f"[{host}]" if ":" in host else host   # IPv6 位址要加方括號
    if embed_port and int(embed_port) != int(port or 0):
        return f"http://{netloc}:{int(embed_port)}"
    return f"http://{netloc}:{int(port)}{OLLAMA_PROXY_PREFIX}"


def hardware_id() -> Optional[str]:
    """這台電腦的作業系統機器識別碼（Windows：登錄 MachineGuid；Linux：/etc/machine-id；macOS：IOPlatformUUID）。
    任何一步失敗或是空值都回 None，不印錯。"""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                                0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                val = winreg.QueryValueEx(k, "MachineGuid")[0]
        elif sys.platform == "darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                 capture_output=True, text=True, timeout=5).stdout
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', out)
            val = m.group(1) if m else ""
        else:
            val = ""
            for f in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                try:
                    val = Path(f).read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                if val:
                    break
        return str(val).strip() or None
    except Exception:
        return None


def machine_id(data_root: Path, user: str = "") -> str:
    """機器代號：workflow/config.local.json 的 machine_id（伺服器端離線匯出工具讀同一個鍵）。
    已有碼就原樣沿用，不改不重寫。沒有才產新碼：硬體識別碼加帳號的雜湊前 12 碼，
    所以檔掉了再產會是同一個；同一台不同帳號碼不同。取不到硬體識別碼才退回隨機 uuid4 前 12 碼。
    只有 RemoteServer 會叫：沒設伺服器的機器不多寫這個鍵。"""
    path = data_root / MACHINE_CONFIG_REL
    cfg = _read_json(path)
    cfg = cfg if isinstance(cfg, dict) else {}
    mid = str(cfg.get("machine_id") or "").strip()
    if mid:
        return mid
    hw = hardware_id()
    if hw:
        import hashlib
        mid = hashlib.sha256(f"{hw}\n{user}".encode()).hexdigest()[:12]
    else:
        import uuid
        mid = uuid.uuid4().hex[:12]
    cfg["machine_id"] = mid
    try:
        _write_json(path, cfg)
    except OSError as e:
        _warn(f"machine_id not saved ({path}): {e}")
    return mid


def exclude_projects(data_root: Path) -> List[str]:
    """本機 workflow/config.local.json 的 memory_server.exclude_projects：這台不回報的專案名（repo 名；"*"＝所有專案）。
    沒設回 []。寫成單一字串當一個名字。檔壞了或值不是字串清單 → stderr 一行、當 "*"（判不出就往不送那邊退）。"""
    path = data_root / MACHINE_CONFIG_REL
    cfg = _read_json(path)
    if cfg is None and path.exists():
        return [EXCLUDE_ALL]   # 讀不出來（_read_json 已印一行）
    section = cfg.get(LOCAL_SECTION) if isinstance(cfg, dict) else None
    value = section.get(EXCLUDE_KEY) if isinstance(section, dict) else None
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        _warn(f"{path.name} {LOCAL_SECTION}.{EXCLUDE_KEY} is not a list of names; treated as {EXCLUDE_ALL!r}")
        return [EXCLUDE_ALL]
    return [v.strip() for v in value if v.strip()]


def project_excluded(name: str, names: List[str]) -> bool:
    """專案名在排除名單裡（不分大小寫）或名單有 "*"。空專案名（根層、組織層）不算。"""
    if not name:
        return False
    return EXCLUDE_ALL in names or name.casefold() in {n.casefold() for n in names}


def _excluded_line(line: str, names: List[str]) -> bool:
    """佇列裡這筆屬於排除名單上的專案（who.project 或卡鍵的 project）：名單設之前就排進來的也不送。"""
    try:
        env = json.loads(line)
    except ValueError:
        return False
    if not isinstance(env, dict):
        return False
    msg = env.get("msg") if isinstance(env.get("msg"), dict) else {}
    places = (env.get("who"), msg.get("atom_key"))
    return any(project_excluded(str(p.get("project") or ""), names) for p in places if isinstance(p, dict))


def red_shown_key(red: Dict[str, Any]) -> Tuple[str, str]:
    """開場「這條紅字印過了」的鍵＝(紅字 id（沒有就用文字 hash）, level)；不含回信時間，同一條每批重送也只印一次，
    直到伺服器不再送它（開場把不在最新回信裡的鍵剪掉，同一條之後再來就再印）。
    開場（hooks/wg_memory_server_start）記、存回信時（RemoteServer._unseen_reds）比，同一支。"""
    import hashlib
    rid = str(red.get("red_id") or red.get("id") or hashlib.sha1(str(red.get("text")).encode("utf-8")).hexdigest()[:12])
    return rid, str(red.get("level") or "")


def _posix(path: Path) -> str:
    """比對用的絕對路徑字串：斜線、Windows 不分大小寫。"""
    text = os.path.abspath(str(path)).replace("\\", "/")
    return text.lower() if os.name == "nt" else text


def _rel_under(path: str, root: str) -> Optional[str]:
    """path 在 root 底下就回相對路徑（斜線），否則 None。兩個都是 _posix 過的字串。"""
    prefix = root.rstrip("/") + "/"
    return path[len(prefix):] if path.startswith(prefix) else None


def _git_origin_url(root: Path) -> str:
    """git 的 origin URL：直接讀 .git/config（工作樹的 .git 是檔案時跟到 commondir），不起子行程。"""
    git = root / ".git"
    gitdir = git
    if git.is_file():
        line = git.read_text(encoding="utf-8", errors="replace").strip()
        if not line.startswith("gitdir:"):
            return ""
        gitdir = (root / line[len("gitdir:"):].strip()).resolve()
        common = gitdir / "commondir"
        if common.is_file():
            gitdir = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
    config = gitdir / "config"
    if not config.is_file():
        return ""
    section = ""
    url = ""
    for raw in config.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
            continue
        key, _, value = line.partition("=")
        if section.replace(" ", "") == '[remote"origin"]' and key.strip().lower() == "url":
            url = value.strip()   # 同 git config --get：多筆取最後一筆
    return url


def _svn_root_url(root: Path) -> str:
    """svn 的 repo 根 URL：讀 .svn/wc.db 的 REPOSITORY 表（同 svn info --show-item repos-root-url）。"""
    db = root / ".svn" / "wc.db"
    if not db.is_file():
        return ""
    import sqlite3
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT root FROM REPOSITORY ORDER BY id LIMIT 1").fetchone()
    finally:
        conn.close()
    return str(row[0]) if row and row[0] else ""


def remote_url(project_root: Path) -> str:
    """專案版控遠端：往上找最近的 .git／.svn；git 取 origin，svn 取 repo 根；都沒有回空字串。"""
    for d in (project_root, *project_root.parents):
        try:
            if (d / ".git").exists():
                return _git_origin_url(d)
            if (d / ".svn").is_dir():
                return _svn_root_url(d)
        except Exception as e:   # OSError、編碼錯、sqlite3.Error：只少專案雜湊，不擋事件
            _warn(f"remote url unreadable at {d}: {type(e).__name__}: {e}")
            return ""
    return ""


def project_name(project_root: Path, url: str) -> str:
    """專案名：memory_server_logic.repo_name_from_url（匯出工具同一支）；拿不到就用資料夾名。"""
    return repo_name_from_url(url) or project_root.name


class Identity:
    """這台機器的資料根、組織層根、使用者；把卡片路徑換成卡鍵、把工作目錄換成 who。只讀檔，不寫檔。"""

    PROJECT_MARK = "/.claude/memory/"

    def __init__(self, data_root: Path, org_root: Optional[Path]):
        self.data_root = Path(data_root)
        self.org_root = org_root
        self._user = ""
        self._memory = _posix(self.data_root / "memory")
        self._org_memory = _posix(org_root / ".claude" / "memory") if org_root else ""
        self._projects: Dict[str, Tuple[str, str]] = {}   # 專案根 → (專案名, 雜湊)

    @property
    def user(self) -> str:
        if not self._user:
            self._user = identity.current_user()
        return self._user

    def _resolution(self, cwd: Optional[str]) -> Optional[Any]:
        """memory_scope.resolve 的結果；炸掉回 None 並 stderr 一行（往私人退）；宣告檔壞了也印一行。"""
        try:
            res = memory_scope.resolve(Path(cwd or os.getcwd()), self.data_root)
        except Exception as e:
            _warn(f"memory scope unresolved ({type(e).__name__}: {e}); treated as personal")
            return None
        if res.status == "broken":
            _warn(f"memory scope declaration broken ({res.error}); treated as personal")
        return res

    def _project(self, root: Path) -> Tuple[str, str]:
        """專案根 → (宣告的專案名, org/name 雜湊)；這個根沒宣告成專案（卡在未宣告資料夾底下）用資料夾名、不帶雜湊。"""
        key = _posix(root)
        if key not in self._projects:
            res = self._resolution(str(root))
            decl = res.decl if res is not None and res.effective_scope == "project" else None
            self._projects[key] = (decl.name, memory_scope.project_hash(decl.org, decl.name)) if decl else (root.name, "")
        return self._projects[key]

    def _project_fields(self, root: Path) -> Dict[str, str]:
        name, rhash = self._project(root)
        return {"project": name, "project_hash": rhash} if rhash else {"project": name}

    def atom_key(self, atom_path: Path) -> Optional[Dict[str, str]]:
        """卡片 .md 路徑 → 卡鍵 {scope, project?, project_hash?, user?, path}；不在任何一層底下回 None。
        分層同 memory_server_stats_merge.plan：根層 memory/（_local→local、personal/<人>/→personal、其餘 global）、組織層、專案層。"""
        raw = os.path.abspath(str(atom_path)).replace("\\", "/")
        p = _posix(atom_path)
        rel = _rel_under(p, self._memory)
        if rel is not None:
            raw_rel = raw[len(raw) - len(rel):]
            if rel.startswith("_local/"):
                return {"scope": "local", "path": raw_rel[len("_local/"):]}
            if rel.startswith("personal/") and rel.count("/") >= 2:
                user, rest = raw_rel[len("personal/"):].split("/", 1)
                return {"scope": "personal", "user": user, "path": rest}
            return {"scope": "global", "path": raw_rel}
        if self._org_memory:
            rel = _rel_under(p, self._org_memory)
            if rel is not None:
                return {"scope": "org", "path": raw[len(raw) - len(rel):]}
        idx = p.find(self.PROJECT_MARK)
        if idx < 0:
            return None
        root = Path(raw[:idx])
        raw_rel = raw[idx + len(self.PROJECT_MARK):]
        fields = self._project_fields(root)
        if raw_rel.lower().startswith("personal/") and raw_rel.count("/") >= 2:
            user, rest = raw_rel[len("personal/"):].split("/", 1)
            return {"scope": "personal", **fields, "user": user, "path": rest}
        return {"scope": "project", **fields, "path": raw_rel}

    def _org_matches(self, declared: Optional[str]) -> bool:
        """宣告的組織名（project 宣告的 org、org 宣告的 name）跟這台接上的組織身份是同一個（不分大小寫）；
        不同或這台沒有組織身份 → stderr 一行回 False。"""
        mine = _org_identity(self.data_root)
        if declared and mine and declared.casefold() == mine.casefold():
            return True
        _warn(f"declared org {declared!r} is not this machine's org {mine!r}; treated as personal")
        return False

    def _place(self, cwd: Optional[str]) -> Tuple[str, Optional[Path]]:
        """工作目錄在哪一層（讀 .claude/MemoryAtomsScope.json，不猜）：root→("global", None)、org→("org", None)、
        project→("project", 專案根)、宣告 personal→(PLACE_PERSONAL, 工作區根)；沒宣告、宣告壞、org 對不上、判斷炸掉
        都回 (PLACE_PRIVATE, None)＝整場不連伺服器。"""
        res = self._resolution(cwd)
        if res is None:
            return PLACE_PRIVATE, None
        if res.effective_scope == memory_scope.PERSONAL and res.status in DECLARED_STATUSES:
            return PLACE_PERSONAL, res.workspace_root
        if res.effective_scope == "root":
            return "global", None
        if res.effective_scope == "org":
            return ("org", None) if self._org_matches(res.decl.name) else (PLACE_PRIVATE, None)
        if res.effective_scope != "project" or not self._org_matches(res.decl.org):
            return PLACE_PRIVATE, None
        key = _posix(res.workspace_root)
        self._projects[key] = (res.decl.name, memory_scope.project_hash(res.decl.org, res.decl.name))
        return "project", res.workspace_root

    def who(self, cwd: Optional[str], mid: str) -> Dict[str, str]:
        """事件的 who：scope 照 _place；在專案時帶專案名與雜湊。"""
        base = {"user": self.user, "machine_id": mid}
        scope, root = self._place(cwd)
        if scope in (PLACE_PRIVATE, PLACE_PERSONAL):
            return {**base, "scope": "personal"}
        if root is None:
            return {**base, "scope": scope}
        return {**base, "scope": scope, **self._project_fields(root)}

    def session_project(self, cwd: Optional[str]) -> str:
        """這場工作目錄所在專案的名字（同 who 的 project）；根層、組織層、私人回空字串。"""
        scope, root = self._place(cwd)
        return self._project(root)[0] if scope == "project" else ""

    def personal_workspace(self, cwd: Optional[str]) -> Optional[Tuple[Path, str, str]]:
        """這場在宣告 personal 的工作區 → (工作區根, 專案名, 雜湊)；不是回 None。名字照宣告的 name，沒寫用資料夾名；
        雜湊＝project_hash(使用者, 名字)（個人工作區沒有組織，拿帳號當組織：同一個人不同機器的同一個工作區雜湊相同）。"""
        scope, root = self._place(cwd)
        if scope != PLACE_PERSONAL or root is None:
            return None
        res = self._resolution(cwd)
        name = (res.decl.name if res is not None and res.decl is not None else "") or root.name
        return root, name, memory_scope.project_hash(self.user, name)


def edition_name(data_root: Path) -> str:
    """hello 的 edition：插件版 plugin；安裝版且資料根有 workflow/upstream-overrides.json → full；其餘 productivity。"""
    try:
        from .edition import edition, PLUGIN
    except ImportError:
        from edition import edition, PLUGIN
    if edition() == PLUGIN:
        return EDITION_PLUGIN
    return EDITION_FULL if (data_root / "workflow" / "upstream-overrides.json").is_file() else EDITION_PRODUCTIVITY


# ── 介面 ───────────────────────────────────────────────────

class ServerProxy:
    """客端唯一介面。建構只走 from_config；各實作各自實作下面每個方法。"""

    excluded_project = ""   # ExcludedServer 填這場被排除的專案名；其餘空字串
    local_vector_default = True   # vector_search.client_vector="auto" 時本機向量開不開：沒設伺服器開；RemoteServer 一家關

    def __init__(self, data_root: Path, cwd: Optional[str] = None, org_root: Optional[Path] = None):
        self.data_root = Path(data_root)
        self.cwd = cwd or os.getcwd()
        self.identity = Identity(self.data_root, org_root)

    @staticmethod
    def from_config(data_root: Optional[Path] = None, cwd: Optional[str] = None) -> "ServerProxy":
        """唯一判斷處：組織層 config/memory-server.json 有 host → RemoteServer（這場的專案在本機排除名單裡、或私人 → ExcludedServer；
        工作區宣告了 personal → PersonalServer），否則 LocalServer。看設定不看連線。"""
        root = Path(data_root) if data_root else claude_data_dir()
        org = _org_root(root)
        cfg = read_server_config(root)
        if cfg is None:
            return LocalServer(root, cwd=cwd, org_root=org)
        excluded = _excluded_session(root, org, cwd)
        if excluded == PLACE_PERSONAL:
            return PersonalServer(root, cfg, cwd=cwd, org_root=org)
        if excluded:
            return ExcludedServer(root, cfg, excluded, cwd=cwd, org_root=org)
        return RemoteServer(root, cfg, cwd=cwd, org_root=org)

    # 組信封的共用小工具（不分實作）
    def atom_key(self, atom_path: Path) -> Optional[Dict[str, str]]:
        """卡鍵；算不出來（讀版控設定出錯等）stderr 一行回 None，不讓呼叫端的流程斷掉。"""
        if is_secret_path(atom_path):
            return None   # secret 卡不算卡鍵：卡名與路徑絕不進任何送伺服器的欄位
        try:
            return self.identity.atom_key(atom_path)
        except Exception as e:
            _warn(f"atom key unavailable for {Path(atom_path).name}: {type(e).__name__}: {e}")
            return None

    def event(self, type_: str, kind: str, msg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """新信封（id、ts、type、kind、msg）；who 由 enqueue 補（LocalServer 用不到 who，不為它產機器代號）。"""
        import uuid
        env: Dict[str, Any] = {"id": uuid.uuid4().hex, "ts": _now_iso(), "type": type_, "kind": kind}
        if msg is not None:
            env["msg"] = msg
        return env

    def use_envelope(self, atom_path: Path, success: bool, weight: float = USE_WEIGHT_FULL) -> Dict[str, Any]:
        """卡被用了一次的事件：use/success 或 use/fail。weight＝算幾次（成敗不明但確定用到＝半次）；一整次不寫，同舊格式。"""
        msg: Dict[str, Any] = {"atom_key": self.atom_key(atom_path)}
        if weight != USE_WEIGHT_FULL:
            msg["weight"] = weight
        return self.event("use", "success" if success else "fail", msg)

    secret_skipped = 0   # 這個行程擋下幾筆 secret 卡的事件（只算數量，不留卡名）

    def _drop_secret(self, envelope: Dict[str, Any], atom_path: Optional[Path]) -> bool:
        """事件進佇列前的唯一一道閘：帶 secret 卡（路徑，或信封裡卡鍵指到 personal/<人>/secret/）→ 擋下、記數、
        stderr 一行（只印數量）回 True。use、promote_request 等所有帶卡的事件都走這裡。"""
        msg = envelope.get("msg")
        key = msg.get("atom_key") if isinstance(msg, dict) else None
        key_path = f"personal/{key.get('user')}/{key.get('path')}" if isinstance(key, dict) and key.get("scope") == "personal" else ""
        if not ((atom_path is not None and is_secret_path(atom_path)) or is_secret_path(key_path)):
            return False
        self.secret_skipped += 1
        _warn(f"secret card event not sent to server (secret_skipped={self.secret_skipped})")
        return True

    # 介面方法
    def enqueue(self, envelope: Dict[str, Any], *, atom_path: Optional[Path] = None) -> None:
        raise NotImplementedError

    def submit(self, *, session_id: str = "", started_at: str = "", ended: bool = False, name: str = "") -> bool:
        """送一批。session_id／started_at／ended／name 放進批首 hello（伺服器的連線清單用）。
        name＝那場在本機 Claude Code 的名字（worker 用 `claude agents --json` 對出來；空＝不帶，伺服器留上次的）。"""
        raise NotImplementedError

    def submit_later(self, session_id: str, *, phase: str = PHASE_END, started_at: str = "") -> int:
        """背景送批（phase 見 PHASES）。回背景行程 pid，0＝沒派。"""
        raise NotImplementedError

    def submit_if_due(self, session_id: str, *, started_at: str = "", every_s: float = FLUSH_EVERY_S_DEFAULT,
                      every_events: int = FLUSH_EVERY_EVENTS_DEFAULT) -> int:
        """Stop 收尾用：flush_due 判該送才派 submit_later(phase=stop)。回 pid，0＝沒派（不該送時只讀兩個小檔）。"""
        raise NotImplementedError

    def wilson(self, atom_key: Optional[Dict[str, str]], *, access: Optional[Dict[str, Any]] = None,
               z: float = 1.28) -> Optional[Tuple[float, float]]:
        """排序要的 (Wilson 下界, n)。access＝呼叫端已讀的那張卡的 access.json 內容（今天的算法要它）。"""
        raise NotImplementedError

    def request_promote(self, atom_key: Optional[Dict[str, str]], to: str) -> bool:
        """手動晉升請求。True＝已交給伺服器、本機不要改卡；False＝照今天本機直接判、直接改。"""
        raise NotImplementedError

    def apply(self, digest: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def alive_at(self) -> Optional[str]:
        raise NotImplementedError

    def pending_surveys(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """管理者發的、還沒答也還沒過期的問卷（開場要問的）。沒有伺服器就沒有問卷。"""
        return []

    def answer_survey(self, survey_id: str, answer: str) -> int:
        """把使用者對 survey_id 的回答排成事件、從待問檔拿掉；回答了幾筆（0＝沒有可答的或這場不送伺服器）。"""
        return 0

    def mode(self) -> str:
        raise NotImplementedError

    # 向量：本機向量關著時，每句搜尋、寫卡查重與衝突偵測改問記憶伺服器
    def local_vector_on(self, vector_config: Optional[Dict[str, Any]]) -> bool:
        """本機向量（本機向量服務＋本機向量庫）這台開不開：vector_search.client_vector 是 true／false 就照它；
        "auto"（預設）或沒寫 → 照實作類的 local_vector_default（沒設伺服器開＝今天的行為；設了伺服器關）。
        其他值 stderr 一行、當 "auto"（判法 lib/server_config.client_vector_on）。"""
        return client_vector_on(vector_config, self.local_vector_default)

    def vector_search(self, query: str, *, layers: List[str], top_k: int,
                      timeout_s: float = VECTOR_SEARCH_TIMEOUT_S) -> VectorAnswer:
        """這句的語意搜尋問記憶伺服器（POST /vector/search）。layers＝本機層名（候選池同一套可見性，hooks/wg_atoms_index
        visible_vector_layers 算的）。回 VectorAnswer：命中只有送出去的層；reason 是 VECTOR_NOT_ASKED 那幾種＝沒打網路；
        熔斷中（VECTOR_BREAKER_OPEN）也不打。"""
        raise NotImplementedError

    def vector_similar(self, text: str, *, layers: List[str], top_k: int, timeout_s: float,
                       exclude_atom: str = "", purpose: str = "") -> VectorAnswer:
        """寫卡查重、衝突偵測的相似卡問記憶伺服器（POST /vector/similar，同 /vector/search 的格式多 exclude_atom、purpose）。
        purpose（VECTOR_PURPOSE_*）決定伺服器的期限（查重 7 秒、衝突 4.5 秒，比客端等的短一截）；空＝不帶（伺服器用最短那檔）。
        命中同 vector_search 再補 file_path（本機檔；本機沒有那張就丟掉），形狀跟今天本機服務回的一樣給下游用。"""
        raise NotImplementedError

    def vector_blind_reason(self) -> str:
        """本機向量關著時，這場整場沒有語意搜尋的原因（開場印一行用；不打網路）；有伺服器可問回空字串。"""
        raise NotImplementedError


def _excluded_session(data_root: Path, org_root: Optional[Path], cwd: Optional[str]) -> str:
    """這場不照常連伺服器的原因（空字串＝照常連）：私人或沒宣告回 PLACE_PRIVATE；宣告 personal 回 PLACE_PERSONAL
    （只送健檢那批 hello）；已宣告專案或 personal 工作區在本機排除名單裡回它的名字（完全不連）。
    算不出這場在哪（讀宣告或版控設定出錯）→ stderr 一行、當排除（判不出就往不送那邊退）。"""
    try:
        who = Identity(data_root, org_root)
        place, root = who._place(cwd)
        if place == PLACE_PRIVATE:
            return PLACE_PRIVATE
        names = exclude_projects(data_root)
        if place == PLACE_PERSONAL:
            personal = who.personal_workspace(cwd)
            name = personal[1] if personal is not None and names else ""
            return name if project_excluded(name, names) else PLACE_PERSONAL
        name = who._project(root)[0] if root is not None and names else ""
    except Exception as e:
        _warn(f"project of this session unknown ({type(e).__name__}: {e}); not reporting to the memory server")
        return "?"
    return name if project_excluded(name, names) else ""


def _access_wilson(access: Optional[Dict[str, Any]], z: float) -> Optional[Tuple[float, float]]:
    """今天的算法：access.json 的 (useful_hits, used_fail) 經 lib/atom_access.usefulness_stats → (下界, n)。"""
    if access is None:
        return None
    try:
        from .atom_access import usefulness_stats
    except ImportError:
        from atom_access import usefulness_stats
    st = usefulness_stats(access, z=z)
    return st["lower_bound"], st["n"]


# ── LocalServer：沒有伺服器＝今天的程式 ─────────────────────────

class LocalServer(ServerProxy):
    """組織層沒設定伺服器。每個方法都是今天的那段程式，結果逐位元相同。"""

    def atom_key(self, atom_path: Path) -> Optional[Dict[str, str]]:
        """不送事件就用不到卡鍵：回 None，排序熱路徑（每張候選卡都問一次 wilson）不多做路徑換算。"""
        return None

    def enqueue(self, envelope: Dict[str, Any], *, atom_path: Optional[Path] = None) -> None:
        """use/* 走今天的 record_usefulness 寫 access.json；其餘（degraded、health）今天就只印本機，不做事。"""
        if envelope.get("type") != "use" or atom_path is None:
            return
        try:
            from .atom_access import record_usefulness
        except ImportError:
            from atom_access import record_usefulness
        record_usefulness(Path(atom_path), used=True, success=envelope.get("kind") == "success", source=USE_SOURCE,
                          weight=use_weight(envelope.get("msg")))

    def submit(self, *, session_id: str = "", started_at: str = "", ended: bool = False, name: str = "") -> bool:
        return True

    def submit_later(self, session_id: str, *, phase: str = PHASE_END, started_at: str = "") -> int:
        return 0

    def submit_if_due(self, session_id: str, *, started_at: str = "", every_s: float = FLUSH_EVERY_S_DEFAULT,
                      every_events: int = FLUSH_EVERY_EVENTS_DEFAULT) -> int:
        return 0

    def wilson(self, atom_key, *, access=None, z=1.28):
        return _access_wilson(access, z)

    def request_promote(self, atom_key, to: str) -> bool:
        return False   # 今天 atom_promote 自己判、自己改

    def apply(self, digest: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    def alive_at(self) -> Optional[str]:
        return _now_iso()

    def mode(self) -> str:
        return LOCAL_MODE

    def vector_search(self, query, *, layers, top_k, timeout_s=VECTOR_SEARCH_TIMEOUT_S):
        return VectorAnswer([], VECTOR_NO_SERVER)   # 只有 client_vector=false 又沒設伺服器才走到：沒有伺服器可問

    def vector_similar(self, text, *, layers, top_k, timeout_s, exclude_atom="", purpose=""):
        return VectorAnswer([], VECTOR_NO_SERVER)

    def vector_blind_reason(self) -> str:
        return VECTOR_NO_SERVER


# ── RemoteServer：有伺服器 ────────────────────────────────────

def _count_delta(lines: List[str]) -> Dict[str, Dict[str, float]]:
    """佇列裡的 use 事件加總成本機增量 {卡鍵字串: {alpha, beta}}。"""
    delta: Dict[str, Dict[str, float]] = {}
    for line in lines:
        try:
            env = json.loads(line)
        except ValueError:
            continue
        if not isinstance(env, dict) or env.get("type") != "use":
            continue
        _add_use(delta, env)
    return delta


def _add_use(delta: Dict[str, Dict[str, float]], env: Dict[str, Any]) -> None:
    key = atom_key_str((env.get("msg") or {}).get("atom_key") or {})
    row = delta.setdefault(key, {"alpha": 0, "beta": 0})
    d_alpha, d_beta = use_delta(env.get("kind") == "success", use_weight(env.get("msg")))
    for field, d in (("alpha", d_alpha), ("beta", d_beta)):
        total = row[field] + d
        row[field] = int(total) if float(total).is_integer() else total   # 整數照舊存整數（delta.json 同舊格式）


class RemoteServer(ServerProxy):
    """組織層有設定伺服器。事件排本機佇列、開場／Stop 到時間或筆數／壓縮前／結束時派背景送批、回信存快取；連不上就留著下次再送。"""

    agent = ""   # 誰在送：空＝session；常駐代理程式的子類填它登記的代理名（hello 帶上、回信照 who.agent 分）
    local_vector_default = False   # 設了伺服器：auto＝不養本機向量，語意搜尋問伺服器

    def __init__(self, data_root: Path, server_config: Dict[str, Any], cwd: Optional[str] = None,
                 org_root: Optional[Path] = None):
        super().__init__(data_root, cwd=cwd, org_root=org_root)
        self.config = server_config
        d = self.data_root / STATE_DIR_REL
        self.dir = d
        self.queue_path = d / "queue.jsonl"
        self.delta_path = d / "delta.json"
        self.baseline_path = d / "baseline.json"
        self.digest_path = d / "digest.json"
        self.alive_path = d / "alive.json"
        self.applied_path = d / "applied.json"
        self.failed_path = d / "failed.json"
        self.rebuild_flag = d / "rebuild-vector.flag"
        self.degraded_path = d / "degraded.json"
        self.survey_path = d / SURVEY_PENDING_NAME
        self.survey_lock = d / SURVEY_LOCK_NAME
        self.queue_lock = d / "queue.lock"
        self._mid = ""
        self._who: Optional[Dict[str, str]] = None
        self._vector_keys_cache: Optional[Tuple[str, str]] = None   # (這場的專案代碼, 組織層根的路徑代號)

    # 身分
    def machine_id(self) -> str:
        if not self._mid:
            self._mid = machine_id(self.data_root, self.identity.user)
        return self._mid

    def who(self) -> Dict[str, str]:
        if self._who is None:
            self._who = self.identity.who(self.cwd, self.machine_id())
        return self._who

    def url(self) -> str:
        return f"http://{self.config.get('host')}:{self.config.get('port')}/events"

    # 向量查詢：線上只走伺服器層名（專案段是專案代碼、組織層叫 org），客端自己換回本機層名
    def _vector_keys(self) -> Tuple[str, str]:
        """(這場的專案代碼, 組織層根的路徑代號)：本機層名換伺服器層名用。不在宣告的專案裡、沒接組織層的那一格是空字串。
        專案代碼照「卡所在的專案根」自己那份宣告算（＝候選池 atom_index["project_root"]：宣告檔所在那層，卡來自它的
        .claude/memory；伺服器也用 repo 根的宣告算），不套 cwd 落在子工作區時 subs 覆寫的名字——那是這場回報事件用的專案。
        不走 who()（它會產機器代號、可能寫 config.local.json）。"""
        if self._vector_keys_cache is None:
            place, root = self.identity._place(self.cwd)
            project_hash = self._repo_project_hash(root) if place == "project" and root is not None else ""
            org = self.identity.org_root
            self._vector_keys_cache = (project_hash, path_slug(org) if org else "")
        return self._vector_keys_cache

    def _repo_project_hash(self, root: Path) -> str:
        """專案根那份宣告檔頂層的專案代碼（project_hash(org, name)）；頂層不是 project 或讀不到 → 空字串（不送專案層），stderr 一行。"""
        try:
            decl = memory_scope.load_decl(root)
        except (OSError, memory_scope.ScopeError) as e:
            _warn(f"scope declaration of {root} unreadable ({type(e).__name__}); project layers not sent to the memory server")
            return ""
        if decl is None or decl.scope != "project":
            return ""
        return memory_scope.project_hash(decl.org, decl.name)

    def _vector_base_url(self) -> str:
        host = str(self.config.get("host") or "")
        netloc = f"[{host}]" if ":" in host else host   # IPv6 位址要加方括號
        return f"http://{netloc}:{self.config.get('port')}"

    def _vector_post(self, path: str, body: Dict[str, Any], timeout_s: float) -> Tuple[Optional[Dict[str, Any]], str]:
        """POST JSON 到伺服器的向量口（驗現有組織層 token）：成功回 (回應, "")；HTTP 錯、連不上、逾時、回一半就斷、回的不是 ok、
        其餘沒料到的例外都回 (None, 原因一句)，不往外丟（每句搜尋的熔斷照算一次失敗）。原因只放代碼與例外型別，不放查詢句與卡片內文。"""
        import http.client
        import socket
        import urllib.error
        import urllib.request
        timeout_text = f"memory server timed out after {timeout_s:g}s"
        try:
            req = urllib.request.Request(self._vector_base_url() + path, method="POST",
                                         data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers={
                                             "Content-Type": "application/json",
                                             "X-Memory-Server-Token": str(self.config.get("token") or ""),
                                         })
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return None, f"memory server answered HTTP {e.code} {_error_code(e)}".rstrip()
        except (socket.timeout, TimeoutError):
            return None, timeout_text
        except (OSError, ValueError) as e:   # URLError（連不上、連線逾時）、壞網址、回的不是 UTF-8
            reason = getattr(e, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return None, timeout_text
            return None, f"memory server unreachable ({type(reason or e).__name__})"
        except http.client.HTTPException as e:   # 回一半就斷（IncompleteRead）、狀態列壞（BadStatusLine）：不是 OSError
            return None, f"memory server reply broken ({type(e).__name__})"
        except Exception as e:   # 沒料到的：當一次失敗、說例外型別，不讓呼叫端（每句搜尋、寫卡查重）斷掉
            return None, f"memory server call failed ({type(e).__name__})"
        try:
            reply = json.loads(text)
        except ValueError:
            return None, "memory server reply is not JSON"
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            code = reply.get("error") if isinstance(reply, dict) else None
            return None, f"memory server error: {str(code or '?')[:60]}"
        return reply, ""

    def _vector_ask(self, path: str, payload: Dict[str, Any], layers: List[str], timeout_s: float) -> VectorAnswer:
        """本機層名換成伺服器層名送出（換不成的層不送），回應的層名照同一張表換回本機層名；沒送的層、缺卡名、分數不是數字的命中丟掉。
        回應的 unindexed_layers（伺服器沒收的層）也換回本機層名，只留送出去的。"""
        project_hash, org_slug = self._vector_keys()
        wire: Dict[str, str] = {}   # 伺服器層名 → 本機層名
        for label in layers:
            server = server_layer(label, project_hash, org_slug)
            if server and server not in wire:
                wire[server] = label
        if not wire:
            return VectorAnswer([], VECTOR_NO_LAYER)
        body = {**payload, "query": clip_query(str(payload.get("query") or "")), "layers": list(wire)}   # 超 8 KB 截在字元邊界
        reply, why = self._vector_post(path, body, timeout_s)
        if reply is None:
            return VectorAnswer([], why)
        hits: List[Dict[str, Any]] = []
        for hit in reply.get("hits") or []:
            if not isinstance(hit, dict):
                continue
            server = str(hit.get("layer") or "")
            name = str(hit.get("atom_name") or "")
            if server not in wire or not name:
                continue
            try:
                score = float(hit.get("score"))
            except (TypeError, ValueError):
                continue
            hits.append({"atom_name": name, "layer": wire[server], "server_layer": server, "score": score})
        hits.sort(key=lambda h: h["score"], reverse=True)
        raw = reply.get("unindexed_layers")   # null＝伺服器剛開機、層名表還沒讀到：當空清單、也不改開場那份紀錄
        unindexed = [s for s in raw or [] if isinstance(s, str) and s in wire]
        if isinstance(raw, list) and f"shared:{project_hash}" in wire:
            self._note_unindexed(project_hash, set(unindexed))
        return VectorAnswer(hits, "", [wire[s] for s in unindexed])

    def _note_unindexed(self, project_hash: str, unindexed_server: set) -> None:
        """這次有送這場專案的層、伺服器也回了層名表：說沒收（shared:<專案代碼>）→ 記進 vector-unindexed.json（開場那行用）；
        有收了就拿掉。寫不進去只 stderr。"""
        path = self.dir / VECTOR_UNINDEXED_NAME
        seen = _read_json(path)
        seen = seen if isinstance(seen, dict) else {}
        missing = f"shared:{project_hash}" in unindexed_server
        if missing == (project_hash in seen):
            return
        if missing:
            seen[project_hash] = _now_iso()
        else:
            seen.pop(project_hash, None)
        try:
            _write_json(path, seen)
        except OSError as e:
            _warn(f"{VECTOR_UNINDEXED_NAME} not saved: {e}")

    def _breaker(self) -> Dict[str, float]:
        state = _read_json(self.dir / VECTOR_BREAKER_NAME)
        state = state if isinstance(state, dict) else {}
        return {"fails": float(state.get("fails") or 0), "until": float(state.get("until") or 0)}

    def _breaker_save(self, fails: float, until: float) -> None:
        try:
            _write_json(self.dir / VECTOR_BREAKER_NAME, {"fails": int(fails), "until": until})
        except OSError as e:
            _warn(f"{VECTOR_BREAKER_NAME} not saved: {e}")

    def vector_search(self, query, *, layers, top_k, timeout_s=VECTOR_SEARCH_TIMEOUT_S):
        """短熔斷（VECTOR_BREAKER_*，狀態存 vector-breaker.json、各 hook 行程共用）：熔斷中不打網路，直接回 VECTOR_BREAKER_OPEN；
        打了失敗連 VECTOR_BREAKER_FAILS 次就停 VECTOR_BREAKER_COOLDOWN_S 秒（冷卻後再失敗一次又停），成功一次就重算。"""
        state = self._breaker()
        now = time.time()
        if state["until"] > now:
            return VectorAnswer([], VECTOR_BREAKER_OPEN)
        answer = self._vector_ask(VECTOR_SEARCH_PATH, {"query": query, "top_k": int(top_k)}, layers, timeout_s)
        if answer.reason in VECTOR_NOT_ASKED:
            return answer
        if answer.reason:
            fails = state["fails"] + 1
            until = now + VECTOR_BREAKER_COOLDOWN_S if fails >= VECTOR_BREAKER_FAILS else 0.0
            if until:
                _warn(f"vector search: {answer.reason}; pausing the memory server search for {VECTOR_BREAKER_COOLDOWN_S:g}s")
            self._breaker_save(fails, until)
        elif state["fails"] or state["until"]:
            self._breaker_save(0, 0.0)
        return answer

    def vector_similar(self, text, *, layers, top_k, timeout_s, exclude_atom="", purpose=""):
        payload: Dict[str, Any] = {"query": text, "top_k": int(top_k)}
        if exclude_atom:
            payload["exclude_atom"] = exclude_atom
        if purpose:
            payload["purpose"] = purpose
        answer = self._vector_ask(VECTOR_SIMILAR_PATH, payload, layers, timeout_s)
        if answer.reason:
            return answer
        try:
            return VectorAnswer(local_card_files(answer.hits), "", answer.unindexed)
        except Exception as e:   # 找本機檔（載 indexer、掃層）出錯：當沒查到、說原因，不讓寫卡流程斷掉
            return VectorAnswer([], f"local card lookup failed ({type(e).__name__}: {e})")

    def vector_blind_reason(self) -> str:
        """上次問伺服器時它說沒收這場的專案（vector-unindexed.json）→ VECTOR_UNINDEXED；其餘有伺服器可問，回空字串。"""
        project_hash, _org = self._vector_keys()
        seen = _read_json(self.dir / VECTOR_UNINDEXED_NAME) if project_hash else None
        return VECTOR_UNINDEXED if isinstance(seen, dict) and project_hash in seen else ""

    # 佇列
    def _read_lines(self) -> List[str]:
        try:
            text = self.queue_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        return [ln for ln in text.splitlines() if ln.strip()]

    def _write_lines(self, lines: List[str]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.queue_path.with_name(f"{self.queue_path.name}.{os.getpid()}.tmp")
        tmp.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8", newline="\n")
        os.replace(tmp, self.queue_path)

    def _degraded_line(self) -> str:
        env = self.event("control", "degraded", {
            "feature": "event_queue", "reason": f"queue over {QUEUE_MAX}, oldest dropped", "state": "on"})
        env["who"] = self.who()
        return json.dumps(env, ensure_ascii=False)

    def _push(self, line: str) -> bool:
        """持鎖時呼叫：加一行；超過上限就丟最舊、補一筆 control/degraded（佇列裡已有就不重複補）。回有沒有丟。"""
        lines = self._read_lines()
        if len(lines) + 1 <= QUEUE_MAX:
            self.dir.mkdir(parents=True, exist_ok=True)
            with open(self.queue_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
            return False
        keep = lines[-(QUEUE_MAX - 2):]
        if any('"event_queue"' in ln and '"degraded"' in ln for ln in keep):
            self._write_lines(lines[-(QUEUE_MAX - 1):] + [line])
        else:
            self._write_lines(keep + [line, self._degraded_line()])
        _warn(f"event queue over {QUEUE_MAX}; oldest events dropped")
        return True

    def _degraded_already_sent(self, env: Dict[str, Any]) -> bool:
        """持鎖時呼叫。control/degraded 只送狀態改變：每個 hook 行程都會各自發現同一個缺口，同一功能同一狀態
        在一批裡只排一次（degraded.json 記已排的；送批成功清掉，下一批再報一次＝伺服器知道它還在）。"""
        if (env.get("type"), env.get("kind")) != protocol.CONTROL_DEGRADED:
            return False
        sent = _read_json(self.degraded_path)
        sent = sent if isinstance(sent, dict) else {}
        feature, state = env["msg"]["feature"], env["msg"]["state"]
        if sent.get(feature) == state:
            return True
        sent[feature] = state
        _write_json(self.degraded_path, sent)
        return False

    def enqueue(self, envelope: Dict[str, Any], *, atom_path: Optional[Path] = None) -> None:
        """寫進佇列；use/success、use/fail 同時加進本機增量。格式不對的一筆不排、stderr 一行。"""
        if self._drop_secret(envelope, atom_path):
            return
        env = dict(envelope)
        env.setdefault("who", self.who())
        errors = protocol.validate(env)
        if errors:
            _warn(f"event not queued ({env.get('type')}/{env.get('kind')}): {errors[0]}")
            return
        line = json.dumps(env, ensure_ascii=False)
        try:
            with _locked(self.queue_lock):
                if self._degraded_already_sent(env):
                    return
                dropped = self._push(line)
                if dropped:
                    _write_json(self.delta_path, _count_delta(self._read_lines()))
                elif env["type"] == "use":
                    delta = _read_json(self.delta_path)
                    delta = delta if isinstance(delta, dict) else {}
                    _add_use(delta, env)
                    _write_json(self.delta_path, delta)
        except (OSError, TimeoutError) as e:
            _warn(f"event not queued ({env['type']}/{env['kind']}): {e}")

    # 送批
    def _hello(self, session_id: str = "", started_at: str = "", ended: bool = False, name: str = "") -> Dict[str, Any]:
        app_commit, app_branch = app_git()
        msg: Dict[str, Any] = {
            "version": _guardian_version(self.data_root),
            "edition": edition_name(self.data_root),
            "app_commit": app_commit,                        # 選填：程式樹 HEAD 短雜湊（取不到 null）；version 分不出分支上哪個提交
            "app_branch": app_branch,                        # 選填：程式樹分支名（取不到 null）
            "vector_model_fingerprint": self._vector_fingerprint(),
            "applied_job_ids": _read_ids(self.applied_path),
            "has_org": self.identity.org_root is not None,   # 選填：回信判組織層卡該不該給這台
            "failed_job_ids": _read_ids(self.failed_path),   # 選填：伺服器把這些退回 ready、下一輪回信再送
            "ended": bool(ended),                            # 選填：這批是那場結束時送的
        }
        if session_id:
            msg["session_id"] = session_id                   # 選填：伺服器的連線清單照它認場次
        if _parse_ts(started_at) is not None:
            msg["started_at"] = started_at                   # 選填：那場開場時間（客端時鐘，只供顯示）
        if session_id and name:
            msg["name"] = name[:protocol.LABEL_MAX]          # 選填：那場在本機 Claude Code 的名字（只供顯示）
        if self.agent:
            msg["agent"] = self.agent                        # 選填：常駐代理程式帶代理名；session 不帶
        roles = self._roles(session_id)
        if roles:
            msg["roles"] = roles                             # 選填：這個人的職能；伺服器產候選卡時照萃取策略收窄落層
        msg.update(self._hello_extra())
        env = self.event("control", "hello", msg)
        env["who"] = self.who()
        return env

    def _roles(self, session_id: str) -> List[str]:
        """hello 的 roles：這個人的職能（排序去重）。只取那場 state 的 user_identity.roles（開場 hook 寫的，候選池同一份）；
        沒 session_id、state 不在或沒這段 → []（不帶 roles）。不另外解析職能：解析鏈會讀設定、可能排降級事件。代理不帶（職能是人的）。"""
        if self.agent or not session_id:
            return []
        state = _read_json(self.data_root / "workflow" / f"state-{session_id}.json")
        ident = state.get("user_identity") if isinstance(state, dict) else None
        raw = ident.get("roles") if isinstance(ident, dict) else None
        if not isinstance(raw, list):
            return []
        return sorted({r.strip() for r in raw if isinstance(r, str) and r.strip()})

    def _hello_extra(self) -> Dict[str, Any]:
        """hello 依宿主多帶（或改寫）的欄位：一般 session 不多帶；PersonalServer 帶 health_numbers、常駐代理程式的子類補它登記的 hello 欄。"""
        return {}

    def _vector_fingerprint(self) -> str:
        """嵌入模型名＋伺服器 Ollama 回的 digest 前 12 碼；拿不到 digest 就只有模型名。"""
        model = str((_vector_config().get("embedding_model") or "")).strip() or "unknown"
        try:
            base = server_ollama_url(str(self.config.get("host")), self.config.get("port"), self.config.get("embed_port"))
        except (TypeError, ValueError):
            return model   # 設定缺埠：送批那一行會報，這裡只少 digest
        import urllib.request
        try:
            with urllib.request.urlopen(f"{base}/api/tags", timeout=STATUS_TIMEOUT_S) as resp:
                tags = json.loads(resp.read().decode("utf-8"))
        except (OSError, ValueError):
            return model   # 定義上就允許只有模型名；伺服器連不上由送批那一行報，不重複報
        for m in tags.get("models") or []:
            name = str(m.get("name") or "")
            if name in (model, f"{model}:latest") and m.get("digest"):
                return protocol.fingerprint(model, str(m["digest"]))
        return model

    def _health(self, session_id: str) -> Dict[str, Any]:
        self._embed_at_send = _embed_counters(self.data_root)   # 送成功才記成「上次送出」
        env = self.event("health", "report", health_numbers(self.data_root, session_id))
        env["who"] = self.who()
        return env

    def submit(self, *, session_id: str = "", started_at: str = "", ended: bool = False, name: str = "") -> bool:
        """批首 hello、health/report，接著佇列全部，POST。成功：清掉送出的、存回信、套用；失敗：全留著、stderr 一行。
        佇列空時這批只有 hello＋health（心跳）。"""
        try:
            with _locked(self.queue_lock):
                sent = self._read_lines()
        except (OSError, TimeoutError) as e:
            _warn(f"submit skipped: {e}")
            return False
        names = exclude_projects(self.data_root)
        outgoing = [ln for ln in sent if not _excluded_line(ln, names)] if names else sent   # 排除的專案：送成功時一起清掉
        head = [self._hello(session_id, started_at, ended, name), self._health(session_id)]
        body = "".join(json.dumps(h, ensure_ascii=False) + "\n" for h in head) + "".join(ln + "\n" for ln in outgoing)
        items, why = self._post_batch(body)
        if items is None:
            _warn(f"{why}; {len(sent)} events stay queued and go with the next batch")
            return False
        sent_ids = {_line_id(ln) for ln in sent}
        try:
            with _locked(self.queue_lock):
                self._write_lines([ln for ln in self._read_lines() if _line_id(ln) not in sent_ids])
        except (OSError, TimeoutError) as e:
            _warn(f"sent events not cleared (server dedups by id, resend is harmless): {e}")
        _write_json(self.applied_path, [])   # hello 已把它帶給伺服器
        _write_json(self.failed_path, [])
        _write_json(self.degraded_path, {})  # 這批已帶走的缺口，下一批再出現就再報
        _write_json(self.dir / EMBED_SENT_NAME, self._embed_at_send)   # 下一批的嵌入次數從這裡起算
        reds = [{"id": it.get("id"), **(it.get("msg") or {}), "who": it.get("who") or {}} for it in items
                if (it.get("type"), it.get("kind")) == protocol.CONTROL_RED and self._red_for_me(it)]
        reds += self._unseen_reds(reds)
        _write_json(self.digest_path, {"received_at": _now_iso(), "items": items, "reds": reds})
        self.apply({"items": items})
        return True

    def _post_batch(self, body: str) -> Tuple[Optional[List[Dict[str, Any]]], str]:
        """一批（一行一筆 JSON）POST 到 /events：成功回 (回信各行, "")；HTTP 錯、連不上、逾時、回信第一行不是 ack
        回 (None, 原因一句)，呼叫端自己決定佇列怎麼辦、印哪一行。"""
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.url(), data=body.encode("utf-8"), method="POST", headers={
            "Content-Type": "application/x-ndjson",
            "X-Memory-Server-Token": str(self.config.get("token") or ""),
        })
        try:
            with urllib.request.urlopen(req, timeout=POST_TIMEOUT_S) as resp:
                reply_text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return None, f"server refused batch (HTTP {e.code})"
        except (OSError, ValueError) as e:   # URLError、逾時、連線被拒都是 OSError
            return None, f"server unreachable ({type(e).__name__}: {e})"
        items = _parse_reply(reply_text)
        if not items or (items[0].get("type"), items[0].get("kind")) != protocol.CONTROL_ACK:
            return None, "server reply has no ack first"
        return items, ""

    def _unseen_reds(self, fresh: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """上一份 digest.json 裡開場還沒印過的紅字（reds-shown.json 沒有它的 red_shown_key），跟這批的 fresh 去重
        （同 id 或同 level＋文字）。digest.json 每批整份覆蓋：不併的話，被專案 session 略過的 system 級、
        開場前又送了一批的，都會被蓋掉沒人看到。"""
        old = _read_json(self.digest_path)
        if not isinstance(old, dict):
            return []
        shown = _read_json(self.dir / REDS_SHOWN_NAME)
        keys = shown.get("keys") if isinstance(shown, dict) and isinstance(shown.get("keys"), list) else []
        seen = {tuple(k) for k in keys if isinstance(k, list)}
        ids = {r["id"] for r in fresh if r.get("id")}
        texts = {(r.get("level"), r.get("text")) for r in fresh}
        carried: List[Dict[str, Any]] = []
        for red in old.get("reds") or []:
            if not isinstance(red, dict) or not red.get("text"):
                continue
            if red_shown_key(red) in seen:
                continue
            if (red.get("id") and red["id"] in ids) or (red.get("level"), red.get("text")) in texts:
                continue
            if red.get("id"):
                ids.add(red["id"])
            texts.add((red.get("level"), red.get("text")))
            carried.append(red)
        return carried

    def _queue_count(self) -> int:
        """佇列幾筆（數換行，不解析）；檔不在＝0。"""
        try:
            with open(self.queue_path, "rb") as fh:
                return sum(chunk.count(b"\n") for chunk in iter(lambda: fh.read(1 << 16), b""))
        except FileNotFoundError:
            return 0

    def _flush_records(self, now_s: float) -> Dict[str, str]:
        """flush-at.json，丟掉超過 FLUSH_RECORD_KEEP_S 沒更新的場次。"""
        raw = _read_json(self.dir / FLUSH_AT_NAME)
        raw = raw if isinstance(raw, dict) else {}
        return {k: v for k, v in raw.items()
                if isinstance(v, str) and now_s - (_parse_ts(v) or 0) < FLUSH_RECORD_KEEP_S}

    def _note_flush(self, session_id: str, phase: str) -> None:
        """派出送批後記這場的時間；SessionEnd 那場結束了就拿掉。寫不了 stderr 一行（下次 Stop 多派一支，無害）。"""
        if not session_id:
            return
        try:
            records = self._flush_records(time.time())
            if phase == PHASE_END:
                records.pop(session_id, None)
            else:
                records[session_id] = _now_iso()
            _write_json(self.dir / FLUSH_AT_NAME, records)
        except OSError as e:
            _warn(f"{FLUSH_AT_NAME} not written: {e}")

    def submit_if_due(self, session_id: str, *, started_at: str = "", every_s: float = FLUSH_EVERY_S_DEFAULT,
                      every_events: int = FLUSH_EVERY_EVENTS_DEFAULT) -> int:
        now_s = time.time()
        last = _parse_ts(self._flush_records(now_s).get(session_id))
        alive = _read_json(self.alive_path)
        answered = _parse_ts(alive.get("received_at") if isinstance(alive, dict) else None)
        answered_since = answered is not None and last is not None and answered >= last
        if not flush_due(now_s, last, self._queue_count(), answered_since, every_s, every_events):
            return 0
        return self.submit_later(session_id, phase=PHASE_STOP, started_at=started_at)

    def submit_later(self, session_id: str, *, phase: str = PHASE_END, started_at: str = "") -> int:
        """派 hooks/memory-server-worker.py 脫離背景送批（同 vcs-sync worker 的派法）；stderr → Logs/memory-server.log。
        派成功就記這場的派送時間（flush-at.json，Stop 去抖動看它）。"""
        try:
            from .wg_platform import background_spawn_kwargs, gui_python
        except ImportError:
            from wg_platform import background_spawn_kwargs, gui_python
        import subprocess
        worker = CODE_ROOT / "hooks" / "memory-server-worker.py"
        log_path = self.data_root / "Logs" / "memory-server.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            with open(log_path, "a", encoding="utf-8", newline="\n") as log_fh:
                proc = subprocess.Popen([gui_python(), str(worker)], stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=log_fh, env=env,
                                        cwd=str(CODE_ROOT), **background_spawn_kwargs(detached=True))
            proc.stdin.write(json.dumps({"session_id": session_id, "cwd": self.cwd, "data_root": str(self.data_root),
                                         "phase": phase, "started_at": started_at}).encode("utf-8"))
            proc.stdin.close()
        except (OSError, ValueError) as e:
            _warn(f"submit worker not started ({type(e).__name__}: {e}); events stay queued")
            return 0
        self._note_flush(session_id, phase)
        return proc.pid

    # 排序
    def wilson(self, atom_key, *, access=None, z=1.28):
        """上次回信的全組織次數＋本機之後的增量；兩邊都沒有這張卡 → 退回今天 access.json 的算法（等待契約的退路）。"""
        key = atom_key_str(atom_key) if atom_key else ""
        base = self._baseline_rows().get(key) if key else None
        delta = self._delta().get(key) if key else None
        if base is None and delta is None:
            return _access_wilson(access, z)
        alpha = float((base or {}).get("alpha", 0)) + float((delta or {}).get("alpha", 0))
        beta = float((base or {}).get("beta", 0)) + float((delta or {}).get("beta", 0))
        return wilson_lb(alpha, beta, z)

    def _baseline_rows(self) -> Dict[str, Dict[str, float]]:
        if not hasattr(self, "_baseline_cache"):
            data = _read_json(self.baseline_path)
            rows = data.get("rows") if isinstance(data, dict) else None
            self._baseline_cache = rows if isinstance(rows, dict) else {}
        return self._baseline_cache

    def _delta(self) -> Dict[str, Dict[str, float]]:
        if not hasattr(self, "_delta_cache"):
            data = _read_json(self.delta_path)
            self._delta_cache = data if isinstance(data, dict) else {}
        return self._delta_cache

    def request_promote(self, atom_key, to: str) -> bool:
        """排一筆 control/promote_request，回 True（本機不改卡；結果下一場從回信拿到）。
        [臨]→[觀] 由伺服器自動判，不收手動請求：不排、stderr 一行，仍回 True（本機一樣不改）。"""
        if to != MANUAL_PROMOTE_TO:
            _warn(f"manual promote to {to} not sent: the server promotes [臨]→[觀] by usefulness on its own")
            return True
        self.enqueue(self.event("control", "promote_request", {"atom_key": atom_key, "to": to}))
        return True

    # 照回信做
    def _for_me(self, item: Dict[str, Any]) -> bool:
        """回信項目的 who 是收件條件：有寫的欄位都要跟這台這場相符。"""
        mine = self.who()
        want = item.get("who") or {}
        return all(want[k] == mine.get(k) for k in ("user", "machine_id", "scope", "project") if k in want)

    def _red_for_me(self, item: Dict[str, Any]) -> bool:
        """存進 digest 的紅字只比人與機器（跟伺服器組回信同一支 protocol.red_matches）：送批的是 SessionEnd 那場，
        該不該給哪一場看留給開場那場判。"""
        return protocol.red_matches(item.get("who") or {}, self.who())

    def _job_for_me(self, item: Dict[str, Any]) -> bool:
        """job 項的收件條件：跟伺服器組回信同一支 protocol.reply_matches；這場的 who 加 has_org（這台接沒接組織層）
        與 agent（常駐代理程式才有，同 hello 帶的那個；session 不帶）。"""
        client = {**self.who(), "has_org": self.identity.org_root is not None, **({"agent": self.agent} if self.agent else {})}
        return protocol.reply_matches(item.get("who") or {}, client)

    def _other_agents(self, item: Any) -> bool:
        """回信項的收件條件帶了 agent、且不是這一方的 agent（session 的 agent 是空字串＝任何帶了 agent 的都不是給它的）。
        沒帶 agent 的照舊往下判（不認得的小類照舊算 invalid）。"""
        who = item.get("who") if isinstance(item, dict) else None
        want = who.get("agent") if isinstance(who, dict) else None
        return bool(want) and want != self.agent

    def apply(self, digest: Dict[str, Any]) -> Dict[str, Any]:
        """逐項查共用派送表派到本類的方法。job/* 依 mode 決定套不套；observe 只收 ack、baseline、red、rebuild_vector。
        回 {"handled": [(type, kind)...], "skipped_mode": 數, "not_for_me": 數, "invalid": 數, "applied_job_ids": [...],
        "failed_job_ids": [...]}；兩份 job id 各加進 applied.json／failed.json，隨下一批 hello 帶給伺服器。"""
        allowed = JOBS_BY_MODE[self.mode()] | protocol.ADMIN_JOBS   # 照現值讀：register_agent 會把代理的工作併進 ADMIN_JOBS
        out: Dict[str, Any] = {"handled": [], "skipped_mode": 0, "not_for_me": 0, "invalid": 0, "applied_job_ids": [],
                               "failed_job_ids": []}
        for item in digest.get("items") or []:
            if self._other_agents(item):   # 收件條件指名別的代理：不是給我的（本機沒登記那個代理也一樣），不驗、不告警
                out["not_for_me"] += 1
                continue
            name = protocol.dispatch(protocol.DISPATCH, item)
            if name is None or protocol.validate(item):
                out["invalid"] += 1
                continue
            if not (self._job_for_me(item) if item["type"] == "job" else self._for_me(item)):
                out["not_for_me"] += 1
                continue
            key = (item["type"], item["kind"])
            if item["type"] == "job" and key not in allowed:   # 伺服器已切高一階、這台還沒 pull 到：退回伺服器下批再送
                out["skipped_mode"] += 1
                out["failed_job_ids"].append(item["id"])
                continue
            handler = getattr(self, _method_name(name), None)
            if handler is None:
                out["invalid"] += 1
                continue
            ok = handler(item)
            out["handled"].append(key)
            if item["type"] == "job":
                out["applied_job_ids" if ok else "failed_job_ids"].append(item["id"])
        if out["invalid"]:   # 不認得或格式壞的項目：只報筆數（不印內容）；指名別的代理的略過不算
            _warn(f"{out['invalid']} reply item(s) skipped: unrecognized or malformed")
        for path, ids in ((self.applied_path, out["applied_job_ids"]), (self.failed_path, out["failed_job_ids"])):
            if ids:
                prev = _read_ids(path)
                _write_json(path, prev + [i for i in ids if i not in prev])
        return out

    def handle_control_ack(self, item: Dict[str, Any]) -> bool:
        msg = item.get("msg") or {}
        _write_json(self.alive_path, {"server_time": msg.get("server_time"), "received_at": _now_iso()})
        for row in msg.get("rejected") or []:
            _warn(f"server rejected event {row.get('id')}: {row.get('reason')}")
        return True

    def handle_control_baseline(self, item: Dict[str, Any]) -> bool:
        """新基準落檔，本機增量歸零＝重算成佇列裡還沒送的 use 事件（送出的已在基準裡）。"""
        rows = {atom_key_str(r["atom_key"]): {"alpha": r["alpha"], "beta": r["beta"]}
                for r in (item.get("msg") or {}).get("rows") or []}
        _write_json(self.baseline_path, {"received_at": _now_iso(), "rows": rows})
        try:
            with _locked(self.queue_lock):
                _write_json(self.delta_path, _count_delta(self._read_lines()))
        except (OSError, TimeoutError) as e:
            _warn(f"delta not reset: {e}")
        for cache in ("_baseline_cache", "_delta_cache"):
            self.__dict__.pop(cache, None)
        return True

    def handle_control_red(self, item: Dict[str, Any]) -> bool:
        msg = item.get("msg") or {}
        _warn(f"[{msg.get('level')}] {msg.get('text')}")
        return True

    def handle_control_rebuild_vector(self, item: Dict[str, Any]) -> bool:
        _write_json(self.rebuild_flag, {"at": _now_iso(), "id": item.get("id")})
        return True

    # 照做項：卡在這台哪裡
    def _project_root(self, project: Optional[str]) -> Optional[Path]:
        """這場工作目錄所在的專案根，且專案名要是 project；不是就回 None（stderr 一行：工作留給在那個專案的 session）。"""
        try:
            from .project_root import resolve_project_root
        except ImportError:
            from project_root import resolve_project_root
        found = resolve_project_root(str(self.cwd)).path
        root = Path(found) if found else None
        if root is None or self.identity._project(root)[0] != project:
            _warn(f"this session is not in project {project!r}; job not applied here")
            return None
        return root

    def _layer_dir(self, place: Dict[str, Any]) -> Optional[Path]:
        """卡鍵或收件條件的那一層 → 這台那一層的記憶目錄（根層 memory/、組織層與專案 .claude/memory/）；沒有那一層回 None。"""
        scope = place.get("scope")
        if scope in ("global", "local") or (scope == "personal" and "project" not in place):
            return self.data_root / "memory"
        if scope == "org":
            if self.identity.org_root is None:
                _warn("no org repo joined on this machine; org job not applied")
                return None
            return self.identity.org_root / ".claude" / "memory"
        if scope in ("project", "personal"):
            root = self._project_root(place.get("project"))
            return root / ".claude" / "memory" if root else None
        _warn(f"job without a layer (scope={scope!r}); not applied")
        return None

    def _card_path(self, atom_key: Dict[str, Any]) -> Optional[Path]:
        """卡鍵 → 這台的卡檔。卡要在、而且從檔案換算回來的卡鍵跟原卡鍵有寫的欄位都相同（層對、同一個 repo）；否則 None。"""
        mem = self._layer_dir(atom_key)
        if mem is None:
            return None
        under = {"local": ("_local",), "personal": ("personal", str(atom_key.get("user") or ""))}
        path = mem.joinpath(*under.get(atom_key["scope"], ()), atom_key["path"])
        if not path.is_file():
            _warn(f"card not on this machine: {atom_key_str(atom_key)}")
            return None
        here = self.atom_key(path) or {}
        if any(here.get(k) != v for k, v in atom_key.items()):
            _warn(f"card layer mismatch: job {atom_key_str(atom_key)} vs local {atom_key_str(here)}")
            return None
        return path

    def _run_tool(self, script: str, args: List[str], ok_returncodes: tuple = (0,)) -> bool:
        """跑 tools/<script>.py（子行程、資料根同這台）；exit 在 ok_returncodes 內回 True（非 0 的仍 stderr 一行），其餘回 False。
        非 0 卻帶 Python traceback 的一律算失敗：舊版工具丟例外時結束碼也是 1，不能當成 ok_returncodes 裡的「仍有漂移」。"""
        try:
            from .wg_platform import no_window_flags
        except ImportError:
            from wg_platform import no_window_flags
        cmd = [sys.executable, str(CODE_ROOT / "tools" / f"{script}.py"), *args]
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "WG_CLAUDE_DIR": str(self.data_root)}
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                               cwd=str(CODE_ROOT), timeout=TOOL_TIMEOUT_S, creationflags=no_window_flags())
        except (OSError, subprocess.SubprocessError) as e:
            _warn(f"{script} not run: {type(e).__name__}: {e}")
            return False
        crashed = r.returncode != 0 and PY_TRACEBACK_MARK in (r.stderr or "")
        if r.returncode not in ok_returncodes or crashed:
            _warn(f"{script} {' '.join(args)} rc={r.returncode}: {(r.stderr or r.stdout or '').strip()[-300:]}")
            return False
        if r.returncode != 0:
            _warn(f"{script} {' '.join(args)} ran, rc={r.returncode} (drift remains on this layer; server re-checks next pull)")
        return True

    def _sync_index(self, msg: Dict[str, Any], mem: Path) -> bool:
        """index_fix 與 heal_l1(link)：只准 sync-atom-index 的修正旗標；層由這台決定（--memory-dir）。"""
        args = [str(a) for a in msg.get("args") or []]
        if msg.get("tool") != SYNC_INDEX_TOOL or not args or not set(args) <= SYNC_INDEX_FIX_ARGS:
            _warn(f"index job refused: tool={msg.get('tool')!r} args={args}")
            return False
        # sync-atom-index 的 exit 1＝工具跑完但這層仍有漂移（常是伺服器沒要修的別類漂移，或伺服器看的是 remote 複本、
        # 這台沒那筆）；不是套用失敗。當失敗會讓伺服器重試三次後丟掉、記 rejected，每輪 pull 重演。
        # 工具丟例外（寫入失敗、權限錯）回 3、或舊版回 1 帶 traceback，_run_tool 都判失敗。
        return self._run_tool(SYNC_INDEX_TOOL, ["--memory-dir", str(mem), *args], ok_returncodes=(0, 1))

    # 照做項：每種一支，回 True＝套用成功或早已套過（id 進下一批 hello）
    def _apply_job_level_change(self, item: Dict[str, Any]) -> bool:
        """等級變更。讀法與寫回照今天那條路：[觀]＝SessionEnd 本機晉升（Path.read_text 讀、LF 寫回、.tmp 換名，
        稽核 auto_observe）；[固]＝手動晉升（原樣讀、BOM 由 apply_level 去掉、write_raw 落檔＋access.json 記晉升，
        稽核 manual_promote）。要寫的內容跟檔案現況相同就不寫（同值重套檔案不變）。"""
        msg = item["msg"]
        to = msg["to"]
        path = self._card_path(msg["atom_key"])
        if path is None:
            return False
        try:
            old = path.read_text(encoding="utf-8") if to == LEVEL_OBSERVED else path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as e:
            _warn(f"level change {path.name} not applied: {e}")
            return False
        new, items, header = apply_level(old, to)
        if new == old:
            return True
        stamp = {"decided_by": "server", "decided_at": msg.get("decided_at"), "job_id": item.get("id")}
        if to == LEVEL_OBSERVED:
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text(new, encoding="utf-8", newline="\n")
                tmp.replace(path)
            except OSError as e:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                _warn(f"level change {path.name} not written: {e}")
                return False
            _promotion_audit(self.data_root, "auto_observe", path.stem, items=len(items),
                             header_promoted=header, method="usefulness", **stamp)
            return True
        try:
            from .atom_io import write_raw
            from .atom_access import record_promotion
        except ImportError:
            from atom_io import write_raw
            from atom_access import record_promotion
        res = write_raw(path, new, source=PROMOTE_SOURCE, op=PROMOTE_OP)
        if not res.ok:
            _warn(f"level change {path.name} not written: {res.error}")
            return False
        try:
            record_promotion(path, target_confidence=LEVEL_FIXED, source=PROMOTE_SOURCE)
        except (OSError, ValueError) as e:   # 卡已寫好；access.json 只少晉升日期，不算失敗
            _warn(f"{path.name}: promotion date not recorded in access.json: {e}")
        _promotion_audit(self.data_root, "manual_promote", path.stem, to=to, items=len(items),
                         header_promoted=header, method="manual", **stamp)
        return True

    def _apply_job_index_fix(self, item: Dict[str, Any]) -> bool:
        """索引修正：在這台那一層（收件條件的 scope／project）跑 sync-atom-index <args>。"""
        mem = self._layer_dir(item.get("who") or {})
        return mem is not None and self._sync_index(item["msg"], mem)

    def _apply_job_heal_l1(self, item: Dict[str, Any]) -> bool:
        """op=link：卡那一層跑 sync-atom-index --add-from-frontmatter（索引連結欄對齊卡片）；
        op=provenance：edit_metadata 補 Source／Quote（同 atom-provenance-backfill --apply 那一步）。"""
        msg = item["msg"]
        key = msg.get("atom_key")
        path = self._card_path(key) if key else None
        if path is None:
            return False
        if msg.get("op") == HEAL_L1_LINK:
            return self._sync_index(msg, self._layer_dir(key))
        if msg.get("op") != HEAL_L1_PROVENANCE:
            _warn(f"heal_l1 op {msg.get('op')!r} unknown; not applied")
            return False
        try:
            from .atom_io import edit_metadata
        except ImportError:
            from atom_io import edit_metadata
        res = edit_metadata(path, provenance=msg.get("provenance"), quote=msg.get("quote"), source=PROVENANCE_SOURCE)
        if not res.ok:
            _warn(f"provenance for {path.name} not written: {res.error}")
        return bool(res.ok)

    def _apply_job_realm_move(self, item: Dict[str, Any]) -> bool:
        """規則歸類搬移：atom-set-realm 的 set_realm(slug, domain=)，搬了就重產目錄檔。已在目標＝套過。
        搬進本地區（core→local）已退場：set_realm 回 retired → 這筆收掉不重試（stderr 一行），卡留在核心範疇。"""
        msg = item["msg"]
        key = msg.get("atom_key")
        if not key or self._card_path(key) is None:
            return False
        try:
            res = _load_code_module("tools/atom-set-realm.py", "atom_set_realm").set_realm(
                str(msg["slug"]), domain=str(msg["domain"]))
        except Exception as e:   # 工具載不起來或搬檔丟例外：這筆不算套過，下一批回信再來
            _warn(f"realm move {msg.get('slug')} failed: {type(e).__name__}: {e}")
            return False
        if res.get("retired"):
            _warn(f"realm move {msg.get('slug')} dropped: {res.get('error')}")
            return True
        if not res.get("ok"):
            _warn(f"realm move {msg.get('slug')} not applied: {res.get('error')}")
            return False
        if not res.get("noop") and not self._run_tool("sync-memory-index", ["--write"]):
            _warn("catalog not regenerated after realm move; next sync-memory-index run will fix it")
        return True

    def _apply_job_candidate_atom(self, item: Dict[str, Any]) -> bool:
        """候選卡：msg 是 atom_write 參數；補 project_cwd（收件條件那一層在這台的根）、過自動寫卡閘後走 write_atom。
        全域、shared 卡沒帶 domain → 走決策萃取寫卡同一個範疇閘（user-extract-worker.classify_write_target），
        分不出就不寫、回 False。同名卡已在＝套過。"""
        params = dict(item["msg"])
        project_cwd = self._layer_root((item.get("who") or {}))
        if project_cwd is None:
            return False
        params["project_cwd"] = str(project_cwd)
        if params.pop("realm", None) == "local":   # 本地區已退場：舊伺服器送來的本地候選改照核心範疇重判（domain 是本地分類，不沿用）
            params.pop("domain", None)
        # 自動寫卡閘（lib/auto_write_gate，本機萃取寫卡同一道）：那個專案沒有記憶層就不寫、不退回根層；
        # 觸發詞拿掉日常字與別張卡名，全被拿掉就不寫。擋下回 False（stderr 已印一行），專案初始化記憶後伺服器重送就套得上。
        try:
            from .auto_write_gate import BLOCKED_NO_LAYER, check as auto_write_check
        except ImportError:
            from auto_write_gate import BLOCKED_NO_LAYER, check as auto_write_check
        gate = auto_write_check(str(params.get("source") or ""), mode=str(params.get("mode", "create")),
                                title=str(params.get("title") or ""), triggers=params.get("triggers") or [],
                                project_cwd=str(project_cwd))
        if not gate.ok:
            if gate.blocked != BLOCKED_NO_LAYER:   # 沒記憶層那一行 check 已印
                _warn(f"candidate {params.get('title')!r} not written: {gate.error}")
            return False
        params["triggers"] = gate.triggers
        if params.get("mode", "create") == "create" and params.get("scope") in ("global", "shared") \
                and not params.get("domain"):
            target = _classify_candidate(params, self.data_root)
            if target["reject"]:
                _warn(f"candidate {params.get('title')!r} not written: {target['reject']} {target['reason']}".rstrip())
                return False
            params.update(scope=target["scope"], domain=target["domain"])
        try:
            from .atom_io import write_atom
        except ImportError:
            from atom_io import write_atom
        try:
            res = write_atom(**params)
        except TypeError as e:   # 回信帶了 atom_write 不認的參數
            _warn(f"candidate {params.get('title')!r} has bad params: {e}")
            return False
        if res.ok or ALREADY_EXISTS in (res.error or ""):
            return True
        if (res.extra or {}).get("blocked") == "sensitive":   # 隱私字眼擋下：知識落根層待審就算套過，免得伺服器重試記拒收
            try:
                from .atom_io import write_sensitive_pending
            except ImportError:
                from atom_io import write_sensitive_pending
            if write_sensitive_pending(str(params.get("title") or ""), params.get("knowledge") or [],
                                       self.data_root / "memory"):
                return True
        _warn(f"candidate {params.get('title')!r} not written: {res.error}")
        return False

    def _apply_job_candidate_review(self, item: Dict[str, Any]) -> bool:
        """中等把握的候選卡：不寫卡，照本機萃取 worker 同一支寫入函式加一行進同一個人工待審檔
        （<那一層的根>/.claude/memory/personal/auto/<user>/_pending.candidates.md，根層落資料根的 memory/personal/auto）。
        worker 那一欄的 turn 是「<session>-<回合>」，伺服器只知道回合，填 candidate_atom 知識段同款的 turn-<回合>。"""
        msg = item["msg"]
        layer_root = self._layer_root(item.get("who") or {})
        if layer_root is None:
            return False
        knowledge = msg.get("knowledge") or [""]
        src = re.search(r"<!-- src: (\S+) -->", " ".join(str(k) for k in knowledge))
        l2_result = {"statement": _KNOWLEDGE_MARK_RE.sub("", str(knowledge[0])), "conf": float(msg["conf"]),
                     "scope": msg.get("scope", "personal")}
        candidate = {"turn_id": src.group(1) if src else ""}
        worker = _load_code_module("hooks/user-extract-worker.py", "user_extract_worker")
        if worker._write_pending_candidate(l2_result, candidate, str(msg.get("user") or ""), str(layer_root)):
            return True
        _warn(f"review candidate {msg.get('title')!r} not written to the pending-review file")
        return False

    def _apply_job_candidate_staging(self, item: Dict[str, Any]) -> bool:
        """發想階段的候選：不寫卡，追加一行到本人暫存主題檔（lib/extract_staging.append_staging_line，本機萃取同一支）。
        只給本人：msg.user 不是這台的使用者就不套（stderr 一行、回 False，伺服器重送滿次數就丟並記拒收）。
        記憶目錄＝收件條件那一層（同 candidate_atom 補 project_cwd 那層）；topic 清成空檔名時用 statement 的卡名當檔名。"""
        msg = item["msg"]
        user = str(msg["user"])
        if user != self.identity.user:
            _warn(f"staging line for {user!r} is not this user's ({self.identity.user!r}); not applied")
            return False
        memory_dir = self._layer_dir(item.get("who") or {})
        if memory_dir is None:
            return False
        try:
            from .extract_staging import append_staging_line
            from .ollama_extract_core import decision_slug
        except ImportError:
            from extract_staging import append_staging_line
            from ollama_extract_core import decision_slug
        statement = str(msg["statement"])
        fallback = decision_slug(statement)   # topic 清成空檔名時的檔名，同本機萃取（決策陳述的卡名）
        try:
            append_staging_line(memory_dir, user, str(msg["staging_dir"]), str(msg["topic"]), statement,
                                str(msg["src"]), fallback)
        except OSError as e:
            _warn(f"staging line not written: {e}")
            return False
        return True

    def _layer_root(self, who: Dict[str, Any]) -> Optional[Path]:
        """收件條件的 scope → 那一層的根（write_atom 的 project_cwd）：根層＝資料根、組織層＝組織層 repo、專案＝專案根。"""
        if who.get("scope") == "org":
            return self.identity.org_root
        if who.get("scope") == "project":
            return self._project_root(who.get("project"))
        return self.data_root

    def _apply_job_heal_proposal(self, item: Dict[str, Any]) -> bool:
        """修卡提案：載 tools/atom-heal.py，對同一張卡跑它的 heal_L2(apply=True)——今天 --apply 那段（edit_metadata 改 Related、
        重掃驗證、修不好寫 _heal_review 診斷卡），只把呼叫模型那一步換成照念伺服器的提案（generate 出口）。
        這台的死連結跟提案對不上（卡在伺服器判過之後又改了）就不套；這台已沒有死連結＝套過。"""
        msg = item["msg"]
        key = msg.get("atom_key")
        path = self._card_path(key) if key else None
        if path is None:
            return False
        name = str(msg.get("atom") or path.stem)
        layer_dir = self._layer_dir(key)
        layer = None if layer_dir == self.data_root / "memory" else str(layer_dir)   # 根層照 atom-heal 預設（不給）
        try:
            heal = _load_code_module("tools/atom-heal.py", "atom_heal")
            atoms, aliases, upper, memory_root = heal.load_layer(layer)
            if Path(atoms.get(name) or "").resolve() != path.resolve():
                _warn(f"heal proposal for {name}: the card scan does not find {path}; not applied")
                return False
            report = heal.scan(name, atoms, aliases)
            broken = [b.get("missing_ref") for b in report.get("broken_refs") or []]
            if not broken:
                return True
            proposals = [p for p in msg.get("proposals") or [] if isinstance(p, dict) and "missing_ref" in p]
            if broken != [p["missing_ref"] for p in proposals]:
                _warn(f"heal proposal for {name}: card changed since the server judged it; not applied")
                return False
            replies = iter(proposals)
            out = heal.heal_L2(name, report, atoms, aliases, True, str(msg.get("backend") or "ollama"), upper,
                               generate=lambda _prompt, **_kw: json.dumps(next(replies), ensure_ascii=False))
            out.update(atom=name, backend=msg.get("backend"), server_job_id=item.get("id"))
            if out.get("needs_human"):
                out["heal_review_card"] = heal.write_heal_review(name, out, memory_root)
        except Exception as e:   # 工具載不起來或掃描丟例外：這筆不算套過
            _warn(f"heal proposal for {name} failed: {type(e).__name__}: {e}")
            return False
        result = out.get("apply_result") or {}
        if result and not result.get("ok"):
            _warn(f"heal proposal for {name} not written: {result.get('err')}")
            return False
        return True

    def _apply_job_merge_proposal(self, item: Dict[str, Any]) -> bool:
        """併卡提案：不改卡，加一行進那一層的人工待審檔（personal/auto/<卡主或這台使用者>/），等人核准後由 AI 執行 supersedes。
        兩張卡都要在這台、層對（_card_path）才寫；同一對（甲乙任一順序）已在檔裡＝套過。"""
        msg = item["msg"]
        a, b = msg["a"], msg["b"]
        if self._card_path(a) is None or self._card_path(b) is None:
            return False
        owner = protocol.merge_owner(a, b)
        mem = self._layer_dir(owner)
        if mem is None:
            return False
        user = str(owner["user"]) if owner["scope"] == "personal" else self.identity.user
        folder = pending_dir(mem, user)
        pending = folder / MERGE_PENDING_FILE
        name_a, name_b = Path(a["path"]).stem, Path(b["path"]).stem
        if not assert_memory_path_allowed(pending):   # 記憶根允許清單閘：不合法就不寫（stderr 已印一行）
            return False
        try:
            text = pending.read_text(encoding="utf-8") if pending.is_file() else ""
            if f" 甲={name_a} 乙={name_b}：" in text or f" 甲={name_b} 乙={name_a}：" in text:
                return True
            folder.mkdir(parents=True, exist_ok=True)
            with open(pending, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(merge_pending_line(name_a, name_b, msg["fact_a"], msg["fact_b"], msg["score"]))
        except OSError as e:
            _warn(f"merge proposal {name_a} / {name_b} not written to {pending}: {e}")
            return False
        return True

    def _probe_facts(self) -> Dict[str, Any]:
        """探測要的事實（memory_server_probe 的函式只吃這包）：環境變數、平台、版本檔、版本別、git 分支、settings.json 的 hooks 段。"""
        import platform
        version = _read_json(self.data_root / "version.json") or _read_json(CODE_ROOT / "version.json")
        settings = _read_json(self.data_root / "settings.json")
        return {
            "environ": dict(os.environ),
            "platform": {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
                         "python": platform.python_version()},
            "version": version if isinstance(version, dict) else {},
            "edition": edition_name(self.data_root),
            "branch": _git_branch(CODE_ROOT),
            "hooks": settings.get("hooks") if isinstance(settings, dict) else None,
        }

    def _apply_job_probe(self, item: Dict[str, Any]) -> bool:
        """探測：照白名單跑 msg.probes 那幾項，結果排一筆 control/probe_result（帶 job_id，伺服器照它去重）。不問人、不改卡。
        已過 msg.expires_at（伺服器還沒標 expired 就寄出了）＝套過、不跑。"""
        expires = _parse_ts(item["msg"].get("expires_at"))
        if expires is not None and expires <= time.time():
            return True
        results = probe.run_probes(list(item["msg"]["probes"]), self._probe_facts())
        self.enqueue(self.event("control", "probe_result", {"job_id": item["id"], "results": results}))
        return True

    def stats_bundle_text(self) -> str:
        """這台的本機歷史統計 → ExportBundle.to_json()。掃描與排除走 memory_server_stats_merge（plan：各層 .access.json 與已套票清單；
        專案只收公開工作區——memory_scope.resolve 生效層是 project／org，私人、沒宣告、宣告壞都不帶；
        本機 exclude_projects 裡的再排一次），write_export 到暫存目錄，再交 memory_server_stats_merge.parse_export
        讀成紀錄並數好這台已折的票；暫存目錄用完就刪。不含卡片內容（只有路徑與 α／β 數字）。"""
        import tempfile
        stats = _stats_merge_module()
        user, mid = self.identity.user, self.machine_id()
        layers, _excluded, _private = stats.plan(self.data_root, user, stats.registered_projects(self.data_root),
                                                 exclude_projects(self.data_root))   # 只收公開工作區，不放行私人
        votes = _vote_map(_vote_dirs(self.data_root, layers))
        with tempfile.TemporaryDirectory(prefix="stats-export-") as tmp:
            dest = Path(tmp) / f"{user}@{mid}"
            stats.write_export(dest, layers, user, mid, _guardian_version(self.data_root))
            bundle = stats.parse_export(dest, votes)
        return bundle.to_json()

    def _apply_job_stats_export(self, item: Dict[str, Any]) -> bool:
        """上傳本機歷史統計：組 bundle、切成 ≤ 2 MB 的段，每段排一筆 control/stats_bundle（帶 job_id 與 part／of，
        伺服器收齊再合併、照 job_id 與帳只算一次）。已過期＝套過、不送。掃描炸掉或整包超過上限 → 回 False（伺服器下批再發）。"""
        expires = _parse_ts(item["msg"].get("expires_at"))
        if expires is not None and expires <= time.time():
            return True
        try:
            text = self.stats_bundle_text()
        except Exception as e:  # noqa: BLE001  讀檔、版控設定、匯出工具任何一步出錯都只是這次不送
            _warn(f"stats export {item['id']} not built: {type(e).__name__}: {e}")
            return False
        size = len(text.encode("utf-8"))
        if size > STATS_BUNDLE_TOTAL_MAX_BYTES:
            _warn(f"stats export {item['id']} is {size} bytes (over {STATS_BUNDLE_TOTAL_MAX_BYTES}); not sent, "
                  "use the server-side offline export and merge instead")
            return False
        parts = stats_bundle_parts(text)
        for n, chunk in enumerate(parts, 1):
            self.enqueue(self.event("control", "stats_bundle",
                                    {"job_id": item["id"], "part": n, "of": len(parts), "bundle": chunk}))
        return True

    def _apply_job_survey(self, item: Dict[str, Any]) -> bool:
        """問一題：寫進 pending-survey.json 等開場問（同 job 已在檔裡＝套過；已過期＝套過、不寫）。
        回答腳本不在這棵程式樹（SURVEY_CLI）→ 不收、回 False（伺服器退回再送，裝了腳本的那天就收得到）；
        survey_id 不是 SURVEY_ID_RE 那幾種字元 → 丟掉、回 False（它會拼進要 AI 跑的指令）。兩種都 stderr 一行。"""
        msg = item["msg"]
        if not survey_id_ok(msg.get("survey_id")):
            _warn(f"survey job {item.get('id')} dropped: survey_id is not {SURVEY_ID_RE.pattern}")
            return False
        if not SURVEY_CLI.is_file():
            _warn(f"survey {msg['survey_id']} not saved: no survey answer script in this install ({SURVEY_CLI.name})")
            return False
        now = datetime.now(timezone.utc)
        expires = _parse_ts(msg.get("expires_at"))
        if expires is not None and expires <= now.timestamp():
            return True
        expires_at = msg.get("expires_at") or (now + timedelta(days=protocol.ADMIN_JOB_EXPIRE_DAYS)).isoformat(timespec="seconds")
        row = {"job_id": item["id"], "survey_id": msg["survey_id"], "question": msg["question"],
               "options": list(msg["options"]), "render_lines": list(msg.get("render_lines") or []),
               "expires_at": expires_at, "received_at": now.isoformat(timespec="seconds")}
        try:
            with _locked(self.survey_lock):
                surveys = self._read_surveys()
                if any(s.get("job_id") == item["id"] for s in surveys):
                    return True
                _write_json(self.survey_path, {"surveys": surveys + [row]})
        except (OSError, TimeoutError) as e:
            _warn(f"survey {msg['survey_id']} not saved: {e}")
            return False
        return True

    def _read_surveys(self) -> List[Dict[str, Any]]:
        data = _read_json(self.survey_path)
        rows = data.get("surveys") if isinstance(data, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def pending_surveys(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """還沒答、沒過期的問卷；過期的順手從檔裡拿掉。鎖拿不到就照讀到的回（只少清一次過期）。"""
        now_s = (now or datetime.now(timezone.utc)).timestamp()
        surveys = self._read_surveys()
        live = [s for s in surveys if _survey_live(s, now_s)]
        if len(live) == len(surveys):
            return live
        try:
            with _locked(self.survey_lock):
                fresh = self._read_surveys()
                _write_json(self.survey_path, {"surveys": [s for s in fresh if _survey_live(s, now_s)]})
        except (OSError, TimeoutError) as e:
            _warn(f"expired surveys not cleared: {e}")
        return live

    def answer_survey(self, survey_id: str, answer: str) -> int:
        """對 survey_id 的每一筆待問（通常一筆）排一筆 control/survey_answer、從待問檔拿掉；回答了幾筆。"""
        try:
            with _locked(self.survey_lock):
                surveys = self._read_surveys()
                hits = [s for s in surveys if s.get("survey_id") == survey_id]
                for s in hits:
                    self.enqueue(self.event("control", "survey_answer", {
                        "job_id": str(s.get("job_id")), "survey_id": survey_id, "answer": answer,
                        "question": str(s.get("question") or "")}))
                if hits:
                    _write_json(self.survey_path, {"surveys": [s for s in surveys if s.get("survey_id") != survey_id]})
        except (OSError, TimeoutError) as e:
            _warn(f"survey {survey_id} answer not saved: {e}")
            return 0
        return len(hits)

    def alive_at(self) -> Optional[str]:
        data = _read_json(self.alive_path)
        return data.get("server_time") if isinstance(data, dict) else None

    def mode(self) -> str:
        value = self.config.get("mode")
        return value if value in MODES else MODE_DEFAULT


class ExcludedServer(RemoteServer):
    """組織層有設定伺服器，但這場的專案在本機 memory_server.exclude_projects 裡：這場完全不連伺服器。
    不排事件、不送批（連 hello 都不送）、不套回信；手動晉升回 False＝照今天本機判、本機改。
    排序（wilson）照 RemoteServer 讀上次回信的基準＋增量，表裡沒有的卡退回 access.json；開場讀快取照常。
    這是使用者自己選的，不是降級：stderr 不印。"""

    def __init__(self, data_root: Path, server_config: Dict[str, Any], project: str, cwd: Optional[str] = None,
                 org_root: Optional[Path] = None):
        super().__init__(data_root, server_config, cwd=cwd, org_root=org_root)
        self.excluded_project = project

    def enqueue(self, envelope: Dict[str, Any], *, atom_path: Optional[Path] = None) -> None:
        return

    def submit(self, *, session_id: str = "", started_at: str = "", ended: bool = False, name: str = "") -> bool:
        return True   # 沒有要送的不算失敗；佇列裡別場排的事件留給下一場沒被排除的 session 送

    def submit_later(self, session_id: str, *, phase: str = PHASE_END, started_at: str = "") -> int:
        return 0

    def submit_if_due(self, session_id: str, *, started_at: str = "", every_s: float = FLUSH_EVERY_S_DEFAULT,
                      every_events: int = FLUSH_EVERY_EVENTS_DEFAULT) -> int:
        return 0

    def request_promote(self, atom_key, to: str) -> bool:
        return False

    def apply(self, digest: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    def pending_surveys(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        return []   # 這場的回答送不出去（enqueue 不排）：不問，留給沒被排除的那場

    def answer_survey(self, survey_id: str, answer: str) -> int:
        return 0    # 不排事件，待問檔也不動

    def mode(self) -> str:
        return EXCLUDED_MODE

    def vector_search(self, query, *, layers, top_k, timeout_s=VECTOR_SEARCH_TIMEOUT_S):
        return VectorAnswer([], VECTOR_EXCLUDED)   # 整場不連伺服器，連查詢句都不送：本機向量關著時只剩觸發詞＋BM25

    def vector_similar(self, text, *, layers, top_k, timeout_s, exclude_atom="", purpose=""):
        return VectorAnswer([], VECTOR_EXCLUDED)

    def vector_blind_reason(self) -> str:
        return VECTOR_EXCLUDED


class PersonalServer(ExcludedServer):
    """工作區宣告了 personal（自己的工作區）。其餘同 ExcludedServer：不排事件、不送萃取（mode observe）、不套回信、
    手動晉升照本機、不問問卷。只多一件事：每場開場派一支背景送批，那批只有一筆 hello，帶 health_numbers
    （這個工作區記憶的健檢數字，見 personal_health_row；不帶卡名與內文）。回信只看第一行 ack（記 alive.json、被拒的印一行）。
    hello 不帶本機 applied／failed 清單（那是照常連線那幾場要交的帳，這裡不碰）；Stop、壓縮前、結束、補送上一場都不送。
    私人工作區的名字不進 who：who 只有 {user, machine_id, scope global}（伺服器照常記進連線清單，那份會上伺服器的統計頁），
    名字只在 health_numbers[].project（伺服器只存進個人健檢檔、只給本人看）。"""

    def __init__(self, data_root: Path, server_config: Dict[str, Any], cwd: Optional[str] = None,
                 org_root: Optional[Path] = None):
        super().__init__(data_root, server_config, PLACE_PERSONAL, cwd=cwd, org_root=org_root)

    def who(self) -> Dict[str, str]:
        return {"user": self.identity.user, "machine_id": self.machine_id(), "scope": "global"}

    def submit_later(self, session_id: str, *, phase: str = PHASE_END, started_at: str = "") -> int:
        """只有開場（phase start）派背景送批，其餘時間點回 0。"""
        if phase != PHASE_START:
            return 0
        return RemoteServer.submit_later(self, session_id, phase=phase, started_at=started_at)   # 越過 ExcludedServer 的「不派」

    def submit(self, *, session_id: str = "", started_at: str = "", ended: bool = False, name: str = "") -> bool:
        """送那一批 hello。ended（補送沒收尾的上一場）不送：一場只送開場那一批。回伺服器有沒有收到（ack）。"""
        if ended:
            return True
        hello = self._hello(session_id, started_at, False, name)
        items, why = self._post_batch(json.dumps(hello, ensure_ascii=False) + "\n")
        if items is None:
            _warn(f"{why}; personal health numbers not sent (they are sent again when a session starts)")
            return False
        self.handle_control_ack(items[0])
        return True

    def _hello_extra(self) -> Dict[str, Any]:
        return {"applied_job_ids": [], "failed_job_ids": [], "health_numbers": self._health_rows()}

    def _health_rows(self) -> List[Dict[str, Any]]:
        """這場工作區的那一列健檢數字（工作區判不出來就是空清單）。"""
        found = self.identity.personal_workspace(self.cwd)
        if found is None:
            return []
        root, name, rhash = found
        return [personal_health_row(self.data_root, root, name, rhash, self.dir / PERSONAL_HEALTH_CACHE_NAME)]


def _load_code_module(rel: str, name: str):
    """程式碼樹裡檔名有連字號的模組（tools/atom-heal.py 這類）照路徑載。每次新載：它們 import 時就讀資料根與層根。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, CODE_ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── 向量層名：本機（專案段是路徑代號）與記憶伺服器（專案段是專案代碼）──────────

def path_slug(path: Any) -> str:
    """資料夾路徑 → 本機層名裡的專案段（路徑代號）。MIRROR hooks/wg_core.cwd_to_project_slug、
    tools/workflow-guardian-mcp/lib/realm.js projectSlugOf：三邊算法要一樣，層名才對得上。"""
    return str(path).replace(":", "-").replace("\\", "-").replace("/", "-").replace(".", "-").lower()


def server_layer(label: str, project_hash: str, org_slug: str) -> Optional[str]:
    """本機層名 → 記憶伺服器的層名；伺服器沒有的層回 None（其他 extra:*、不在專案時的專案層）。
    本機：global／personal:global:<u>／extra:local-atoms／shared:<slug>／role:<slug>:<r>／personal:<slug>:<u>，
    組織層是 shared:<組織層根的 slug>。伺服器：根層本地卡叫 local，專案段換成這場的專案代碼（project_hash），組織層叫 org。
    送出去的層只有這場看得到的，專案段一律是這場的專案，所以不比對 slug（路徑寫法大小寫、斜線不同也換得對）。"""
    parts = label.split(":")
    if label == "global" or (len(parts) == 3 and parts[:2] == ["personal", "global"]):
        return label
    if label == LOCAL_LAYER_LOCAL:
        return SERVER_LAYER_LOCAL
    if len(parts) == 2 and parts[0] == "shared" and org_slug and parts[1] == org_slug:
        return "org"
    if not project_hash:
        return None
    if len(parts) == 2 and parts[0] == "shared":
        return f"shared:{project_hash}"
    if len(parts) == 3 and parts[0] in ("role", "personal"):
        return f"{parts[0]}:{project_hash}:{parts[2]}"
    return None


def server_layer_group(label: str) -> str:
    """伺服器層名 → 候選池的哪一組（global／project／org，同 hooks/handlers/ups_search 建池的三組）：
    每句搜尋用（組, 卡名）在本機可見池找檔。"""
    if label == "org":
        return "org"
    if label in ("global", SERVER_LAYER_LOCAL) or label.startswith("personal:global:"):
        return "global"
    return "project"


def write_target_layer(layers: List[str]) -> str:
    """寫卡查重送的層（realm.js dedupLayersFor：global、本地卡層、再加寫入者自己那一層）裡，這張卡要寫進去的那一層：
    最後一個不是 extra:* 的（寫 global 時就是 global）。伺服器回 unindexed_layers 時只有這一層沒收才算「沒跑完」——
    別的層沒收多半只是那層還沒有卡（例：本人的個人層），不出聲。"""
    return next((label for label in reversed(layers) if not label.startswith("extra:")), layers[-1] if layers else "")


def local_card_files(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """伺服器回的命中補上本機檔 file_path：用（本機層名, 卡名）在這台的層裡找，層與卡的認定同向量索引
    （tools/memory-vector-service/indexer 的 discover_layers／discover_atoms，寫卡閘 _cards_in_layers 同一套）。
    本機沒有的（伺服器有、這台還沒 pull，或層對不上）丟掉，不逐張出聲。"""
    if not hits:
        return []
    idx = _load_code_module("tools/memory-vector-service/indexer.py", "server_proxy_vector_indexer")
    labels = {h["layer"] for h in hits}
    picked = [lay for lay in idx.discover_layers() if lay[0] in labels]
    found = {(layer, path.stem): path for layer, path, _rel in idx.discover_atoms(picked)}
    out = []
    for hit in hits:
        path = found.get((hit["layer"], hit["atom_name"]))
        if path is not None:
            out.append({**hit, "file_path": str(path)})
    return out


def _error_code(err: Any) -> str:
    """伺服器錯誤回應裡的固定代碼（{"ok": false, "error": "<代碼>"}）；讀不到回空字串。"""
    try:
        body = json.loads(err.read().decode("utf-8"))
    except Exception:   # 沒有內容、不是 JSON、連線已斷：只少代碼
        return ""
    return str(body.get("error") or "")[:60] if isinstance(body, dict) else ""


def _promotion_audit(data_root: Path, action: str, atom: str, **fields: Any) -> None:
    """memory/_promotion_audit.jsonl 一行（SYNC: hooks/wg_core.log_promotion_audit 的格式與檔）；寫不進去 stderr 一行。"""
    entry = {"ts": datetime.now().isoformat(timespec="seconds"), "action": action, "atom": atom, **fields}
    try:
        with open(data_root / PROMOTION_AUDIT_REL, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        _warn(f"promotion audit not written: {e}")


_KNOWLEDGE_MARK_RE = re.compile(r"^- \[[臨觀固]\]\s*")


def _classify_candidate(params: Dict[str, Any], data_root: Path) -> Dict[str, Any]:
    """候選卡的範疇：決策萃取寫卡同一個閘（hooks/user-extract-worker.classify_write_target），設定讀資料根的分層設定。"""
    try:
        from .edition import layered_config
    except ImportError:
        from edition import layered_config
    knowledge = params.get("knowledge") or [""]
    statement = _KNOWLEDGE_MARK_RE.sub("", str(knowledge[0]))
    worker = _load_code_module("hooks/user-extract-worker.py", "user_extract_worker")
    return worker.classify_write_target(str(params["scope"]), str(params.get("title") or ""),
                                        list(params.get("triggers") or []), statement,
                                        layered_config(data_root / "workflow" / "config.json"))


def merge_pending_line(name_a: str, name_b: str, fact_a: str, fact_b: str, score: float,
                       now: Optional[datetime] = None) -> str:
    """併卡待審檔的一行（一行一提案；句子裡的換行壓成空白）。"""
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    fa, fb = (" ".join(str(f).split()) for f in (fact_a, fact_b))
    return (f"- [ ] 併卡提案 {stamp} score={float(score):.2f} 甲={name_a} 乙={name_b}：甲「{fa}」／乙「{fb}」"
            " → 核准後由 AI 執行 supersedes（留一張、另一張標掉不注入）\n")


def survey_id_ok(survey_id: Any) -> bool:
    """survey_id 能不能拼進給 AI 跑的指令：字串且整串是 SURVEY_ID_RE。"""
    return isinstance(survey_id, str) and SURVEY_ID_RE.fullmatch(survey_id) is not None


def _survey_live(row: Dict[str, Any], now_s: float) -> bool:
    """待問的一筆還沒過期（expires_at 讀不懂的當沒期限：寫入時一定補上，讀不懂是壞檔，留給人看）。"""
    expires = _parse_ts(row.get("expires_at"))
    return expires is None or expires > now_s


def _vote_dirs(data_root: Path, layers: List[Tuple[Any, ...]]) -> List[Path]:
    """這台各層的 _votes 目錄：根層、memory_server_stats_merge.plan 的每個層根；個人層另看上兩層（根層或專案層：個人卡的票投在那裡，
    path_rel 是 personal/<人>/…）。不在的目錄照列，讀的時候略過。"""
    roots = [Path(data_root) / "memory"] + [Path(layer[2]) for layer in layers]
    roots += [Path(layer[2]).parents[1] for layer in layers if layer[0] == "personal"]
    return list(dict.fromkeys(root / VOTES_DIR_NAME for root in roots))


def _vote_map(dirs: List[Path]) -> Dict[str, Tuple[str, str]]:
    """票 id → (path_rel, verdict)，給 memory_server_stats_merge.parse_export 數這台已折的票（讀法同 bootstrap.load_votes：
    壞行、缺欄、verdict 不是 helpful／misleading 的略過）。"""
    votes: Dict[str, Tuple[str, str]] = {}
    for vd in dirs:
        if not vd.is_dir():
            continue
        for vf in sorted(vd.glob("*.jsonl")):
            for line in vf.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    v = json.loads(line)
                    vid, rel, verdict = v["id"], v["path_rel"], v["verdict"]
                except (ValueError, KeyError, TypeError):
                    continue
                if verdict in VOTE_VERDICTS:
                    votes[str(vid)] = (str(rel), verdict)
    return votes


def stats_bundle_parts(text: str, limit: int = protocol.STATS_BUNDLE_PART_MAX_BYTES) -> List[str]:
    """bundle 字串切段：每段 UTF-8 編碼後 ≤ limit 位元組，切在字元邊界上（不把一個中文字切兩半）；沒超過就一段。
    伺服器照 part 順序接回原字串。"""
    data = text.encode("utf-8")
    parts: List[str] = []
    start = 0
    while start < len(data):
        end = _utf8_char_start(data, min(start + limit, len(data)))
        parts.append(data[start:end].decode("utf-8"))
        start = end
    return parts


def _stats_merge_module():
    """lib/memory_server_stats_merge（它用 lib. 開頭的絕對 import，頂層模組載入時要先把程式碼樹放進 sys.path）。"""
    if str(CODE_ROOT) not in sys.path:
        sys.path.insert(0, str(CODE_ROOT))
    from lib import memory_server_stats_merge
    return memory_server_stats_merge


def _git_branch(root: Path) -> str:
    """root 那個 repo 目前的分支名；不是 git、沒裝 git、逾時都回空字串。"""
    try:
        from .wg_platform import no_window_kwargs
    except ImportError:
        from wg_platform import no_window_kwargs
    try:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True,
                              text=True, encoding="utf-8", timeout=GIT_TIMEOUT_S, **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


_APP_GIT: Optional[Tuple[Optional[str], Optional[str]]] = None   # 每個行程只問一次 git


def _git_out(args: List[str]) -> Optional[str]:
    """程式樹（CODE_ROOT）的 git 輸出一行；不是 git、沒裝 git、逾時、空輸出都回 None。"""
    try:
        from .wg_platform import no_window_kwargs
    except ImportError:
        from wg_platform import no_window_kwargs
    try:
        done = subprocess.run(["git", "-C", str(CODE_ROOT), *args], capture_output=True, text=True,
                              encoding="utf-8", timeout=GIT_TIMEOUT_S, **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    out = done.stdout.strip()
    return out if done.returncode == 0 and out else None


def app_git() -> Tuple[Optional[str], Optional[str]]:
    """hello 的 (app_commit, app_branch)：程式樹 HEAD 的 7 碼短雜湊與分支名，取不到各為 None；行程內快取。"""
    global _APP_GIT
    if _APP_GIT is None:
        _APP_GIT = (_git_out(["rev-parse", "--short=7", "HEAD"]), _git_out(["rev-parse", "--abbrev-ref", "HEAD"]))
    return _APP_GIT


def _read_ids(path: Path) -> List[str]:
    """applied.json／failed.json → job id 清單；檔不在或不是清單回 []。"""
    data = _read_json(path)
    return [str(x) for x in data] if isinstance(data, list) else []


def _method_name(dispatch_name: str) -> str:
    """派送表的名字 → 本類方法名：control 照名（handle_control_*），job 換成照做器的空方法（_apply_job_*）。"""
    if dispatch_name.startswith("handle_job_"):
        return "_apply_" + dispatch_name[len("handle_"):]
    return dispatch_name


def _line_id(line: str) -> str:
    try:
        return str(json.loads(line).get("id") or "")
    except (ValueError, AttributeError):
        return ""


def _parse_reply(text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for ln in text.splitlines():
        if not ln.strip():
            continue
        try:
            item = json.loads(ln)
        except ValueError:
            _warn("server reply line is not JSON; skipped")
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


# ── health/report 的數字 ───────────────────────────────────────

def _guardian_version(data_root: Path) -> str:
    for root in (data_root, CODE_ROOT):
        data = _read_json(root / "version.json")
        if isinstance(data, dict) and data.get("guardian"):
            return str(data["guardian"])
    return "unknown"


def _vector_config() -> Dict[str, Any]:
    try:
        from .edition import layered_config
    except ImportError:
        from edition import layered_config
    try:
        return (layered_config() or {}).get("vector_search") or {}
    except Exception as e:   # 設定壞了只少幾個數字，不擋送批
        _warn(f"vector config unreadable: {e}")
        return {}


def _vector_status() -> Dict[str, Any]:
    """本機向量服務 GET /status（逾時 1 秒）；拿不到回空 dict（呼叫端省略那兩欄）。"""
    try:
        from .project_root import vector_service_port
    except ImportError:
        from project_root import vector_service_port
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{vector_service_port()}/status",
                                    timeout=STATUS_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _hook_p50_ms(data_root: Path, session_id: str) -> Optional[float]:
    """這一場 hook 每次執行總耗時的中位數（Logs/guard-hook_timing.jsonl 的 kind=run）。"""
    import statistics
    path = data_root / "Logs" / "guard-hook_timing.jsonl"
    if not session_id or not path.is_file():
        return None
    totals: List[float] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            if session_id not in ln:
                continue
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if rec.get("kind") == "run" and rec.get("session_id") == session_id:
                totals.append(float(rec.get("total_ms") or 0))
    return statistics.median(totals) if totals else None


def _effect_report_module():
    """tools/memory-effect-report.py（檔名有連字號，照路徑載）。資料根在它 import 時決定，所以每次重載。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_memory_effect_report", CODE_ROOT / "tools" / "memory-effect-report.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EMBED_SENT_NAME = "embed-stats-sent.json"   # 上次送出成功時的累計次數
EMBED_COUNTERS = {"embed_calls": "calls", "embed_fallbacks": "fallbacks", "breaker_trips": "breaker_trips"}
EMBED_P95_WINDOW_S = 24 * 3600   # embed_p95_ms 只拿最近這段時間的樣本：舊行程留下的慢樣本不該一直拖著數字


def _since_sent(now: Any, sent: Any) -> int:
    """累計次數減掉上次送出時的值；累計值變小（檔被重建）就當從 0 重算，送現值。"""
    cur, prev = int(now or 0), int(sent or 0)
    return cur - prev if cur >= prev else cur


def _embed_counters(data_root: Path) -> Dict[str, int]:
    stats = _read_json(data_root / STATE_DIR_REL / "embed-stats.json")
    stats = stats if isinstance(stats, dict) else {}
    return {counter: int(stats.get(counter) or 0) for counter in EMBED_COUNTERS.values()}


def _recent_embed_samples(stats: Dict[str, Any], now: float) -> List[float]:
    """embed-stats.json 的 samples 裡 EMBED_P95_WINDOW_S 內的延遲毫秒；格式不對的那筆略過（舊版的 samples_ms 沒有時間，不算）。"""
    since = now - EMBED_P95_WINDOW_S
    recent = []
    for sample in stats.get("samples") or []:
        if not isinstance(sample, dict):
            continue
        at, ms = sample.get("at"), sample.get("ms")
        if isinstance(at, (int, float)) and isinstance(ms, (int, float)) and at >= since:
            recent.append(float(ms))
    return recent


def health_numbers(data_root: Path, session_id: str) -> Dict[str, Any]:
    """health/report 的 msg：拿得到的欄位才放（拿不到的省略，不填 0 假裝量過）。
    來源：向量服務 /status（vector_cards、vector_index_error）、Logs/guard-hook_timing.jsonl（hook_p50_ms）、
    workflow/memory-server/embed-stats.json {samples[{at, ms}], calls, fallbacks, breaker_trips}（嵌入四欄；三個次數是累計值，
    送的是上次送出之後的增量＝減掉 embed-stats-sent.json；p95 只用 EMBED_P95_WINDOW_S 內的樣本算，沒有就不放）、
    tools/memory-effect-report.session_numbers（inject_full、inject_oneline、token_tax_cards、recall_misses）。"""
    import statistics
    msg: Dict[str, Any] = {}
    status = _vector_status()
    index = status.get("index") if isinstance(status.get("index"), dict) else None
    if index is not None:
        msg["vector_cards"] = int(index.get("unique_atoms") or 0)
        msg["vector_index_error"] = str(index.get("error") or "")
    p50 = _hook_p50_ms(data_root, session_id)
    if p50 is not None:
        msg["hook_p50_ms"] = p50
    stats = _read_json(data_root / STATE_DIR_REL / "embed-stats.json")
    if isinstance(stats, dict):
        samples = _recent_embed_samples(stats, time.time())
        if samples:
            msg["embed_p95_ms"] = statistics.quantiles(samples, n=20)[-1] if len(samples) > 1 else samples[0]
        sent = _read_json(data_root / STATE_DIR_REL / EMBED_SENT_NAME)
        sent = sent if isinstance(sent, dict) else {}
        for field, counter in EMBED_COUNTERS.items():
            msg[field] = _since_sent(stats.get(counter), sent.get(counter))
    try:
        msg.update(_effect_report_module().session_numbers(session_id))
    except Exception as e:   # 效果數字算不出來只少四欄，不擋送批
        _warn(f"effect numbers unavailable: {type(e).__name__}: {e}")
    return msg


# ── 個人工作區的健檢數字（PersonalServer 的 hello.health_numbers）────────────

PERSONAL_HEALTH_CACHE_NAME = "personal-health-cache.json"   # {工作區根: {"sig": [檔數, 最新 mtime_ns], "row": 那一列}}
PERSONAL_HEALTH_CACHE_MAX_S = 24 * 3600   # 記憶目錄沒動也最多沿用一天（壞連結、重複跟別層的卡有關，別層會變）
HEALTH_TOOL_TIMEOUT_S = 120               # 三支工具每支的上限（在背景送批那支跑，沒人在等）
RAW_LEVEL = "[臨]"                        # 卡片信心標記：還沒被用過驗過的那一級（不翻）
AUDIT_NO_OTHER_PROJECTS = "/"             # memory-audit --project 的篩選字：登記專案的代號不含斜線＝只掃這一層與根層
INDEX_FILE_NAME = "_atom_index.json"


def _memory_signature(mem: Path) -> List[int]:
    """記憶目錄有沒有動過的指紋：.md 與索引檔的檔數、最新的 mtime_ns。"""
    count, newest = 0, 0
    for p in mem.rglob("*"):
        if p.suffix != ".md" and p.name != INDEX_FILE_NAME:
            continue
        try:
            newest = max(newest, p.stat().st_mtime_ns)
        except OSError:
            continue
        count += 1
    return [count, newest]


def _tool_json(script: str, args: List[str], data_root: Path, ok_returncodes: tuple = (0,)) -> Any:
    """跑程式樹裡一支唯讀工具、收它 stdout 的 JSON；跑不起來、結束碼不在 ok_returncodes、輸出不是 JSON → RuntimeError（一句原因）。"""
    try:
        from .wg_platform import console_python, no_window_kwargs
    except ImportError:
        from wg_platform import console_python, no_window_kwargs
    env = {**os.environ, "WG_CLAUDE_DIR": str(data_root), "PYTHONIOENCODING": "utf-8"}
    tool = Path(script).name
    try:
        done = subprocess.run([console_python(), str(CODE_ROOT / script), *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=HEALTH_TOOL_TIMEOUT_S, cwd=str(CODE_ROOT),
                              env=env, **no_window_kwargs())
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"{tool}: {type(e).__name__}: {e}") from e
    if done.returncode not in ok_returncodes:
        raise RuntimeError(f"{tool} exit {done.returncode}: {(done.stderr or '').strip()[-200:]}")
    try:
        return json.loads(done.stdout)
    except ValueError as e:
        raise RuntimeError(f"{tool}: output is not JSON") from e


def _in_memory_dir(path_text: Any, mem: str, data_root: Path) -> bool:
    """memory-audit 列的卡路徑（資料根底下是相對路徑、其餘絕對）在不在 mem（_posix 過）底下。"""
    if not path_text:
        return False
    p = Path(str(path_text))
    return _rel_under(_posix(p if p.is_absolute() else data_root / p), mem) is not None


def measure_personal_health(data_root: Path, mem: Path) -> Dict[str, Any]:
    """一個工作區記憶目錄的五個數字，全取三支現有工具的 JSON 輸出（唯讀）：
    atom-health-check --report → 卡數、壞連結、[臨] 比例；sync-atom-index --plan-json → 索引漂移項數；
    memory-audit --project-dir（只掃這一層與根層）→ 疑似重複對數（至少一張在這一層）。算不出來丟 RuntimeError。"""
    report = _tool_json("tools/atom-health-check.py", ["--report", "--json", "--memory-root", str(mem)], data_root)
    plan = _tool_json("tools/sync-atom-index.py", ["--plan-json", "--memory-dir", str(mem)], data_root)
    audit = _tool_json("tools/memory-audit.py", ["--project-dir", str(mem), "--project", AUDIT_NO_OTHER_PROJECTS, "--json"],
                       data_root, ok_returncodes=(0, 1))   # 1＝卡片有格式錯，JSON 照印
    cards = int(report.get("total_atoms") or 0)
    raw = sum(1 for a in report.get("atoms") or [] if str(a.get("confidence") or "").startswith(RAW_LEVEL))
    mine = _posix(mem)
    pairs = audit.get("duplicates") or []
    duplicates = sum(1 for d in pairs if _in_memory_dir(d.get("file_a"), mine, data_root)
                     or _in_memory_dir(d.get("file_b"), mine, data_root))
    drift = plan.get("drift") or {}
    return {"cards": cards, "duplicates": duplicates, "broken_refs": len(report.get("broken_refs") or []),
            "index_drift": sum(len(v) for v in drift.values() if isinstance(v, list)),
            "raw_ratio": round(min(raw / cards, 1.0), 4) if cards else 0.0}


def personal_health_row(data_root: Path, workspace: Path, project: str, project_hash: str, cache_path: Path,
                        now_s: Optional[float] = None) -> Dict[str, Any]:
    """hello.health_numbers 的一列。記憶目錄（<工作區>/.claude/memory）沒動、上次量的不到一天 → 用快取那列；
    否則重量並寫回快取。沒有記憶目錄或量不出來 → 只有 project、measured_at、error 的那種列（不進快取，下一場再量），
    stderr 一行。"""
    now_s = time.time() if now_s is None else now_s
    mem = Path(workspace) / ".claude" / "memory"
    stamp = datetime.fromtimestamp(now_s, timezone.utc).isoformat(timespec="seconds")
    if not mem.is_dir():
        return {"project": project, "measured_at": stamp, "error": "no memory layer in this workspace"}
    key = _posix(workspace)
    sig = _memory_signature(mem)
    cache = _read_json(cache_path)
    cache = cache if isinstance(cache, dict) else {}
    hit = cache.get(key) if isinstance(cache.get(key), dict) else {}
    row = hit.get("row") if isinstance(hit.get("row"), dict) else None
    measured = _parse_ts(row.get("measured_at")) if row else None
    if row and hit.get("sig") == sig and measured is not None and now_s - measured < PERSONAL_HEALTH_CACHE_MAX_S:
        return {**row, "project": project, "project_hash": project_hash}
    try:
        numbers = measure_personal_health(data_root, mem)
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError) as e:
        _warn(f"personal health numbers unavailable for {project}: {e}")
        return {"project": project, "measured_at": stamp, "error": str(e)[:300] or type(e).__name__}
    row = {"project": project, "project_hash": project_hash, **numbers, "measured_at": stamp}
    cache[key] = {"sig": sig, "row": row}
    try:
        _write_json(cache_path, cache)
    except OSError as e:
        _warn(f"{cache_path.name} not written (numbers are measured again when a session starts): {e}")
    return row


# ── 給掛點用的入口 ─────────────────────────────────────────────

_proxies: Dict[str, ServerProxy] = {}


def get_proxy(cwd: Optional[str] = None) -> ServerProxy:
    """這個行程的 ServerProxy（每個資料根建一次）。hook 掛點都叫這支。"""
    root = claude_data_dir()
    key = str(root)
    if key not in _proxies:
        _proxies[key] = ServerProxy.from_config(root, cwd=cwd)
    return _proxies[key]


def report_degraded(feature: str, reason: str) -> None:
    """lib/degraded.notify 的掛點：排一筆 control/degraded（LocalServer 不做事）。絕不讓紅字本身失敗。"""
    try:
        proxy = get_proxy()
        proxy.enqueue(proxy.event("control", "degraded", {"feature": feature, "reason": reason[:300], "state": "on"}))
    except Exception as e:
        _warn(f"degraded event not queued: {type(e).__name__}: {e}")


def promote_via_server(file_path: Path, content: str, cwd: Optional[str] = None) -> Optional[str]:
    """atom_promote 的寫入掛點（lib/atom_io_cli write_raw op=atom_promote）：交給伺服器就回給使用者的一句話、本機不寫；
    LocalServer／ExcludedServer 回 None＝照今天直接寫。cwd＝這場的專案目錄（判排除名單）。"""
    return request_promote_text(file_path, card_level(content), cwd)


def request_promote_text(file_path: Path, to: str, cwd: Optional[str] = None) -> Optional[str]:
    """手動晉升請求交給 ServerProxy；交給伺服器了回給使用者的一句話，LocalServer／ExcludedServer 回 None
    （照今天本機判、本機改）。cwd＝這場的專案目錄，排除名單看它。"""
    proxy = get_proxy(cwd)
    if not proxy.request_promote(proxy.atom_key(file_path), to):
        return None
    return promote_text(file_path, to, queued=to == MANUAL_PROMOTE_TO)


def promote_text(file_path: Path, to: str, queued: Optional[bool]) -> str:
    """有記憶伺服器時手動晉升的回覆。queued：True 已排請求、False 這一級不收手動請求、None 只是預覽（execute 沒開）。"""
    name = Path(file_path).stem
    if queued is None:
        return (f"{name} → {to}: promotions are decided by the memory server. "
                f"Run with execute=true to send a request (manual requests only go to {MANUAL_PROMOTE_TO}).")
    if queued:
        return (f"{name} → {to}: request sent; the memory server decides in its next round "
                f"and the result arrives with a later session. Local card not changed.")
    return (f"{name} → {to}: not sent; the memory server promotes to {to} on usefulness by itself "
            f"(manual requests only go to {MANUAL_PROMOTE_TO}). Local card not changed.")


def _cli() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="ServerProxy 手動操作（除錯用）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("submit", help="把佇列送一次")
    p.add_argument("--cwd", default=None)
    p.add_argument("--session", default="")
    args = ap.parse_args()
    proxy = ServerProxy.from_config(cwd=args.cwd)
    ok = proxy.submit(session_id=args.session)
    print(f"SERVER_PROXY DONE impl={type(proxy).__name__} mode={proxy.mode()} ok={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(_cli())
