# lib/ 模組地圖（workflow-guardian-mcp）

> `server.js` 為「進入點 + lib 模組」。進入點 `server.js` 只剩：requires/wiring、MCP stdio 轉接、
> 插件掛載（`lib/plugins.js`）、boot block、parity export 面。HTTP 與網頁都不在核心，由插件掛上來。

## 相依方向（DAG；唯一環：mcp ↔ atom-tools，由 mcp.handleToolCall 對 atom-tools 的 lazy-require 化解）

```
paths ← log, realm, atom-access, funnel, atom-tools, mcp, plugins, i18n, server
log   ← funnel, atom-tools, mcp, server
realm ← atom-tools
atom-access ← atom-tools
funnel ← atom-tools
atom-render ← server(re-export)
plugins ← server
mcp ⇄ atom-tools     (mcp 對 atom-tools 用 lazy require；atom-tools 對 mcp 取 sendToolResult)
mcp ⇄ harvest        (同 atom-tools 模式：mcp lazy require；harvest 對 mcp 取 sendToolResult)
mcp ⇄ anti-evasion   (同上；anti-evasion 另相依 paths)
mcp ⇄ root-leak       (同上；root_write_declare，守門家族，缺檔就不登記工具)
```

## 模組 → 職責 → py 鏡像

| 模組 | 職責 | py 鏡像 / SYNC |
|------|------|----------------|
| `paths.js` | 路徑錨（CLAUDE/WORKFLOW/MEMORY/TOOLS/CONFIG/REGISTRY/VERSION）＋ config/registry/version 載入。零內部相依葉。 | — |
| `log.js` | crash 記錄與致命錯誤守門（crashLog / onFatal）。全域 `process.on` handler 留 server.js 呼叫本檔。 | — |
| `boot-record.js` | 服務程序啟動紀錄 `workflow/mcp-boot/<pid>.json`（hook 讀它判服務是否活著；案例 `verify/verify_boot_record.js`）。 | — |
| `extension-dirs.js` | 擴充（memoryatoms-<名>）裝在哪、開著沒；Node 側鏡像。 | `lib/extension_dirs.py` |
| `i18n.js` | 給人看的提示走語言表 `lib/i18n/zh-TW.json`、`en.json`，程式只留鍵。 | `lib/i18n` |
| `realm.js` | 範疇/路由分類（classifyRealm / cleanRealmSegment / resolveMemDir / applyFeedback·LocalRouting / slugify …）。詞庫/保護清單/權重讀 `memory/_meta/realm-lexicon.json`（單一來源，py 同檔；缺失 fallback＋stderr）。`orgMemoryRoot()` 組織層根（MIRROR `hooks/wg_core.py:org_memory_root`：共用 config `org_memory` 被本機 `workflow/org-memory.local.json`（`paths.loadOrgLocal`）蓋過後，enabled 且 roots 恰 1 → root；缺鍵／空／>1 → null＋stderr）；`dedupLayersFor("org")`＝global + `shared:<org slug>`。 | `lib/atom_locations.py`（parity test_14/14b/17 require 實跑＋schema 守法；test_22 讀本檔原始碼 eval） |
| `atom-render.js` | atom 內容構造/渲染/驗證（buildAtomContent / renderKnowledgeLines / isBlockKnowledge / validateAtomContent）。buildAtomContent 收 `supersedes`：Related 之後輸出 `- Supersedes: a, b`，未給／空陣列不輸出任何行；收 `provenance` → `- Source:`（Author 後）、`quote` → `- Quote:`（Source 後、Confidence 前；Source 缺時仍佔此位）、`depends` → `- Depends:`（Created-at 後、Related 前），未給／空不輸出。 | `lib/atom_spec.py`（byte-identical；test_13 require server.js re-export） |
| `atom-access.js` | `<atom>.access.json` 遙測讀取＋效用 Wilson 下界（usefulnessStats / wilsonLowerBound / enrichAtomWithAccess）。 | `lib/atom_access.py`（SYNC；verify_promotion_gate 讀本檔） |
| `funnel.js` | python subprocess 橋接群（conflict-detector / write-gate / atom_io_cli / access）＋ `syncMemoryIndex([memoryDir])`：無參數刷全域 catalog，帶專案 memory dir 則 `--memory-dir` 只 upsert 該專案 MEMORY.md 的 `<!-- atom-catalog -->` 區塊。`funnelWriteIndex(baseDir, slug, relPath, triggers, source, depends)`：depends 是陣列才進 write_index payload（`[]` 清空、非空取代），未給＝索引沿用既有 depends。 | `lib/atom_io*.py` / `lib/atom_access.py`（spawn 面）；`tools/sync-memory-index.py` |
| `harvest.js` | MCP tool `knowledge_harvest_report` handler：驗 items schema（action≠skip 必 atom+path、skip 必 reason）、回 chip `[Harvest] N 寫入／M 退役／K 不寫`（items=[] → `本場無新知識`）；**不碰 state、不寫檔**（one-writer）。 | `hooks/handlers/post_tool_use.py`（items ↔ receipt 核對、state.knowledge_harvest／ledger 唯一寫者） |
| `atom-tools.js` | 8 個 MCP tool 業務（atom_write / atom_promote / atom_feedback / atom_edit_meta / atom_move / atom_retire / memory_search / atom_source）。`memory_search`：`spawnAtomCli("search")` 唯讀、排版 table|json、warnings 併入回覆、不寫 state 無 receipt；results 每筆含 `provenance`（atom `- Source:` 原值，空字串＝無）。`atom_source`：`spawnAtomCli("source", {atom, cwd})` 唯讀，py extra `{atom, path, source, quote, state: live|quote_only|unrecoverable, context:[{role,ts,text}], warnings}`；table 印 `<atom> — <state>` / Source / Quote / 每則 context 一行（text 截 300 字）。atom_write `quote` 三態同 `provenance`（replace 讀舊檔 `- Quote:` 回填）。atom_write `dedupe`（create 去重宣告）：py 回 `need_declaration`（action=skip，舊 js 照拒）時先於 skip 分支原文轉述；of 可為候選、或這次比對層裡同名的卡（py 查層）；沒候選時 same／supersedes 照宣告走；宣告 same → 以 mode=append、title=of 重進 toolAtomWrite（候選層 → scope 見 `appendScopeForLayer`，回覆開頭帶改併入哪張）；supersedes → 候選併進 supersedes 再照常 create。atom_write `conflict`（shared create 衝突宣告，規則 CONFLICT_DECLARED_BY_AI）：原樣傳給偵測器 `--declared`；偵測器回 `need_declaration` → 不寫、回「衝突待宣告（這次不寫檔）」列這次向量前幾名（`ref`）；`contradict`（AI 宣告衝突）→ 落 `.conflict.md` 不寫 shared（同名報告還在就獨占建立 `<slug>.<n>.conflict.md`，不覆寫、不併檔）；`extend_overlap`（只在守門總開關關時出現）→ 整張改落 `shared/_pending_review` 草稿，同名草稿已在就拒寫。atom_write `scope_reason`（規則 PROJECT_LITERAL_IS_HINT）：透傳給 `realm_check`（global、org 兩條），只剩字面「此專案」命中時照寫並留帳。scope=org 語法糖：`atom_write`／`atom_retire` 改寫成 shared + project_cwd=`orgMemoryRoot()`，未啟用即拒。atom_write `provenance`／`depends` 三態同 supersedes（replace 讀舊檔 `- Source:`／`- Depends:` 回填）。atom_write／atom_retire 成功時結果文字最後一行 `receipt: {op, ok, atom, path, index_ok, supersedes | old_path, new_path}`（retire 失敗亦附 `ok:false` + steps_done/steps_failed）；atom_write 給 `items`（≤20 張）時 js 端逐張串行走同一單張流程、每張各一行 `receipt:`（PostToolUse 逐行讀），一張失敗不中斷其餘、要宣告的另標一類（批次回覆的字走語言表 `mcp.atom_tools.batch_*`）。atom_write `supersedes` 三態：未給＝replace 保留原 `- Supersedes:` 行（js 讀舊檔回填）、`[]`＝清除、非空＝替換；自指 js 先拒，目標存在／循環／核心保護由 py build 裁決。atom_retire 全交 py `atom_io_cli` action=retire（locate → memory-audit.delete_atom(project_dir)），js 只轉述＋receipt＋專案層 `syncMemoryIndex(memRoot)`。atom_write scope=global：所有 mode 先 spawn py `realm_check`（`lib/realm_gate.py`，專名命中即拒、`skip_gate` 跳不過；缺 `project_cwd` 退用進程 cwd）；create：缺 `domain` 不 spawn；atom_move 回報以 `formatAtomMoveReport` 把本次結果與 `index_preexisting_issues`（既有 validate 錯誤）分開；落點由 py `locate(mode=create)` 回的 `target_dir/category` 決定（js 不重作路由）；`dry_run` 透傳 py `create_atom`（append/replace 定位後短路）；shared create/replace 後 `syncMemoryIndex(baseDir)`。 | `lib/atom_io.py` toolAtomWrite 對拍（test_25 讀本檔 delegation guard） |
| `mcp.js` | MCP stdio JSON-RPC transport；`buffer` 私有其內；4 個 dead IPC handler 隨此搬。`registerTool`（插件登記工具，走 `callPluginTool`）；TOOL_DEFINITIONS 核心 11 個 tool：atom_write / atom_promote / atom_feedback（`toolAtomFeedback` 在 atom-tools.js，spawn `python -m lib.atom_feedback vote` 投 helpful／misleading 票）/ atom_move / atom_edit_meta / anti_evasion_report / knowledge_harvest_report / atom_retire / memory_search / atom_source / root_write_declare（scope enum 含 `org` 語法糖；atom_write 選填 `quote`、`dedupe`、`conflict`、`scope_reason`）；tools/list 守門開關都回同一份，只有 memory_search 帶 `_meta` `anthropic/alwaysLoad`（開場就載入）；initialize 只對 clientInfo.name 不是 claude-code 的客戶端回 server instructions（判不出就帶）。handleToolCall lazy-require atom-tools / anti-evasion / harvest / root-leak。 | 無 |
| `anti-evasion.js` | MCP tool `anti_evasion_report` handler（只回 chip、**不碰 state**；one-writer）＋ `aecSeverity` ＋ `aecChipText`（回條一行帶三類件數，報告不進聊天；要模型補的事由 Python PostToolUse 回告）＋ 報告三類的欄位表 `REPORT_CLASSES`／`AI_DECIDED_KINDS`（schema、`aecArgErrors` 拒收檢查共用這一份）。報告怎麼給人看不在核心，由插件掛。 | `hooks/wg_evasion.py::aec_severity`（same-rule mirror）＋ `hooks/handlers/post_tool_use.py`（state/檔唯一寫者；(d)/(h) 推後判定只在 Python） |
| `root-leak.js` | MCP tool `root_write_declare` handler（根層滲透閘的宣告入口）：驗 reason 非空、不是佔位字、paths 是陣列，回 chip；**不碰 state**（one-writer）。守門家族：插件包不帶，缺檔時 mcp.js 不登記這個工具。 | `hooks/handlers/pre_tool_use_root_leak.py`（record_declaration 記 state、PreToolUse 讀本回合宣告）＋ `hooks/handlers/post_tool_use.py` |
| `plugins.js` | 插件點：`<程式碼根>/extensions/<名稱>/plugin.json` 有寫 `mcp` 就 require 它並呼叫 `register({registerTool})`（有 `.claude-plugin/plugin.json` 的要 `enabledPlugins` 開著才掛）；壞掉的插件 stderr 一行 `[Guardian:Degraded]`，核心照開機。登記表長相見 `hooks/wg_plugins.py` 檔頭。 | `hooks/wg_plugins.py`（只認第一層資料夾、name 要和資料夾同名） |
| `server.js` | 進入點：requires/wiring、MCP 轉接、插件掛載、boot block、`require.main` guard + re-export（C4）。 | — |

