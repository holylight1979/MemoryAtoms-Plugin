"""wg_release_rules.py：放行／欠帳判定規則（純函式：不讀檔、不跑 git、不改 state）。

做什麼：「算不算同一個檔、算不算本回合、算不算改碼、算不算寫入、算不算唯讀、
要不要求 push／綜觀／口令、算不算重試」集中在這裡判。每一種情境是一條有名字的規則（RULES）；呼叫端（stop、post_tool_use、
pre_tool_use、wg_core、wg_overview、wisdom_engine、lib/overview_hub）只蒐集事實（state、transcript、git 結果、
檔案內容）交給這裡，擋訊息與 stderr 印命中的規則名與證據（format_hit）。
新情境＝這裡加一條規則＋hooks/verify/verify_release_rules.py 一個會紅的案例；不在呼叫端加例外，也不靠整輪不擋或放寬。
要查 git 的判定（RED_WHILE_REVERTED）由 post_tool_use 查完事實，規則名與條件登記在這裡。
擋訊息格式（契約，parse_hits 反解靠它）：`✗ (<字母>) <規則名>：<一句現象>｜證據：<一行一證據>`（en：`✗ (<字母>) <規則名>: <一句現象> | evidence: <一行一證據>`）。
怎麼跑案例：python -X utf8 -m pytest -q hooks/verify/verify_release_rules.py
"""
from __future__ import annotations

import ast
import fnmatch
import os
import re
import shlex
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple
from wg_lazy_re import lazy_re  # 模組層樣式第一次用到才編譯（HOOK_IMPORT_ON_USE）

_LIB = str(Path(__file__).resolve().parent.parent / "lib")   # 語言表模組在 lib/；直接匯入本檔時 wg_core 不一定先載過
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
import i18n  # noqa: E402  給人看的提示走語言表

RULES: Dict[str, str] = {
    "SAME_FILE": "同一個檔不同寫法（反斜線／正斜線、大小寫、`..`）是同一個檔：去重、快照成員、同根比較一律用 canon_path。",
    "TURN_SINCE_USER_PROMPT": "本回合＝使用者打字開的那一回合到現在的每個 turn_seq；同伴 session 訊息、背景通知不另開回合"
                              "（收據、改檔、commit、收尾報告、收割、注入都照這個窗口算）。",
    "BLOCK_BUDGET_SHARED": "等值證法閘（REFACTOR_NEEDS_EQUIVALENCE、PERF_HOT_PATH_NEEDS_MEASURE 答了缺東西）"
                           "每個使用者回合一份擋次預算（reconcile_gate.max_blocks_per_turn，預設 2）：同一個使用者回合擋滿就改問使用者"
                           "【收尾放行確認】（判法在 handlers/stop_equivalence.py）。"
                           "吃 stop_gate_max_blocks 的那份共用擋次（退縮閘、收尾檢核推遲寫卡、Reload 建議、取用稽核、"
                           "一般同步擋）每個使用者回合歸零、同一回合擋滿後放行並告知（SHARED_BUDGET_RELEASE_NOTICE；寫碼守門開時；"
                           "寫碼守門關照舊，整個 session 累計；判法在 handlers/stop.py）。",
    "INLINE_PY_READONLY": "python -c 的內嵌碼（多行也一樣）與 `python -` 從 heredoc 讀的程式（定界符加了引號、或內文沒有 $／反引號）"
                          "用 ast 靜態判：無寫檔 open 模式、無刪搬寫 API、無 subprocess／shutil／exec／eval（含 builtins.exec 這類）→ 不算寫入，放行；"
                          "import … as 取別名照判（看呼叫鏈尾的名字）。判出可能寫檔或判不了（node -e、pwsh -Command）→ 當成讀不懂"
                          "寫入目標，放行並留帳（UNKNOWN_TARGET_LOGGED）。",
    "UNKNOWN_WRITE_RECOVERED": "Bash／PowerShell 寫入目標判不出（UNKNOWN_TARGET_LOGGED 那一筆）的指令跑完後（PostToolUse 與"
                               "結束碼非 0 的 PostToolUseFailure 都算），從版控狀態補出它真的改了哪些檔、記進 modified_files（via=vcs_status），"
                               "收尾各閘、同步提醒照常判。真的改了＝git status／svn status 列為改動或未納管，而且 mtime 不早於"
                               "這次指令的開始時間減 0.05 秒、也不晚於現在加 2 秒（開始時間＝transcript 裡那筆 tool_use 的時戳；"
                               "同則平行送出的第一個工具常常還沒落盤，找不到就用已落盤的最後一筆紀錄的時間）：快照前就髒、"
                               "這次沒動的檔不算；本 session 已經記過的檔，內容雜湊跟上次一樣、或沒有雜湊（超過 2 MiB）而 mtime 不晚於"
                               "上次記下的時間，也不算（不刷成本回合改的）。整棵 status 超過 1.2 秒 → 只查指令文字裡點名、存在的檔"
                               "（幾個根合用 0.8 秒），同 session 之後這個根直接只查點名的。不在 git／svn 工作區、找不到開始時間、"
                               "查詢失敗 → 照舊只記未知寫入，那一筆寫明補不到的原因（unrecovered）。判法在 hooks/wg_unknown_write.recover。",
    "INLINE_FLAG_BEFORE_PROGRAM": "內嵌碼旗標（python -c／-、node -e／-p、pwsh -Command／-c／-e）只認直譯器自己的選項位置：程式（腳本、"
                                  "-m 模組、pwsh 的 -File）之後的參數屬於程式，`python x.py -C <路徑>`、`python x.py -` 不是內嵌碼；"
                                  "python／node 分大小寫、帶值的選項（python -X／-W，node -r／-C…）連值一起跳過；PowerShell 不分大小寫。"
                                  "判定在 hooks/wg_core._inline_flag_at。",
    "SHELL_LITERAL_VAR_EXPANDED": "Bash 寫入目標解析：同一條指令裡獨立一段、一定會跑的 `NAME=字面值`（或 export；前面不是 &&／|| 條件，"
                                  "不在管線、背景、子 shell 裡），之後的 $NAME／${NAME} 代換成那個值再算目標（C5：`S='<scratchpad>' && "
                                  "git show … > \"$S/old.py\"` 算得出是 scratchpad）；值不是字面（含 $、反引號、$(…)）、沒指定過、"
                                  "單引號裡的 $、指令前綴的指定（`S=x cmd \"$S\"`）、PowerShell 變數照舊判不出（UNKNOWN）。"
                                  "內嵌碼被 ast 判成可能寫檔的原因只附在它自己那段：前面已有判不出的段時不黏過去。判定在 hooks/wg_core._remember_vars／_expand_vars。"
                                  "子規則 SHELL_ENV_VAR_EXPANDED：指令裡沒碰過的環境變數（$TEMP、$TMP…；名字只以 $NAME／${NAME} 出現，"
                                  "沒有 NAME=、export／unset／read／for NAME in、${NAME:=…}，條件式的也算碰過）照 hook 行程的 os.environ 代換（同 $HOME 理）；"
                                  "環境裡沒有、大小寫不同、PWD／OLDPWD 這類 shell 自己改的、source／. ／eval 之後的段照舊判不出。判定在 hooks/wg_core._env_for_expansion。",
    "GIT_READONLY_SUBCMD": "跨層閘：指令裡每段 git 都是唯讀子命令（show、hash-object 無 -w、rev-parse、diff、log、status、ls-files、cat-file、"
                           "ls-tree、rev-list、blame、describe、branch 無改名）且沒有寫到根層的目標 → 放行；擋就留 guard-crossrealm.jsonl（帶 session_id）。"
                           "「每段 git」只算 repo 在根層（家目錄 .claude、資料根、程式碼根）的段：Bash 用寫入目標掃描器的 cd／-C 追蹤推 repo，"
                           "cd 到專案 repo 之後的 git archive 不算；repo 推不出、參數（-o、--output=、目錄）碰到根層或含展不開的變數照算；"
                           "有命令替換、要算的 git 字樣（GIT_WORD_IN_OUTPUT_ARGS 不算的除外）比掃描器認到的 git 段多（eval、bash -c、heredoc 裡）、"
                           "GIT_DIR／GIT_WORK_TREE、PowerShell → 照舊整條每段都算；這時 Bash 有要算的 git 字樣落在段首不是 git 的段"
                           "（eval、bash -c、xargs、env、nohup、管給 sh 的 echo）、或整條沒有 git 開頭的段 → 照擋，擋訊息說認不出是哪一段在叫 git、"
                           "證據是那一段（同一條裡另有唯讀的 git 段也一樣）。"
                           "寫入目標算不出（UNKNOWN）照擋，擋訊息說「算不出」不說「落在根層」。判定在 hooks/wg_core._root_git_segments。",
    "DOT_GIT_PATH_NOT_GIT_CALL": "跨層閘數 git 字樣、判指令有沒有 git 時，路徑裡的 `.git`（`ls repo/.git/hooks`）不算：它不是在叫 git。"
                                 "不然唯讀的 ls 會被當成「有 git、掃描器沒認到」，退回整條切段判。樣式在 hooks/wg_core._GIT_WORD_RE。",
    "GIT_WORD_IN_OUTPUT_ARGS": "跨層閘數 git 字樣時，段首就是只印出或只讀的命令（echo、printf、ls、cat、grep、head、tail、type、which、wc）"
                               "參數裡的不算：echo 的說明字、檔名 post-git-pull.sh、grep 樣式不是在叫 git。那段不能有寫到檔的重導向"
                               "（/dev/null、2>&1 可以）、不能是 printf -v，管線後面也都要是這種段（輸出只到終端機；`echo '… git commit' | sh` 照算）。"
                               "整條有命令或行程替換、heredoc、$'…'、${…引號…}、$_、改 PATH，或任一段段首是 shell 保留字、群組、括號、"
                               "函式定義、eval、source、alias、hash、trap、exec、fc（整組輸出可再導走、改命令名指向、重跑字串）→ 一個都不豁免。"
                               "判定在 hooks/wg_core._git_word_pieces。",
    "SEGMENTS_SPLIT_LIKE_SHELL": "整條切段判 git 時（_shlex_segments）照 shell 切：引號裡的換行不是段界，一行的引號沒收就接下一行再切，"
                                 "`python -c \"…多行…\"` 整段是一個參數，接到最後引號仍不完整才算解析不了；引號外的換行照切段；"
                                 "`;`／`&&`／`|` 黏在字上（`a; do`、`x&&git`）也是分隔。",
    "SHELL_KEYWORD_PREFIX_STRIPPED": "段首的 shell 保留字（do、then、else、elif、if、while、until、!、{）不是命令，剝掉再認："
                                     "for／while 迴圈本體、if 分支、{ } 群組裡的寫檔命令與 git 照樣認得（寫入目標掃描器 hooks/wg_core._scan_segment"
                                     "與整條切段的 _shlex_segments 同一份字表 SHELL_PREFIX_KEYWORDS）。",
    "DELETE_FORMS_SAME_ACROSS_SHELLS": "同一件刪除換個寫法，寫入目標照樣認得：Bash 的 rm（-r 不帶值，舊碼把它當 touch -r 吃掉下一個字）、"
                                       "rmdir；PowerShell 的 Remove-Item 與別名 ri、del、erase、rd、rmdir、rm；Set-Location／sl／chdir／"
                                       "Push-Location（含 -Path、-LiteralPath）之後的相對目標照換過的目錄算。目標從管線進來（Get-Item x | Remove-Item）"
                                       "或 [System.IO.File|Directory]:: → UNKNOWN（照 UNKNOWN_TARGET_LOGGED），不是沒看到。判定在 hooks/wg_core._scan_segment。",
    "UNKNOWN_PART_KEEPS_KNOWN_TARGETS": "寫入目標掃描器：一條指令裡有判不出目標的部分（$(…) 裡有寫入、[IO.File]:: 這類內嵌碼、展不開的變數目標），"
                                        "只多記一筆 UNKNOWN，同段與別段看得懂的目標照列：`rm <核心檔> '[IO.File]::'`、"
                                        "`rm <核心檔>; echo x > \"$VAR/out\"` 舊碼只回 UNKNOWN、跨層閘放過，現在照擋。"
                                        "判定在 hooks/wg_core._scan_segment 與 _shell_write_paths。",
    "DIR_TARGET_JUDGED_BY_CONTAINER":"寫入檢查逐目標判時，整個資料夾當目標（rm -rf、Remove-Item -Recurse、搬走）看它所在的上一層屬於哪個專案，"
                                      "不拿資料夾自己的專案標記（.git、_AIDocs、部位表）：刪掉整個專案資料夾不是在改那個專案的檔。"
                                      "上一層是專案就照它的規則；資料夾裡的單一檔照舊。cwd 這類「我在哪」的目錄不走這條。"
                                      "判定在 hooks/wg_overview.write_target_root。",
    "GREP_CONTENT_IS_READ": "Grep 工具 output_mode=content 且 path 是一個檔 → 算讀過該檔（部位證據 part_files_read）。",
    "BASH_COMMENT_LINES_STRIPPED": "Bash 指令裡行首 # 註解行先剝掉再認讀檔命令，且每一行行首都算指令開頭（宣告行放註解不讓同條 head 失效）。",
    "WORKTREE_NO_PUSH": "改檔所在 repo 是 git worktree（common-dir ≠ git-dir）或分支沒有 upstream → 同步閘不要求 push。",
    "SYNC_BLOCK_SKIPS_SYNCED": "Stop 底部的一般 sync block 先剔除已同步的改檔再判門檻：在 git／svn 工作區、status 乾淨、所在 git 根"
                               "沒有已 commit 未 push 的（WORKTREE_NO_PUSH 不要求 push 的也算）。查不了版控的照算未同步。"
                               "判法在 handlers/stop_sync.py 的 _synced_paths。",
    "SYNC_SKIPS_VANISHED_OUTSIDE_VCS": "Stop 底部的一般 sync block：改過的檔已不在、往上也找不到版控根（整個移除的 git worktree、刪掉的暫存目錄）"
                                       "→ 沒有任何東西可同步，不算未同步（stderr 列出）。檔還在而查不了版控的照 SYNC_BLOCK_SKIPS_SYNCED 算未同步；"
                                       "磁碟或網路分享根連不到、往上找版控根時出錯（斷線看起來也像不在）也照算未同步。"
                                       "判法在 handlers/stop_sync.py 的 _synced_paths。",
    "PROMPT_REOPENS_DONE": "送進新的一則話（UserPromptSubmit，同伴訊息、背景通知也算）時，phase 是 done（上一回合收尾或 SessionEnd 設的）"
                           "就改回 working、拿掉 SessionEnd 留的 ended_at，當場寫回 state（後面檢索、注入逾時被砍也不留舊的 done）；"
                           "syncing（同步進行中）、merged（轉址）不動。收尾的同步提醒與底部一般 sync block 都跳過 done，"
                           "不改回的話第一回合收得乾淨之後整個 session 都不再提醒。擋次照舊：同步提醒每 session 最多 "
                           "sync_reminder.max_reminders 次，底部一般 block 照 SYNC_BLOCK_NEW_ITEMS_ONLY。判法在 handlers/user_prompt_submit.py。",
    "SYNC_BLOCK_NEW_ITEMS_ONLY": "Stop 底部的一般 sync block（待記知識、文件漂移）：同一筆在前面的使用者回合擋過就不再擋，有新的一筆才擋；"
                                 "同一個使用者回合照舊（擋幾次歸 stop_gate_max_blocks 共用預算）。一筆＝待記知識的整段內容、文件漂移的"
                                 "來源→文件加記下的時間（解決後又漂移算新的）。擋過的記在 state.sync_block_shown（項目 → 第一次擋的回合記號＝開場時間＋"
                                 "使用者回合序號，開場重建 state 回合序號從頭算也不撞；只留還欠的），重建時連同同步提醒次數一起照搬；「還會擋」預覽用同一個判定，收尾檢核 (g) 已交代只免同步提醒、不免這段。"
                                 "判法在 handlers/stop_sync.py 的 _sync_block_keys／_sync_block_items。",
    "BLOCK_LISTS_LATER_GATES": "Stop 任一道閘擋下時，附一段照目前狀態預覽後面還會擋的閘（知識收割、收尾檢核、同步），讓模型一回合補齊。"
                               "只讀不寫：不動 state、不吃預算；後面的閘另有每回合一次、擋滿放行等條件，以真正擋下為準。"
                               "判成提醒的閘不列；知識收割看這次判欠會不會擋（HARVEST_AT_PHASE_DONE）。"
                               "判法在 handlers/stop.py 的 _later_gates。",
    "RUNTIME_DATA_NO_OVERVIEW": "路徑被 .gitignore 忽略、落在執行期資料目錄（workflow/state*、workflow/need-goal、Logs）、"
                                "或路徑含快取目錄（__pycache__、.pytest_cache、.mypy_cache、.ruff_cache；沒有 .gitignore 也算）"
                                "→ 是執行期資料，不算本專案程式（需求目標判改程式也用這一支判式）。",
    "BASH_READONLY_COUNTS_AS_READ": "Bash／PowerShell 唯讀讀檔指令（cat、head、tail、less、more、sed -n、grep -n、svn cat、git show、"
                                    "Get-Content…；一段裡每個路徑參數都算）執行成功後，字面路徑且是實檔的算讀過，與 Read 同效；"
                                    "Bash 沒加引號的 glob 照 cwd 展開成實檔再算（展不出東西不算）；`for V in 清單; do …\"$V\"…; done` 清單每項都是字面"
                                    "（沒加引號的 glob 照展開）、本體沒有 break／continue／exit／return 時逐項代進本體再認讀檔指令"
                                    "（lib/overview_hub.bash_for_bodies）；"
                                    "其他含變數（$）、清單含 $／$(…) 的迴圈、指令失敗（exit≠0）、檔不存在不算；echo／printf／ls／find 不是讀檔指令。",
    "BASH_UNREACHED_READ_NOT_COUNTED": "Bash 讀檔指令要在執行鏈上會跑到才算讀過（lib/overview_hub._bash_live_text，不做完整 shell 解析）："
                                       "照 ; 與換行切串、串內照 && ／|| 切段；|| 之後到串尾、判斷指令（false、test、[、[[、!、grep -q、"
                                       "command -v）接 && 之後到串尾、break／continue 開頭到 done、exit／return 開頭或串裡會跑到的"
                                       "exit／return 之後全部 → 不算。"
                                       "前段是一般指令的 && 後段照算（它失敗整條結束碼非零，交結束碼篩）；heredoc 內文原樣、不套這幾條。",
    "TEMP_REPO_COMMIT_EXEMPT": "git commit 落在暫存目錄（系統 TEMP／TMP、scratchpad、/tmp）下的 repo → 不要求版控口令。",
    "TEMP_COPY_NOT_PROJECT": "寫入目標或跑的腳本在暫存目錄下 → 不當專案：不找部位表、不查唯讀路徑。",
    "RED_WHILE_REVERTED": "跑紅時，受測根裡有本 session 改過的程式檔內容等於非 HEAD 的已提交版本（退回舊碼反證）→ 刻意紅：不算失敗、不計重試。",
    "RETRY_COUNTS_RERUN_CYCLES": "重試只數「同一組測試上次跑之後碼有改過、再跑仍紅」的輪數：兩次重跑之間不論改幾次、幾個檔只算一輪；"
                                 "紅之後第一次重跑就綠＝0；第一次跑別組紅不算；plan 與 direct 同門檻，兩輪升級 FixEscalation；"
                                 "刻意紅、只改計畫類檔不算。不猜改檔為了哪一組，同時修多組時沒改到的那組也算（已知限制）。",
    "GREEN_SAME_CASE_CLEARS": "跑綠的指令點名與某筆紅測同一個案例檔 → 那筆紅測清掉（不限 pytest、不看指令前綴）。",
    "GREEN_NARROWED_KEEPS_UNCOVERED_RED":"綠的範圍有篩選（節點 id、-k、-m、Jest -t）時，紅掉的案例都在綠點名的節點裡才清那筆紅；"
                                          "判不了（-k 運算式、輸出沒列案例）照留，同一個篩選指令重跑除外。沒篩選照既有清帳規則。",
    "GREEN_CLEARS_ONLY_CASES_IT_RAN": "綠只清它真的跑到的紅案：綠點名了整檔或節點（沒 -k／-m 這類篩選）時，紅測摘要逐支列出的失敗"
                                      "（FAILED／ERROR 節點行）在綠點名的檔或節點裡才算跑到；全跑到才清整筆，只跑到一部分就把跑到的那幾支"
                                      "從那筆紅拿掉（cleared_units）、其餘照留；紅的輸出沒列案例時，紅點名的案例檔都在綠點名的檔裡才清。"
                                      "綠沒點名檔也沒篩選＝跑整套，照既有清帳規則；有篩選照 GREEN_NARROWED_KEEPS_UNCOVERED_RED。"
                                      "點名的範圍含目錄（選項的值不算）；同一組點名重跑全清。紅那一面：新的一次紅完整列出失敗"
                                      "（列出的支數等於結算 failed＋error）時，舊紅裡這次也跑到的那幾支以這次為準（還紅的這次照列）；"
                                      "輸出截斷或沒列的紅不動舊紅。",
    "RED_SCOPE_FROM_FULL_COMMAND": "紅測的範圍從整條指令解析、不用只存前 200 字的 cmd（handlers/post_tool_use_verify._test_scope）：記紅時存每段測試子命令"
                                   "與它前面的換目錄（test_scope.steps，跟指令多長無關、不截斷）；判綠涵不涵蓋、紅取不取代舊紅、是不是重跑同一組，"
                                   "兩邊都用解析後的目標比。認不出測試子命令＝判不出目標（舊條目 cmd 剛好 200 字也算）：不拿片段當路徑、留帳"
                                   " guard-testfail_scope，只認原樣重跑或列得出名字的紅被跑到；擋訊息（handlers/stop_testfail._rerun_scope）對看不出是哪一支的紅"
                                   "列出解析出的每段照抄重跑，判不出或太長就給「原指令完整照跑或跑整套」。",
    "CODING_TURN_ONLY": "寫碼守門的每回合守門（退避偵測、退縮閘、收尾檢核、hook 計時帳）只在寫碼回合跑"
                        "（wg_core.coding_turn）：這個使用者回合已經改了程式檔或有判不出目標的寫入；"
                        "prompt 的關鍵字意圖不當開關。寫碼守門關時也跑的處理（記憶注入、收割）照舊每回合跑；coding_guard.coding_turn_only=false 退回每回合都跑。",
    "GATE_SELF_ERROR": "閘自己判定時出錯（例外、設定讀不到），不讓 AI 一直付代價：收尾閘（有擋次預算）同一個使用者回合因這個錯"
                       "擋 1 次後放行；工具前閘（出錯時常讀不到 state、無從計次）直接放行。兩者都要 stderr 一行＋guard log 記一筆"
                       " event=error（閘名、錯誤種類與訊息）。判法在 gate_self_error_verdict。",
    "GATE_DENY_CAP": "工具前閘的擋次上限：同一個使用者回合、同一道閘、同一件缺件，擋滿 cap 則回覆（呼叫端明寫；怎麼數則見 "
                     "DENY_CAP_PER_REPLY）後下一則放行並留帳，換使用者回合歸零（判法 wg_core.deny_cap）。目前用它的是驗證批次閘"
                     "（cap=1，VERIFY_BATCH_BLOCK_ONCE_PER_TURN）與病形閘（cap=1，SMELL_GATE_ONCE_PER_TURN）。"
                     "舊稱 DECL_GATE_DENY_CAP、LOCATE_DENY_CAP 併入本條。",
    "DENY_CAP_PER_REPLY": "擋次上限照「則」數，不照工具呼叫數：同一則回覆裡平行送出的呼叫是送出前就決定好的，AI 還沒看到第一則擋訊息。"
                          "同一件缺件在同一則裡只算一次，那一則的其他呼叫照第一次的結果（擋就照擋）、不加次數；下一則回覆的呼叫才加。"
                          "哪一則＝這次呼叫之前最後一則 assistant 的 message.id（同 CHAIN_SAME_BATCH，lib/chain_store.batch_of）。"
                          "判不出是哪一則（子代理、transcript 讀不到、沒有 message.id）照每個呼叫算，留帳 guard-deny_cap event=batch_unknown。",
    "NONINTERACTIVE_RELEASE_AT_BUDGET": "沒有人能回答放行詢問（headless／SDK 主 session、背景 session、子代理）：等值證法照預算擋，"
                                        "擋滿就放行並留帳（event=noninteractive_released），不叫它問、不擋到底；擋訊息不說「不能放行」"
                                        "（判法 wg_release.non_interactive_reason）。",
    "ORDER_UNTIL_PUSH": "版控口令（上GIT 等）在該批作業 push 完、或使用者打字開新回合之前持續有效（寫碼守門開時；寫碼守門關照舊："
                        "commit 過就用掉）。只 commit、背景通知開的續跑回合、收尾閘逼出的補修 commit 都不讓它失效；"
                        "續跑回合裡使用者打的第一則字算新回合、口令失效；使用者自己的回合還沒結束時排隊補打的話照舊追加。"
                        "push 完成＝Bash／PowerShell 指令有一段子命令真的是 git push（不帶 --dry-run／-n）"
                        "或 svn commit，對應結果沒標錯；收尾與口令閘判口令前都補掃 transcript。"
                        "子代理的推送不在主 transcript：跑成功時由 PostToolUse 記（note_push_ran），一樣算這批 push 完。"
                        "判法在 handlers/ups_gates（order_spent）。",
    "RELOAD_ADVICE_MCP_EDITS_ONLY": "本 session（主 session＋子代理）"
                                    "沒改過路徑含 tools/workflow-guardian-mcp/ 的檔（哪一份工作樹都算），"
                                    "就不判 Reload 建議、不列程序表（RELOAD_ADVICE_ALREADY_LOADED 不查）。",
    "DEFERRAL_COVERS_EVASION_SENTENCE": "退縮閘這次擋下的那一句，若這次收尾新記的退避旗標命中的詞就在那一句裡，"
                                        "就拿掉旗標（留帳 evasion event=covered_by_deferral；退避事件照留給收尾檢核對照），"
                                        "下一則使用者訊息不再為同一句追問；不是同一句的旗標照留（寫碼守門開時；寫碼守門關照舊）。",
    "AEC_FOLLOWUPS_EMPTY": "收尾檢核 (k) 追蹤項是空字串（「無」才收）：PostToolUse 回告模型、報告標 k_missing"
                           "（handlers/post_tool_use._aec_followups_field）。",
    "CLOSING_RITUAL_SWITCHES": "收尾儀式各有開關，關掉就不擋收尾：aec.scan_report_gate=false → 沒交收尾檢核不擋；atom_audit.enabled=false → "
                               "卡片表態不擋。兩個開關沒設＝照擋。",
    "RELOAD_ADVICE_ALREADY_LOADED": "收尾文字叫使用者 Reload Window（重新載入視窗）→ 查這個 session 的工具服務程序（每個 session 的 claude"
                                    "程序底下各有自己的服務；找不到所屬 claude 程序就看全機）啟動時載入的程式版本：全部有紀錄、心跳 3 分鐘內、"
                                    "不舊於磁碟上的版本 → 這個建議多餘，每個使用者回合擋一次並附兩邊版本；列不出、讀不到、有服務沒紀錄或心跳過期、"
                                    "有任何一個還是舊的 → 放行；AI 寫明「重載原因：…」（程式更新以外的理由）照它的判斷。依據是程序樹與服務自己"
                                    "記的版本，不是 session 名稱（Claude Code 沒寫進文件的命名行為）；「有沒有叫人重載」用字詞找，只當觸發點。",
    # G6 階段 5：其餘固定規則改交 AI 判（字詞表與門檻只篩候選，判斷由 AI 宣告附理由、程式只核對有沒有理由並留帳）
    "EXTRACT_VETO_NEEDS_JUDGMENT": "決策萃取已寫成卡（confirmed_extractions）之後，使用者下一則含「否／不要記／別記／取消記憶」不再整批丟掉通知："
                                   "通知照送，另問 AI「這句是不是在否決剛記的那條」；是 → AI 用 atom_retire 撤那張卡並寫"
                                   "「否決記憶｜是：<理由>」；只是句子裡剛好有這個字（是否、否則）→「否決記憶｜不是：<理由>」；"
                                   "兩種都留帳（guard-extract_veto event=judged），沒回留 undeclared、不自動撤。",
    "CONFLICT_DECLARED_BY_AI": "寫入時衝突偵測（memory-conflict-detector write-check）的相似度門檻與本地模型標籤只篩候選：判 CONTRADICT（複驗一致）"
                               "或 EXTEND 且相似度 ≥ 門檻的候選不再自動擋寫或改道待審，atom_write 回「衝突待宣告（這次不寫檔）」列候選；"
                               "AI 帶 conflict=[{of, verdict: conflict|not_conflict, why}] 重送，要宣告的是這次向量前幾名的候選"
                               "（不同層同名寫 <layer>:<卡名>）、why 要有文字，多寫的略過不算錯："
                               "任一 conflict → 照舊落待審報告不寫 shared；全部 not_conflict → 照寫；兩種都留帳（guard-conflict_declared）。"
                               "拉取稽核本地模型沒判出結果（ERROR）時，相似度高只標候選、不標衝突。",
    "PROJECT_LITERAL_IS_HINT": "realm 閘（scope=global／org 寫入）的字面「此專案／本專案／這個專案／這專案」只是提示：命中的只有這類字樣時，"
                               "AI 帶 scope_reason（一句：為什麼這段是跨專案的，例如在講這個詞本身）→ 照寫、留帳（guard-realm_declared）；"
                               "沒帶 → 照擋並說明可宣告。專案專名、專案路徑、已登記專案名是查得到的事實，照擋、宣告不放。",
    "STATE_RMW_LOCKED": "同一個 session 的 hook 行程（同一則回覆的平行工具呼叫、共用 session_id 的子代理）讀改寫 state 要排隊："
                        "dispatcher 開 hook 模式（wg_core.begin_state_rmw），第一次讀某個 session 的 state 就拿它的鎖（state-<sid>.lock）、"
                        "握到 handler 結束，讀→改→寫整段在鎖裡，序號（event_seq）也在鎖裡配。等鎖最多等到 hook 上限的一半（起點＝行程建立）；"
                        "等不到不無鎖寫、不整份覆蓋：照讀沒上鎖的那份讓閘照判，寫回改留待併帳（state-<sid>.<時間>-<pid>.pending，只記跟這支行程的"
                        "基準比改了哪些鍵；同一支再寫只記之後的變動），stderr 與 Logs/guard-state_lock.jsonl 留訊號；換檔失敗也改留待併帳。"
                        "子規則 STATE_PENDING_MERGED：下一支拿到鎖的行程讀 state 前把待併帳照欄位分型併回（集合取聯集、業務鍵紀錄逐筆併、累加計數"
                        "兩邊都沒歸零才相加、回合與序號取大、時間取新、分版本整組新的勝、整組綁定的與判不出的留磁碟那份並記下），併過的帳名跟合併"
                        "結果同一次寫進 state（_state_pending_applied），刪不掉的下次跳過再刪，不套兩次。讀到檔不在＝讀到空 state：留的帳逐欄合併、"
                        "不當整份換掉；fallback 重建的 state 不蓋掉已存在的檔。沒進 hook 模式的寫者寫回時才拿鎖，鎖裡發現檔跟自己的基準比被換過"
                        "也照同一套三方合併。判定在 hooks/wg_core（state 讀寫段）。",
}