## 拆分不可動的地雷（保留約束）

- **C2**：MCP stdin `buffer` 私有於 `mcp.js`（transport 與 handleMessage 同檔）。
- **C4**：`server.js` 保留 `require.main===module` guard，並 re-export `buildAtomContent/renderKnowledgeLines/isBlockKnowledge`（verify_atom_io_equivalence test_13 bare require）。
- **一寫者（one-writer spine）**：`anti-evasion.js`、`harvest.js` 的 MCP tool handler **全程不碰 state**；state 寫入/持久化/HUD spawn 由 Python `post_tool_use.py`（帶原始 session_id + turn_seq）獨佔——解 MCP 進程無 session 身份 + Node 沒有 hook 用的那種檔案鎖（插件要改 state 也交 `lib/state_rmw` 在鎖裡做）。Stop 閘以 **turn_seq+session_id 雙鍵**判 emit 滿足（sibling 隔離）。`knowledge_harvest_report` 的 items 核對與 `atom_write`／`atom_retire` 的 receipt 行同樣由 Python PostToolUse 消費（記進 `state.atom_ops[<sid>]`／`state.knowledge_harvest[<sid>]`），Node 側只產 receipt、只回 chip。
- **MCP 介面 smoke**：`verify/smoke_mcp_stdio.js` 以 stdio JSON-RPC 起 server.js 驗 tools/list（核心名單每一個都在，不比總數）、harvest／supersedes／retire／memory_search 真查／atom_source 缺參拒／scope=org dry_run 的 js 層契約；不在 `run_verify.py` 掃描範圍，手動 `node tools/workflow-guardian-mcp/verify/smoke_mcp_stdio.js`。