class Verdict(NamedTuple):
    rule: str                        # RULES 的鍵
    owed: bool                       # 照這條規則還欠不欠（要擋＝True）
    why: str                         # 一句現象（擋訊息與 stderr 原樣印）
    evidence: Tuple[str, ...] = ()   # 一行一證據


def canon_path(path: Any) -> str:
    """SAME_FILE：比對用的路徑鍵。先消掉 `.`／`..`，再統一斜線、去尾斜線、轉小寫（Windows 檔名不分大小寫）。"""
    return os.path.normpath(str(path)).replace("\\", "/").rstrip("/").lower()


def user_turn(state: Dict[str, Any], turn_seq: int) -> int:
    """TURN_SINCE_USER_PROMPT：本回合的起點＝使用者本人打字開的那一回合（ups_gates.track_turn_prompts 記的 turn_prompts_seq，
    與 turn_seq 同一套編號）。舊 state 沒有這個欄位才用 turn_seq。"""
    v = state.get("turn_prompts_seq")
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else int(turn_seq)


def in_turn(t: Any, turn_seq: int, since: Optional[int] = None) -> bool:
    """TURN_SINCE_USER_PROMPT：turn_seq 值 t 落在本回合。since＝user_turn 給了就是 since ≤ t ≤ turn_seq；沒給只認 t == turn_seq
    （只給舊呼叫端與單元案用）。t 不是整數 → 不算。"""
    try:
        t = int(t)
    except (TypeError, ValueError):
        return False
    return (min(int(since), int(turn_seq)) <= t <= int(turn_seq)) if since is not None else t == int(turn_seq)


def turn_start(user_since: int, session_key: str, own_mods: Iterable[Any] = (), own_receipts: Iterable[Any] = ()) -> int:
    """TURN_SINCE_USER_PROMPT 的起點。主 session＝user_since。子代理（session_key 帶 `#agent:`）這一趟可能跨好幾個使用者回合
    （背景子代理），本回合從它自己最早一筆改檔或收據算起，和 user_since 取早的那個。"""
    if "#agent:" not in str(session_key):
        return int(user_since)
    turns = []
    for rec in [*(own_mods or []), *(own_receipts or [])]:
        t = rec.get("turn_seq") if isinstance(rec, dict) else None
        if isinstance(t, int) and not isinstance(t, bool):
            turns.append(t)
    return min([int(user_since), *turns])


def in_user_turn(t: Any, state: Dict[str, Any], turn_seq: Optional[int] = None) -> bool:
    """TURN_SINCE_USER_PROMPT：呼叫端只有 state 時用（turn_seq 沒給就拿 state 的）。"""
    now = int(state.get("turn_seq", 0)) if turn_seq is None else int(turn_seq)
    return in_turn(t, now, user_turn(state, now))


def gate_self_error_verdict(gate: str, stage: str, error: str, blocked_this_turn: bool = False) -> Verdict:
    """GATE_SELF_ERROR：gate＝閘名；stage＝"stop"（收尾閘，有擋次預算）或 "tool"（工具前閘）；error＝錯誤種類與訊息；
    blocked_this_turn＝收尾閘這個使用者回合已因自己出錯擋過一次。owed＝這次要擋。記 stderr 與 guard log 由呼叫端做。"""
    if stage == "stop" and not blocked_this_turn:
        return Verdict("GATE_SELF_ERROR", True, i18n.t("hook.release_rules.gate_self_error", gate=gate), (error[:200],))
    why = i18n.t("hook.release_rules.gate_self_error_tool", gate=gate) if stage == "tool" else i18n.t("hook.release_rules.gate_self_error_released", gate=gate)
    return Verdict("GATE_SELF_ERROR", False, why, (error[:200],))


# ─── 擋訊息格式（契約） ───────────────────────────────────────────────────────
HIT_PREFIX = "✗ "
_HIT_RE = lazy_re(r"^\s*✗ \(([^)]+)\) ([A-Z][A-Z0-9_]*)[：:]")


def format_hit(letter: str, v: Verdict) -> str:
    """`✗ (<字母>) <規則名>：<一句現象>｜證據：<一行一證據>`（文字走語言表）。沒有證據就印 why 當唯一一行證據。"""
    ev = list(v.evidence) or [v.why]
    return i18n.t("hook.release_rules.hit_row", prefix=HIT_PREFIX, letter=letter, rule=v.rule, why=v.why,
                  evidence=i18n.t("hook.release_rules.semi_sep").join(ev))


def parse_hits(text: str) -> List[str]:
    """擋訊息裡每一條 `✗ (<字母>) <規則名>：` 的字母（保序、去重）。預算與擋滿訊息用它知道這次擋了哪幾條。"""
    out: List[str] = []
    for ln in str(text or "").splitlines():
        m = _HIT_RE.match(ln)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def parse_hit_rules(text: str) -> List[Tuple[str, str]]:
    """擋訊息裡 (字母, 規則名) 清單（擋滿訊息列全部條目用）。"""
    out: List[Tuple[str, str]] = []
    for ln in str(text or "").splitlines():
        m = _HIT_RE.match(ln)
        if m and (m.group(1), m.group(2)) not in out:
            out.append((m.group(1), m.group(2)))
    return out


# ─── BLOCK_BUDGET_SHARED ────────────────────────────────────────────────────

def budget_counts(rec: Any, uturn: int) -> Dict[str, int]:
    """擋次預算紀錄（等值閘存在 state equivalence_gate[sid]["budget"]） → 本使用者回合每條規則擋過幾次。換了回合 → 全部從 0 起。
    升級前的舊格式（只有整場一個 count）保守承接成每條規則都已擋 count 次（鍵 "*"），不因升級多放兩次。"""
    if not isinstance(rec, dict) or int(rec.get("turn", -1)) != int(uturn):
        return {}
    counts = rec.get("counts")
    if isinstance(counts, dict):
        return {str(k): int(v) for k, v in counts.items()}
    legacy = int(rec.get("count", 0) or 0)
    return {"*": legacy} if legacy else {}


def _count_of(counts: Dict[str, int], letter: str) -> int:
    return int(counts.get(letter, counts.get("*", 0)))


def budget_exhausted(rec: Any, uturn: int, max_blocks: int, letters: Iterable[str]) -> List[str]:
    """這次命中的字母裡，哪幾條在本回合已經擋滿（count ≥ max）。空清單＝還沒擋滿。"""
    counts = budget_counts(rec, uturn)
    return [l for l in letters if _count_of(counts, l) >= int(max_blocks)]


def budget_tick(rec: Any, uturn: int, letters: Iterable[str]) -> Dict[str, Any]:
    """擋了一次：命中的每條規則各 +1，回新紀錄 {"turn", "counts", "count"}；count 欄＝最大值（舊讀取端相容）。"""
    counts = budget_counts(rec, uturn)
    for l in letters:
        counts[l] = _count_of(counts, l) + 1
    real = [v for k, v in counts.items() if k != "*"] or list(counts.values())
    return {"turn": int(uturn), "counts": counts, "count": max(real) if real else 0}


def exhausted_summary(code_text: str) -> str:
    """擋滿訊息的摘要：列出全部命中條目「✗ (eq) RULE；✗ (hot) RULE」，不只第一行。"""
    pairs = parse_hit_rules(code_text)
    if pairs:
        return i18n.t("hook.release_rules.semi_sep").join(f"{HIT_PREFIX}({l}) {r}" for l, r in pairs)
    lines = [ln.strip() for ln in str(code_text or "").splitlines() if ln.strip()]
    return lines[1] if len(lines) > 1 else (lines[0] if lines else "")


# ─── 只改註解（連鎖斷路器 hooks/wg_chain 判「改到檔」用） ─────────────────────────

def _strip_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
                    and isinstance(body[0].value.value, str):
                node.body = body[1:] or [ast.Pass()]
    return tree


def code_shape(src: str) -> Optional[str]:
    """Python 原始碼去掉註解、docstring、空白、行號後的形狀（ast.dump）；解析不了回 None。"""
    try:
        tree = ast.parse(str(src))
    except (SyntaxError, ValueError, RecursionError):
        return None
    return ast.dump(_strip_docstrings(tree), annotate_fields=True, include_attributes=False)


def comment_only_change(old_src: Optional[str], new_src: Optional[str], path: str = "x.py") -> Optional[bool]:
    """True＝只改了註解／docstring／空白；False＝改到程式；None＝判不了（非 .py、任一邊解析不了、基準缺）。"""
    if old_src is None or new_src is None or not str(path).lower().endswith((".py", ".pyw")):
        return None
    a, b = code_shape(old_src), code_shape(new_src)
    if a is None or b is None:
        return None
    return a == b


# ─── INLINE_PY_READONLY ─────────────────────────────────────────────────────
_WRITE_MODE_RE = lazy_re(r"[wax+]")
_DENY_MODULES = frozenset({"subprocess", "shutil", "tempfile", "sqlite3", "shelve", "dbm", "zipfile", "tarfile", "ctypes",
                           "importlib", "runpy", "code", "socket", "multiprocessing", "threading", "pty", "signal"})
_DENY_ATTRS = frozenset({"remove", "unlink", "rename", "renames", "replace", "rmdir", "removedirs", "makedirs", "mkdir",
                         "write", "write_text", "write_bytes", "writelines", "touch", "copy", "copy2", "copyfile", "copytree",
                         "copymode", "copystat", "move", "rmtree", "system", "popen", "run", "call", "check_call",
                         "check_output", "Popen", "chmod", "chown", "truncate", "symlink", "link", "fdopen", "startfile",
                         "execv", "execl", "execvp", "execve", "spawnl", "spawnv", "kill", "putenv", "unsetenv",
                         "setattr", "delattr", "dump", "save", "to_csv", "to_json", "to_excel", "to_pickle", "mknod"})
_DENY_NAMES = frozenset({"exec", "eval", "compile", "__import__", "globals", "locals", "vars", "getattr", "setattr", "delattr",
                         "breakpoint", "input", "open", "__builtins__", "memoryview"})
_ALLOW_WRITE_CHAINS = frozenset({"sys.stdout.write", "sys.stderr.write", "sys.stdout.writelines", "sys.stderr.writelines",
                                 "sys.stdout.flush", "sys.stderr.flush"})
# 這些名字只准當「呼叫的那個函式」直接出現：拿去指派、當參數、放進容器（f = open；[open][0]('x','w')）都是別名，判不了 → 擋
_ALIAS_SENSITIVE = _DENY_NAMES | {"open"}


def _attr_chain(node: ast.AST) -> str:
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif isinstance(node, ast.Call):
        parts.append("(call)")
    return ".".join(reversed(parts))


def _open_mode(call: ast.Call) -> Optional[str]:
    """open(...) 的 mode：位置第 2 參或 mode= 關鍵字；是字串常數回字串；沒給回 "r"；不是常數回 None（判不了）。"""
    mode_node = call.args[1] if len(call.args) >= 2 else None
    for kw in call.keywords:
        if kw.arg == "mode":
            mode_node = kw.value
        elif kw.arg is None:
            return None            # **kwargs 展開：判不了
    if mode_node is None:
        return "r"
    if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
        return mode_node.value
    return None


def inline_python_verdict(code: str) -> Verdict:
    """INLINE_PY_READONLY：owed=False＝只讀、放行；owed=True＝有寫入可能或判不了、照擋。why 說第一個被擋的原因。"""
    try:
        tree = ast.parse(str(code or ""))
    except (SyntaxError, ValueError, RecursionError) as e:
        return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_unparsable", error=type(e).__name__), (str(code)[:60],))
    call_funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    # import … as 取別名照判：寫入靠呼叫鏈尾的名字判（o.remove 一樣抓得到），別名只拿來認出 builtins 的動態執行
    aliases = {a.asname: a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names if a.asname}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else [str(node.module or "").split(".")[0]]
            bad = [n for n in names if n in _DENY_MODULES]
            if bad:
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_import_denied", module=bad[0]), (f"import {bad[0]}",))
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_import_star"), (ast.dump(node)[:60],))
            if isinstance(node, ast.ImportFrom) and any(a.name in _DENY_ATTRS or a.name in _DENY_NAMES for a in node.names):
                bad = next(a.name for a in node.names if a.name in _DENY_ATTRS or a.name in _DENY_NAMES)
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_import_from_denied", name=bad), (bad,))
        elif isinstance(node, ast.Name) and id(node) not in call_funcs and node.id in _ALIAS_SENSITIVE:
            return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_name_as_value", name=node.id), (node.id,))
        elif isinstance(node, ast.Attribute) and id(node) not in call_funcs and node.attr in _DENY_ATTRS:
            return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_attr_as_value", name=_attr_chain(node)), (_attr_chain(node),))
        elif isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_defines"), (type(node).__name__,))
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, (ast.Name, ast.Attribute)):
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_unnamed_call"), (ast.dump(node.func)[:60],))
            chain = _attr_chain(node.func)              # `Path('a').read_text()`、`open('a').read()` 這類在呼叫結果上取屬性：看葉子名
            leaf = chain.rsplit(".", 1)[-1]
            if leaf == "open":
                mode = _open_mode(node)
                if mode is None:
                    return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_open_mode_unknown"), (chain,))
                if _WRITE_MODE_RE.search(mode):
                    return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_open_writes", mode=mode), (chain,))
                if chain in ("os.open",):
                    return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_os_open_flags"), (chain,))
                continue
            if chain in _ALLOW_WRITE_CHAINS:
                continue
            root = chain.split(".", 1)[0]
            if "." in chain and aliases.get(root, root) in ("builtins", "__builtins__") and leaf in _DENY_NAMES:
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_call_dynamic", name=chain), (chain,))
            if leaf in _DENY_ATTRS and "." in chain:
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_call_destructive", name=chain), (chain,))
            if isinstance(node.func, ast.Name) and node.func.id in _DENY_NAMES:
                return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_call_dynamic", name=node.func.id), (node.func.id,))
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                chain = _attr_chain(t)
                if chain in ("sys.stdout", "sys.stderr") or chain.startswith("os.environ"):
                    continue
                if isinstance(t, ast.Subscript) and _attr_chain(t.value).startswith("os.environ"):
                    continue
                if chain.startswith("sys.") or chain.startswith("os."):
                    return Verdict("INLINE_PY_READONLY", True, i18n.t("hook.release_rules.inline_py_assigns", name=chain), (chain,))
    return Verdict("INLINE_PY_READONLY", False, i18n.t("hook.release_rules.inline_py_readonly"), (str(code)[:60],))


# ─── GIT_READONLY_SUBCMD ────────────────────────────────────────────────────
_GIT_READONLY_SUBS = frozenset({"show", "hash-object", "rev-parse", "diff", "log", "status", "ls-files", "cat-file",
                                "ls-tree", "rev-list", "blame", "describe", "branch", "remote", "worktree", "config",
                                "for-each-ref", "name-rev", "merge-base", "shortlog", "grep", "check-ignore", "var", "tag"})
_GIT_WRITE_FLAGS = {"hash-object": ("-w",),
                    "branch": ("-m", "-M", "-d", "-D", "-c", "-C", "--move", "--delete", "--copy", "-f", "--force", "-u", "--set-upstream-to",
                               "--unset-upstream", "--edit-description"),
                    "remote": ("add", "remove", "rm", "rename", "set-url", "set-head", "set-branches", "prune", "update"),
                    "worktree": ("add", "remove", "move", "prune", "lock", "unlock", "repair"),
                    "config": ("--unset", "--add", "--replace-all", "--edit", "-e", "--unset-all", "--remove-section", "--rename-section"),
                    "tag": ("-a", "-d", "-f", "-m", "-s", "-u", "--delete", "--force"),
                    # 唯讀子命令也有會寫檔的選項
                    "diff": ("--output", "-o"), "log": ("--output", "-o"), "show": ("--output", "-o"), "shortlog": ("--output", "-o"),
                    "grep": ("--output", "-O", "--open-files-in-pager")}
_GIT_OUTPUT_OPT = "--output"       # 每個唯讀子命令都認得的寫檔選項
# 規則 SHELL_KEYWORD_PREFIX_STRIPPED：段首這些字是 shell 語法，後面才是命令（for／while 迴圈本體、if 分支、{ } 群組）
SHELL_PREFIX_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{"})
_GIT_GLOBAL_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix", "--config-env"})


_SEG_BREAKS = frozenset(";&|\n")


def _unquoted_pieces(raw: str) -> Optional[List[str]]:
    """引號外的 ; & | 換行切開（單引號裡什麼都照字面；雙引號裡與引號外 \\ 跳脫下一個字）；引號到最後沒收回 None。"""
    pieces: List[str] = []
    buf: List[str] = []
    quote = ""
    i = 0
    while i < len(raw):
        c = raw[i]
        i += 1
        if c == "\\" and quote != "'" and i < len(raw):
            buf += [c, raw[i]]
            i += 1
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c in _SEG_BREAKS:
            pieces.append("".join(buf))
            buf = []
            continue
        buf.append(c)
    return None if quote else pieces + ["".join(buf)]


def _shlex_segments(raw: str) -> Optional[List[List[str]]]:
    """指令切段：按引號外的換行與 && || ; | & 切（shlex 會把換行當空白吞掉，第二行的 reset 會被當成第一行 status 的參數），
    每段再用 shlex 斷字。規則 SEGMENTS_SPLIT_LIKE_SHELL：引號裡的換行與 ; & | 都不是段界（`python -c "…多行…"`、
    `echo ";&" git reset` 整段是 echo 的參數），引號到最後沒收才回 None；分隔符黏在字上（`a; do`、`x&&git`）也切。
    段首的 shell 保留字（do、then、{…）剝掉（SHELL_KEYWORD_PREFIX_STRIPPED）。"""
    pieces = _unquoted_pieces(raw)
    if pieces is None:
        return None
    segs: List[List[str]] = []
    for piece in pieces:
        try:
            tokens = shlex.split(piece, posix=True)
        except ValueError:
            return None
        while tokens and tokens[0] in SHELL_PREFIX_KEYWORDS:
            tokens.pop(0)
        if tokens:                       # && 與 || 之間、只有保留字的段是空的
            segs.append(tokens)
    return segs


def _git_segments_readonly(command: str, segments: Optional[Sequence[Sequence[str]]] = None) -> Tuple[bool, List[str]]:
    """每個以 git 開頭的指令段是不是唯讀子命令。回 (全唯讀, 證據)。segments 沒給：整條指令自己切段（_shlex_segments），
    每段 git 都判；給了（跨層閘從掃描器挑出 repo 在根層的 git 段，每段是 git 後面的參數）只判那幾段。
    引號不完整、含命令替換（$( 或反引號）→ 判不了，當不唯讀。一段 git 開頭的都沒有 → (False, [])。"""
    raw = str(command or "").replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"\$\(|`", raw):
        return False, [i18n.t("hook.release_rules.git_ro_cmd_subst")]
    segs = [["git", *s] for s in segments] if segments is not None else _shlex_segments(raw)
    if segs is None:
        return False, [i18n.t("hook.release_rules.git_ro_unbalanced_quote")]
    evidence: List[str] = []
    seen_git = False
    for seg in segs:
        if not seg:
            continue
        name = seg[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
        if name.endswith(".exe"):
            name = name[:-4]
        if name != "git":
            continue
        seen_git = True
        i = 1
        while i < len(seg) and seg[i].startswith("-"):
            if seg[i] in _GIT_GLOBAL_VALUE_OPTS:
                i += 2
            else:
                i += 1
        if i >= len(seg):
            return False, evidence + [i18n.t("hook.release_rules.git_ro_no_subcommand")]
        sub = seg[i].lower()
        rest = seg[i + 1:]
        if sub not in _GIT_READONLY_SUBS:
            return False, evidence + [i18n.t("hook.release_rules.git_ro_not_readonly_sub", sub=sub)]
        for flag in (*_GIT_WRITE_FLAGS.get(sub, ()), _GIT_OUTPUT_OPT):
            if flag in rest or any(r.startswith(flag + "=") for r in rest if flag.startswith("--")) \
                    or (not flag.startswith("--") and len(flag) == 2 and any(r.startswith(flag) and len(r) > 2 and not r.startswith("--") for r in rest)):
                return False, evidence + [i18n.t("hook.release_rules.git_ro_writes_flag", sub=sub, flag=flag)]
        if sub == "config" and not any(r in ("--get", "--get-all", "--list", "-l", "--get-regexp") for r in rest):
            return False, evidence + [i18n.t("hook.release_rules.git_ro_config_set")]
        evidence.append(i18n.t("hook.release_rules.git_ro_sub_readonly", sub=sub))
    return seen_git, evidence


def git_readonly_verdict(command: str, root_write_targets: Sequence[str],
                         git_segments: Optional[Sequence[Sequence[str]]] = None, stray_git: str = "") -> Verdict:
    """GIT_READONLY_SUBCMD：owed=False＝放行（每段 git 都唯讀、且寫入目標沒有落在根層）；owed=True＝照擋。
    root_write_targets 裡 UNKNOWN 開頭的是算不出的目標（擋訊息照實說算不出，不說落在根層）。
    git_segments：要判的 git 段（git 後的參數）；None＝整條指令每段 git 都判；[]＝git 都在別的 repo 跑，不用判。
    stray_git：整條判時，第一個有 git 字樣、段首卻不是 git 的段（eval、bash -c、xargs、管給 sh 的 echo…；呼叫端算）。
    它、或整條找不到 git 開頭的段 → 照擋，說認不出是哪一段在叫 git，證據是那一段（不是「不是全唯讀」、也不是指令開頭）。"""
    if root_write_targets:
        known = [t for t in root_write_targets if not str(t).startswith("UNKNOWN")]
        why = i18n.t("hook.release_rules.git_ro_root_target") if known else i18n.t("hook.release_rules.git_ro_unknown_target")
        return Verdict("GIT_READONLY_SUBCMD", True, why, tuple(str(t)[:80] for t in root_write_targets[:3]))
    if git_segments is not None and not git_segments:
        return Verdict("GIT_READONLY_SUBCMD", False, i18n.t("hook.release_rules.git_readonly_elsewhere"),
                       (i18n.t("hook.release_rules.git_readonly_none_in_root"),))
    ok, ev = _git_segments_readonly(command, git_segments)
    if not ok and ev:
        return Verdict("GIT_READONLY_SUBCMD", True, i18n.t("hook.release_rules.git_readonly_not_all"), tuple(ev[-2:]))
    if stray_git or not ok:                  # not ok 又沒證據＝整條沒有 git 開頭的段
        return Verdict("GIT_READONLY_SUBCMD", True, i18n.t("hook.release_rules.git_word_unattributed"),
                       ((stray_git or str(command))[:60],))
    return Verdict("GIT_READONLY_SUBCMD", False, i18n.t("hook.release_rules.git_readonly_all"), tuple(ev[:4]))


# ─── GREP_CONTENT_IS_READ ／ BASH_COMMENT_LINES_STRIPPED ────────────────────

def grep_read_paths(tool_input: Dict[str, Any], is_file: Any = os.path.isfile) -> List[str]:
    """GREP_CONTENT_IS_READ：Grep 工具 output_mode=content 且 path 指到一個檔 → [path]；其他（目錄、files_with_matches、count）→ []。
    is_file 可注入（案例用）。"""
    if str((tool_input or {}).get("output_mode") or "") != "content":
        return []
    p = str((tool_input or {}).get("path") or "")
    return [p] if p and is_file(p) else []


def strip_comment_lines(command: str) -> str:
    """BASH_COMMENT_LINES_STRIPPED：去掉行首（可有空白）以 # 開頭的整行，其餘原樣；接續行（上一行以 \\ 結尾）不算註解。"""
    out: List[str] = []
    cont = False
    for ln in str(command or "").splitlines():
        if not cont and ln.lstrip().startswith("#"):
            continue
        out.append(ln)
        cont = ln.rstrip().endswith("\\")
    return "\n".join(out)


# ─── WORKTREE_NO_PUSH ───────────────────────────────────────────────────────

def is_worktree_checkout(git_dir: Optional[str], common_dir: Optional[str]) -> bool:
    """`git rev-parse --git-dir` 與 `--git-common-dir` 不同＝這個 checkout 是 worktree。任一拿不到 → False（判不了當主工作樹）。"""
    if not git_dir or not common_dir:
        return False
    return canon_path(git_dir) != canon_path(common_dir)


def push_required_verdict(root: str, is_worktree: bool, has_upstream: bool) -> Verdict:
    """WORKTREE_NO_PUSH：owed=True＝要求 push；worktree 或沒 upstream → False。"""
    if is_worktree:
        return Verdict("WORKTREE_NO_PUSH", False, i18n.t("hook.release_rules.push_worktree", root=root),
                       ("git-dir ≠ git-common-dir",))
    if not has_upstream:
        return Verdict("WORKTREE_NO_PUSH", False, i18n.t("hook.release_rules.push_no_upstream", root=root), (i18n.t("hook.release_rules.push_upstream_unresolved"),))
    return Verdict("WORKTREE_NO_PUSH", True, i18n.t("hook.release_rules.push_main_tree", root=root), ("git-dir == git-common-dir", i18n.t("hook.release_rules.push_upstream_exists")))


# ─── RUNTIME_DATA_NO_OVERVIEW ───────────────────────────────────────────────
RUNTIME_DATA_DIRS: Tuple[str, ...] = ("workflow/state", "workflow/need-goal", "workflow/verify-ledger", "workflow/dpm-done",
                                      "workflow/acceptance-spec", "workflow/aec-report", "Logs")
# 工具自己生的快取目錄名：路徑任一段是它就算執行期資料（專案沒寫 .gitignore 時 check-ignore 不會命中）
RUNTIME_CACHE_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def runtime_data_verdict(path: str, root: Optional[str], gitignored: Optional[bool],
                         runtime_dirs: Iterable[str] = RUNTIME_DATA_DIRS) -> Verdict:
    """RUNTIME_DATA_NO_OVERVIEW：owed=False＝免綜觀（gitignored、在執行期資料目錄、或路徑含快取目錄）；owed=True＝照要求。
    gitignored=None＝查不到（當不忽略）。目錄比對：相對根的路徑以 runtime_dirs 之一開頭（`workflow/state` 也含 `workflow/state-xxxx.json`）；
    快取目錄只比相對根的各段（根以外的上層目錄名不算），沒給根就比整條路徑。"""
    if gitignored:
        base_name = os.path.basename(str(path).replace("\\", "/").rstrip("/"))
        return Verdict("RUNTIME_DATA_NO_OVERVIEW", False, i18n.t("hook.release_rules.runtime_gitignored", name=base_name), (i18n.t("hook.release_rules.runtime_gitignored_hit"),))
    rel = None
    if root:
        full, base = canon_path(path), canon_path(root)
        if full.startswith(base + "/"):
            rel = full[len(base) + 1:]
    cache = next((s for s in (rel if rel is not None else canon_path(path)).split("/") if s in RUNTIME_CACHE_DIR_NAMES), None)
    if cache:
        return Verdict("RUNTIME_DATA_NO_OVERVIEW", False, i18n.t("hook.release_rules.runtime_cache_dir", cache=cache), (i18n.t("hook.release_rules.runtime_path", path=str(path)[:80]),))
    if rel is not None:
        for d in runtime_dirs:
            d = str(d).replace("\\", "/").strip("/").lower()
            if rel == d or rel.startswith(d + "/") or rel.startswith(d + "-") or rel.startswith(d + "."):
                return Verdict("RUNTIME_DATA_NO_OVERVIEW", False, i18n.t("hook.release_rules.runtime_data_dir", rel=rel, dir=d), (i18n.t("hook.release_rules.runtime_rel_path", rel=rel),))
    return Verdict("RUNTIME_DATA_NO_OVERVIEW", True, i18n.t("hook.release_rules.runtime_not_runtime"), (str(path)[:80],))


_GLOB_CHARS = frozenset("*?[")


def bash_read_counts(paths: Iterable[str], exit_code: Optional[int], is_file: Any = os.path.isfile) -> List[str]:
    """BASH_READONLY_COUNTS_AS_READ：Bash／PowerShell 讀檔指令解析出的路徑（lib/overview_hub.read_paths_from_tool）裡，
    算讀過的那些：exit 0 或未知才算；含 $、未展開 glob、不是實檔的不算。"""
    if exit_code not in (None, 0):
        return []
    return [p for p in paths if "$" not in p and not (_GLOB_CHARS & set(p)) and is_file(p)]


# ─── B9／B14 暫存目錄 ─────────────────────────────────────────────────────────
# 暫存目錄特徵片段：只認系統暫存下才會出現的形狀（pytest 的 tmp 根、CC 的 Temp/claude/…/scratchpad）；
# 專案裡一個普通目錄取名 scratchpad 不算（正式 repo 的子目錄不能靠名字拿暫存豁免）
_TEMP_TOKENS: Tuple[str, ...] = ("/pytest-of-", "/temp/claude/", "/.pytest_cache/")


def norm_temp_path(path: str) -> str:
    """暫存判斷用的表示：去 `\\\\?\\` 前綴（UNC 寫法還原成 `\\\\server`）、normpath、斜線統一、小寫。8.3 短路徑的展開由呼叫端
    （handlers/_shared._comparable）做完再傳進來；這裡不碰檔案系統。"""
    p = str(path or "")
    if p[:8].upper() == "\\\\?\\UNC\\":
        p = "\\\\" + p[8:]
    elif p.startswith("\\\\?\\"):
        p = p[4:]
    return os.path.normpath(p).replace("\\", "/").rstrip("/").lower() if p else ""


TEMP_DISABLED: Tuple[str, ...] = ("<temp-rules-off>",)     # 案例與探針把專案建在 tmp 時關掉暫存規則（WG_TEMP_RULES=off）


def temp_roots(environ: Optional[Dict[str, str]] = None, tempdir: Optional[str] = None) -> List[str]:
    """暫存根清單：tempfile.gettempdir()（呼叫端傳）、環境 TEMP／TMP／TMPDIR、/tmp、/var/tmp。正規化、去重。
    環境 WG_TEMP_RULES=off → 回 TEMP_DISABLED（is_temp_path 一律 False）：pytest 把假專案建在 tmp 下時用。"""
    env = environ if environ is not None else os.environ
    if str(env.get("WG_TEMP_RULES", "")).lower() == "off":
        return list(TEMP_DISABLED)
    cands = [tempdir or "", env.get("TEMP", ""), env.get("TMP", ""), env.get("TMPDIR", ""), "/tmp", "/var/tmp"]
    out: List[str] = []
    for c in cands:
        n = norm_temp_path(c)
        if n and n not in out:
            out.append(n)
    return out


def is_temp_path(path: str, roots: Iterable[str]) -> bool:
    """TEMP_REPO_COMMIT_EXEMPT／TEMP_COPY_NOT_PROJECT 共用：路徑在任一暫存根之下，或含暫存目錄特徵片段（pytest-of-、scratchpad、Temp/claude）。
    `<tmp>/../../專案/x.py` 消掉 .. 之後不在暫存根下，不算。"""
    roots = list(roots or ())
    if roots == list(TEMP_DISABLED):
        return False
    n = norm_temp_path(path)
    if not n:
        return False
    for r in roots:
        r = str(r).rstrip("/")
        if r and (n == r or n.startswith(r + "/")):
            return True
    return any(tok in n + "/" for tok in _TEMP_TOKENS)


def temp_commit_verdict(run_dir: str, roots: Iterable[str]) -> Verdict:
    """TEMP_REPO_COMMIT_EXEMPT：owed=False＝免口令。"""
    if is_temp_path(run_dir, roots):
        return Verdict("TEMP_REPO_COMMIT_EXEMPT", False, i18n.t("hook.release_rules.temp_commit_exempt", dir=str(run_dir)[:60]), (i18n.t("hook.release_rules.temp_commit_under_root"),))
    return Verdict("TEMP_REPO_COMMIT_EXEMPT", True, i18n.t("hook.release_rules.temp_commit_real_repo"), (str(run_dir)[:60],))


# ─── DeepPostMortem 指令 ───────────────────────────────────────────────────
def dpm_instruction_text(trigger: str, evidence: str = "") -> str:
    """DeepPostMortem 指令：叫 atom_write 補一條完整 post-mortem（worktree 裡的 session 也一樣，記憶寫到資料根）。
    evidence＝規則證據行（format_hit 格式，例：重試的逐輪證據），放在標頭下一行，parse_hits 讀得到。"""
    head = i18n.t("hook.release_rules.dpm_head", trigger=trigger)
    if evidence:
        head += evidence.rstrip("\n") + "\n"
    return head + i18n.t("hook.release_rules.dpm_body")


# ─── C1 刻意紅／重試／同案例綠清帳 ────────────────────────────────────────────

def deliberate_red_verdict(reverted: Sequence[Tuple[str, str]], pending: Sequence[str] = ()) -> Verdict:
    """RED_WHILE_REVERTED：reverted＝[(檔名, 等於哪個 ref)]、pending＝同根本 session 還有現行改碼（沒退回）的程式檔。
    刻意紅＝有退回的檔**而且**同根沒有任何自己的現行改碼（那時跑紅不可能是自己現行的碼造成）；只退回其中一檔、另一檔還留著真錯
    → 真的紅照記。"""
    if reverted and not pending:
        name, ref = reverted[0]
        return Verdict("RED_WHILE_REVERTED", False, i18n.t("hook.release_rules.red_reverted", name=name, ref=ref),
                       tuple(f"{n} == {r}" for n, r in reverted[:3]))
    if reverted and pending:
        return Verdict("RED_WHILE_REVERTED", True, i18n.t("hook.release_rules.red_pending_edits", files=i18n.t("hook.release_rules.list_sep").join(pending[:3])), tuple(f"{n} == {r}" for n, r in reverted[:2]))
    return Verdict("RED_WHILE_REVERTED", True, i18n.t("hook.release_rules.red_real"), ())


RULES["COMMIT_ORDER_DECISION_ALWAYS_LOGGED"] = ("git commit 口令閘（handlers/pre_tool_use_commit_order.check_git_commit_order）判出這條指令會 commit 之後，每個結果都留一筆 "
                                                "Logs/guard-commit_order.jsonl（event：denied／order＋口令字／quoted＋引的原句／temp_exempt／"
                                                "claude_exempt／fail_open／error，帶 session_id、allowed、指令前 200 字）；不是 commit 的指令不寫。"
                                                "放行條件裡有交給 LLM 判的語意授權（授權原句），事後要抽查得到。")
RULES["PROJECT_RULE_WORDS_ARE_HINTS"] = ("背景自動萃取（user-extract-worker）與存量整理（classify-project-scope plan）判「這條是不是專案專屬規則」時，"
                                        "線索詞（此專案／本專案／上傳／發布／必須／禁止／git／svn…）只是提示：命中只有線索詞 → 萃取落 personal、"
                                        "留帳 guard-scope_hint（event=hint，附命中的詞與原句），整理建議表列 suggest=review（疑似專案專屬，待確認）"
                                        "附命中的詞給人判，不自動寫 shared、不自動搬。可定案的只有 L2（LLM）宣告 shared，與查得到的事實"
                                        "（目前專案的專名、專案路徑、已登記專案名）。")
RULES["NEGATIVE_CONTROL_DECLARED"] = ("刻意拿舊碼（或別的對照組）跑測試、預期它紅＝負向對照：宣告行「負向對照｜<這條指令裡出現的路徑或字樣>："
                                      "<理由>」（回覆文字／工具參數／thinking 三管道，主檔與子代理檔，含這次指令自己的 `#` 註解）點到的字樣"
                                      "是這條指令的一段、理由有文字內容 → 這次紅記 deliberate_reds（rule＝本規則、附宣告行），不進 failing_tests、"
                                      "不計重試；點到的字樣不在指令裡、沒寫理由、沒宣告 → 照記紅。\1")
_NEG_CONTROL_RE = lazy_re(r"(?:負向對照|(?<![A-Za-z])negative[ -]control)\s*[｜|]\s*(.+)", re.IGNORECASE)
_ASCII_SEP_NOT_PATH_RE = lazy_re(r":(?![\\/])")   # 「C:\…」「C:/…」的冒號屬於路徑


def parse_negative_controls(text: str) -> List[Dict[str, str]]:
    """「負向對照｜<字樣>：<理由>」→ [{subject, reason, line}]；字樣與理由用第一個「：」分，沒有全形冒號才找不接路徑分隔的「:」。"""
    out: List[Dict[str, str]] = []
    for raw in str(text or "").splitlines():
        m = _NEG_CONTROL_RE.search(raw)
        if not m:
            continue
        rest = m.group(1)
        sep = rest.find("：")
        if sep < 0:
            ascii_sep = _ASCII_SEP_NOT_PATH_RE.search(rest)
            subject, reason = (rest[:ascii_sep.start()], rest[ascii_sep.end():]) if ascii_sep else (rest, "")
        else:
            subject, reason = rest[:sep], rest[sep + 1:]
        out.append({"subject": subject.strip().strip("`'\"「」"), "reason": reason.strip(), "line": raw.strip()[:240]})
    return out


def negative_control_verdict(command: str, decls: Sequence[Dict[str, str]]) -> Verdict:
    """NEGATIVE_CONTROL_DECLARED：owed＝這次紅要照記（沒有點到這條指令、附理由的負向對照宣告）。斜線方向不分；
    比的是指令真的會跑的行（`#` 註解行去掉），宣告寫在註解裡不能自己對上自己。"""
    rule = "NEGATIVE_CONTROL_DECLARED"
    cmd = "\n".join(ln for ln in str(command or "").splitlines() if not ln.lstrip().startswith("#")).replace("\\", "/")
    for d in decls:
        subject = d["subject"].replace("\\", "/")
        if subject and subject in cmd and reason_present(d["reason"]):
            return Verdict(rule, False, i18n.t("hook.release_rules.negative_control_declared", subject=d['subject']), (d["line"],))
    return Verdict(rule, True, i18n.t("hook.release_rules.negative_control_missing"), ())


RETRY_ESCALATE_ROUNDS = 2          # 兩輪重跑仍紅就升級 FixEscalation（plan 與 direct 同一個門檻）
RETRY_ROUNDS_SHOWN = 5             # 訊息最多列幾輪證據
_RED_CASE_RE = lazy_re(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)


def red_case_names(summary: str) -> List[str]:
    """pytest 輸出裡紅掉的案例（FAILED／ERROR 開頭那行的節點 id），依出現順序、去重。"""
    out: List[str] = []
    for name in _RED_CASE_RE.findall(str(summary or "")):
        if name not in out:
            out.append(name)
    return out


_PYTEST_TALLY_RE = lazy_re(r"^=*\s*\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b.*$",
                              re.MULTILINE)
RED_CASES_CAP = 200     # 收據最多記這麼多支紅案；超過就當清單不完整


def red_case_facts(output: str) -> Tuple[List[str], bool]:
    """收據的紅案欄（red_cases／red_known）的事實：pytest 輸出裡紅掉的案例（red_case_names）與這份清單完不完整：最後一行 pytest 結算
    （「N failed, M passed … in Xs」）的 failed＋error 數要等於列出的紅案數。沒有結算行（輸出被截、不是 pytest）、數不合、
    超過 RED_CASES_CAP → 不完整。"""
    names = red_case_names(output)
    tallies = _PYTEST_TALLY_RE.findall(str(output or ""))
    if not names or not tallies or len(names) > RED_CASES_CAP:
        return names[:RED_CASES_CAP], False
    count = sum(int(n) for n in re.findall(r"(\d+) (?:failed|errors?)\b", tallies[-1]))
    return names, count == len(names)


def same_test_run(prev_cmd: str, cmd: str, prev_cwd: Optional[str] = None, cwd: Optional[str] = None) -> bool:
    """RETRY_COUNTS_RERUN_CYCLES：這次是不是重跑同一組測試。兩邊點名的程式檔集合完全相同（共用的設定檔不會讓不同案例檔
    算同一組；兩邊都給 cwd 就比絕對路徑），或兩邊都沒點名檔而指令前 40 字相同。"""
    both = bool(prev_cwd) and bool(cwd)
    a = set(case_files_in_cmd(prev_cmd, prev_cwd if both else None))
    b = set(case_files_in_cmd(cmd, cwd if both else None))
    if a or b:
        return a == b
    return str(prev_cmd).strip()[:40] == str(cmd).strip()[:40]


def retry_round_verdict(prev_red: Any, edited: Any, round_no: int, cmd: str, red_cases: Sequence[str]) -> Verdict:
    """RETRY_COUNTS_RERUN_CYCLES：測試又跑紅了，這次算不算一輪重試。prev_red＝同一組測試還活著的紅（呼叫端用
    same_test_run 找；沒有就是 None）、edited＝那組上次跑之後改過的檔；重跑同一組、而且中間碼有改過（不論幾次、
    幾個檔）才算一輪。不猜改檔是為了修哪一組：同時修好幾組時，沒改到的那組重跑仍紅也算（已知限制）。"""
    if not isinstance(prev_red, dict):
        return Verdict("RETRY_COUNTS_RERUN_CYCLES", False, i18n.t("hook.release_rules.retry_not_rerun"), ())
    if not edited:
        return Verdict("RETRY_COUNTS_RERUN_CYCLES", False, i18n.t("hook.release_rules.retry_no_edit"), ())
    return Verdict("RETRY_COUNTS_RERUN_CYCLES", True, i18n.t("hook.release_rules.retry_round", round=round_no),
                   (i18n.t("hook.release_rules.retry_cmd", command=str(cmd)[:120]), i18n.t("hook.release_rules.retry_red_cases", cases=i18n.t("hook.release_rules.list_sep").join(red_cases[:3]) or i18n.t("hook.release_rules.no_cases_listed")),
                    i18n.t("hook.release_rules.retry_edited", files=i18n.t("hook.release_rules.list_sep").join(sorted(edited)[:3]))))


def retry_rounds_text(rounds: Sequence[Dict[str, Any]]) -> str:
    """FixEscalation／DeepPostMortem 共用的證據行（format_hit 格式，字母 r，parse_hits 讀得到）：規則名、第幾輪、
    每輪的重跑指令與紅案（輸出沒列案例就用失敗摘要第一行）。"""
    shown = [r for r in rounds if isinstance(r, dict)][-RETRY_ROUNDS_SHOWN:]
    if not shown:
        return format_hit("r", Verdict("RETRY_COUNTS_RERUN_CYCLES", True, i18n.t("hook.release_rules.retry_no_rounds"), ()))
    rows = tuple(i18n.t("hook.release_rules.retry_round_row", round=r.get('round'), command=str(r.get('cmd', ''))[:120], cases=i18n.t("hook.release_rules.list_sep").join(r.get('red') or []) or r.get('summary') or i18n.t("hook.release_rules.no_cases_listed")) for r in shown)
    return format_hit("r", Verdict("RETRY_COUNTS_RERUN_CYCLES", True, i18n.t("hook.release_rules.retry_still_red", round=shown[-1].get('round')), rows))


def fix_escalation_text(state: Dict[str, Any]) -> Optional[str]:
    """重試輪數到門檻 → FixEscalation 提示（標頭、規則證據行、照做就能過的下一步）；沒到回 None。"""
    count = int(state.get("wisdom_retry_count", 0) or 0)
    if count < RETRY_ESCALATE_ROUNDS:
        return None
    return i18n.t("hook.release_rules.fix_escalation", count=count, rounds=retry_rounds_text(state.get('retry_rounds') or []))


_NARROW_FLAG_RE = lazy_re(r"(?:^|\s)(?:-k|-m|-t|--testNamePattern|--deselect|--lf|--last-failed)(?=\s|=|$)")
_RUN_MODULE_RE = lazy_re(r"(?:^|\s)-m\s+(?:pytest|unittest)\b")     # python -m pytest 的 -m 是「跑模組」，不是標記篩選
_NODE_ID_TOKEN_RE = lazy_re(r"""[^\s"']+::[^\s"']+""")
_CMD_SEG_SPLIT_RE = lazy_re(r"\|\||&&|[;|\n]")
_TEST_RUNNER_RE = lazy_re(r"(?:^|[\s/\\\"'])(?:pytest|py\.test|unittest|jest|vitest)(?:\.exe)?(?=[\s\"']|$)", re.IGNORECASE)


def _test_runner_args(cmd: str) -> str:
    """指令裡測試子命令之後的文字：以 ; && || | 換行切段，只取含 pytest／unittest／jest／vitest 的段、子命令之後那截；
    同一指令別段的 `python -m <模組>` 不算篩選。沒有任何段認得出測試子命令 → 整條（-m pytest／unittest 已剝），照舊保守判。"""
    text = str(cmd or "")
    parts = [seg[m.end():] for seg in _CMD_SEG_SPLIT_RE.split(text) for m in [_TEST_RUNNER_RE.search(seg)] if m]
    return " ; ".join(parts) if parts else _RUN_MODULE_RE.sub(" ", text)


def _norm_node(s: str) -> str:
    return str(s).strip().strip("'\"").replace("\\", "/").lower().lstrip("./")


def _node_covered(red: str, nodes: Sequence[str]) -> bool:
    """紅掉的案例在不在綠點名的節點裡（同一個節點，或路徑寫法不同但尾段相同）。"""
    return any(red == n or red.endswith("/" + n) or n.endswith("/" + red) for n in nodes)


def green_covers_red_verdict(red_cmd: str, red_summary: str, green_cmd: str) -> Verdict:
    """GREEN_NARROWED_KEEPS_UNCOVERED_RED：這次綠能不能清這筆紅（owed＝True 表示照留）。綠沒有篩選 → 交給既有清帳規則；
    有篩選（節點 id、-k、-m、Jest -t）→ 紅掉的案例（red_case_names）都在綠點名的節點裡才清；同一個篩選指令重跑也清；
    其餘照留（-k 運算式判不了、輸出沒列案例）。篩選旗標與節點 id 只看測試子命令之後（_test_runner_args）。"""
    rule = "GREEN_NARROWED_KEEPS_UNCOVERED_RED"
    args = _test_runner_args(green_cmd)
    nodes = [_norm_node(n) for n in _NODE_ID_TOKEN_RE.findall(args)]
    if not nodes and not _NARROW_FLAG_RE.search(args):
        return Verdict(rule, False, i18n.t("hook.release_rules.green_not_narrowed"), ())
    if " ".join(str(red_cmd or "").split()) == " ".join(str(green_cmd or "").split()):
        return Verdict(rule, False, i18n.t("hook.release_rules.green_same_filter"), ())
    red = [_norm_node(c) for c in red_case_names(red_summary)]
    missing = [r for r in red if not _node_covered(r, nodes)]
    if red and not missing:
        return Verdict(rule, False, i18n.t("hook.release_rules.green_covers_nodes"), tuple(red[:3]))
    return Verdict(rule, True, i18n.t("hook.release_rules.green_narrowed_keeps_red"),
                   (i18n.t("hook.release_rules.green_cmd", command=str(green_cmd)[:120]), i18n.t("hook.release_rules.green_not_covered", cases=i18n.t("hook.release_rules.list_sep").join(missing[:3]) or i18n.t("hook.release_rules.no_cases_cannot_judge"))))


def _file_covered(red_file: str, files: Sequence[str]) -> bool:
    """同一個檔：路徑相同或尾段相同（pytest 節點相對它的 rootdir、指令相對 cwd，兩邊只能靠尾段接起來）。"""
    return any(red_file == f or red_file.endswith("/" + f) or f.endswith("/" + red_file) for f in files)


def _dir_covered(red_file: str, dirs: Sequence[str]) -> bool:
    return any(red_file.startswith(d + "/") or f"/{d}/" in "/" + red_file for d in dirs)


# 會吃下一個參數當值的 pytest 選項：它後面那個字不是要跑的路徑
_VALUE_OPTS = frozenset({"-k", "-m", "-p", "-c", "-o", "-n", "-W", "--tb", "--maxfail", "--basetemp", "--rootdir", "--deselect",
                         "--ignore", "--ignore-glob", "--junitxml", "--junit-xml", "--cov", "--cov-report", "--durations",
                         "--log-level", "--confcutdir", "--import-mode", "--lfnf", "--capture"})
_PATH_ARG_RE = lazy_re(r"^[\w./\-]+$")


def _runner_dirs(args: str) -> List[str]:
    """測試子命令之後點名的目錄（不是選項、不是選項的值、沒有副檔名、不是節點）；「.」＝整套不算。小寫正斜線。"""
    toks = [t.strip("'\"").replace("\\", "/") for t in str(args or "").split()]
    out: List[str] = []
    for i, t in enumerate(toks):
        prev = toks[i - 1] if i else ""
        if (not t or t.startswith("-") or "::" in t or not _PATH_ARG_RE.match(t) or prev in _VALUE_OPTS
                or re.search(r"\.[A-Za-z0-9]+$", t)):
            continue
        d = t.lower().strip("/").removeprefix("./")
        if d and d != "." and d not in out:
            out.append(d)
    return out


def green_ran_cases_verdict(red_cmd: str, red_summary: str, green_cmd: str,
                            cleared: Sequence[str] = ()) -> Tuple[Verdict, List[str]]:
    """GREEN_CLEARS_ONLY_CASES_IT_RAN：這次綠跑到這筆紅的哪幾支。回 (Verdict, 跑到的紅案)；owed＝True 表示還有沒跑到的、那筆紅照留
    （呼叫端把跑到的那幾支記進 cleared_units）。cleared＝之前的綠已經跑到的（不再算）。綠點名的範圍＝節點、整檔、目錄；同一組點名重跑
    全清；有 -k／-m 這類篩選交給 green_covers_red_verdict（只看還沒清掉的那幾支）；綠什麼都沒點名＝整套，全清。"""
    rule = "GREEN_CLEARS_ONLY_CASES_IT_RAN"
    args = _test_runner_args(green_cmd)
    nodes = [_norm_node(n) for n in _NODE_ID_TOKEN_RE.findall(args)]
    files = case_files_in_cmd(_NODE_ID_TOKEN_RE.sub(" ", args))
    dirs = _runner_dirs(args)
    listed = failed_units(red_summary)
    red = [u for u in listed if u not in set(cleared or ())]
    if _NARROW_FLAG_RE.search(args):
        left = "\n".join(f"FAILED {u}" for u in red) if listed else red_summary
        v = green_covers_red_verdict(red_cmd, left, green_cmd)
        return v, ([] if v.owed else red)
    if not nodes and not files and not dirs:
        return Verdict(rule, False, i18n.t("hook.release_rules.green_whole_suite"), ()), red
    if " ".join(_test_runner_args(red_cmd).split()) == " ".join(args.split()):
        return Verdict(rule, False, i18n.t("hook.release_rules.green_same_named"), ()), red
    if not red:
        red_args = _test_runner_args(red_cmd)
        red_sel = case_files_in_cmd(red_args) + _runner_dirs(red_args)
        if red_sel and all(_file_covered(f, files) or _dir_covered(f, dirs) or f in dirs for f in red_sel):
            return Verdict(rule, False, i18n.t("hook.release_rules.green_covers_named_scope"), tuple(red_sel[:3])), []
        return Verdict(rule, True, i18n.t("hook.release_rules.green_cannot_tell"),
                       (i18n.t("hook.release_rules.green_cmd", command=str(green_cmd)[:120]), i18n.t("hook.release_rules.red_cmd", command=str(red_cmd)[:120]))), []
    ran = [u for u in red if _node_covered(u, nodes) or _file_covered(u.split("::", 1)[0], files)
           or _dir_covered(u.split("::", 1)[0], dirs)]
    left = [u for u in red if u not in ran]
    if not left:
        return Verdict(rule, False, i18n.t("hook.release_rules.green_ran_all_red"), tuple(ran[:3])), ran
    return Verdict(rule, True, i18n.t("hook.release_rules.green_ran_some", ran=len(ran), left=len(left)),
                   (i18n.t("hook.release_rules.green_cmd", command=str(green_cmd)[:120]), i18n.t("hook.release_rules.green_not_run", cases=i18n.t("hook.release_rules.list_sep").join(left[:3])))), ran


_CASE_EXTS = r"(?:py|js|ts|cs|lua|go|rs|rb|java|kt|sh|ps1)"
_CASE_TOKEN_RE = lazy_re(r"[\w./\\:-]+\." + _CASE_EXTS + r"\b", re.IGNORECASE)
_QUOTED_CASE_RE = lazy_re(r"""(["'])([^"'\n]*?\.""" + _CASE_EXTS + r""")(?:::[^"'\n]*)?\1""", re.IGNORECASE)


def case_files_in_cmd(cmd: str, cwd: Optional[str] = None) -> List[str]:
    """指令裡像程式檔的 token，保留路徑（不只檔名：service_a/tests/test_api.py 與 service_b/… 是兩個檔）；
    引號裡的路徑整段算一個（`"my tests/test_a.py"` 不切成 tests/test_a.py）。
    給 cwd 時相對路徑接在 cwd 後面變成絕對正規化路徑。`::test_x` 尾段去掉。"""
    text = str(cmd or "")
    raws = [m.group(2) for m in _QUOTED_CASE_RE.finditer(text)]
    raws += [m.group(0) for m in _CASE_TOKEN_RE.finditer(_QUOTED_CASE_RE.sub(" ", text))]
    out: List[str] = []
    for raw in raws:
        tok = raw.replace("\\", "/").split("::", 1)[0]
        if cwd and not (os.path.isabs(tok) or re.match(r"^[A-Za-z]:/", tok)):
            tok = str(cwd).replace("\\", "/").rstrip("/") + "/" + tok
        key = canon_path(tok) if (cwd or os.path.isabs(tok) or re.match(r"^[A-Za-z]:/", tok)) else tok.lower().lstrip("./")
        if key and key not in out:
            out.append(key)
    return out


def green_clears_red(red_cmd: str, green_cmd: str, red_cwd: Optional[str] = None, green_cwd: Optional[str] = None) -> bool:
    """GREEN_SAME_CASE_CLEARS：綠的指令點名的案例檔與紅的是同一個檔（含目錄；兩邊都給 cwd 就比絕對路徑，沒給就比指令裡的相對路徑原字）。
    兩邊都沒點名檔 → False（交給既有前綴／pytest 規則）。只有一邊有 cwd → 不比絕對路徑，照相對字串比。"""
    both = bool(red_cwd) and bool(green_cwd)
    a = set(case_files_in_cmd(red_cmd, red_cwd if both else None))
    b = set(case_files_in_cmd(green_cmd, green_cwd if both else None))
    return bool(a and b and (a & b))


# ─── 紅測的鑰匙是案例 id：哪一次綠跑涵蓋了哪一支 ─────────────────────────────────────────
RULES["GREEN_COVERS_CASE_ID"] = ("紅測的鑰匙是案例 id（`檔::案名`，從 FAILED／ERROR 行解析）：任何一次 pytest 綠跑（結算行沒有 failed／error、"
                                 "至少一支 passed）涵蓋它就清。涵蓋＝(a) -v 輸出裡那個 id 顯示 PASSED；或 (b) 綠跑點名的範圍含它（沒點名＝整套；"
                                 "點名它的檔、所在目錄、它的節點或上層節點），而且沒有 -k，或 -k 用 or 分開的每一段有一段是案名的子字串（不分大小寫）；"
                                 "-m、--deselect、--lf、--sw、--ignore、Jest -t、PYTEST_ADDOPTS 這類看不出選了哪幾支的篩選只認 (a)；"
                                 "結算行有 skipped（紅案可能是被改成 skip 躲掉的）也只認 (a)，靠範圍推的不清。整支檔跑綠（沒有 skipped）＝那支檔的紅案全清。"
                                 "本 session 的綠由 PostToolUse 當場清（handlers/post_tool_use_verify._green_clears）；每次 pytest 綠跑另記進樹級綠跑帳"
                                 "（wg_verify_ledger.record_green_run，<資料根>/workflow/verify-ledger/green-runs.jsonl，留最新 GREEN_RUNS_CAP 筆），"
                                 "紅測閘判之前用紅記下之後、同一棵樹（同一個版控根，不在版控就同 cwd）的綠收據對一遍（handlers/stop_testfail.reconcile_green_runs）："
                                 "子代理與別的 session 跑的綠也算。解析不出 id 的紅退回指令鍵：本 session 照舊規則清，跨行程只認解析後範圍（test_scope）一樣的綠。")
_K_EXPR_RE = lazy_re(r"""(?:^|\s)-k(?:\s+|=)?(?:"([^"]*)"|'([^']*)'|([^\s"']+))""")
# 除了 _VALUE_OPTS，外掛常見、會吃下一個字當值的選項（值不是要跑的路徑）
_PLUGIN_VALUE_OPTS = frozenset({"--timeout", "--dist", "--reruns", "--count", "--log-file", "--log-cli-level", "--cov-config", "--html"})
# 看不出選了哪幾支的篩選（標記、取消選取、只跑上次紅的、接著上次跑、排除路徑、Jest 名稱樣式）：有它們只認 -v 的 PASSED 行
_CASE_BLIND_FILTER_RE = lazy_re(r"(?:^|\s)(?:-m|-t|--testNamePattern|--deselect|--lf|--last-failed|--sw|--stepwise|--sw-skip"
                                r"|--ignore|--ignore-glob)(?=\s|=|$)")
_PASSED_ID_RE = lazy_re(r"(\S+::\S+)\s+PASSED\b|\bPASSED\s+(\S+::\S+)")
_REDIRECT_TOKEN_RE = lazy_re(r"^\d?[<>]|^&>")
PASSED_IDS_CAP = 100      # 一次綠跑最多記這麼多支 PASSED（收據大小的上限；超過的那幾支只能靠點名範圍判）


def passed_case_ids(output: str) -> List[str]:
    """pytest -v（或 -rA）輸出裡顯示 PASSED 的案例 id，照 _norm_node 正規化、去重、最多 PASSED_IDS_CAP 支。"""
    out: List[str] = []
    for m in _PASSED_ID_RE.finditer(str(output or "")):
        nid = _norm_node(m.group(1) or m.group(2))
        if nid not in out:
            out.append(nid)
            if len(out) >= PASSED_IDS_CAP:
                break
    return out


def pytest_skipped(output: str) -> bool:
    """pytest 結算行有沒有 skipped（任一次結算有非零的 skipped）：紅案改成 skip 也會整支跑綠，這種綠只認 -v 明確 PASSED 的 id。"""
    return any(re.search(r"\b[1-9]\d* skipped\b", t) for t in _PYTEST_TALLY_RE.findall(str(output or "")))


def runs_pytest(command: str) -> bool:
    """指令裡有看得出範圍的 pytest 子命令（pytest、py.test、python -m pytest）。"""
    return any(re.search(r"py\.?test", seg, re.IGNORECASE) for seg, visible in test_segments(command) if visible)


def pytest_green(command: str, output: str) -> bool:
    """這次是不是一次 pytest 綠跑：指令有 pytest 子命令、輸出有結算行、每一次結算都沒有 failed／error、至少一次有 passed。"""
    if not runs_pytest(command):
        return False
    runs = command_test_runs(output)
    tallies = _PYTEST_TALLY_RE.findall(str(output or ""))
    return bool(runs) and all(green for _, green in runs) and any(re.search(r"\b[1-9]\d* passed\b", t) for t in tallies)


def _k_segments(args: str) -> Optional[List[str]]:
    """-k 的運算式用 or 分開的每一段（小寫、去頭尾空白）；沒有 -k 回 None。給了好幾次照 pytest 取最後一個。"""
    found = list(_K_EXPR_RE.finditer(str(args or "")))
    if not found:
        return None
    m = found[-1]
    expr = next(g for g in m.groups() if g is not None)
    return [s.strip().lower() for s in re.split(r"\s+or\s+", expr, flags=re.IGNORECASE)]


def _named_targets(args: str) -> List[str]:
    """測試子命令之後點名的目標（檔、目錄、節點；選項、選項的值、-k 的運算式、重導向、純數字都不算），小寫正斜線、去 ./。"""
    out: List[str] = []
    skip = False
    for t in _K_EXPR_RE.sub(" ", str(args or "")).split():
        if skip:
            skip = False
            continue
        if t == ";" or t.isdigit():
            continue
        if _REDIRECT_TOKEN_RE.match(t):
            skip = t in (">", ">>", "<", "1>", "2>", "&>")      # 重導向符號單獨一個字：下一個字是目標檔
            continue
        if t.startswith("-"):
            skip = t in _VALUE_OPTS or t in _PLUGIN_VALUE_OPTS
            continue
        out.append(_norm_node(t))
    return [t for t in dict.fromkeys(out) if t]


def _target_covers(case: str, target: str) -> bool:
    """點名的一個目標有沒有選到這支案例：同一個節點或它的上層節點（`檔::類別`）、同一支檔、它所在的目錄（相對寫法照尾段接，同 _file_covered）、「.」。"""
    case_file = case.split("::", 1)[0]
    if target == ".":
        return True
    if "::" in target:
        return _node_covered(case, [target]) or _node_prefix(case, target)
    if _file_covered(case_file, [target]):
        return True
    parts = case_file.split("/")[:-1]
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    return any(target == p or target.endswith("/" + p) for p in prefixes)


def _node_prefix(case: str, target: str) -> bool:
    """`檔::類別` 選到 `檔::類別::案名`：節點的檔那段照尾段接（相對、絕對寫法都認），之後的 `::` 段要逐段相同。"""
    t_file, t_rest = target.split("::", 1)
    c_file, c_rest = case.split("::", 1) if "::" in case else (case, "")
    return _file_covered(c_file, [t_file]) and (c_rest == t_rest or c_rest.startswith(t_rest + "::"))


def green_covers_case(case: str, args: str, passed: Sequence[str] = (), passed_only: bool = False) -> bool:
    """GREEN_COVERS_CASE_ID：一次 pytest 綠跑有沒有涵蓋這支紅案。case＝案例 id；args＝綠跑測試子命令之後的參數（runner_args）；
    passed＝-v 輸出顯示 PASSED 的 id（passed_case_ids）；passed_only＝這次只認 passed、不靠範圍推（結算行有 skipped、
    命令列看不見的篩選 PYTEST_ADDOPTS、參數太長沒存）。"""
    case = _norm_node(case)
    if any(_node_covered(case, [_norm_node(p)]) for p in passed or ()):
        return True
    if passed_only or _CASE_BLIND_FILTER_RE.search(_K_EXPR_RE.sub(" ", str(args or ""))):
        return False
    targets = _named_targets(args)
    if targets and not any(_target_covers(case, t) for t in targets):
        return False
    segs = _k_segments(args)
    if segs is None:
        return True
    name = case.split("::", 1)[1] if "::" in case else case
    return any(s and s in name for s in segs)


def runner_args(command: str) -> str:
    """測試子命令之後的參數（_test_runner_args；續行先併、heredoc 內文先剝），樹級綠跑帳記這個。"""
    return _test_runner_args(_CONTINUATION_RE.sub(" ", strip_heredoc_bodies(str(command or ""))))


def green_runs_clear(entry: Dict[str, Any], runs: Sequence[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """GREEN_COVERS_CASE_ID：這筆紅被這幾次綠跑清掉多少。runs 每筆有 args、passed、passed_only（見 green_covers_case）、scope（樹級綠跑帳的收據）。
    回 (整筆清掉, 這次清掉的案例 id)。有案例 id → 逐支看有沒有哪一次綠涵蓋它，全清＝整筆清掉；
    沒有 id（輸出沒列 FAILED 行）→ 退回指令鍵：有一次綠的解析後範圍（scope）跟紅記下的 test_scope 一樣才整筆清。"""
    units = red_units(entry)
    if not units:
        scope = entry.get("test_scope")
        keyed = isinstance(scope, dict) and bool(scope.get("steps") or scope.get("sha"))
        return keyed and any(r.get("scope") == scope for r in runs), []
    hit = [u for u in units if any(green_covers_case(u, str(r.get("args") or ""), r.get("passed") or (), bool(r.get("passed_only")))
                                   for r in runs)]
    return len(hit) == len(units), hit


# ─── 同一條指令跑了不只一次測試：每支紅案以最後一次看得出範圍的結果為準 ─────────────────────────────
# heredoc 內文不是 shell 指令（文件補丁／內嵌 python 常含「git commit」「pytest」字樣）；剝掉再拆段：口令閘不把文字當 commit 段、
# 紅測記帳不把內文的「import pytest」當成一段測試。只剝內文（起始行 delimiter 之後到第一個結束行，零行內文也算）：起始行 delimiter
# 後面的字（`cat > msg <<'EOF' && git commit -F msg` 的 commit 在那裡）是真命令，照留。逐行掃不用 regex 跨行比對，所以空 heredoc
# 後面接同名 heredoc 不會把中間的命令一起剝掉。沒有結束行的 heredoc 不動，內文會被當命令段檢查（寧多擋）。
HEREDOC_MARK = "<<HEREDOC_STRIPPED"
_HEREDOC_START_RE = lazy_re(r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1(.*)$")


def strip_heredoc_bodies(command: str) -> str:
    lines = (command or "").split("\n")
    out: List[str] = []
    i = 0
    while i < len(lines):
        m = _HEREDOC_START_RE.search(lines[i])
        end = next((k for k in range(i + 1, len(lines)) if lines[k].strip() == m.group(2)), None) if m else None
        if end is None:
            out.append(lines[i])
            i += 1
            continue
        out.append(lines[i][:m.start()] + HEREDOC_MARK + m.group(3))
        i = end + 1
    return "\n".join(out)


RULES["RED_LAST_RESULT_IN_COMMAND"] = ("同一條指令跑了不只一次測試（輸出有多個 pytest 結算行）：每支紅案以這條指令裡最後一次「看得出範圍」的結果為準。"
                                        "看得出範圍的段＝解析得出測試子命令與點名範圍的段；heredoc 內文餵給直譯器的那段（`python - <<EOF`）看不出跑了哪支。"
                                        "紅之後同一指令裡看得出範圍的綠跑到它 → 不記；紅來自看不出範圍的段、而同一指令裡看得出範圍的綠跑過它（不分先後）→ 不記"
                                        "（看不出來源的紅蓋不掉看得出來源的綠，比照 RECEIPT_UNPARSED_GENERAL_ONLY）；看得出範圍的紅之後只有看不出範圍的綠 → 照記；"
                                        "段數對不上結算數、哪次紅沒逐支列出 → 判不了，照舊整筆記。全部不記 → 這次紅記 deliberate_reds（rule＝本規則）、不進 failing_tests、"
                                        "不計重試，同指令看得出範圍的綠照常清舊紅；部分不記 → 不記的那幾支預先記進那筆紅的 cleared_units。只跑一次的指令不在此列"
                                        "（heredoc 裡單跑一次紅照記）。判定 wg_release_rules.red_units_last_result（事實 test_segments／command_test_runs），"
                                        "套用點 handlers/post_tool_use_verify._track_test_result（負向對照之後、重試計數之前），留帳 guard-testfail_scope event=red_last_result。")
_CONTINUATION_RE = lazy_re(r"[\\`]\r?\n")
# heredoc 餵給直譯器的那段：會跑東西（可能跑測試）但看不出跑了哪支；`cat > 檔 <<EOF` 只是寫檔，不算一段
_INTERPRETER_HEREDOC_RE = lazy_re(r"(?:^|[\s/\\])(?:python[0-9.]*|py|node|bash|sh|zsh|pwsh|powershell|ruby|perl)(?:\.exe)?\b[^\n]*<<HEREDOC_STRIPPED",
                                  re.IGNORECASE)


def test_segments(command: str) -> List[Tuple[str, bool]]:
    """指令裡依序會跑測試的段 [(段文字, 看得出範圍)]：heredoc 內文先剝掉、續行先併，再照 ; && || | 換行切段；認得出測試子命令的段
    看得出範圍（點名的檔、目錄、節點、篩選都在段裡）；heredoc 餵給直譯器的段看不出範圍。"""
    text = _CONTINUATION_RE.sub(" ", strip_heredoc_bodies(str(command or "")))
    out: List[Tuple[str, bool]] = []
    for seg in _CMD_SEG_SPLIT_RE.split(text):
        if _TEST_RUNNER_RE.search(seg):
            out.append((" ".join(seg.split()), True))
        elif _INTERPRETER_HEREDOC_RE.search(seg):
            out.append((" ".join(seg.split()), False))
    return out


def command_test_runs(output: str) -> List[Tuple[List[str], bool]]:
    """輸出裡每一次 pytest 結算（結算行）依序 → (這一次之前逐支列出的 FAILED／ERROR 節點, 這一次綠不綠)；結算行上沒有非零的 failed／error 就是綠。"""
    runs: List[Tuple[List[str], bool]] = []
    pending: List[str] = []
    for raw in str(output or "").splitlines():
        line = raw.strip()
        m = _FAILED_UNIT_RE.match(line)
        if m:
            pending.append(m.group(1).replace("\\", "/").lower())
            continue
        if _PYTEST_TALLY_RE.match(line):
            green = not re.search(r"\b[1-9]\d* (?:failed|errors?)\b", line.lower())
            runs.append((list(dict.fromkeys(pending)), green))
            pending = []
    return runs


def red_units_last_result(segments: Sequence[Tuple[str, bool]],
                          runs: Sequence[Tuple[List[str], bool]]) -> Optional[Tuple[List[str], List[str], str]]:
    """RED_LAST_RESULT_IN_COMMAND：segments＝test_segments、runs＝command_test_runs，依序一一對應。回 (照記的紅案, 不記的紅案, 一句原因)；
    只跑一次、段數對不上結算數、哪次紅沒逐支列出 → None（判不了，照舊整筆記）。"""
    if len(runs) < 2 or len(segments) != len(runs) or any(not units and not green for units, green in runs):
        return None

    def covers(unit: str, seg: str) -> bool:
        v, ran = green_ran_cases_verdict("", f"FAILED {unit}", seg)
        return (not v.owed) or unit in ran

    keep: List[str] = []
    drop: List[str] = []
    for u in dict.fromkeys(u for units, _ in runs for u in units):
        last_red = max(i for i, (units, _) in enumerate(runs) if u in units)
        greens = [j for j, (_, green) in enumerate(runs) if green and segments[j][1] and covers(u, segments[j][0])]
        if any(j > last_red for j in greens) or (not segments[last_red][1] and greens):
            drop.append(u)
        else:
            keep.append(u)
    why = i18n.t("hook.release_rules.red_last_result", runs=len(runs), drop=len(drop), keep=len(keep))
    return keep, drop, why


# ─── 收據紅綠 ───

def receipt_red(verdicts: Iterable[str], exit_code: Any) -> bool:
    """收據紅不紅：任一哨兵 FAIL（verdicts 是「名稱:結論」字串），或 exit 不是 0；沒記 exit 不算紅。"""
    return any(str(v).upper().endswith(":FAIL") for v in verdicts or ()) or exit_code not in (0, None)


def receipt_green(verdicts: Iterable[str], exit_code: Any) -> bool:
    """收據綠不綠：有 PASS 而且沒紅（只有 DONE 的量測收據不算綠）。"""
    return any(str(v).upper().endswith(":PASS") for v in verdicts or ()) and not receipt_red(verdicts, exit_code)


# ─── 提問（AskUserQuestion／ExitPlanMode 前）：附推薦、全貌先於拍板（wg_ask_gate 收事實、這裡判） ───

RULES.update({
    "ASK_NEEDS_RECOMMENDATION": "AskUserQuestion 每一題至少一個選項 label 標 (Recommended)，或題目文字含「建議：」一句；"
                                "【收尾放行確認】固定兩選項（放行這一回合／繼續擋，先修好）的放行題不是決策題、豁免；含標記但選項走樣"
                                "（多了、少了、加了 (Recommended)）照欠並指路照抄兩個選項；工具輸入判不了不欠。"
                                "沒有就欠，訊息列缺的題目與照抄可過的寫法；送法照 GATE_MODE_TABLE（這道閘只在寫碼守門開時跑，開時是提醒："
                                "提問照放行，下一個工具結果附一行）。",
    "ASK_OVERVIEW_BEFORE_DECISION": "提問涉及改法選擇（ExitPlanMode，或題目含改法／做法／方案／寫法／實作／架構／重構／設計）時："
                                    "題目與選項 label／描述提到的路徑對得上部位表 → 只看那些部位，有部位的 part_files_read 是 0 檔就提醒"
                                    "（讀了別的部位不算），證據行「題目提到 <路徑>→部位 <名>，本回合該部位讀過 0 檔」；題目沒提路徑或提的"
                                    "路徑不在部位表 → 退回看 part_files_read 是不是全空。提醒＝擋訊息或提示多一句「先讀過部位檔再問」；"
                                    "只提醒，不單獨擋（owed＝要附這句）。",
})

_REC_LABEL_RE = lazy_re(r"[(（]\s*recommended\s*[)）]", re.IGNORECASE)
_REC_TEXT_RE = lazy_re(r"(?:建議|recommend(?:ation|ed)?)\s*[:：]", re.IGNORECASE)
_DECISION_RE = lazy_re(r"改法|做法|方案|寫法|怎麼改|如何改|實作|架構|重構|設計|approach|implement|refactor|design", re.IGNORECASE)


def _ask_questions(tool_input: Any) -> List[Tuple[str, List[str], List[str]]]:
    """AskUserQuestion 的工具輸入 → [(題目, [選項 label…], [選項 label 與描述的字串…])]；不含 header；格式不對的題目略過。"""
    qs = tool_input.get("questions") if isinstance(tool_input, dict) else None
    out: List[Tuple[str, List[str], List[str]]] = []
    for q in qs if isinstance(qs, list) else []:
        if not isinstance(q, dict):
            continue
        opts = q.get("options") if isinstance(q.get("options"), list) else []
        labels = [str(o.get("label") or "") if isinstance(o, dict) else str(o) for o in opts]
        texts = [f"{o.get('label') or ''}\n{o.get('description') or ''}" if isinstance(o, dict) else str(o) for o in opts]
        out.append((str(q.get("question") or ""), labels, texts))
    return out


def _is_release_q(text: str, labels: Sequence[str], release_tag: str, release_labels: Iterable[str]) -> bool:
    """放行題看結構：題目含標記、選項正好是固定兩個（光有標記不算）。"""
    return release_tag in text and set(labels) == set(release_labels)


def ask_release_only(tool_input: Any, release_tag: str, release_labels: Iterable[str]) -> bool:
    """整次提問全是放行題：真有待放行紀錄時整次豁免（夾了一般題、標記塞進一般題都不算）。"""
    fixed = tuple(release_labels)
    qs = _ask_questions(tool_input)
    return bool(qs) and all(_is_release_q(t, ls, release_tag, fixed) for t, ls, _x in qs)


def _unrecommended(tool_input: Any, release_tag: str, release_labels: Iterable[str]) -> List[Tuple[int, str, List[str]]]:
    """沒附推薦的題目：(第幾題, 題目, 選項 label)。放行題（題目含標記、選項正好是固定兩個）不算；
    含標記但選項走樣的照列（加了 (Recommended) 也列：它已不是放行題，使用者選了也不會被認成放行）。"""
    fixed = tuple(release_labels)
    out = []
    for i, (text, labels, _x) in enumerate(_ask_questions(tool_input), 1):
        if _is_release_q(text, labels, release_tag, fixed):
            continue
        if release_tag not in text and (_REC_TEXT_RE.search(text) or any(_REC_LABEL_RE.search(l) for l in labels)):
            continue
        out.append((i, text, labels))
    return out


def ask_recommendation_verdict(tool_input: Any, release_tag: str, release_labels: Iterable[str]) -> Verdict:
    """ASK_NEEDS_RECOMMENDATION：每一題都要有推薦（選項 label 標 (Recommended) 或題目含「建議：」）。"""
    rule = "ASK_NEEDS_RECOMMENDATION"
    release_labels = tuple(release_labels)
    if not _ask_questions(tool_input):
        return Verdict(rule, False, i18n.t("hook.release_rules.ask_nothing_to_judge"))
    miss = _unrecommended(tool_input, release_tag, release_labels)
    if not miss:
        return Verdict(rule, False, i18n.t("hook.release_rules.ask_all_recommended"))
    fixed = i18n.t("hook.release_rules.slash_sep").join(release_labels)

    def line(i: int, t: str, ls: List[str]) -> str:
        head = i18n.t("hook.release_rules.ask_question_head", index=i, title=t[:40])
        if release_tag in t:
            return (head + i18n.t("hook.release_rules.ask_release_options", tag=release_tag, options=fixed))
        return head + i18n.t("hook.release_rules.ask_no_recommended", options=i18n.t("hook.release_rules.slash_sep").join(l or i18n.t("hook.release_rules.empty_label") for l in ls) or i18n.t("hook.release_rules.none_label"))
    return Verdict(rule, True, i18n.t("hook.release_rules.ask_missing_recommendation", count=len(miss)), tuple(line(*m) for m in miss))


def ask_recommendation_fix(tool_input: Any, release_tag: str, release_labels: Iterable[str]) -> str:
    """照抄可過的寫法：拿第一個沒推薦的題目示範兩種補法。"""
    miss = _unrecommended(tool_input, release_tag, release_labels)
    label = next((l for l in (miss[0][2] if miss else []) if l), "A")
    return i18n.t("hook.release_rules.ask_fix_copy", label=label, suggest_line=i18n.t("hook.release_rules.suggest_line", label=label))


_CJK ="㐀-鿿豈-﫿"
_SEG = rf"[A-Za-z0-9_.\-{_CJK}]+"                                     # 中間段：可含中文
_SEG_ASCII = r"[A-Za-z0-9_.\-]+"
_LAST = rf"(?:[A-Za-z0-9_.\-{_CJK}]*?\.[A-Za-z][A-Za-z0-9]{{0,5}}(?![A-Za-z0-9_])|{_SEG_ASCII})"   # 最後一段：含中文要有副檔名
_URL_RE = lazy_re(r"[A-Za-z][A-Za-z0-9+.\-]*://\S+")
_QUOTED_RE = lazy_re(r"`([^`\n]+)`|「([^」\n]+)」|\"([^\"\n]+)\"|'([^'\n]+)'")
_ASK_ABS_PATH_RE = lazy_re(rf"(?<![A-Za-z0-9])[A-Za-z]:[\\/](?![\\/])(?:{_SEG}[\\/])*{_LAST}?")
_ASK_REL_PATH_RE = lazy_re(rf"(?<![A-Za-z0-9_.\-\\/:])(?:\.{{1,2}}[\\/])?{_SEG_ASCII}(?:[\\/](?:{_SEG}(?=[\\/])|{_LAST}))+[\\/]?")
_ASK_BARE_FILE_RE = lazy_re(
    r"(?<![A-Za-z0-9_.\-\\/:])[A-Za-z0-9_\-]*[A-Za-z][A-Za-z0-9_\-]*\.[A-Za-z][A-Za-z0-9]{0,5}(?![A-Za-z0-9_.\\/])")
_NOT_PATH_SEG_RE = lazy_re(r"T\d+(?:\.\d+)*|[\d.\-]*|.")          # 節點編號、純數字（日期、版本號）、單一字元（A/B）


def _looks_like_path(p: str) -> bool:
    """相對寫法每一段都是節點編號、純數字或單一字元 → 不是路徑（T1.1/T1.2、2026/10/14、1.2/3.4、A/B）。"""
    segs = [s for s in re.split(r"[\\/]", p) if s not in ("", ".", "..")]
    return bool(segs) and not all(_NOT_PATH_SEG_RE.fullmatch(s) for s in segs)


def ask_paths(tool_input: Any) -> List[str]:
    """題目與選項 label／描述（不含 header）裡像路徑的字，依出現順序去重：引號（`、「」、"、'）包住而含斜線或像檔名的整段照原樣
    （可含空白與中文）；絕對路徑（磁碟代號開頭）；含斜線的相對路徑（第一段英數，之後的段可含中文，最後一段含中文要帶副檔名）；
    不含斜線的檔名（TECH.md）。網址整段先拿掉；相對寫法每段都是節點編號、純數字或單一字元的不算。"""
    out: List[str] = []

    def add(p: str) -> None:
        if p and p not in out and (re.match(r"[A-Za-z]:[\\/]", p) or _looks_like_path(p)):
            out.append(p)

    for t, _l, texts in _ask_questions(tool_input):
        for s in [t, *texts]:
            s = _URL_RE.sub(" ", s)
            for m in _QUOTED_RE.finditer(s):
                q = next(g for g in m.groups() if g is not None).strip()
                if re.search(r"[\\/]", q) or _ASK_BARE_FILE_RE.fullmatch(q):
                    add(q)
            s = _QUOTED_RE.sub(" ", s)
            for rx in (_ASK_ABS_PATH_RE, _ASK_REL_PATH_RE, _ASK_BARE_FILE_RE):
                for m in rx.finditer(s):
                    add(m.group(0).rstrip("."))
                s = rx.sub(" ", s)
    return out


def ask_overview_verdict(tool_name: str, tool_input: Any, part_files_read: int,
                         named: Sequence[Tuple[str, str, int]] = ()) -> Verdict:
    """ASK_OVERVIEW_BEFORE_DECISION：只看題目文字（不看 header、選項）判改法選擇；ExitPlanMode 一律算。
    named＝題目提到、對得上部位表的路徑：(題目裡的寫法, 部位名, 該部位 part_files_read 檔數)，每個部位一筆；有就只看這些部位，
    有部位讀過 0 檔就提醒（讀了別的部位不算）。沒有 named → 退回看 part_files_read（OverviewHub 各部位總數）是不是全空。
    owed＝要附提醒句，呼叫端不因這條單獨擋。"""
    rule = "ASK_OVERVIEW_BEFORE_DECISION"
    decision = tool_name == "ExitPlanMode" or any(_DECISION_RE.search(t) for t, _l, _x in _ask_questions(tool_input))
    if not decision:
        return Verdict(rule, False, i18n.t("hook.release_rules.overview_not_a_decision"))
    if named:
        unread = [(p, part) for p, part, n in named if not n]
        if not unread:
            return Verdict(rule, False, i18n.t("hook.release_rules.overview_all_parts_read"),
                           tuple(i18n.t("hook.release_rules.overview_part_read", path=p, part=part, count=n) for p, part, n in named))
        return Verdict(rule, True, i18n.t("hook.release_rules.overview_unread_parts", how=i18n.t("hook.release_rules.ask_overview_how")),
                       tuple(i18n.t("hook.release_rules.overview_part_unread", path=p, part=part) for p, part in unread))
    if part_files_read > 0:
        return Verdict(rule, False, i18n.t("hook.release_rules.overview_no_named_path", count=part_files_read))
    return Verdict(rule, True, i18n.t("hook.release_rules.overview_no_part_read", how=i18n.t("hook.release_rules.ask_overview_how")),
                   (i18n.t("hook.release_rules.overview_part_files_empty"),))


# ─── RELOAD_ADVICE_ALREADY_LOADED ──────────────────────────────────────────────

RELOAD_ADVICE_RE = lazy_re(r"reload\s*window|重新載入視窗|重載視窗|重新載入\s*vs\s*code", re.IGNORECASE)
RELOAD_REASON_RE = lazy_re(r"(?:重載原因|reload\s+reason)\s*[:：]\s*\S", re.IGNORECASE)     # AI 宣告程式更新以外的重載理由（改了啟動設定等）
RELOAD_ALIVE_S = 180.0      # 心跳在這麼久之內才算新（服務每 60 秒更新一次；過期＝睡眠後或寫不了紀錄）


def _ms_text(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M:%S")


def reload_advice_verdict(text: str, records: Sequence[Tuple[Optional[float], float]], disk_mtime: Optional[float],
                          now: float, alive_s: float = RELOAD_ALIVE_S) -> Verdict:
    """RELOAD_ADVICE_ALREADY_LOADED：owed＝收尾叫使用者重載是多餘的。records＝每個正在跑的工具服務的（啟動時載入的程式版本毫秒、
    心跳秒），載入版本 None＝那個服務沒有啟動紀錄（舊版服務）；disk_mtime＝磁碟上的程式版本毫秒（讀不到 None）。
    在跑的服務都有紀錄、心跳都新、都不舊於磁碟版本才算多餘（容許 1 毫秒的浮點誤差）；判不出一律放行；
    AI 寫明「重載原因：…」（程式更新以外的理由，例如改了啟動設定）照它的判斷放行。"""
    rule = "RELOAD_ADVICE_ALREADY_LOADED"
    if not RELOAD_ADVICE_RE.search(text or ""):
        return Verdict(rule, False, i18n.t("hook.release_rules.reload_not_advised"))
    if RELOAD_REASON_RE.search(text or ""):
        return Verdict(rule, False, i18n.t("hook.release_rules.reload_reason_given"))
    if disk_mtime is None or not records:
        return Verdict(rule, False, i18n.t("hook.release_rules.reload_version_unknown"))
    if any(m is None or now - beat > alive_s for m, beat in records):
        return Verdict(rule, False, i18n.t("hook.release_rules.reload_record_stale"))
    if any(m + 1.0 < disk_mtime for m, _ in records):
        return Verdict(rule, False, i18n.t("hook.release_rules.reload_needed"))
    return Verdict(rule, True, i18n.t("hook.release_rules.reload_redundant", count=len(records)),
                   (i18n.t("hook.release_rules.reload_versions", disk=_ms_text(disk_mtime), loaded=i18n.t("hook.release_rules.list_sep").join(_ms_text(m) for m, _ in records[:3])),))


# ─── 紅燈精準：退避軟偵測的 context 豁免（事實由 handlers/stop.py 收，詞表在 memory/_meta/forbidden-phrases.json） ───
RULES.update({
    "EVASION_CONTEXT_EXEMPT": "退避軟偵測（Stop detect_evasion → evasion_flag → 下輪注入舉證、收尾檢核升紅）在下列四件事都有證據時豁免："
                              "context 用量大於 deferral_gate.max_context_ratio（剛好等於門檻和 DeferralGate 一樣算還夠；量不出不豁免）；"
                              "命中的是延後到下個／新 session、之後／下次再這一類（詞表 context_exempt_deferral）；被推的事有落地："
                              "本使用者回合交過 (k) 有內容（不是「無」）的收尾檢核，或寫了 memory/_staging/next-phase-*.md；本回合使用者"
                              "原話在（turn_prompts 存在、非空、屬於目前回合）而且沒叫現在做（現在／馬上／立刻／這回合／直接做／這邊做）。"
                              "任一判不出就照舊標記。豁免照記錄（guard log），不注入、不升紅。owed＝照舊標記。",
})

_DO_IT_NOW_RE = lazy_re(r"現在|馬上|立刻|這回合|直接做|這邊做|這裡做|(?<!\bfor\s)\bnow\b|\bright\s+away\b|\bimmediately\b|\bthis\s+turn\b", re.IGNORECASE)


def evasion_context_exempt_verdict(exempt_phrase: bool, ratio: float, max_ratio: float, landed: bool,
                                   prompts: Optional[Sequence[str]], prompts_current: bool) -> Verdict:
    """EVASION_CONTEXT_EXEMPT：owed＝照舊標記（不豁免）。exempt_phrase＝命中詞屬可豁免的延後語（wg_evasion 判）；ratio＝context
    用量（0.0＝量不出）；landed＝本回合 (k) 有內容或寫了交接檔；prompts＝本回合使用者原話（None＝沒有這個欄位）；
    prompts_current＝那份原話屬於目前的使用者回合。"""
    rule = "EVASION_CONTEXT_EXEMPT"
    if not exempt_phrase:
        return Verdict(rule, True, i18n.t("hook.release_rules.exempt_not_deferral"))
    if not ratio or ratio <= max_ratio:
        return Verdict(rule, True, i18n.t("hook.release_rules.exempt_ratio_below", ratio=f"{ratio:.2f}", max=f"{max_ratio:.2f}"))
    if not landed:
        return Verdict(rule, True, i18n.t("hook.release_rules.exempt_not_landed"))
    if not prompts or not prompts_current:
        return Verdict(rule, True, i18n.t("hook.release_rules.exempt_order_unknown"))
    if any(_DO_IT_NOW_RE.search(str(p or "")) for p in prompts):
        return Verdict(rule, True, i18n.t("hook.release_rules.exempt_user_said_now"))
    return Verdict(rule, False, i18n.t("hook.release_rules.exempt_granted", ratio=f"{ratio:.2f}"))


# ─── G6 階段 4（判斷入口盤點 P7）：退避留給 LLM 介入的入口。事實由 wg_evasion／handlers/stop 收，這裡只判結構與對應 ───
RULES.update({
    "NOT_DOING_DECLARED": "退避語（軟偵測與 DeferralGate）命中的那一行若本身就是「不做｜<哪一件>：<理由>」，或同一段文字有不做行而它的事項"
                          "出現在命中那一行 → 不標、不擋、留帳（guard log evasion_declared／deferral_declared）；理由要有文字內容、不是佔位。"
                          "說明句被詞表誤命中（「下個 session 開場會列出…」是在描述已驗過的事）→ 寫「不是退避｜<命中的詞或句>：因為 <理由>」"
                          "同樣只查有沒有理由、留帳。不帶前綴的白話句也算：命中那一行本身、或另一行帶到命中的詞，句中有因為／所以／"
                          "理由是／原因是（en：because／therefore／the reason is／reason:）且後面有理由 → 同樣不標、留帳"
                          "（擋訊息與舉證要求只教白話句，前綴寫法照收）。詞表各類的 exception 文字（風險、為什麼超出）附在提示裡給 LLM 寫理由用，程式不評理由內容。",
    "RED_ITEMS_ONLY_FROM_FAILURE_LINES": "紅測的失敗項只從失敗行取：pytest 摘要 FAILED／ERROR 開頭的節點行（扣掉之後的綠已跑到的 "
                                         "cleared_units）；沒有節點行時只認行首 FAIL／FAILED／ERROR 的行（unittest、go、jest）"
                                         "加上指令點名的案例檔。指令裡 # 開頭的註解行、git 輸出、Exit code 行都不是失敗項。"
                                         "擋訊息抬頭算還沒跑綠的支數與已綠的支數（不是幾筆紀錄），逐筆只列還沒跑綠的失敗項（已清的絕不列）與指令實際跑的那行（不是摘要第一行、不是註解），附重跑哪幾支檔就夠（還紅的那幾支所在的檔）；沒列出失敗項就說沒列出、"
                                         "要不截斷重跑。",
})

RULES["PROTOCOL_LINES_BOTH_LANGUAGES"] = ("模型照寫、程式要解析的宣告行（不做／追蹤／不是退避／等值證法／熱路徑／量測／負向對照／重載原因／建議／"
                                          "否決記憶／授權原句／派工／報告的空值「無」）：提示只教目前語言那一種記號（走語言表），解析式兩種語言都認"
                                          "（已存的舊帳、多機混用都要過）。新增或改記號要語言表那一行與解析式一起改，"
                                          "hooks/verify/verify_protocol_lines.py 把各語言提示裡的範例行餵回解析式。")
# 「追蹤｜<哪一件>：<現在不做的原因>」與舊寫法「不做｜…」同一種宣告（收尾那一問：快又有效的現在做，其餘各記一行追蹤）
_NOT_DOING_RE = lazy_re(r"(?:不做|追蹤|(?<![A-Za-z])(?:not[ -]doing|track(?:ing)?))\s*[｜|]\s*([^：:\n]{1,80}?)\s*[：:]\s*(.+)", re.IGNORECASE)
# 說明句被退避詞表誤命中（「下個 session 開場會列出…」是在描述已驗過的事）→ AI 說明這不是退避，程式只查有沒有理由、留帳
_NOT_EVASION_RE = lazy_re(r"(?:不是退避|(?<![A-Za-z])not[ -]evasion)\s*[｜|]\s*([^：:\n]{1,80}?)\s*[：:]\s*(?:因為|理由[：:]?|because\b|reason\s*[：:]?)?\s*(.+)", re.IGNORECASE)
# 白話說明句（不帶前綴）：句中有原因詞，後面接得出理由 → 同樣算回答（規則 NOT_DOING_DECLARED）；兩種語言都認
_PLAIN_REASON_RE = lazy_re(r"(?:因為|所以|理由是?\s*[：:]|原因是?\s*[：:]?|(?<![A-Za-z])(?:because|therefore|the\s+reason\s+is|reason\s*[：:]))\s*(.+)",
                           re.IGNORECASE)
_USER_SAID_RE = lazy_re(r"(?:使用者\s*(?:說|原話|的話|說的)|(?<![A-Za-z])user\s+said)\s*[：:]?\s*[「『\"“]([^「」『』\"”\n]{1,160})[」』\"”]", re.IGNORECASE)
_WS_RE = lazy_re(r"\s+")
_ITEM_STRIP_RE = lazy_re(r"[\s，,、：:（）()「」『』`*\-—–~～?？!！.。；;]")
_WORD_CHAR_RE = lazy_re(r"[A-Za-z0-9一-鿿]")


def _nows(s: Any) -> str:
    return _WS_RE.sub("", str(s or "")).lower()


def has_text(s: Any, min_chars: int = 2) -> bool:
    """有文字內容：至少 min_chars 個中文或英數字（純標點、「....」不算）。"""
    return len(_WORD_CHAR_RE.findall(str(s or ""))) >= min_chars


_ANGLE_SEGMENT_RE = lazy_re(r"<[^<>\n]*>")
# 擋訊息教 AI 填理由的範本佔位：<理由>、<理由：…>、<一句理由>、<為什麼…>（各閘的 hint 都這樣開頭）
_REASON_PLACEHOLDER_RE = lazy_re(r"<\s*(?:一句)?(?:理由|為什麼)[^<>\n]*>|<\s*(?:one[- ](?:line|sentence)\s+)?(?:reason|why)\b[^<>\n]*>", re.IGNORECASE)


def reason_present(reason: str, hint_texts: Sequence[str] = ()) -> bool:
    """理由有填：拿掉角括號片段之後還有任一字母或數字（任何語言），而且沒留著擋訊息的範本佔位：<理由…>、<為什麼…>，
    或角括號裡的字出現在呼叫端印給 AI 的範本說明 hint_texts 裡（半抄範本「留到下個 session，<理由>」不算）。
    理由裡引用標籤（「修正 <幣別> 標籤」）照算。只查有沒有，不評內容充不充分。"""
    text = str(reason or "")
    if _REASON_PLACEHOLDER_RE.search(text):
        return False
    for seg in _ANGLE_SEGMENT_RE.findall(text):
        inner = seg[1:-1].strip()
        if inner and any(inner in h for h in hint_texts if h):
            return False
    return any(ch.isalnum() for ch in _ANGLE_SEGMENT_RE.sub("", text))


def parse_not_doing(text: str) -> List[Dict[str, str]]:
    """收尾文字裡的不做行與不是退避行 → [{mode, item, reason, quote, line}]：mode＝not_doing（「不做｜<哪一件>：<理由>」）或
    disclaim（「不是退避｜<命中的詞或句>：因為 <理由>」，說明句被詞表誤命中時用）或 plain（沒前綴的白話句，含因為／所以／
    理由是／原因是〔en：because／therefore／the reason is／reason:〕，item 空；要對到命中的那一行或句中帶到命中的詞才算數，
    見 not_doing_covering）；quote＝「使用者說「…」」引用的片段（沒有＝空字串，不是退避行與白話句一律空）。"""
    out: List[Dict[str, str]] = []
    for raw in str(text or "").splitlines():
        m = _NOT_DOING_RE.search(raw)
        if m:
            reason = m.group(2).strip()
            q = _USER_SAID_RE.search(reason)
            out.append({"mode": "not_doing", "item": m.group(1).strip(), "reason": reason,
                        "quote": q.group(1).strip() if q else "", "line": raw.strip()[:240]})
            continue
        m = _NOT_EVASION_RE.search(raw)
        if m:
            out.append({"mode": "disclaim", "item": m.group(1).strip(), "reason": m.group(2).strip(), "quote": "",
                        "line": raw.strip()[:240]})
            continue
        m = _PLAIN_REASON_RE.search(raw)
        if m:
            out.append({"mode": "plain", "item": "", "reason": m.group(1).strip(), "quote": "", "line": raw.strip()[:240]})
    return out


def not_doing_covering(line: str, decls: Sequence[Dict[str, str]], phrase: str = "") -> Optional[Dict[str, str]]:
    """命中退避語的那一行對到哪一條不做行：那一行本身就是不做行（含白話說明句），或某條的事項（去標點、至少 2 字）出現在那一行，
    或某條白話說明句裡帶到命中的詞（phrase）。"""
    ln = _nows(line)
    for d in decls:
        if _nows(d["line"]) and _nows(d["line"]) in ln:
            return d
    for d in decls:
        item = _ITEM_STRIP_RE.sub("", d["item"]).lower()
        if len(item) >= 2 and item in _ITEM_STRIP_RE.sub("", str(line or "")).lower():
            return d
    ph = _nows(phrase).lower()
    if ph:
        for d in decls:
            if d.get("mode") == "plain" and ph in _nows(d["line"]).lower():
                return d
    return None


def not_doing_reason_hint(exception: str = "") -> str:
    """不做行範本裡「<理由：…>」那段說明：詞表那一類的 exception（去掉「除非附」），沒有就用通用的四種理由。"""
    return re.sub(r"^除非附\s*", "", str(exception or "")).strip().strip("「」") or i18n.t("hook.release_rules.not_doing_reason_default")


CLOSING_ASK = i18n.t("hook.release_rules.closing_ask", track_line=i18n.t("hook.release_rules.track_line"))
# 「只是描述」那半句只教白話句（前綴會原樣出現在給使用者看的回覆裡）；不是退避行照收（舊帳、照舊寫的模型）
PLAIN_DISCLAIM_ASK = i18n.t("hook.release_rules.plain_disclaim_ask")


def not_doing_hint(exception: str = "") -> str:
    return i18n.t("hook.release_rules.not_doing_hint", plain_disclaim_ask=PLAIN_DISCLAIM_ASK)


def not_doing_verdict(line: str, decls: Sequence[Dict[str, str]], prompts: Sequence[str], exception: str = "",
                      phrase: str = "") -> Verdict:
    """NOT_DOING_DECLARED：owed＝照舊標記或擋。line＝命中退避語的那一行；prompts＝近 3 則使用者原話（退避這一路不再核引用）。
    理由裡的角括號片段若是這個範本印給 AI 的說明（<不修的實際風險>）＝沒換掉的佔位，不算理由。"""
    hint_why = (not_doing_reason_hint(exception),)
    d = not_doing_covering(line, decls, phrase)
    if d is None:
        return Verdict("NOT_DOING_DECLARED", True, i18n.t("hook.release_rules.notdoing_missing"), (str(line or "").strip()[:120], not_doing_hint(exception)))
    if d.get("mode") == "disclaim":
        if reason_present(d["reason"], hint_why):
            return Verdict("NOT_DOING_DECLARED", False, i18n.t("hook.release_rules.notdoing_disclaimed", item=d['item'][:60], reason=d['reason'][:120]), (d["line"],))
        return Verdict("NOT_DOING_DECLARED", True, i18n.t("hook.release_rules.notdoing_disclaim_no_reason"), (d["line"], not_doing_hint(exception)))
    if d.get("mode") == "plain":
        if reason_present(d["reason"], hint_why):
            return Verdict("NOT_DOING_DECLARED", False, i18n.t("hook.release_rules.notdoing_plain", reason=d['reason'][:120]), (d["line"],))
        return Verdict("NOT_DOING_DECLARED", True, i18n.t("hook.release_rules.notdoing_plain_no_reason"), (d["line"], not_doing_hint(exception)))
    if d["quote"]:              # 使用者叫跳過：不再要求逐件引到原句（退避這一路），寫了就收、留帳
        return Verdict("NOT_DOING_DECLARED", False, i18n.t("hook.release_rules.notdoing_user_said", quote=d['quote'][:60], item=d['item'][:60]), (d["line"],))
    if reason_present(d["reason"], hint_why):
        return Verdict("NOT_DOING_DECLARED", False, i18n.t("hook.release_rules.notdoing_declared", item=d['item'][:60], reason=d['reason'][:120]), (d["line"],))
    return Verdict("NOT_DOING_DECLARED", True, i18n.t("hook.release_rules.notdoing_no_reason"), (d["line"], not_doing_hint(exception)))


def yes_no_declaration(text: str, label: Any) -> Optional[Dict[str, Any]]:
    """AI 回程式問句的宣告行「<label>｜是：<理由>」或「<label>｜不是：<理由>」（en：yes／no；label 可給多個，各語言的記號都認）→ 理由有填（reason_present）的最後一條：
    {"yes", "reason", "line"}；沒有回 None（理由空、純標點、範本佔位都不算）。只認行首（可帶空白、清單符號、粗體）：
    句中引用的宣告字樣（「不要寫成『否決記憶｜是：…』」）是說明不是答覆；寫了好幾條以最後一條為準。
    EXTRACT_VETO_NEEDS_JUDGMENT 用。"""
    labels = "|".join(re.escape(x) for x in ((label,) if isinstance(label, str) else label))
    rx = re.compile(rf"^[\s*\-•]*(?:{labels})\s*[｜|]\s*(不是|是|yes\b|no\b)\s*[：:]\s*(.+)", re.IGNORECASE)
    found = None
    for raw in str(text or "").splitlines():
        m = rx.match(raw)
        if m and reason_present(m.group(2)):
            found = {"yes": m.group(1).lower() in ("是", "yes"), "reason": m.group(2).strip()[:200], "line": raw.strip()[:240]}
    return found


CONFLICT_VERDICTS = ("conflict", "not_conflict")


def conflict_declarations(declared: Any) -> List[Dict[str, Any]]:
    """atom_write 的 conflict 參數（一個物件或物件陣列）→ 物件陣列；別的型別回空。"""
    if isinstance(declared, dict):
        return [declared]
    if isinstance(declared, list):
        return [d for d in declared if isinstance(d, dict)]
    return []


def conflict_declaration_verdict(candidates: Sequence[str], declared: Any) -> Tuple[Verdict, List[Dict[str, str]]]:
    """CONFLICT_DECLARED_BY_AI：candidates＝門檻篩出的候選卡名。每個候選都要有一條 {of: 候選名, verdict: conflict|not_conflict,
    why: 理由（reason_present）} → not owed，回照候選順序的宣告 [{of, verdict, why}]；owed＝要（重新）宣告，why 列出缺的與寫錯的。
    宣告了不在候選裡的卡不算錯，略過不收。"""
    decls = conflict_declarations(declared)
    problems: List[str] = []
    got: List[Dict[str, str]] = []
    for name in candidates:
        mine = [d for d in decls if str(d.get("of", "")).strip() == name]
        d = mine[0] if mine else None
        if d is None:
            problems.append(i18n.t("hook.release_rules.conflict_undeclared", name=name))
        elif len({str(x.get("verdict", "")).strip() for x in mine}) > 1:
            problems.append(i18n.t("hook.release_rules.conflict_two_verdicts", name=name))
        elif str(d.get("verdict", "")).strip() not in CONFLICT_VERDICTS:
            problems.append(i18n.t("hook.release_rules.conflict_bad_verdict", name=name))
        elif not reason_present(str(d.get("why", ""))):
            problems.append(i18n.t("hook.release_rules.conflict_no_why", name=name))
        else:
            got.append({"of": name, "verdict": str(d["verdict"]).strip(), "why": str(d["why"]).strip()[:200]})
    if problems:
        return Verdict("CONFLICT_DECLARED_BY_AI", True, i18n.t("hook.release_rules.conflict_declare_each", problems=i18n.t("hook.release_rules.semi_sep").join(problems))), []
    hit = [d["of"] for d in got if d["verdict"] == "conflict"]
    why = i18n.t("hook.release_rules.conflict_declared", names=i18n.t("hook.release_rules.list_sep").join(hit)) if hit else i18n.t("hook.release_rules.conflict_none")
    return Verdict("CONFLICT_DECLARED_BY_AI", False, why, tuple(f"{d['of']}：{d['verdict']}：{d['why']}" for d in got)), got


_FAILED_UNIT_RE = lazy_re(r"^(?:FAILED|ERROR)\s+(\S+)", re.MULTILINE)


def failed_units(summary: Any) -> List[str]:
    """紅測摘要裡 pytest 逐支列出的失敗（FAILED／ERROR 開頭那幾行的節點或檔，收集錯誤只有檔），小寫正斜線；沒列就空。"""
    return list(dict.fromkeys(m.group(1).replace("\\", "/").lower() for m in _FAILED_UNIT_RE.finditer(str(summary or ""))))


_FAILURE_LINE_RE = lazy_re(r"^\s*(?:-{2,3}\s*)?(?:FAILED|FAIL|ERROR)\b.*$", re.MULTILINE)
# 註解：行首的 #，或前面是空白的 #（shell 只在字首把 # 當註解開頭）
_COMMENT_RE = lazy_re(r"(?:^|(?<=\s))#.*$", re.MULTILINE)


def red_units(entry: Dict[str, Any]) -> List[str]:
    """RED_ITEMS_ONLY_FROM_FAILURE_LINES：這筆紅測還算紅的那幾支（failed_units 扣掉之後的綠已跑到的 cleared_units）。"""
    done = set((entry or {}).get("cleared_units") or ())
    return [u for u in failed_units((entry or {}).get("summary", "")) if u not in done]


def failure_lines(summary: Any) -> List[str]:
    """沒有 pytest 節點行時的失敗行：行首 FAIL／FAILED／ERROR（可帶 go 的 ---）的那幾行，去頭尾空白；其他行不是失敗項。"""
    return [m.group(0).strip() for m in _FAILURE_LINE_RE.finditer(str(summary or ""))]


def cmd_run_line(cmd: Any) -> str:
    """指令實際跑的部分（去掉 # 註解，多行併成一行）：擋訊息與比對用，AI 寫在指令註解裡的不做行不算指令。"""
    return " ".join(ln.strip() for ln in _COMMENT_RE.sub("", str(cmd or "")).splitlines() if ln.strip())


def cleared_units(entry: Dict[str, Any]) -> List[str]:
    """這筆紅測逐支列出的失敗裡，之後的綠已經跑到的那幾支（cleared_units 與 failed_units 的交集，照摘要順序）。"""
    done = set((entry or {}).get("cleared_units") or ())
    return [u for u in failed_units((entry or {}).get("summary", "")) if u in done]


def red_unit_files(units: Sequence[str]) -> List[str]:
    """這幾支紅案所在的檔（去重保序）：重跑這幾支檔就夠。"""
    return list(dict.fromkeys(str(u).split("::", 1)[0] for u in units))


def red_count_label(failing: Sequence[Dict[str, Any]]) -> str:
    """擋訊息抬頭的數字：還沒跑綠的支數（逐支列出的扣掉已清；沒列出的整筆算 1 支），不是幾筆紀錄；真的有綠掉幾支才附「（M 支已綠）」
    （「0 支已綠」讀起來像清過帳卻一支沒綠，實跑誤導過 AI）。"""
    left = sum(len(red_units(f or {})) or 1 for f in failing)
    done = sum(len(cleared_units(f or {})) for f in failing)
    return i18n.t("hook.release_rules.red_left", left=left) + (i18n.t("hook.release_rules.red_done", done=done) if done else "")


RERUN_FILES_SHOWN_MAX = 600


def red_rerun_files_label(entry: Dict[str, Any]) -> str:
    """這筆紅測還沒跑綠的那幾支所在的檔，重跑這幾支檔就夠（整檔跑綠＝那檔的紅案全清，GREEN_CLEARS_ONLY_CASES_IT_RAN）；
    沒逐支列出的回空（由 _rerun_scope 給範圍）。太長就只列前三支加支數。"""
    files = red_unit_files(red_units(entry))
    if not files:
        return ""
    shown = i18n.t("hook.release_rules.list_sep").join(files)
    if len(shown) > RERUN_FILES_SHOWN_MAX:
        shown = i18n.t("hook.release_rules.list_sep").join(files[:3]) + i18n.t("hook.release_rules.red_more_n", count=len(files))
    return i18n.t("hook.release_rules.red_rerun_prefix") + shown


def red_item_label(entry: Dict[str, Any], shown: int = 3) -> str:
    """擋訊息裡這筆紅測的失敗項：逐支列還沒跑綠的節點（已清的絕不列）；沒有就列失敗行；都沒有就明說輸出沒列出是哪一支。"""
    units = red_units(entry)
    if units:
        return i18n.t("hook.release_rules.list_sep").join(units[:shown]) + (i18n.t("hook.release_rules.red_more_n", count=len(units)) if len(units) > shown else "")
    lines = failure_lines(entry.get("summary", ""))
    if lines:
        return i18n.t("hook.release_rules.list_sep").join(ln[:100] for ln in lines[:shown])
    return i18n.t("hook.release_rules.red_no_failure_lines")


# 使用者原話的子句與否定字（口令閘 pre_tool_use_commit_order._order_negated 用）。否定詞表只會多擋不會多放：
# 子句以逗號、句號、分號、問嘆號、換行為界；頓號與「或」不斷，否定會跨列舉
CLAUSE_END_RE = lazy_re(r"[，,。！？!?；;\n]")
NEG_WORD_RE = lazy_re(r"不要|不可以|不能|不行|不用|不必|不准|不許|禁止|先不|先別|(?<![特分類個區識差告性級])別|勿|暫不|暫緩"
                         r"|\b(?:don'?t|do\s+not|not|never|no)\b", re.IGNORECASE)


# ─── 閘小修 006 追蹤帳本同一件 ───
RULES.update({
    "TRACKING_SAME_ITEM_NOT_REWRITTEN": "追蹤帳本唯一寫入口 wg_harvest.append_tracking（寫入端：退縮閘那一問的「追蹤｜…」行）：open 列寫進去前，"
                                        "對帳上（含同一批較早的列）部位相容（相同或一邊沒寫）的未結項：① AI 在那行行尾寫了"
                                        "「｜同追蹤項：<那筆裡連續至少 8 字>」而去標點空白後恰好是一筆的一段 → 換成新說法（新列帶 supersedes、"
                                        "同時寫結案列關掉舊的）；對不到或對到多筆 → 不合併、照記、stderr。② 沒宣告但跟某筆部位相同（嚴格相等）、原文相同"
                                        "（不分 session）→ 不重記、stderr；字面相近（只差括號註、開頭相同）程式不併，併錯會吞掉一件。"
                                        "換句話說的同一件程式不判，交 ①。",
})
# ─── G7 等值與熱路徑 ───
# 重構意圖收尾要有等值證法三類收據（或附理由的不適用宣告），熱路徑答「是」要有量測收據。事實（意圖、改檔、收據、收尾文字）
# 由 handlers/stop.py 的 Equivalence Gate 收，這裡只判；判斷（適不適用、是不是熱路徑、量法）交 AI 宣告並附理由，程式只核對有沒有答、
# 收據在不在。
RULES.update({
    "REFACTOR_NEEDS_EQUIVALENCE": "意圖 refactor、本回合改過程式檔、宣告完成 → 最後一次改程式檔之後要有三筆 PRESERVE_CHECK PASS 收據"
                                  "（指令各帶 --mutation order／side_effect／boundary，沒紅），或收尾文字一行"
                                  "「等值證法｜不適用｜<理由>」（理由有文字內容、不是佔位；留帳 guard-equivalence.jsonl）。"
                                  "缺 → 照 reconcile_gate.max_blocks_per_turn 擋，擋滿問使用者。意圖（state turn_intent）只由使用者本人打的字判"
                                  "（user_typed_text；同伴訊息、背景通知沿用上一個意圖），AI 自己說「重構」不會把自己擋住。",
    "PERF_HOT_PATH_NEEDS_MEASURE": "意圖 refactor 或 perf、本回合改過程式檔、宣告完成 → 收尾文字要答「熱路徑｜是｜<哪裡>」或"
                                   "「熱路徑｜否｜<為什麼>」。答是 → 最後一次改程式檔之後要有量測收據（`<NAME> DONE k=v` 哨兵，要帶 k=v 數字；"
                                   "pytest 統計行轉成的 PYTEST_MEASURE 沒有數字不算）或"
                                   "「量測｜不做｜<理由>」（留帳）；答否附理由 → 放行（留帳）。沒答 → 每個使用者回合擋一次；"
                                   "答了但缺收據或缺理由 → 照 reconcile_gate.max_blocks_per_turn 擋，擋滿問使用者。是不是熱路徑、怎麼量由 AI 判。",
})

RULES["EQUIVALENCE_LOOP_EXPANDED"] = ("三類變異寫在一條 for 迴圈裡跑（`for m in order side_effect boundary; do … --mutation $m …; done`，"
                                      "清單每項字面、本體沒有指令位置上的 break／continue／exit／return；引號裡的字樣不算）→ 每份展開的本體各算一筆"
                                      "收據，條件是那筆收據的 PRESERVE_CHECK PASS 行數（哨兵帳 n）不少於展開份數、沒有 FAIL、沒紅；"
                                      "展開在 handlers/stop_equivalence._loop_mutation_receipts（lib/overview_hub.bash_for_bodies），判類別照 proved_mutations。")
RULES["EQUIVALENCE_NA_DECLARED_ALWAYS_LOGGED"] = ("收尾文字有「等值證法｜不適用｜<理由>」（理由有文字內容、不是佔位）→ 每次都留帳 guard-equivalence.jsonl "
                                                  "not_applicable（行、理由、needed＝等值閘這回合管不管），排在所有收尾閘前面："
                                                  "意圖不是重構、本回合沒改程式、前面的閘先擋下都照記；"
                                                  "同一個使用者回合同一行只記一筆（handlers/stop._declared_once）。")
EQUIVALENCE_MUTATIONS = ("order", "side_effect", "boundary")
EQUIVALENCE_SENTINEL = "PRESERVE_CHECK"
EQUIVALENCE_ENTRY = i18n.t("hook.release_rules.equivalence_entry")
HOT_PATH_ENTRY = i18n.t("hook.release_rules.hot_path_entry")
_MUTATION_ARG_RE = lazy_re(r"--mutation(?:\s+|=)[\"']?(order|side_effect|boundary)\b")
_EQ_NA_RE = lazy_re(r"(?:等值證法|(?<![A-Za-z])equivalence(?:[ -]proof)?)\s*[｜|]\s*(?:不適用|not[ -]applicable|n/?a\b)\s*(?:[｜|]\s*(.*))?$", re.IGNORECASE)
_HOT_RE = lazy_re(r"(?:熱路徑|(?<![A-Za-z])hot[ -]path)\s*[｜|]\s*(是|否|yes\b|no\b)\s*(?:[｜|]\s*(.*))?$", re.IGNORECASE)
_MEASURE_SKIP_RE = lazy_re(r"(?:量測|(?<![A-Za-z])measure(?:ment)?)\s*[｜|]\s*(?:不做|skip\b)\s*(?:[｜|]\s*(.*))?$", re.IGNORECASE)
# 擋訊息範例的角括號佔位（角括號裡有中文說明，或英文範例的 <where>／<why>／<reason…>）；程式的泛型 List<int> 不算
_EXAMPLE_PLACEHOLDER_RE = lazy_re(r"<[^<>\n]*[一-鿿][^<>\n]*>|<\s*(?:where|why|reason)\b[^<>\n]*>", re.IGNORECASE)


def proved_mutations(receipts: Iterable[Tuple[Any, ...]]) -> List[str]:
    """(指令, 哨兵「名稱:結論」, exit[, …]) → 證到的類別（照三類順序）：有 PRESERVE_CHECK:PASS、沒紅、指令帶 --mutation <類>。
    一筆收據只算一類：取指令裡最後一個 --mutation（preserve-check.py 的 argparse 單值參數，重複指定只跑最後一個；
    三次串成一條指令的，哨兵同一行只記一次，也只算最後一類，三類要分三次跑）。
    收據資格（指令完整、沒自己寫哨兵字樣、在最後一次改檔之後）由呼叫端先篩。"""
    got = set()
    for cmd, verdicts, exit_code, *_ in receipts:
        if f"{EQUIVALENCE_SENTINEL}:PASS" not in {str(v).upper() for v in verdicts or ()} or receipt_red(verdicts, exit_code):
            continue
        found = _MUTATION_ARG_RE.findall(str(cmd or ""))
        if found:
            got.add(found[-1])
    return [m for m in EQUIVALENCE_MUTATIONS if m in got]


def has_measure(receipts: Iterable[Tuple[Any, ...]]) -> bool:
    """(指令, 哨兵「名稱:結論」, exit, 這筆收據各 DONE 哨兵的 k=v 清單) → 有一筆沒紅、而且至少一個 DONE 帶 k=v（`<NAME> DONE k=v`
    的量測數字）。只有 DONE 沒有數字的不算：設定把 pytest 統計行轉成的 PYTEST_MEASURE:DONE 沒有 k=v，跑一般測試不等於量了熱路徑。"""
    for _cmd, verdicts, exit_code, *rest in receipts:
        kvs = rest[0] if rest else ()
        if not receipt_red(verdicts, exit_code) and any(kv for kv in kvs or ()):
            return True
    return False


def parse_equivalence_lines(text: str) -> Dict[str, List[Dict[str, str]]]:
    """收尾文字裡的三種入口行 → {"na": [{reason, line}], "hot": [{answer, why, line}], "skip": [{reason, line}]}，一行一條。
    行首的 markdown 記號（`、*、-、>）與行尾的 `、* 先剝掉（行尾的 > 留著：它可能是角括號佔位的一半）。
    熱路徑行後面還留著擋訊息的角括號佔位（照抄入口寫法）不算回答。"""
    out: Dict[str, List[Dict[str, str]]] = {"na": [], "hot": [], "skip": []}
    for raw in str(text or "").splitlines():
        ln = raw.strip().lstrip("`*->").strip().rstrip("`*").strip()
        m = _EQ_NA_RE.search(ln)
        if m:
            out["na"].append({"reason": (m.group(1) or "").strip().strip("`"), "line": ln[:200]})
            continue
        m = _HOT_RE.search(ln)
        if m and not _EXAMPLE_PLACEHOLDER_RE.search(m.group(2) or ""):
            answer = "是" if m.group(1).lower() in ("是", "yes") else "否"
            out["hot"].append({"answer": answer, "why": (m.group(2) or "").strip().strip("`"), "line": ln[:200]})
            continue
        m = _MEASURE_SKIP_RE.search(ln)
        if m:
            out["skip"].append({"reason": (m.group(1) or "").strip().strip("`"), "line": ln[:200]})
    return out


def equivalence_verdict(proved: Sequence[str], na: Sequence[Dict[str, str]]) -> Verdict:
    """REFACTOR_NEEDS_EQUIVALENCE：owed＝三類沒證齊、也沒有附理由的不適用宣告。"""
    ok = next((d for d in na if reason_present(d.get("reason", ""))), None)
    if ok:
        return Verdict("REFACTOR_NEEDS_EQUIVALENCE", False, i18n.t("hook.release_rules.equiv_na_declared", reason=ok['reason'][:120]), (ok["line"],))
    missing = [m for m in EQUIVALENCE_MUTATIONS if m not in proved]
    if not missing:
        return Verdict("REFACTOR_NEEDS_EQUIVALENCE", False, i18n.t("hook.release_rules.equiv_all_present"))
    why = (i18n.t("hook.release_rules.equiv_na_no_reason", missing=i18n.t("hook.release_rules.list_sep").join(missing)) if na
           else i18n.t("hook.release_rules.equiv_missing", missing=i18n.t("hook.release_rules.list_sep").join(missing)))
    have = i18n.t("hook.release_rules.equiv_proved", proved=i18n.t("hook.release_rules.list_sep").join(proved)) if proved else i18n.t("hook.release_rules.equiv_proved_none")
    return Verdict("REFACTOR_NEEDS_EQUIVALENCE", True, why, (have, *(d["line"] for d in na[:2]), i18n.t("hook.release_rules.equiv_entry", entry=EQUIVALENCE_ENTRY)))


def hot_path_verdict(hot: Sequence[Dict[str, str]], skip: Sequence[Dict[str, str]], measured: bool) -> Verdict:
    """PERF_HOT_PATH_NEEDS_MEASURE：owed＝沒答、答是但沒量測收據也沒附理由的不做、答否沒附理由。有一行答是就照是判（嚴的那邊）。"""
    entry = i18n.t("hook.release_rules.equiv_entry", entry=HOT_PATH_ENTRY)
    yes = [h for h in hot if h["answer"] == "是"]
    if yes:
        where = yes[0]["why"][:80] or i18n.t("hook.release_rules.no_where")
        if measured:
            return Verdict("PERF_HOT_PATH_NEEDS_MEASURE", False, i18n.t("hook.release_rules.hot_path_measured", where=where), (yes[0]["line"],))
        ok = next((d for d in skip if reason_present(d.get("reason", ""))), None)
        if ok:
            return Verdict("PERF_HOT_PATH_NEEDS_MEASURE", False, i18n.t("hook.release_rules.hot_path_skip_declared", where=where, reason=ok['reason'][:120]),
                           (yes[0]["line"], ok["line"]))
        why = (i18n.t("hook.release_rules.hot_path_skip_no_reason", where=where) if skip
               else i18n.t("hook.release_rules.hot_path_no_receipt", where=where))
        return Verdict("PERF_HOT_PATH_NEEDS_MEASURE", True, why, (yes[0]["line"], *(d["line"] for d in skip[:1]), entry))
    no = [h for h in hot if h["answer"] == "否"]
    ok = next((h for h in no if reason_present(h["why"])), None)
    if ok:
        return Verdict("PERF_HOT_PATH_NEEDS_MEASURE", False, i18n.t("hook.release_rules.hot_path_no", why=ok['why'][:120]), (ok["line"],))
    if no:
        return Verdict("PERF_HOT_PATH_NEEDS_MEASURE", True, i18n.t("hook.release_rules.hot_path_no_no_reason"), (no[0]["line"], entry))
    return Verdict("PERF_HOT_PATH_NEEDS_MEASURE", True, i18n.t("hook.release_rules.hot_path_unanswered"), (entry,))


# ─── 閘小修 008 A：閘的判定與提示（事實由各自的模組收，這裡只登錄規則名與說明） ───
RULES.update({
    "USER_TURN_KEY_KEPT": "使用者回合鍵（turn_prompts_seq）不掉：state 在 compact／resume 重建時回合編號與回合鍵照搬"
                          "（session_start_state._CARRY_ON_REBUILD：turn_seq、turn_prompts_seq、user_turn_count、turn_open、turn_typed）；"
                          "鍵還是不在（state 從零建）時，UserPromptSubmit 第一則進來的訊息就算是同伴訊息、背景通知也把鍵錨在這一則"
                          "（ups_gates.track_turn_prompts；不加 user_turn_count；寫碼守門關照舊不錨），之後照 TURN_SINCE_USER_PROMPT 前進。鍵不在時 user_turn "
                          "退回逐則前進的 turn_seq，每則同伴訊息都被當成新使用者回合（各閘每回合的擋次與預算重來）。",
    "COMPLETION_CLAIM_PER_SENTENCE": "宣告完成（wg_evasion.claims_completion）：最後 2000 字裡有「這則之後工作還在繼續」的話（仍在等、"
                                     "等待…回報、尚未開始）整則不算；否則逐句看，有一句有完成詞、而那一句本身沒有其餘排除詞（還沒／尚未…完成、"
                                     "待補、中途、進行中）就算，這幾個只取消它自己那一句；收尾閘往前找宣告完成的那則（wg_evasion.turn_completion_text）同一套；"
                                     "句界＝句號、驚嘆號、問號、換行，逗號、分號不切（「A2 已完成，仍在等 A1 回報」仍是中途）。"
                                     "收割待補閘的「中途狀態句不擋」（wg_harvest.in_progress_text）同源：另有一句宣告完成就不算中途。",
    "GATE_TEXT_AVOIDS_EVASION_WORDS": "閘的擋訊息與提示（hooks／lib 送得到 AI 眼前的字串）不用會中退避詞表（memory/_meta/forbidden-phrases.json）"
                                      "的字句：AI 在回覆裡照抄被擋的那則時，退避偵測不開引用豁免，照抄的字會被記成 AI 退避。"
                                      "改說法、不改偵測面；守門案例對每則字串跑 detect_evasion（verify_evasion_guard）。",
    "SUBPROCESS_RUN_LOOKED_UP_AT_CALL": "跑子行程的函式不把 subprocess.run 綁成參數預設值：預設 None、呼叫當下才取 subprocess.run。"
                                        "綁在定義時，測試的 git 錄製重播換掉 subprocess.run 也攔不到，結果看匯入順序、錄製檔對不上。",
})


# ─── 閘的三件設計題（無頭警報後資料閘照擋、唯讀 Bash 讀檔、暫存目錄專案寫入）：判定在各自的模組，這裡只登錄規則名與說明 ───
RULES.update({
    "CHAIN_HEADLESS_KEEPS_DATA_GATES": "沒人能答（無頭、子代理）時連鎖斷路器警報之後，會改使用者資料的閘照擋（含讓警報響的那一次），其餘閘照舊只記錄。"
                                       "哪幾道與理由見 hooks/wg_chain.py 的 RULES 同名條與 KEEP_BLOCKING（判定 keeps_blocking）。",
    "SHELL_READ_COUNTS_LIKE_READ": "唯讀 Bash／PowerShell 讀檔跟 Read 同效（讀檔帳的讀過部位檔用 wg_overview.read_targets）："
                                   "一條指令讀好幾個檔每個都照記（跟送幾個 Read 一樣）；MSYS 寫法 /c/x 當 C:/x"
                                   "（跟寫檔判定 wg_core._write_target_abs 同一個檔）；會印出命中行的 grep 不帶 -n 也算（只印檔名、筆數或不印的 -l、-L、-c、-q 帶了 -n 也不算）；"
                                   "開頭 `cd <目錄> &&` 之後的相對路徑照那個目錄補（中間的 cd 不追）。其餘照 BASH_READONLY_COUNTS_AS_READ。",
    "SHELL_WRITE_COMMAND_NOT_A_READ": "Bash／PowerShell 指令有寫檔目標（wg_core.write_paths_from_tool 判出任何目標，含判不出的；重導向 >、tee、"
                                      "sed -i、Out-File…）就不是唯讀：整條讀到的檔都不算讀過；`2>&1`、`> /dev/null` 不是寫檔目標。",
    "EPHEMERAL_WRITE_NOTED_ONCE": "專案放在系統暫存目錄底下（handlers/_shared._is_ephemeral_path 的暫存根那一支），寫入照舊不記進改檔清單；"
                                  "同一 session、同一個專案根（版控根，沒有就 cwd，再沒有就暫存根底下第一層）第一次印一行 stderr "
                                  "[Guardian:EphemeralWrite] 說明沒記、收尾閘看不到（_shared.note_ephemeral_skip）；不在暫存根底下、只因快取目錄"
                                  "（__pycache__、.pytest_cache）判成暫存的不是專案，不印。",
})
RULES.update({
    "CHAIN_NO_EDIT_NO_EDGE": "連鎖斷路器：兩次擋之間的動作都沒改到檔（重跑、沒寫入目標的指令、重交報告）不算修補，同一道閘不接邊、"
                             "不算同閘次數。判定與「改到檔」的清單見 hooks/wg_chain.py 的 RULES 同名條（changes_files）。",
    "CHAIN_ABORT_SHOWS_REPLACED_BLOCK": "連鎖斷路器警報在哪一次響，那道閘原本的擋訊息（含附註）照附在取代它的中止通知或停手訊息最後（截長留開頭）。"
                                        "見 hooks/wg_chain.py 的 RULES 同名條（notice_text／halt_text 的 replaced）。",
})


# ─── 卡片來源自動填：使用者原話（判定在 hooks/wg_provenance.py，這裡只登錄規則名與說明） ───
RULES.update({
    "QUOTE_FROM_USER_OPENED_TURN": "卡片的 Quote 只取寫卡那一回合是使用者本人打字開的原話（wg_provenance._turn_quote；回填工具 "
                                   "atom-provenance-backfill 的 not_user_turn 同一條）：主 session 的 state.turn_typed 是 False"
                                   "（同伴訊息、背景通知開的續跑回合，turn_prompts 沿用前一回合原話給口令閘用）→ 不填；子代理（hook 帶 "
                                   "agent_id）不看 state、不拿子代理檔的任務 prompt，改由子代理檔第一筆的 promptId 對主檔開那一回合的紀錄"
                                   "（wg_provenance._subagent_opener），lib/provenance.is_human_record 是才填（isSidechain 一律不算真人）；"
                                   "貼上的內容（lib/harness_text.strip_pasted）不當原話。守門總開關開關都套。",
})


# ─── 寫碼回合的記憶注入只送該到的（判定在 hooks/handlers/ups_inject.assemble_injection，這裡只登錄規則名與說明） ───
RULES.update({
    "CODING_TURN_FULL_ONLY_ON_TRIGGER": "寫碼回合（守門總開關開、而且這個使用者回合已經改過程式檔：wg_core.coding_turn，"
                                        "ups_inject._lean_turn 看它；prompt 關鍵字判成的寫碼意圖不算，所以使用者打字開的第一則永遠不瘦身、"
                                        "同回合排隊進來的後續 prompt 在改過碼之後才瘦身）記憶卡只有 trigger 命中的給整段"
                                        "（含原有的同題節錄、塞不下時的印象節錄）；bm25／vector／related 命中的不看 hot／cold 一律走 cold 一行"
                                        "（form＝cold，取用端稽核只追 trigger 命中的，不受影響）。一行送過的卡照舊進 injected_atoms"
                                        "（搜尋段不再給它當候選、失念偵測當它注入過），之後的寫碼回合被 trigger 命中時從全池補回候選給整段"
                                        "（ups_inject._line_upgrades，來源記 trigger）。總開關關、或不是寫碼回合照舊。",
    "POINTER_NO_NAME_ECHO": "寫碼回合的一行指標（cold 行、budget 塞不下退的路標）摘要或標題只是卡名再寫一次時不重印，只留卡名＋路徑"
                            "（wg_atoms_budget.title_echoes_name：去掉標點、空白、大小寫與截斷的 … 後是卡名的開頭）；摘要是印象行、或比卡名多資訊的照留。",
    "VECTOR_CONFIDENT_FULL": "向量找到、照 hot／cold 判成 cold（本來只給一行路標）的卡，若它最像這句的那一段語意分數"
                             "（section_hints[卡][0].score）≥ vector_search.full_text_min_score（預設 0.70，用 qwen3-embedding 量的，換嵌入模型要重量）"
                             "就升成 hot 給全文（ups_inject._vector_confident）；寫碼回合（_lean_turn）照舊一行，沒有分數（舊服務不回 sections）"
                             "不升，trigger／bm25／related 命中的不受影響。升熱後仍受 per-turn 硬頂三態約束。",
    "NO_RESEND_AFTER_RESUME": "寫碼回合同一張卡在這個 session 最近一次壓縮之後已整段送出過（injection_log 的 form_final＝ok、不是只抽了"
                              "命中章節 sections，送出時間 at 晚於 pre_compact_snapshot／post_compact_at 一秒以上：ups_inject.delivered_forms"
                              " 的 full），resume 清空 injected_atoms 後再命中只給一行指回（form＝seen，不算路標、取用端稽核不追問）；"
                              "壓縮之後、之前只送過一行或只送章節、判不出先後的照常送。送出時間與章節標記只在總開關開時記。",
})


# ─── 收尾一次交齊（事實與時點在 handlers/post_tool_use.py 收尾檢核段、handlers/post_tool_batch.closing_call，這裡只登錄規則名與說明） ───
RULES.update({
    "CLOSING_CALL_ALL_THREE": "收尾那批（handlers/post_tool_batch.closing_call：收尾類提醒靠它）認兩支：收尾檢核（一次交齊時知識收割也在裡面）、"
                              "knowledge_harvest_report；任一支所在的那批就是收尾前最後一個工具回應。",
})


# ─── 驗證批次閘（PreToolUse Bash／PowerShell；事實與擋次在 hooks/wg_verify_batch.py，這裡只登錄規則名與說明；不歸寫碼守門開關管） ───
RULES.update({
    "VERIFY_FULL_RUN_NEEDS_USER_ORDER": "會拖時間的整組驗證（run_verify.py 不帶參數；pytest 沒點名檔，即沒有位置參數或只有目錄，也沒 -k／-m／--lf 這類縮範圍選項；"
                                        "PYTEST_ADDOPTS 縮了範圍不算整組；會拖時間＝指令跑的樹底下符合 verify_case_globs 的測試檔 ≥ large_suite_files〔數到門檻停、"
                                        "state.verify_batch_suite_files 每根快取一筆〕）要本回合使用者原話有口令（guard.verify_batch.full_run_keywords，預設 整組／全量／"
                                        "全部測試／run_verify；原話取法同 CommitOrder：state.turn_prompts 經 user_typed_prompts，背景通知、子代理回報不算）"
                                        "→ 沒口令擋，擋訊息說測試檔幾支。測試檔沒到門檻的整組沒口令也放行、留帳 reason=small。"
                                        "解析不了的指令（heredoc、eval、bash -c）不管。",
    "VERIFY_SAME_BATCH_ALREADY_GREEN": "同一組驗證指令（self_receipt 正規化後的 程式＋參數；`python -m pytest` 與 `pytest` 同一組、直譯器選項不算）"
                                       "在 state 收據（verify_receipts）裡最近一筆是綠的（沒有 FAIL 哨兵、結束碼 0；結束碼不明而有 PASS 哨兵也算），而且收據之後本 session"
                                       "（子代理看自己的 agent_modified_files）沒有改檔（收據 seq 對改檔 last_seq；兩邊都沒序號才比 UTC 時間）→ 擋"
                                       "「這批改動已驗證過：收據時間、指令、綠」。上次紅、之後有改檔、改檔少序號又少時間（分不出先後）→ 放行。"
                                       "口令只開整組的門、不洗掉已驗過：全量綠了沒改檔再跑全量照擋。",
    "VERIFY_BATCH_BLOCK_ONCE_PER_TURN": "驗證批次閘每個使用者回合每條規則最多擋 1 次（wg_core.deny_cap cap=1），第 2 次放行、留帳 released、stderr 說明已放行；"
                                        "擋訊息格式 `✗ (r) <規則名>：<一句現象>｜證據：<一行一證據>`；擋下與放行都留帳 Logs/guard-verify_batch.jsonl；"
                                        "閘自己出錯放行留帳 error（GATE_SELF_ERROR）。",
})


# ─── 驗證檔檔頭閘（PreToolUse Bash／PowerShell 的 git commit；判法在 hooks/wg_verify_header_gate.py，這裡只登錄規則名與說明） ───
RULES["VERIFY_HEADER_GUARD"] = ("git commit 那刻，這次提交新增進版控（HEAD 沒有這個路徑；改名、修改、刪除不算）、路徑有一段叫 verify、"
                                "副檔名 .py／.js 的檔，前 40 行要有一行 `守：<路徑>` 或 `Guards: <路徑>`（逗號或頓號分開多個，相對 repo 根，"
                                "每個都要是 repo 裡存在的檔、不能指自己；輔助模組寫它服務的測試檔）→ 沒有就擋：寫不出守的是哪個檔＝一次性腳本，"
                                "放 %SystemDrive%\\ClaudeWork 或 memory/_staging。conftest.py、__init__.py、cassettes／fixtures 底下免檢。"
                                "要提交哪些檔跟隱私閘同一份判法（tools/project-smells.py commit_entries，含同一條指令前面 git add 要加的）；"
                                "拆不出、git 查詢失敗放行並留 stderr；包在 bash -c、別名裡的 commit 不查。"
                                "只在被提交的 repo 是記憶系統自己的程式庫（跟程式碼根同一個 .git，含 worktree）時查，開關 verify_header_gate.enabled；"
                                "別的專案預設不查，專案自己在 <repo 根>/.claude/workflow/config.json 寫 verify_header_gate.enabled=true 才查。"
                                "判法在 hooks/wg_verify_header_gate.check，入口 handlers/pre_tool_use（隱私閘之後）。")


# ─── 版號閘（PreToolUse Edit／Write／Bash／PowerShell；判法在 hooks/wg_version_gate.py，這裡只登錄規則名與說明） ───
RULES["VERSION_NEEDS_USER_NUMBER"] = ("記憶系統程式庫 version.json 的版號由使用者定：要寫進去的 guardian 值（Edit／Write 的新內容；"
                                      "Bash／PowerShell 指令同時提到 version.json 或 bump-version 和 x.y.z 字樣）每個都要逐字出現在本回合"
                                      "使用者自己打的話裡（貼上的不算、跟檔裡現在的值相同的不算）→ 沒有就擋：先列目前版號、最近幾次發版、"
                                      "三個候選（升第三碼／第二碼／第一碼）用 AskUserQuestion 問，他說了版號再改。"
                                      "只管跟程式碼根同一個 .git 的 repo（含 worktree），開關 version_gate.enabled；state 讀不到放行並留 stderr。"
                                      "判法在 hooks/wg_version_gate.check，入口 handlers/pre_tool_use（驗證檔檔頭閘之後）。")


# ─── 暫存路徑閘（PreToolUse Bash／PowerShell；判法在 hooks/wg_temp_path_gate.py，這裡只登錄規則名與說明） ───
RULES["TEMP_PATH_OUTSIDE_WORKROOT"] = ("Bash／PowerShell 指令只看四類動作，其餘不管："
                                       "(a) 測試暫存：pytest --basetemp、TMPDIR／TEMP／TMP／WG_CLAUDE_DIR／PYTEST_DEBUG_TEMPROOT 賦值（含 export、$env:X=）"
                                       "的值是絕對路徑而且不在允許區 → 擋；"
                                       "(b) 隔離複本：git worktree add 的目標不在允許區 → 擋；git clone 的目標只在第一層目錄不存在時擋（落在已存在的"
                                       "根層第一層資料夾底下＝真專案）；"
                                       "(c) 根層新建：mkdir／md／New-Item 的目標與上面抓到的路徑，第一層目錄（C:\\t、/c/w1）在磁碟上不存在 → 擋；"
                                       "(d) 專案裡的暫存夾：mkdir／md／New-Item -ItemType Directory、cp -r／Copy-Item -Recurse／robocopy／xcopy 的目標、"
                                       "git worktree add 的目標，最後一段名字像暫存（tmp、temp、scratch、wt、bak、backup、copy、old、out 開頭，或含 _tmp、"
                                       "_bak、_backup、_copy、_old、-tmp、-bak、-copy、_test_out、結尾 .bak）而且落在某個 git repo 工作樹內 → 擋，"
                                       "被那個 repo 的 .gitignore 蓋到放行；名字不像暫存不跑 git。"
                                       "允許區：%SystemDrive%\\ClaudeWork、CLAUDE_SCRATCHPAD_DIR 與路徑含 AppData\\Local\\Temp\\claude\\ 的 scratchpad、"
                                       "%TEMP%／%TMP%、<資料根>/memory/_staging。相對路徑照前面的 cd 與 tool cwd 解；含展不開的變數、heredoc 本文不判；"
                                       "出錯放行留 stderr。開關 temp_path_gate.enabled。判法在 hooks/wg_temp_path_gate.check，入口 handlers/pre_tool_use。"
                                       "用完的驗證暫存由 SessionEnd 清（hooks/wg_work_temp_cleanup：ClaudeWork\\t\\ 底下超過 work_temp_cleanup.max_age_hours "
                                       "的子資料夾刪，t\\ 以外超過 stale_report_hours 的只列不刪）。")


# ─── 收尾與子代理收尾跟上 Claude Code 新輸入欄位（事實與時點在 handlers/stop.py，這裡只登錄規則名與說明） ───
RULES.update({
    "SUBAGENT_RESULT_FROM_SUBAGENT_STOP": "子代理注入的效用帳：背景子代理派出時 PostToolUse(Agent) 只拿到 async_launched、沒有內容；"
                                          "SubagentStop 依 agent_id 找 subagent_injections 最後一筆還沒結算的紀錄，output_summary 填 "
                                          "last_assistant_message（截 400 字）、status 改 completed、記收到結果的回合 result_turn_seq"
                                          "（handlers/stop._fill_subagent_result）。Stop 效用歸因收到結果才結：還沒收尾的標 waiting、不結、不標 no_output；"
                                          "收到結果的看收到的回合落在本回合才結算，同一 turn 已結算過也照結這幾筆（主回合注入不重算）。"
                                          "寫碼守門關也記（dispatcher 照樣分派 SubagentStop，記完就走、不跑收尾閘）。對不到 agent_id（內部子代理、沒注入卡）就略過。",
    "STOP_DEFERS_WHILE_BACKGROUND_RUNNING": "Stop 輸入的 background_tasks／session_crons 有項目＝回合在等背景工作叫醒、不是做完：紅測閘照跑"
                                            "（看的是說了完成），其餘收尾閘（退避偵測、退縮歸屬、收割、收尾檢核、同步、深度檢討、效用歸因、底部同步擋）"
                                            "延到背景工作回報那次收尾。每個背景項目（task:<id>／cron:<id>）記連續延後次數（state bg_defer_counts），"
                                            "這次清單沒有的歸零；這次的項目全都已延滿 5 次（handlers/stop_background.BG_DEFER_MAX）就不再延、照擋，"
                                            "掛著不會結束的 Monitor、/loop 不會讓收尾閘永遠不跑。延後與到上限各寫 Logs/guard-stop_background.jsonl 一筆"
                                            "（event=skip／cap）＋stderr 一行。欄位不在（任務登錄讀不到）照舊不延。寫碼守門開或關同一套（handlers/stop_background._bg_defer）。",
})


# ─── 擋或提醒（RULE_MODE）：寫碼守門每條規則照擋（block）還是提醒（remind），判定與送法只讀這一處 ───
# 照擋只兩類：病形閘、測試沒過卻說修好；其餘寫碼守門一律提醒（知識收割表上是提醒，第偶數次判欠才升成擋：wg_harvest.harvest_send_mode）。
# 「不在範圍」是不屬於寫碼守門的安全與權限邊界（版控口令、記憶寫入），照擋、不讀本表。
# 本段放在檔尾、最後算 RULE_MODE：之後再加規則的段落要同時把它登進本表（verify_release_rules 掃表案會紅）。
RULES.update({
    "COMMIT_SMELL_NEW_BLOCKS": "commit／svn commit 那刻，這次提交新寫進的病形（巢狀過深、匿名區塊過長…，判法在 tools/project-smells.py check_commit）"
                               "→ 擋；拆不出要提交什麼（包在 bash -c、--git-dir、查不到的別名）判不了也擋。舊碼原本就有的只列出、不擋。"
                               "判法在 handlers/pre_tool_use_smell.check_smell_gate。",
    "SMELL_GATE_ONCE_PER_TURN": "病形閘每個使用者回合、每個 repo 最多擋 1 次（wg_core.deny_cap cap=1，鍵 smell@<repo 根>）：修了又長出新病、"
                                "原樣重送、判不了一律擋都不會一直擋下去。第 2 次起放行、留帳 Logs/guard-smell_gate.jsonl event=released，"
                                "擋訊息改當提醒送給 AI，要它把沒修就提交的病寫進收尾檢核「AI 自己做主」。沒有 state 記不住擋過 → 照擋。"
                                "判法在 handlers/pre_tool_use_smell._smell_once_per_turn。",
    "RED_TEST_BLOCKS_COMPLETION": "本 session 自己跑紅、還沒綠的測試在，收尾最後一則宣告完成 → 擋（紅測閘，handlers/stop.handle_stop 的 Test-Fail Gate 段）；"
                                  "寫碼守門開或關同一套：不讀本表、不看擋次預算、沒有放行詢問。使用者說「先這樣／跳過」時 UserPromptSubmit "
                                  "整份清掉紅測清單（handlers/ups_gates）。紅只在宣告完成的收尾才被拿出來判：沒宣告完成的回合不判，那筆紅照留，"
                                  "之後哪個回合宣告完成就擋（改完程式跑紅、之後沒再跑綠，不管隔幾回合照擋）。同一條指令跑了不只一次測試的紅在記帳時就定案"
                                  "（RED_LAST_RESULT_IN_COMMAND），不等收尾。擋訊息抬頭「還有 N 支沒跑綠」只在真的有綠掉幾支時附「（M 支已綠）」。",
    "DEFERRAL_OF_DOABLE_WORK": "主任務完工、context 還夠，收尾把帶受詞、可做的事推給下個 session／獨立議題／非我造成（wg_evasion.deferral_gate_reason）。",
    "HARVEST_AT_PHASE_DONE": "階段完工要交知識收割清單（wg_harvest.harvest_gate_reason）。｜寫碼守門開：一行提醒掛在收尾那批工具結果（handlers/post_tool_batch.closing_reminders）；"
                             "Stop 同 session 每兩次判欠擋一次（wg_harvest.harvest_send_mode）：第奇數次只留帳 event=remind、不續跑、不開放行題，第偶數次走擋路（連鎖斷路器照問，不吃共用擋次）。"
                             "次數記在 state harvest_owed_count[sid]，只有 harvest_gate_reason 回非空才算（使用者說先這樣／跳過放行不算，一個使用者回合最多算一次），"
                             "連鎖斷路器攔下的那次不記，收割回報核過（wg_harvest.apply_report）歸零。寫碼守門關每次擋、不數。",
    "HARVEST_ITEM_NEEDS_RECEIPT": "收割回報裡的項目要對得上寫卡收據（wg_harvest.pending_gate_reason）。",
    "CLOSING_CHECK_REQUIRED": "動到 core 檔或多檔、宣告完成，本回合要交收尾檢核 anti_evasion_report（handlers/stop.py ScanReport 段）。",
    "CLOSING_CHECK_MEMORY_NOT_DEFERRED": "收尾檢核 (d)／(h) 不得把寫 atom 推到之後（post_tool_use 判 d_pending，handlers/stop.py AEC-Pending 段）。",
    "SYNC_REMINDER_UNSYNCED": "本 session 改過的檔還沒 commit 或還沒 push，要照口令規則交代（handlers/stop.py SyncReminder 段；口令閘本身不在此）。",
    "SYNC_BLOCK_PENDING_ITEMS": "還有待記知識或文件漂移沒處理（handlers/stop.py 底部同步段，SYNC_BLOCK_NEW_ITEMS_ONLY）。",
    "DEEP_POSTMORTEM_ON_FAILURE": "這個 session 有真失敗訊號，結束前補一張完整檢討卡（handlers/stop_postmortem._should_deep_postmortem）。",
    "ATOM_CONSUMPTION_AUDIT": "注入的指標卡要回報有沒有用到（handlers/stop_usefulness._audit_pointer_atom_consumption）。",
    "EVASION_FLAG_NEXT_PROMPT": "收尾文字有退避語：記旗標、下一則使用者訊息時注入（wg_evasion.detect_evasion），不續跑。",
    "REMIND_ON_PRIOR_RESULT": "提醒掛在前一個動作的工具結果（PostToolUse），不掛 PreToolUse 的 additionalContext；收尾類的要求掛在改程式檔那則"
                              "工具結果，Stop 只留帳、不續跑、不開放行題。提醒一行內：規則名＋現象＋做法（remind_line），不附卡全文；"
                              "同一條規則同一個對象同一個 session 只提醒一次（remind_due）。",
    "GATE_MODE_TABLE": "寫碼守門照擋或提醒只看 RULE_MODE：兩類（RULE_CLASS 標病形／紅測）是 block，其餘寫碼守門是 remind；"
                       "表上沒登的規則名當 block（行為不變）。總開關關時一律照舊（gate_mode 回 block），判定不放寬。"
                       "知識收割表上是 remind，同 session 第偶數次判欠才升成 block（HARVEST_AT_PHASE_DONE）。",
    "OVERVIEW_READONLY_PATHS": "寫入目標命中這一層 readonly_paths（程式產物／索引）：不在寫碼守門範圍，照擋（wg_overview.write_check）。",
    "OVERVIEW_HUB_UNDER_V6": "OverviewHub 的讀檔帳、唯讀路徑檢查與讀它設定的閘綁寫碼守門總開關：寫碼守門關時 wg_overview._cfg 的 enabled 一律 False，"
                             "不記、不擋。",
    "REMIND_PENDING_IN_STATE": "工具前守門判成提醒的那一件先記進 state remind_pending（規則名、對象、現象、做法），"
                               "下一個工具結果（PostToolUse）取走：該提醒的併進 additionalContext、記進 remind_sent；送過的只留帳不重送"
                               "（wg_overview.remind_queue／remind_flush）。state 寫不進去就只 stderr＋留帳，不改用 PreToolUse 送。"
                               "remind_sent 是**一份清單**（元素 remind_key(規則, 對象)；state 本來就一 session 一檔，不按 session 分桶），"
                               "工具前守門與改程式檔那批的收尾類提醒（post_tool_batch.closing_reminders）都走 wg_overview.remind_mark 記同一份；"
                               "讀到舊寫法的 dict 由 remind_sent_list 攤平，不炸。",
    "STOP_REMIND_LEDGER_ONLY": "Stop 遇到提醒類規則（gate_mode 回 remind）：判定照跑、一回合一次的記號照記，但只留帳（guard log "
                               "event=remind）＋stderr 一行，不 output_block、不送 additionalContext 續跑、不開【收尾放行確認】、"
                               "不記 pending_release、不吃擋滿預算、不算進連鎖斷路器的觸發（handlers/stop_output._remind_logged）；"
                               "等值證法閘一批條目混了照擋與提醒的，只有照擋條目進擋訊息（handlers/stop_equivalence）。",
})

BLOCK = "block"
REMIND = "remind"

# 照擋的規則名 → 屬哪一類（上表三類＋不在範圍）。共用的判事實規則（SAME_FILE、TURN_SINCE_USER_PROMPT…）不決定送法，標 remind 不影響照擋閘使用。
RULE_CLASS: Dict[str, str] = {
    **dict.fromkeys(("COMMIT_SMELL_NEW_BLOCKS", "SMELL_GATE_ONCE_PER_TURN"), "病形"),
    **dict.fromkeys(("RED_TEST_BLOCKS_COMPLETION", "RED_ITEMS_ONLY_FROM_FAILURE_LINES", "RED_SCOPE_FROM_FULL_COMMAND",
                     "GREEN_CLEARS_ONLY_CASES_IT_RAN", "GREEN_NARROWED_KEEPS_UNCOVERED_RED", "GREEN_SAME_CASE_CLEARS",
                     "NEGATIVE_CONTROL_DECLARED",
                     "RED_LAST_RESULT_IN_COMMAND", "RED_WHILE_REVERTED", "RETRY_COUNTS_RERUN_CYCLES",
                     "COMPLETION_CLAIM_PER_SENTENCE"), "紅測"),
    **dict.fromkeys(("COMMIT_ORDER_DECISION_ALWAYS_LOGGED", "ORDER_UNTIL_PUSH", "TEMP_REPO_COMMIT_EXEMPT",
                     "CONFLICT_DECLARED_BY_AI",
                     "OVERVIEW_READONLY_PATHS", "VERIFY_FULL_RUN_NEEDS_USER_ORDER", "VERIFY_SAME_BATCH_ALREADY_GREEN",
                     "VERIFY_BATCH_BLOCK_ONCE_PER_TURN", "VERIFY_HEADER_GUARD", "TEMP_PATH_OUTSIDE_WORKROOT",
                     "VERSION_NEEDS_USER_NUMBER"), "不在範圍"),
}
RULE_MODE: Dict[str, str] = {name: BLOCK if name in RULE_CLASS else REMIND for name in RULES}

REMIND_LINE_CAP = 240 if i18n.current_language() == "zh-TW" else 480   # 上限照份量算：英文同樣意思字數約兩倍，照 240 截會切掉行尾教模型寫的記號


# Stop 原本會擋、寫碼守門開時改成提醒的規則：說明文字補一句現況（判定與原文不動；送法見 GATE_MODE_TABLE／STOP_REMIND_LEDGER_ONLY）
for _name in ("REFACTOR_NEEDS_EQUIVALENCE", "PERF_HOT_PATH_NEEDS_MEASURE", "RELOAD_ADVICE_ALREADY_LOADED",
              "DEFERRAL_OF_DOABLE_WORK", "HARVEST_ITEM_NEEDS_RECEIPT", "CLOSING_CHECK_REQUIRED",
              "CLOSING_CHECK_MEMORY_NOT_DEFERRED", "SYNC_REMINDER_UNSYNCED", "SYNC_BLOCK_PENDING_ITEMS", "DEEP_POSTMORTEM_ON_FAILURE",
              "ATOM_CONSUMPTION_AUDIT"):
    RULES[_name] += "｜寫碼守門開：提醒不擋，掛在改程式檔（或觸發事實成立）那則工具結果一行（handlers/post_tool_batch.closing_reminders），Stop 只留帳 event=remind、不續跑、不開放行題；寫碼守門關照舊擋。"

def mode_of(rule: str) -> str:
    """規則 GATE_MODE_TABLE：這條規則照擋還是提醒；表上沒登的當 block（沒分類前行為不變）。"""
    return RULE_MODE.get(str(rule), BLOCK)


def gate_mode(rule: str, v6: bool) -> str:
    """呼叫端決定送法的唯一入口：總開關關（寫碼守門=False）一律 block＝照舊；開時照 RULE_MODE。"""
    return mode_of(rule) if v6 else BLOCK


def remind_line(rule: str, what: str, fix: str) -> str:
    """規則 REMIND_ON_PRIOR_RESULT：提醒一行，格式 `[Guardian:Reminder] <規則名>：<現象>｜做法：<做法>`（文字走語言表）；換行壓成空白，超過上限截斷。"""
    flat = " ".join(i18n.t("hook.release_rules.remind_line", rule=rule, what=what, fix=fix).split())
    return flat if len(flat) <= REMIND_LINE_CAP else flat[:REMIND_LINE_CAP - 1] + "…"


def remind_key(rule: str, obj: Any = "") -> str:
    """同一條規則、同一個對象（部位、檔、頂層目錄；空＝整個 session 一件）的提醒鍵。對象是路徑時照 canon_path 比。"""
    o = str(obj or "")
    is_path = "/" in o or "\\" in o
    return f"{rule}|{canon_path(o) if is_path else o}"


def remind_due(sent: Iterable[str], rule: str, obj: Any = "") -> bool:
    """這件提醒這個 session 送過沒（sent＝呼叫端存在 state 的提醒鍵）；沒送過才送，送了由呼叫端把 remind_key 加進去。"""
    return remind_key(rule, obj) not in set(sent or ())


# ─── 非寫碼回合不介入（判定在 ups_inject._lean_turn；這裡只登錄） ───
RULES.update({
    "NON_CODING_TURN_NO_NUDGE": "守門「純問答與只改文件的回合不跑」的例外收斂：寫碼回合一律照 wg_core.coding_turn（本使用者回合改過程式檔或有判不出目標的寫入；"
                                "prompt 關鍵字意圖不算）。記憶注入瘦身（CODING_TURN_FULL_ONLY_ON_TRIGGER）看 coding_turn，不看關鍵字意圖。",
})
RULE_MODE.setdefault("NON_CODING_TURN_NO_NUDGE", REMIND)   # 登在 RULE_MODE 建表之後：說明型規則，不是擋點（GATE_MODE_TABLE 要每條都有送法）

# ─── 共用擋次擋滿的放行不無聲（判法在 handlers/stop、handlers/stop_output，這裡只登錄） ───
RULES.update({
    "SHARED_BUDGET_RELEASE_NOTICE": "吃 stop_gate_max_blocks 的閘（退縮、收尾檢核推遲寫卡、Reload 建議、取用稽核、底部同步段）本回合擋滿後，"
                                    "本來要擋的那次照舊放行，但要告知：留帳 guard-shared_budget event=budget_released、stderr 與 systemMessage "
                                    "一行（閘名＋已擋幾次＋欠什麼），並記一件提醒等下一個工具結果送給模型；同閘同使用者回合一次。"
                                    "守門家族關（插件版）只有取用稽核吃這份預算，只留帳與 systemMessage、不排模型提醒。"
                                    "等值證法閘有自己的預算與放行詢問（BLOCK_BUDGET_SHARED），不走這條（handlers/stop_output._budget_released）。",
})
RULE_MODE.setdefault("SHARED_BUDGET_RELEASE_NOTICE", REMIND)


# ─── 子代理記憶補位：不經 Agent 工具的子代理在 SubagentStart 補（判法在 handlers/subagent_start.py，這裡只登錄） ───
RULES.update({
    "SUBAGENT_START_NON_AGENT_INJECT": "不經 Agent 工具的子代理（skill 的 context: fork、Workflow）在 SubagentStart 補記憶："
                                       "agent_id 已在 subagent_injections，或父逐字稿最近一則 assistant 動作是 Agent／Task（PreToolUse 已挑過）就不送；"
                                       "是 Skill／Workflow 就拿它的輸入當任務文字，用 pre_tool_use.pick_subagent_memory 挑卡（預算同子代理注入），"
                                       "挑到用 additionalContext 送，並登記一筆 subagent_injections（status async_launched，等 SubagentStop 回填）；"
                                       "拿不到任務文字就不送。每次判定寫 Logs/guard-subagent_start.jsonl 一筆（handlers/subagent_start）。",
})
RULE_MODE.setdefault("SUBAGENT_START_NON_AGENT_INJECT", REMIND)   # 登在 RULE_MODE 建表之後：說明型規則，不是擋點


# ─── 這則拿什麼字檢索：非人類訊息不注入、/continue 接交接單（判法在 handlers/ups_search.py、handlers/user_prompt_submit.py，這裡只登錄） ───
RULES.update({
    "NON_HUMAN_PROMPT_NO_INJECT": "UserPromptSubmit 整則是背景任務通知、沒有正文的其他 session 閒置／送達通知、或只貼了圖片"
                                  "（貼圖時 prompt 是一行 [Image: source: <絕對路徑>]；harness_text.non_human_kind 回 image）→ 不檢索、不注入；"
                                  "前置閘與收尾記帳照跑，Logs/guard-ups_inject.jsonl 記 event=skip_inject、reason 寫是哪一種（handlers/user_prompt_submit）。"
                                  "通知或圖片夾著使用者打的字照常注入，查詢只用使用者本人打的字（harness_text.user_typed_text），"
                                  "注入預算照原文與查詢取大（handlers/ups_search.retrieval_query）。",
    "RETRIEVAL_QUERY_STRIPS_PATHS": "拿去配對記憶卡的查詢字（使用者打的字、同伴訊息正文、排程正文、/continue 接的交接單）先過 harness_text.retrieval_text："
                                    "圖片標記整個拿掉；絕對路徑（磁碟代號、UNC、~/、至少兩段的 POSIX，引號包住含空白的也算）只留有副檔名的檔名、"
                                    "資料夾路徑整段拿掉；相對路徑、單一檔名、網址、斜線指令不動。路徑裡的資料夾名（暫存夾、家目錄、使用者名）會打中卡片觸發詞"
                                    "但使用者不是在講那些事，留檔名是讓點名程式檔的卡照樣命中。只改查詢，使用者原話（口令、意圖、Quote）不動（handlers/user_prompt_submit）。",
    "PEER_MESSAGE_INJECT_FROM_BODY": "UserPromptSubmit 整則是其他 session 的訊息 → 用訊息正文檢索注入（harness_text.peer_message_text），Logs/guard-ups_inject.jsonl 記 event=peer_query；同 session 已送過的卡不重送，注入預算只照正文算；正文只當查詢，使用者原話、意圖、口令都不吃它（handlers/user_prompt_submit）。",
    "SCHEDULED_PROMPT_NOT_USER": "排程工具（CronCreate、ScheduleWakeup）建立時，PostToolBatch 把提示原文記進 state scheduled_prompts"
                                 "（handlers/post_tool_batch.note_scheduled_prompts，最多 20 則）；UserPromptSubmit 收到空白折疊後一模一樣的字 → "
                                 "包成 harness 區塊（harness_text.mark_scheduled），口令、決策萃取、糾正、意圖都不吃它、不開使用者回合；"
                                 "正文只當檢索查詢，Logs/guard-ups_inject.jsonl 記 event=scheduled_query（handlers/user_prompt_submit）。"
                                 "hook 輸入沒有來源欄位、transcript 的排程紀錄在 hook 跑完才寫入，所以靠建立時記下的原文比對。",
    "UPS_CANCEL_WARN_NEXT_HOOK": "UserPromptSubmit 被 Claude Code 逾時丟掉輸出（transcript 的 hook_cancelled 帶 timedOut，只看 workflow-guardian 那支）→ 下一次 PostToolBatch 或 UserPromptSubmit 示警：給 AI 一行、給使用者一行 systemMessage，Logs/guard-hook_timing.jsonl 記 kind=cancelled，同一筆不重報、哨兵不再報同一件（wg_ups_timeout.check_ups_cancelled）。只示警、不補送。",
    "CONTINUE_QUERY_FROM_HANDOFF": "/continue 回合 UserPromptSubmit 在 skill 展開前跑、只看得到指令那一行：檢索查詢＝使用者打的字＋交接單前 30 行"
                                   "（參數點名的 .md 優先，否則 staging 最新的 next-phase*.md；handlers/ups_search.continue_handoff_path），"
                                   "Logs/guard-ups_inject.jsonl 記 event=continue_query；找不到或讀不了交接單就只用打的字查，記 continue_query_missing"
                                   "（handlers/ups_search.retrieval_query）。",
})
RULE_MODE.setdefault("NON_HUMAN_PROMPT_NO_INJECT", REMIND)    # 登在 RULE_MODE 建表之後：說明型規則，不是擋點
RULE_MODE.setdefault("RETRIEVAL_QUERY_STRIPS_PATHS", REMIND)
RULE_MODE.setdefault("PEER_MESSAGE_INJECT_FROM_BODY", REMIND)
RULE_MODE.setdefault("SCHEDULED_PROMPT_NOT_USER", REMIND)
RULE_MODE.setdefault("UPS_CANCEL_WARN_NEXT_HOOK", REMIND)
RULE_MODE.setdefault("CONTINUE_QUERY_FROM_HANDOFF", REMIND)


# ─── 觸發詞處理表、完工時提的開場警告、同步登記自我清理（判法在各自模組，這裡只登錄） ───
RULES.update({
    "TRIGGER_HANDLING_BY_KIND": "trigger 命中後照觸發詞處理表（出廠表 atoms-custom/trigger-handling.default.json、根層／組織層／專案層各一份 atoms-custom/trigger-handling.json，近層同名種類整條取代）判全文／只送標題／不送；只有被表歸類的常見詞命中時才改送標題，BM25 或向量也命中同一張卡就照送全文；表壞了跳過那份並出降級紅字，卡照舊注入（hooks/wg_trigger_handling.py，掛點 handlers/ups_search.collect_matched_atoms 與 ups_inject.assemble_injection）。子代理注入不套用。",
    "PHASE_ALERTS_AT_DONE": "開場警告記成 source＋target 去重的結構化警告（hooks/wg_phase_alerts.py）：open 級照舊開場報；done 級在知識收割閘判欠時附在擋訊息後一條一行附解法，判為提醒模式時改排進 remind_queue 下一個工具結果送出；同鍵本 session 一次，跨 session 帳 workflow/phase-alerts-ledger.json 連續第 3 次起加「第 N 次」；別的專案的不提。",
    "VCS_GONE_ROOT_FORGOTTEN": "登記的同步 root 資料夾已不存在（磁碟本身在）→ 開場 advisory 與背景 worker 呼叫 wg_vcs_sync.forget_root，移除 roots.json 登記、殘留請求與標記並寫一行 log，不報紅燈；roots.lock 取不到就不動。收工作樹走 tools/remove-worktree.py。",
})
RULE_MODE.setdefault("TRIGGER_HANDLING_BY_KIND", REMIND)   # 說明型規則，不是擋點
RULE_MODE.setdefault("PHASE_ALERTS_AT_DONE", REMIND)
RULE_MODE.setdefault("VCS_GONE_ROOT_FORGOTTEN", REMIND)


# ─── 規則載入與 API 錯誤中斷只留帳（handlers/instructions_loaded.py、handlers/stop_failure.py；settings.json 直接掛 handler 檔，這裡只登錄） ───
RULES.update({
    "INSTRUCTIONS_LOADED_LEDGER": "InstructionsLoaded（CLAUDE.md、rules、@include 載入）只記帳、不輸出：哪個檔、為什麼載、哪個 session 追加一行到 "
                                  "Logs/instructions-loaded.jsonl，供週健檢對帳「以為有載」（handlers/instructions_loaded；"
                                  "週健檢 tools/health-weekly._instructions_loaded_block）。",
    "STOP_FAILURE_ABORTED": "StopFailure（回合因 API 錯誤結束，官方不跑 Stop）只留帳、不輸出：Logs/guard-stop_failure.jsonl 記錯誤類型、細節、回合序號、"
                            "有沒有待結算的注入歸因、有沒有標 aborted；有待結算的 → state 標 turn_aborted_seq＝本回合、usefulness_attributed_seq "
                            "設成本回合，這回合的注入歸因標 aborted，不算用過也不算沒用（handlers/stop_failure）。標不上 stderr 一行。",
})
RULE_MODE.setdefault("INSTRUCTIONS_LOADED_LEDGER", REMIND)
RULE_MODE.setdefault("STOP_FAILURE_ABORTED", REMIND)


# ─── 重開告知快取重寫量、跨 session 預警附對方名字（判法在各自模組，這裡只登錄） ───
RULES.update({
    "RESUME_CACHE_REWRITE_NOTE": "重開舊 session（SessionStart source=resume／fork）時，官方輸入說快取多半已失效（prompt_cache_likely_expired）"
                                 "且第一個請求要重送 ≥10 萬 token（context_tokens）→ 送一行給使用者（systemMessage）與 Claude（additionalContext），"
                                 "附閒置時間與重寫量；快取還在、量不到門檻、欄位沒給（舊版 Claude Code）都不送（handlers/session_start_state._resume_cache_note）。",
})
RULE_MODE.setdefault("RESUME_CACHE_REWRITE_NOTE", REMIND)


# ─── MCP 開場指路與註冊外殼（判法在 tools/workflow-guardian-mcp/lib/mcp.js、hooks/ensure-mcp.py，這裡只登錄） ───
RULES.update({
    "MCP_INSTRUCTIONS_NON_CC_ONLY": "workflow-guardian MCP 的 initialize 只在 clientInfo.name 不是 claude-code 時回 server instructions（查／寫記憶的指路，"
                                    "≤1,500 字元）；判不出（沒帶 clientInfo）就帶。tools/list 只有 memory_search 標 _meta anthropic/alwaysLoad、"
                                    "開場就載入，其餘照常延遲（tools/workflow-guardian-mcp/lib/mcp.js initializeResult）。",
    "MCP_ENTRY_HIDDEN_LAUNCHER": "ensure-mcp 在 Windows 組的 MCP 註冊是 <GUI pythonw> hooks/run-hidden.py <node> <js>（隱窗外殼，與 live 註冊同形），"
                                 "其他平台 node <js>；GUI pythonw 或 run-hidden.py 缺檔 → stderr 一行（[ensure_mcp:hidden]）、退回直接起 node"
                                 "（hooks/ensure-mcp.py _hidden_launcher／_build_server_entry）。",
})
RULE_MODE.setdefault("MCP_INSTRUCTIONS_NON_CC_ONLY", REMIND)
RULE_MODE.setdefault("MCP_ENTRY_HIDDEN_LAUNCHER", REMIND)

RULES.update({
    "HOOK_TEXT_CAP_SELF_TRUNCATE": "hook 送給模型或使用者的單一字串（additionalContext／systemMessage／reason）超過 9,000 字元就自己截：保留前段、尾行指到 workflow/hook-overflow/ 的全文檔並寫 guard-hook-text-cap；官方 10,000 字元上限會把整段換成路徑加 2KB 預覽且模型不會去讀（wg_core.cap_hook_text／cap_hook_output，接在 output_json 與 UPS、SessionStart 出口）。",
    "COMPACT_REINJECT_AT_SESSION_START": "壓縮後由 SessionStart(compact) 讀 PreCompact 快照直接送回壓縮前已注入卡的緊湊內文並記 compact_reinjected_at；有記號時 PostCompact 不暫存、PostToolBatch 不重送，沒送成才由 PostToolBatch 補位（handlers/session_start_state._compact_recovery）。",
})
RULE_MODE.setdefault("HOOK_TEXT_CAP_SELF_TRUNCATE", REMIND)
RULE_MODE.setdefault("COMPACT_REINJECT_AT_SESSION_START", REMIND)

RULES.update({
    "TEMP_ARTIFACTS_LEFT_REMIND": "Stop 時產出物帳本上本 session 建的資料夾、git 工作樹、臨時 repo 此刻還在（aec_ledger.artifact_status 現場查）→ 提醒一行去刪、不擋："
                                  "使用者看這次收尾出口的 systemMessage，模型由下一個工具結果收到（wg_overview.remind_queue）；最多列 8 個路徑。"
                                  "不列：單一檔、暫存區的根本身（ClaudeWork、ClaudeWork\\t、%TEMP%、memory/_staging）、session scratchpad 底下的、按過保留的、開場快照比對出來的、repo 裡沒進版控也沒被 ignore 的新資料夾。"
                                  "同一組清單本 session 只提醒一次（提醒帳鍵＝規則名＋清單雜湊）；寫碼守門開才跑，aec.tempfile_remind.enabled=false 關"
                                  "（handlers/stop._temp_left_remind）。",
})
RULE_MODE.setdefault("TEMP_ARTIFACTS_LEFT_REMIND", REMIND)
