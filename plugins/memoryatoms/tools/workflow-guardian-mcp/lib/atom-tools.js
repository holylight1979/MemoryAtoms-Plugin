// atom-tools.js — atom_write / atom_promote / atom_edit_meta / atom_move / atom_retire / memory_search / atom_source 七個 MCP tool 業務邏輯。
// sendToolResult 來自 mcp.js（循環相依：mcp.handleToolCall lazy-require 本檔，故本檔載入時 mcp 已就緒）。
// atom_write／atom_retire 每次落檔成功，結果文字最後一行固定 `receipt: {...}`（機器可讀收據）；
// Python PostToolUse 解析進 state.atom_ops，knowledge_harvest_report 的逐項核對以它為準（one-writer：本檔不寫 state）。
const fs = require("fs");
const path = require("path");
const { CLAUDE_DIR, CODE_DIR, MEMORY_DIR, TOOLS_DIR, layeredConfig, PYTHON_EXE, v6Enabled, EDITION, PLUGIN } = require("./paths");
const { crashLog } = require("./log");
// 落點／定位／路由全部由 py lib/atom_io.locate_atom 裁決（spawnAtomCli("locate")），
// js 只採用回傳的路徑；realm.js 只剩 js 自己真的需要的（使用者名、去重層清單）。
const { getCurrentUser, dedupLayersFor, orgMemoryRoot } = require("./realm");

// SYNC: lib/atom_index_json.py TRIGGER_MAX_LEN — 超長 trigger 在寫入當下即拒，
// 不留給後續 validate_index / atom_move 才爆（exit 2）。
const TRIGGER_MAX_LEN = 30;
// 第一人稱偏好字樣：新建卡沒帶 scope 命中就不默認 shared（全專案的人都會被注入），要 AI 明說給誰看。
// 只看 title 與 knowledge；判斷仍交 AI（帶了 scope 就照寫）。只收明講偏好的說法，「我的」「my」這類泛用詞不收（誤擋太多）。
const PERSONAL_PREF_RE = /我習慣|我偏好|我喜歡|我不喜歡|請你以後|\bI prefer\b|\bI (?:don't |do not )?like\b|\bfrom now on\b|\bmy preference\b/gi;

/** dir 在 ~/.claude 或程式碼樹底下（含本身）；Windows 不分大小寫。 */
function inCoreTree(dir) {
  const norm = (p) => (process.platform === "win32" ? path.resolve(p).toLowerCase() : path.resolve(p));
  const d = norm(dir);
  return [CLAUDE_DIR, CODE_DIR].some((root) => {
    const rel = path.relative(norm(root), d);
    return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
  });
}

/** title／knowledge 命中的第一人稱偏好字樣（去重保序，最多 5 個）。 */
function personalPrefHits(title, knowledge) {
  const text = [title, ...(Array.isArray(knowledge) ? knowledge : [knowledge])].map((x) => String(x || "")).join("\n");
  const hits = [];
  for (const m of text.matchAll(PERSONAL_PREF_RE)) {
    if (!hits.includes(m[0])) hits.push(m[0]);
  }
  return hits.slice(0, 5);
}
const { parseAtomMeta, readAtomAccess, spawnAtomAccess, usefulnessStats } = require("./atom-access");
const {
  execConflictDetector, appendMergeHistory, buildConflictReport, execWriteGate,
  triggerVectorReindex, syncMemoryIndex, spawnAtomCli,
  funnelWriteRaw,
} = require("./funnel");
const { sendToolResult } = require("./mcp");
const { t } = require("./i18n");
// 提示裡給人貼的指令：實際直譯器＋腳本絕對路徑（與 Python 端 wg_platform.paste_command 同形）
const orgJoinCmd = () => `${PYTHON_EXE.includes(" ") ? `"${PYTHON_EXE}"` : PYTHON_EXE} "${path.join(TOOLS_DIR, "org-memory.py")}"`;
const initProjectCmd = (cwd) => `${PYTHON_EXE.includes(" ") ? `"${PYTHON_EXE}"` : PYTHON_EXE} "${path.join(TOOLS_DIR, "init-project-memory.py")}" --cwd "${cwd}"`;

/** receipt 行：固定格式 `receipt: {json}`，單行、鍵序固定，供 Python PostToolUse 以
 *  最後一行解析。path 一律是實際落點（conflict reroute 到 _pending_review 亦然）。 */
function receiptLine(obj) {
  return `receipt: ${JSON.stringify(obj)}`;
}

// 檔頭欄位讀法（同 py lib/atom_io.write_atom）：只看檔頭（atom-render.headerOf：第一個 `## ` 標題之前，知識段程式碼範例裡的
// `- Source:` 不算）、[ \t]* 不跨行（`\s*` 遇到空欄位行會吃掉換行，把下一行讀成這欄的值，replace 再原樣寫回）。
const { headerOf } = require("./atom-render");

/** 從既有 atom 檔頭讀 `- Source:`（provenance）字串；無此行回 null，空行回 ""。 */
function readSourceLine(content) {
  const m = headerOf(content).match(/^- Source:[ \t]*(.*)$/m);
  return m ? m[1].trim() : null;
}

/** 從既有 atom 檔頭讀 `- Quote:` 原句；無此行回 null，空行回 ""。 */
function readQuoteLine(content) {
  const m = headerOf(content).match(/^- Quote:[ \t]*(.*)$/m);
  return m ? m[1].trim() : null;
}

/** 從既有 atom 檔頭讀 `- Depends:` 清單；無此行回 null，空行回 []（同 py：空的 Depends 行算清）。 */
function readDependsLine(content) {
  const m = headerOf(content).match(/^- Depends:[ \t]*(.*)$/m);
  if (!m) return null;
  return m[1].split(",").map((s) => s.trim()).filter(Boolean);
}

/** 從既有 atom 檔頭讀 `- Supersedes:` 清單（replace 未給 supersedes 時保留原行用）；無此行或空行回 null。 */
function readSupersedesLine(content) {
  const m = headerOf(content).match(/^- Supersedes:[ \t]*(.+)$/m);
  if (!m) return null;
  return m[1].split(",").map((s) => s.trim()).filter(Boolean);
}

// ─── Atom Write Handler ────────────────────────────────────────────────────

/** write-gate 分型欄位轉述：只 echo py 回的 kind／bytes／limit／route_to／missing_sections／how，
 *  不另寫句子（js 轉述與 py reason 同字）。閘 fail-open 時 py 沒回這些欄位 → 回空字串。 */
/** entry（切入點代號標記）格式：字串陣列、每個非空、不含逗號（`- Entry:` 行以逗號分隔）。 */
function entryInvalid(entry) {
  return entry !== undefined
    && (!Array.isArray(entry) || !entry.every((e) => typeof e === "string" && e.trim() && !e.includes(",")));
}

function gateLines(g) {
  if (!g || !g.kind) return "";
  const b = g.budget || {};
  const lines = [`[write-gate] kind=${g.kind} bytes=${b.bytes}/${b.limit}` +
    (b.existing_bytes ? ` existing=${b.existing_bytes}` : "") +
    (g.route_to ? ` route_to=${g.route_to}` : "")];
  if (Array.isArray(g.missing_sections) && g.missing_sections.length) lines.push(`missing_sections: ${g.missing_sections.join("、")}`);
  if (g.depends_missing) lines.push("depends_missing: true");
  if (g.how) lines.push(g.how);
  const d = g.dedupe_declared;
  if (d) lines.push(`dedupe_declared: ${d.verdict} of=${d.of}` + (typeof d.score === "number" ? ` score=${d.score}` : ""));
  if (g.dedupe_note) lines.push(g.dedupe_note);
  // 查重沒跑完（py similarity_kind：failed 問記憶伺服器沒問到、secret 卡不送伺服器、unindexed 伺服器沒收某層）：一定講出來
  if (g.similarity_unchecked) {
    lines.push(similarityLine(g, t("mcp.atom_tools.dedup_unchecked", { reason: g.similarity_unchecked })));
  }
  return lines.join("\n");
}

// 查重／衝突偵測沒跑完的那一行：種類由 py 判（memory-write-gate SIMILARITY_*、memory-conflict-detector）；
// secret、unindexed 查重與衝突偵測同一句，其餘（failed）用呼叫端組好的那一句。鍵都寫字面（語言表對帳數得到）
function similarityLine(r, failedLine) {
  if (r.similarity_kind === "secret") return t("mcp.atom_tools.similarity_secret", { reason: r.similarity_unchecked });
  if (r.similarity_kind === "unindexed") return t("mcp.atom_tools.similarity_unindexed", { reason: r.similarity_unchecked });
  return failedLine;
}

/** 閘回 skip 的拒寫訊息：py reason 原句 + 欄位 echo。 */
function gateRejectText(g) {
  return `Write-gate rejected: ${g.reason}` + (gateLines(g) ? `\n${gateLines(g)}` : "");
}

/** dedupe 宣告 same 的 append 用哪個 scope：候選只來自這次去重比過的層（realm.dedupLayersFor）。
 *  global／本地 atom 層 → global（realm 閘照跑）；shared 層 → shared（組織層寫入仍是 org）；role／personal 層＝寫入者原 scope。 */
function appendScopeForLayer(layer, scope) {
  if (layer === "global" || layer === "extra:local-atoms") return "global";
  if (String(layer).startsWith("shared:")) return scope === "org" ? "org" : "shared";
  return scope;
}

function trimmedNonEmpty(s) {
  return s.trim();
}

// 「甲, 乙、丙」這種字串拆成 ["甲","乙","丙"]；本來就是陣列原樣回
function splitListString(value) {
  if (typeof value !== "string") return value;
  return value.split(/,|、|\n/).map(trimmedNonEmpty).filter(Boolean);
}

// py write_index 的 extra.index_lock（索引寫鎖逾時／拿不到，照寫了：可能被持鎖者蓋掉）→ 回覆一行；正常回空字串
function indexLockLine(extra) {
  const status = extra && extra.index_lock;
  return status ? t("mcp.atom_tools.index_lock_timeout", { status }) : "";
}

// 一次呼叫最多寫幾張卡（items 批次）；超過整批拒、一張都不寫
const BATCH_MAX = 20;

/** items 批次：每張逐一串行走單張流程（同一個 toolAtomWrite、同樣的閘），一張失敗不中斷其餘。
 *  回覆＝每張一段（序號、title、結果、單張原本的回覆）＋最後每張各一行 receipt（與單張同格式），
 *  PostToolUse 逐行記帳、收割核對照舊對得上。全部沒寫成才標 isError（有一張寫成就要讓 hook 收收據）。 */
async function toolAtomWriteBatch(id, args) {
  const { items } = args;
  const extra = Object.keys(args).filter((k) => k !== "items");
  if (extra.length) {
    return sendToolResult(id, t("mcp.atom_tools.batch_mixed", { keys: extra.join(", ") }), true);
  }
  if (!Array.isArray(items) || !items.length) {
    return sendToolResult(id, t("mcp.atom_tools.batch_empty"), true);
  }
  if (items.length > BATCH_MAX) {
    return sendToolResult(id, t("mcp.atom_tools.batch_too_many", { count: items.length, max: BATCH_MAX }), true);
  }
  const sections = [];
  const receipts = [];
  const counts = { ok: 0, failed: 0, declare: 0 };
  // 每張的結果標籤；鍵都寫字面（語言表對帳數得到）
  const labels = {
    ok: t("mcp.atom_tools.batch_label_ok"),
    failed: t("mcp.atom_tools.batch_label_failed"),
    declare: t("mcp.atom_tools.batch_label_declare"),
  };
  for (const [i, item] of items.entries()) {
    let got = null;
    const capture = (_id, text, isError = false, meta = {}) => { got = { text: String(text), isError: !!isError, meta: meta || {} }; };
    if (item === null || typeof item !== "object" || Array.isArray(item)) {
      got = { text: t("mcp.atom_tools.batch_item_not_object"), isError: true, meta: {} };
    } else if (item.items !== undefined) {
      got = { text: t("mcp.atom_tools.batch_item_nested"), isError: true, meta: {} };
    } else {
      try { await toolAtomWrite(id, item, capture); } catch (e) {
        got = { text: `atom_write error: ${e && e.message || e}`, isError: true, meta: {} };
      }
    }
    if (!got) got = { text: t("mcp.atom_tools.batch_no_reply"), isError: true, meta: {} };
    const status = !got.isError ? "ok" : got.meta.needDeclaration ? "declare" : "failed";
    counts[status]++;
    // 單張回覆裡的 receipt 行抽到整份回覆最後，一張一行
    const body = got.text.split("\n").filter((line) => {
      if (!line.startsWith("receipt: ")) return true;
      receipts.push(line);
      return false;
    }).join("\n");
    const title = typeof item?.title === "string" ? item.title : t("mcp.atom_tools.batch_no_title");
    sections.push(`[${i + 1}/${items.length}] ${labels[status]} — ${title}\n${body}`);
  }
  const head = t("mcp.atom_tools.batch_head", { total: items.length, ok: counts.ok, failed: counts.failed, declare: counts.declare }) +
    (counts.failed + counts.declare ? "\n" + t("mcp.atom_tools.batch_resend", { failed: labels.failed, declare: labels.declare }) : "");
  const tail = receipts.length ? `\n\n${receipts.join("\n")}` : "";
  return sendToolResult(id, [head, ...sections].join("\n\n") + tail, counts.ok === 0);
}

async function toolAtomWrite(id, args, send = sendToolResult) {
  if (args.items !== undefined) return toolAtomWriteBatch(id, args);
  // dedupe 宣告 same 由 create 轉成 append 重進本函式時，每則回覆（含閘拒寫）開頭先講改併入哪張卡
  const routeNote = typeof args._dedupe_route === "string" ? `${args._dedupe_route}\n` : "";
  let quoteDropNote = "";   // quote 去識別失敗被丟掉的提示，所有 mode 成功回覆都帶
  // meta 只有批次看（needDeclaration：閘要宣告，重送該張即可）；單張的 sendToolResult 不收第四參數
  const reply = (text, isError, meta) => send(id, routeNote + text + (!isError && quoteDropNote ? "\n" + quoteDropNote : ""), isError, meta);
  let {
    title, scope, confidence, triggers, knowledge, actions, related, mode,
    project_cwd, skip_gate, skip_conflict_check,
    role, user, audience, pending_review_by, merge_strategy,
    realm, domain, status, subdir, allow_new_category, dry_run, cross_project,
    supersedes, provenance, depends, quote, kind_hint, dedupe, entry, conflict, scope_reason,
    secret, not_sensitive, secret_reason,
  } = args;
  dry_run = !!dry_run;
  // 個人隱私敏感資訊：不管原本寫哪個 scope，都落本人的 personal/<user>/secret/（根層，不進版控）
  if (secret) { scope = "personal"; cross_project = true; }
  if (dedupe !== undefined && (dedupe === null || typeof dedupe !== "object" || Array.isArray(dedupe))) {
    return reply(t("mcp.atom_tools.dedupe_type"), true);
  }
  if (conflict !== undefined && (!Array.isArray(conflict)
      || !conflict.every((d) => d !== null && typeof d === "object" && !Array.isArray(d)))) {
    return reply(t("mcp.atom_tools.conflict_type"), true);
  }
  if (scope_reason !== undefined && typeof scope_reason !== "string") {
    return reply(t("mcp.atom_tools.scope_reason_type"), true);
  }
  if (supersedes !== undefined && !Array.isArray(supersedes)) {
    return reply("supersedes must be an array of atom names (omit to keep, [] to clear)", true);
  }
  if (depends !== undefined && !Array.isArray(depends)) {
    return reply("depends must be an array of strings like path:<abs path> (omit to keep, [] to clear)", true);
  }
  if (mode !== "append" && entryInvalid(entry)) {   // append 不動檔頭、忽略 entry，不因它拒收
    return reply('entry must be an array of entrypoint ids like ["E04", "E08"] (omit to keep, [] to clear)', true);
  }
  if (provenance !== undefined && typeof provenance !== "string") {
    return reply("provenance must be a string (source path / URL / commit)", true);
  }
  if (quote !== undefined && typeof quote !== "string") {
    return reply("quote must be a string (single-line user quote, ≤200 chars)", true);
  }

  // Validate core required fields (scope now optional, defaults to shared)
  if (!title || !confidence || !triggers || !knowledge || !mode) {
    return reply("Missing required parameters (title, confidence, triggers, knowledge, mode)", true);
  }
  // triggers／knowledge／actions 傳成逗號字串時先拆成陣列：不拆會在落檔後才於 triggers.join 炸掉，
  // 留下 Trigger 欄被逐字拆開的半成品卡（實踩）
  triggers = splitListString(triggers);
  if (typeof knowledge === "string") knowledge = [knowledge];
  if (typeof actions === "string") actions = [actions];
  if (!Array.isArray(triggers) || !triggers.length) {
    return reply("triggers must be a non-empty array of strings (or a comma-separated string)", true);
  }

  // trigger 長度寫入當下即驗（create/replace 會回寫索引 triggers；append 不動）。
  // [...t] 以 code point 計長，對拍 py len()。
  if ((mode === "create" || mode === "replace") && Array.isArray(triggers)) {
    const tooLong = triggers.filter((t) => [...String(t)].length > TRIGGER_MAX_LEN);
    if (tooLong.length) {
      return reply(
        `trigger too long (>${TRIGGER_MAX_LEN} chars): ${tooLong.map(t => `"${t}"`).join(", ")}\n` +
        `Shorten the trigger — an over-limit trigger poisons every later validate_index run (atom_move exit 2).`,
        true);
    }
  }

  // V4: default scope, transparent legacy mapping
  if (!scope) {
    const prefHits = mode === "create" ? personalPrefHits(title, knowledge) : [];
    if (prefHits.length) {
      // 根層（~/.claude 或程式碼樹）不收 shared：叫人帶 shared 只會再被擋一次
      const hits = prefHits.join(t("mcp.atom_tools.pref_hits_sep"));
      const msg = inCoreTree(project_cwd || process.cwd())
        ? t("mcp.atom_tools.personal_pref_needs_scope_root", { hits })
        : t("mcp.atom_tools.personal_pref_needs_scope", { hits });
      return reply(msg, true);
    }
    scope = "shared";
  }
  if (scope === "project") {
    try { process.stderr.write(`[atom_write] scope=project is deprecated; mapped to shared\n`); } catch {}
    scope = "shared";
  }
  // org＝語法糖：組織層就是「orgMemoryRoot() 那個專案根」的 shared 層（py 落點零改）
  const isOrg = scope === "org";
  if (isOrg) {
    const orgRoot = orgMemoryRoot();
    if (!orgRoot) {
      return reply(t("mcp.atom_tools.org_not_joined", { tool: "atom_write", cmd: orgJoinCmd() }), true);
    }
    // Realm gate（org）：組織層給所有專案共用，內容帶專案名／專案路徑／「此專案」→ 擋（py lib/realm_gate.check_org_write
    // 單源）。必須在 org→shared 改寫之前跑，否則 org 寫入永遠不過 realm 閘。不受 skip_gate 影響。
    // 守門總開關關時不跑組織層 realm 閘
    const rgo = v6Enabled() ? await spawnAtomCli("realm_check", {
      scope: "org", project_cwd: project_cwd || process.cwd(), title, triggers, knowledge, actions, domain, scope_reason,
    }) : { ok: true };
    if (!rgo.ok) return reply(`atom_write: ${rgo.error}`, true);
    scope = "shared";
    project_cwd = orgRoot;
  }

  // V4 personal default user
  if (scope === "personal" && !user) user = getCurrentUser();

  // Realm gate：專案專屬內容不得落 global——所有 mode（create/append/replace）都跑，
  // 且**不受 skip_gate 影響**（skip_gate 只跳品質/去重閘）。裁決在 py lib/realm_gate.py
  // 單源（專名從 cwd 的專案 root 機械化推導）；缺 project_cwd 時退用本 MCP 進程 cwd
  // （Claude Code 以 session cwd 啟動 stdio server）。cwd∈~/.claude → py 端不啟動。
  if (scope === "global") {
    const gateCwd = project_cwd || process.cwd();
    const rg = await spawnAtomCli("realm_check", {
      project_cwd: gateCwd, title, triggers, knowledge, actions, domain, scope_reason,
    });
    if (!rg.ok) return reply(`atom_write: ${rg.error}`, true);
  }

  // 呼叫者傳的 quote 寫 global／org 前去專案名（判式單源 py lib/realm_gate.deidentify_quote）：
  // 去不乾淨就丟掉 quote、卡照寫（fail-closed）；CLI 壞掉視同去不乾淨。專案層（shared／personal）不處理。
  if (typeof quote === "string" && quote.trim() && (isOrg || scope === "global")) {
    const dq = await spawnAtomCli("deidentify_quote", {
      text: quote, cwd: args.project_cwd || process.cwd(), layer: isOrg ? "org" : "global",
    });
    const ex = (dq && dq.ok && dq.extra) || {};
    if (typeof ex.quote === "string" && ex.quote) {
      quote = ex.quote;
    } else {
      const reason = (dq && dq.ok && ex.reason) || "cli_error";
      quote = undefined;
      quoteDropNote = t("mcp.atom_tools.quote_dropped", { reason });
      try { process.stderr.write(`[atom_write] quote dropped: ${reason}\n`); } catch {}
    }
  }

  // 個人隱私敏感資訊閘：所有 scope、所有 mode 都跑，skip_gate 不放行（判定單源 py lib/sensitive_gate.py）。
  // 一般卡：命中字眼要宣告；secret 卡：整張沒隱私不收、只有部分行是隱私要拆（secret_reason 可整張收）。
  {
    const sg = await spawnAtomCli("sensitive_check", {
      title, triggers, knowledge, actions, provenance, quote, not_sensitive, secret: !!secret, secret_reason,
    });
    if (!sg.ok) return reply(`atom_write: ${sg.error}`, true);
  }

  // 落點／定位／路由一律問 py 一次（lib/atom_io.locate_atom 單一裁決者）：cwd-scope 防護、
  // 範疇閘（缺 domain 拒寫並列 Lv1）、feedback-* 失敗家族、local realm 自動分類、subdir
  // 沙盒、敏感 audience → _pending_review、分隔符變體撞名、既有檔定位（含子夾）。
  // js 不自算任何路徑，只採用 target_dir / index_dir / index_root / rel_path。
  const lr0 = await spawnAtomCli("locate", {
    title, scope, project_cwd, role, user, audience, realm, domain, triggers,
    subdir, mode, allow_new_category: !!allow_new_category, enforce_cwd_scope: true,
    cross_project: !!cross_project, secret: !!secret,
    ...(Array.isArray(entry) && { entry: entry.map((e) => e.trim()) }),   // 自動 realm 看 Entry（ENTRY_BOUND_STAYS_CORE）
  });
  if (!lr0.ok) {
    // 插件版才改寫（安裝版維持原錯誤）。專案層（shared／專案 personal／role）寫入，但這個 cwd 底下還沒有專案記憶層（新使用者第一張專案卡會踩到）：
    // 不替使用者在專案裡建資料夾，把原因、實際可貼的初始化指令、與改寫 global 的出口一次講完。
    if (EDITION === PLUGIN && /^No project root found/.test(String(lr0.error || ""))) {
      return reply(`atom_write: ${t("mcp.atom_tools.project_not_initialized", {
        scope, cwd: project_cwd || process.cwd(), cmd: initProjectCmd(project_cwd || process.cwd()),
      })}`, true);
    }
    return reply(`atom_write: ${lr0.error}`, true);
  }
  const loc = lr0.extra || {};
  // 本人跨專案 personal（明給 cross_project，或從核心根呼叫自動落根層）也住根層、每個專案都注入：
  // 跟 global 過同一道專案名掃描（py lib/realm_gate.check_global_write 單源；scope_reason 放行規則相同）。secret 卡不共享，不掃。
  if (loc.personal_global && !secret) {
    const rgp = await spawnAtomCli("realm_check", {
      scope: "personal", project_cwd: project_cwd || process.cwd(), title, triggers, knowledge, actions, domain, scope_reason,
    });
    if (!rgp.ok) return reply(`atom_write: ${rgp.error}`, true);
  }
  const slug = loc.slug;
  const baseDir = loc.base_dir, indexDir = loc.index_dir, indexRoot = loc.index_root;
  const scopeLabel = loc.scope_label;
  const category = loc.category || null;
  const existingPath = lr0.path || null;
  if (Array.isArray(loc.auto_realm) && loc.auto_realm.length) {
    realm = "local";
    domain = loc.domain;
    try { process.stderr.write(
      `[atom_write] auto-realm: ${slug} → local/${domain} (matched: ${loc.auto_realm.join(",")})\n`); } catch {}
  }
  if (loc.realm_hold) {
    try { process.stderr.write(
      t("mcp.atom_tools.realm_hold", { rule: loc.realm_hold.rule, slug, entry: loc.realm_hold.entry.join(","), would: loc.realm_hold.would }) + "\n"); } catch {}
  }
  let pendingReviewBy = pending_review_by || null;
  if (loc.routed_to_pending && !pendingReviewBy) pendingReviewBy = "management";

  // Supersedes 自指在 js 先擋（slug 已知）；目標存在／循環／核心保護由 py build 單源裁決。
  if (Array.isArray(supersedes) && supersedes.includes(slug)) {
    return reply(`supersedes rejected: atom "${slug}" cannot supersede itself`, true);
  }

  // 落點由 py locate 決定；只有守門總開關關、偵測器回 extend_overlap 時改道待審草稿（下方衝突偵測段）
  let memDir = loc.target_dir;
  let filePath = existingPath || path.join(memDir, slug + ".md");
  let relPath = existingPath ? loc.rel_path : loc.create_rel_path;

  const author = getCurrentUser();
  const today = new Date().toISOString().slice(0, 10);

  // ── Mode: create ──
  if (mode === "create") {
    // 既有檔（含子夾／local／失敗家族）與分隔符變體撞名皆由 py locate 判定
    if (existingPath || fs.existsSync(filePath)) {
      return reply(
        `Atom already exists: ${existingPath || filePath} — use mode=append or mode=replace`, true);
    }
    fs.mkdirSync(memDir, { recursive: true });

    // 原子記憶語意契約：新 atom 必須 [臨]
    if (confidence !== "[臨]") {
      return reply(
        `New atom must start at [臨] (confidence=${confidence} rejected).\n` +
        `Reason: [觀]/[固] mean the atom has proven useful in use; first-write cannot assert that.\n` +
        `Knowledge items inside should also use [臨] prefix.\n` +
        `Promotion: atom_promote, by usefulness only: Wilson lower-bound ≥ promote_lb with n ≥ min_n for [臨]→[觀], n ≥ fix_min_n for [觀]→[固]. Confirmations and ReadHits are not promotion gates.`,
        true);
    }

    let gateWarnings = [];
    let gateInfo = "";
    // 去重只比「寫入者能 append 到」的層：global + ~/.claude 本地 atom + 當前專案
    // 自己的 shared／role／personal。不限層會撞到別的專案、別人 personal 的 atom。衝突偵測比同一組層。
    const gateLayers = dedupLayersFor(isOrg ? "org" : scope, baseDir, { role, user, personalGlobal: !!loc.personal_global, localLayer: loc.dedupe_local !== false });   // dedupe_local 由 py 判；舊 py 沒這欄＝照舊比本地層
    {
      // 閘一律跑：skip_gate 只跳 dedup／quality（py 端 skip_gate=true），預算與分型（kind／route_to／
      // 缺段／Depends）照做；「記住」與 skip_gate 都不等於可以把個案敘事整坨塞進 atom。
      const gateResult = await execWriteGate(knowledge.join("\n"), confidence, gateLayers, title,
        { mode: "create", actions, depends, kind_hint, skip_gate: !!skip_gate, dedupe,
          project_cwd: project_cwd || undefined, secret: !!secret });   // title：指標卡去重門檻提高；project_cwd：本機向量關著時 py 判這場的專案；secret：落 personal/<人>/secret/ 的卡不送伺服器比
      if (gateResult.need_declaration || (gateResult.action === "update" && gateResult.dedup_match)) {
        // 轉述 py reason（相似要宣告：候選卡＋三種寫法／舊行為 suggest update）；js 只補搜尋層與欄位 echo。
        // need_declaration 時 py 的 action 是 skip（讓還沒 Reload 的舊 js 照樣拒寫），所以要排在 skip 之前判
        return reply(
          `Write-gate: ${gateResult.reason} (searched layers: ${gateLayers.join(", ")})` +
          (gateLines(gateResult) ? `\n${gateLines(gateResult)}` : ""), true, { needDeclaration: true });
      }
      if (gateResult.action === "skip") {
        return reply(gateRejectText(gateResult), true);
      }
      const declared = gateResult.dedupe_declared;
      if (gateResult.action === "append" && declared && gateResult.append_to) {
        // 宣告 same：改走既有 append 路徑併入候選卡（重進本函式，該路徑的 realm／定位／預算閘全照跑）
        const appendScope = appendScopeForLayer(gateResult.append_to.layer, args.scope);
        return toolAtomWrite(id, {
          ...args, mode: "append", title: declared.of, scope: appendScope,
          ...(appendScope === "global" && { project_cwd: undefined }),
          dedupe: undefined, _dedupe_route: t("mcp.atom_tools.dedupe_route", { reason: gateResult.reason, why: declared.why }),
        }, send);
      }
      if (declared && declared.verdict === "supersedes") {
        // 宣告取代：候選卡併進 Supersedes（目標存在／循環／核心保護照舊由 py build 裁決）
        supersedes = [...new Set([...(Array.isArray(supersedes) ? supersedes : []), declared.of])];
      }
      // 樣式軟警（逐筆表格/路徑清單）：不擋，附在成功訊息尾端轉述給寫入者
      if (Array.isArray(gateResult.warnings) && gateResult.warnings.length) {
        gateWarnings = gateResult.warnings;
      }
      gateInfo = gateLines(gateResult);
    }

    // ─── write-time conflict detection (SPEC §7.1) ───
    // Only shared scope. skip_conflict_check honored for migrations/tests.
    // dry_run 跳過：偵測器會落 .conflict.md 報告／_pending_review 草稿（副作用），預覽不該留痕。
    if (scope === "shared" && !skip_conflict_check && !dry_run) {
      const cr = await execConflictDetector(knowledge.join("\n"), "shared", project_cwd, subdir, conflict, title, gateLayers);
      // 本機向量關著、衝突偵測問記憶伺服器沒問到：照寫，但一定講出來（不回「沒衝突」）
      if (cr.similarity_unchecked) {
        gateWarnings.push(similarityLine(cr, t("mcp.atom_tools.conflict_unchecked", { reason: cr.similarity_unchecked })));
      }
      // 門檻候選要 AI 宣告是不是衝突（規則 CONFLICT_DECLARED_BY_AI）：沒宣告或沒涵蓋向量前幾名 → 不寫檔、列名單與寫法
      if (cr.verdict === "need_declaration") {
        const cands = (cr.candidates || []).map((c) =>   // ref：不同層同名時是 <layer>:<卡名>，of 照抄它
          t("mcp.atom_tools.conflict_candidate", { ref: c.ref || c.atom_name, classification: c.classification, sim: (c.similarity || 0).toFixed(3), preview: c.fact_preview || "" })).join("\n");
        return reply(
          t("mcp.atom_tools.conflict_pending_head") + "\n" +
          (cr.declaration_problem ? t("mcp.atom_tools.conflict_problem", { problem: cr.declaration_problem }) + "\n" : "") +
          t("mcp.atom_tools.conflict_pending_cands", { count: (cr.candidates || []).length }) + `\n${cands}\n` +
          t("mcp.atom_tools.conflict_criteria") + "\n" +
          t("mcp.atom_tools.conflict_resend"), true, { needDeclaration: true });
      }
      // 偵測器降級訊號（複驗不穩 / 跨分區 / LLM ERROR fail-open）→ 併入成功訊息浮出
      if (Array.isArray(cr.warnings) && cr.warnings.length) {
        gateWarnings = gateWarnings.concat(cr.warnings.map(w => `[conflict-detector] ${w}`));
      }
      // 有鄰居但沒擋（AGREE／EXTEND／UNRELATED）也要浮出判定與分數——可觀測性鐵律：
      // 寫入者才分得出「判了 EXTEND 放行」和「根本沒命中鄰居」（R6 實測時分不出）。
      if (Array.isArray(cr.matches) && cr.matches.length && cr.verdict !== "contradict") {
        const m0 = cr.matches[0] || {};
        gateWarnings.push(`[conflict-detector] ${cr.verdict || "ok"}：${m0.classification || "?"} vs "${m0.atom_name || "?"}" sim=${(m0.similarity || 0).toFixed(3)}`);
      }
      if (Array.isArray(cr.declared) && cr.declared.length) {
        gateWarnings.push(`[conflict-detector] conflict_declared: ${cr.declared.map((d) => `${d.of}=${d.verdict}`).join(", ")}`);
      }
      if (cr.declaration_ignored) {
        gateWarnings.push(t("mcp.atom_tools.conflict_ignored"));
      }
      if (cr.verdict === "contradict") {
        // AI 宣告衝突（或舊偵測器沒帶宣告結果）→ 落待審報告、不寫 shared
        const prim = (cr.matches || []).find((m) => m.atom_name === cr.primary) || (cr.matches || [])[0] || {};
        const decl = (cr.declared || []).find((d) => d.of === prim.atom_name || d.of === `${prim.layer}:${prim.atom_name}`);
        const pendingDir = path.join(baseDir, "shared", "_pending_review");
        fs.mkdirSync(pendingDir, { recursive: true });
        const report = buildConflictReport({
          slug, incomingTitle: title, incomingContent: knowledge.join("\n"),
          matches: cr.matches, detectorModel: cr.detector_model, author,
        });
        // 同名報告還在（前一次衝突還沒審）：另起 <slug>.<n>.conflict.md，不蓋掉、也不併進前一份
        // （核准 <slug> 時 conflict-review 只收掉 <slug>.conflict.md，後來這份照樣列在 /conflict pending）。
        // 獨占建立（wx）：兩個 MCP 行程同時寫同名報告也各得一個檔名
        let reportPath = "";
        for (let n = 1; !reportPath; n++) {
          const p = path.join(pendingDir, n === 1 ? `${slug}.conflict.md` : `${slug}.${n}.conflict.md`);
          try { fs.writeFileSync(p, report, { encoding: "utf-8", flag: "wx" }); reportPath = p; } catch (e) {
            if (e.code !== "EEXIST" || n >= 1000) throw e;
          }
        }
        appendMergeHistory(baseDir, "pending-create", slug, scopeLabel, author,
          `contradict vs ${prim.atom_name || "?"} sim=${(prim.similarity || 0).toFixed(3)}` + (decl ? ` declared: ${decl.why}` : ""));
        return reply(
          (decl ? t("mcp.atom_tools.blocked_declared", { name: prim.atom_name || "?", why: decl.why }) + "\n"
                : `BLOCKED by conflict detector — CONTRADICT vs "${prim.atom_name || "?"}".\n`) +
          `Report written: ${reportPath}\n` +
          t("mcp.atom_tools.blocked_exit"),
          false  // not isError — pending is normal flow
        );
      }
      if (cr.verdict === "extend_overlap") {
        // 守門總開關關時偵測器照門檻判：高相似 EXTEND → 整張卡改落待審草稿（仍是完整 atom 格式），不要求宣告
        memDir = path.join(baseDir, "shared", "_pending_review");
        filePath = path.join(memDir, slug + ".md");
        if (fs.existsSync(filePath)) {   // 既有卡定位不看 _pending_review：同名草稿只能在這裡擋，否則 create 會蓋掉它
          return reply(t("mcp.atom_tools.pending_exists", { path: filePath }), true);
        }
        fs.mkdirSync(memDir, { recursive: true });
        if (!pendingReviewBy) pendingReviewBy = "management";
        relPath = path.relative(indexRoot, filePath).replace(/\\/g, "/");
        const m0 = (cr.matches || []).find((m) => m.atom_name === cr.primary) || (cr.matches || [])[0] || {};
        appendMergeHistory(baseDir, "pending-create", slug, scopeLabel, author,
          `extend_overlap vs ${m0.atom_name || "?"} sim=${(m0.similarity || 0).toFixed(3)}`);
      }
    }

    // create funnel 併單一 spawn（lib.atom_io_cli create_atom）：內容構造 build+validate →
    // write_raw → access.json(init + set last_used) → write_index，一次 Python 冷啟跑完整條
    // 管線。落檔 .md / .access.json / index byte-identical（守 verify_atom_io_equivalence
    // 對拍）。build/validate/write_raw 失敗致命；index 失敗非致命（crashLog-only）。
    // supersedes 只在呼叫者有給時才進 build kwargs（未給＝不帶鍵，py 輸出 byte 不變）。
    const cr = await spawnAtomCli("create_atom", {
      build: {
        title, scope: scopeLabel, confidence, triggers, knowledge, actions, related,
        audience, author, pending_review_by: pendingReviewBy, merge_strategy, created_at: today,
        status,
        ...(Array.isArray(supersedes) && { supersedes }),
        ...(typeof provenance === "string" && { provenance }),
        ...(typeof quote === "string" && { quote }),
        ...(Array.isArray(depends) && { depends }),
        ...(Array.isArray(entry) && { entry: entry.map((e) => e.trim()) }),
      },
      file_path: filePath,
      today,
      // index scope 傳 scopeLabel（與 frontmatter 一致）——不再由 py 端預設 global
      // 蹍掉專案層 scope。
      // depends 透傳給 index（欄位名固定 depends，py write_index 收了才落 index）
      index: { base_dir: indexDir, slug, rel_path: relPath, triggers, scope: scopeLabel,
               ...(Array.isArray(depends) && { depends }) },
      kind_hint,
      dry_run,
      ...(loc.realm_hold && { realm_hold: loc.realm_hold }),   // py 落檔成功後寫 realm_hold 帳
    });
    if (!cr.ok) {
      return reply(`atom_create funnel failed: ${cr.error}`, true);
    }
    if (dry_run) {
      return reply(
        `DRY-RUN (nothing written): would create atom ${slug}.md (${confidence}, scope=${scopeLabel})\n` +
        `Path: ${filePath}\n` +
        (category ? `Category: ${category}\n` : "") +
        `Index rel_path: ${relPath}\n` +
        `Gates passed: domain/category, [臨], write-gate, build+validate, budget.` +
        (gateInfo ? `\n${gateInfo}` : "") +
        (gateWarnings.length ? "\n" + t("mcp.atom_tools.write_gate_warning", { warnings: gateWarnings.join(t("mcp.atom_tools.list_sep")) }) : "")
      );
    }
    if (cr.extra && cr.extra.index_ok === false) {
      crashLog("appendToIndex funnel (json)", cr.extra.index_error);
    }
    triggerVectorReindex();
    // catalog 同步：global → memory/MEMORY.md（+側檔/各層 _INDEX.md）；shared → 該專案
    // MEMORY.md 的 marker 區塊（--memory-dir）。待審（_pending_review）不入 index → 不觸發。
    if (scopeLabel === "global" || loc.personal_global) syncMemoryIndex();
    else if (scope === "shared" && !pendingReviewBy) syncMemoryIndex(baseDir);

    const crx = cr.extra || {};
    return reply(
      `Created atom: ${slug}.md (${confidence}, scope=${scopeLabel})\n` +
      `Path: ${filePath}\n` +
      (category ? `Category: ${category}\n` : "") +
      `Author: ${author}\n` +
      (pendingReviewBy ? `Pending-review-by: ${pendingReviewBy} (sensitive audience auto-routed)\n` : "") +
      `Triggers: ${triggers.join(", ")}\n` +
      `MEMORY.md index updated.` +
      (gateInfo ? `\n${gateInfo}` : "") +
      (gateWarnings.length ? "\n" + t("mcp.atom_tools.write_gate_warning", { warnings: gateWarnings.join(t("mcp.atom_tools.list_sep")) }) : "") +
      (indexLockLine(crx) ? "\n" + indexLockLine(crx) : "") +
      "\n" + receiptLine({
        op: "create", ok: true, atom: slug, path: filePath,
        index_ok: crx.index_ok !== false,
        supersedes: Array.isArray(crx.supersedes) ? crx.supersedes : (supersedes || []),
      })
    );
  }

  // ── Mode: append ──
  if (mode === "append") {
    // 既有檔定位（扁平舊址／子夾／local／失敗家族）已由 py locate 一次做完
    if (!existingPath || !fs.existsSync(filePath)) {
      return reply(`Atom not found: ${slug}.md — use mode=create first`, true);
    }
    // 預算與分型（py 端 mode=append：跳 dedup／quality，算既有 knowledge 區＋新增；超了不截斷、回該去哪）
    const ga = v6Enabled() ? await execWriteGate(knowledge.join("\n"), confidence, null, title,   // 守門總開關關時 append 不過預算閘
      { mode: "append", existing_path: filePath, actions, depends, kind_hint }) : {};
    if (ga.action === "skip") {
      return reply(gateRejectText(ga), true);
    }
    const gaInfo = gateLines(ga);
    if (dry_run) {
      return reply(
        `DRY-RUN (nothing written): would append ${knowledge.length} knowledge line(s) to ${filePath}` +
        (gaInfo ? `\n${gaInfo}` : ""));
    }

    // 拼接+validate+落檔統一 spawn py（lib.atom_io.append_atom_file）；不走 js readFileSync
    // 自拼 splice（CRLF 混寫面，見 lib/atom_io.py:_atomic_write 註解）。
    // Last-used 不在 .md，append 後改寫 access.json（下方 spawnAtomAccess）。
    // provenance／quote 三態同 replace（沒給＝不動；""＝刪行；非空＝換掉），py 端改檔頭那一行。
    const wr = await spawnAtomCli("append", {
      file_path: filePath, knowledge, source: "mcp",
      ...(typeof provenance === "string" && { provenance }),
      ...(typeof quote === "string" && { quote }),
    });
    if (!wr.ok) {
      return reply(`funnel append failed: ${wr.error}`, true);
    }

    // 同步刷 access.json last_used
    await spawnAtomAccess("set", [filePath, "--field", "last_used",
                                  "--value", today, "--source", "mcp"]);

    triggerVectorReindex();

    // append 不動索引 → index_ok 恆 true；supersedes 對 append 無意義，收據固定 []。
    return reply(
      `Appended ${knowledge.length} knowledge lines to ${slug}.md\n` +
      `Last-used updated.\n` +
      (gaInfo ? `${gaInfo}\n` : "") +
      receiptLine({ op: "append", ok: true, atom: slug, path: filePath, index_ok: true, supersedes: [] })
    );
  }

  // ── Mode: replace ──
  if (mode === "replace") {
    // Guard: replace = overwrite an EXISTING atom. If the target is absent, this was a
    // silent upsert that birthed a brand-new atom bypassing the create [臨] gate. Refuse.
    // 定位（含分隔符變體提示）由 py locate 回。
    if (!existingPath || !fs.existsSync(filePath)) {
      const variant = loc.separator_variant || null;
      return reply(
        `Atom not found: ${slug}.md — mode=replace requires an existing atom.\n` +
        (variant
          ? `(A separator-variant "${variant}" exists — rename it to "${slug}.md" first, or append to it.)\n`
          : "") +
        `To add a NEW atom use mode=create (new atoms must start at [臨]).`,
        true);
    }
    // Confirmations / ReadHits 在 access.json，replace 不需保留（檔本就分離）
    // 仍保留 Author / Created-at（屬知識性 metadata）
    // Supersedes 三態：未給＝保留原行；[]＝清除；非空＝替換。
    let prevAuthor = author;
    let prevCreatedAt = today;
    let hadCreatedAt = false;
    let prevSupersedes = null;
    let prevProvenance = null;
    let prevQuote = null;
    let prevDepends = null;
    if (fs.existsSync(filePath)) {
      try {
        const old = fs.readFileSync(filePath, "utf-8");
        const am = headerOf(old).match(/^- Author:[ \t]*(.+)$/m);
        if (am) prevAuthor = am[1].trim();
        const cm = headerOf(old).match(/^- Created-at:[ \t]*(.+)$/m);
        if (cm) { prevCreatedAt = cm[1].trim(); hadCreatedAt = true; }
        prevSupersedes = readSupersedesLine(old);
        prevProvenance = readSourceLine(old);
        prevQuote = readQuoteLine(old);
        prevDepends = readDependsLine(old);
      } catch {}
    }
    // Source / Quote / Depends 三態同 Supersedes：未給＝保留原行；""／[]＝清除；非空＝替換。
    const provenanceFinal = typeof provenance === "string" ? provenance : prevProvenance;
    const quoteFinal = typeof quote === "string" ? quote : prevQuote;
    const dependsFinal = Array.isArray(depends) ? depends : prevDepends;
    const supersedesFinal = Array.isArray(supersedes) ? supersedes : (prevSupersedes || []);
    // 預算與分型（py 端 mode=replace：跳 dedup／quality；hub 五段＋Depends、預算上限由 py 回）
    const gr = v6Enabled() ? await execWriteGate(knowledge.join("\n"), confidence, null, title,   // 守門總開關關時 replace 不過預算閘
      { mode: "replace", existing_path: filePath, actions, depends: dependsFinal, kind_hint }) : {};
    if (gr.action === "skip") {
      return reply(gateRejectText(gr), true);
    }
    const grInfo = gateLines(gr);
    // 呼叫者明給新清單才重驗（自指／循環／核心保護／可解析，py 單源）；保留原行的不重驗，
    // 原行寫入當時已驗過，且其目標之後若被退役也不該讓這次 replace 失敗。
    if (Array.isArray(supersedes) && supersedes.length) {
      const sc = await spawnAtomCli("check_supersedes", {
        targets: supersedes, self_slug: slug, index_dir: indexDir, index_root: indexRoot,
      });
      if (!sc.ok) return reply(`supersedes rejected: ${sc.error}`, true);
    }

    // 同 create，內容構造 spawn py funnel "build"（含 validate）。supersedes 只在有值
    // （呼叫者給、或原檔有行）時進 kwargs，無則不帶鍵（輸出 byte 不變）。
    // existing_path：檔頭以舊卡為底（py atom_io.carry_replace_header，與 py write_atom 同一份）。舊格式卡沿用舊標題、
    // 舊卡沒 Created-at 就不補、呼叫者沒給的欄位（Related／Status／Confirmations／Last-used…）原行帶回。
    const br = await spawnAtomCli("build", {
      existing_path: filePath,
      title, scope: scopeLabel, confidence, triggers, knowledge, actions, related,
      audience, author: prevAuthor, pending_review_by: pendingReviewBy,
      merge_strategy, created_at: prevCreatedAt, status,
      ...((Array.isArray(supersedes) || prevSupersedes) && { supersedes: supersedesFinal }),
      ...(provenanceFinal !== null && { provenance: provenanceFinal }),
      ...(quoteFinal !== null && { quote: quoteFinal }),
      ...(dependsFinal !== null && { depends: dependsFinal }),
      // entry 沒給＝py carry_replace_header 把舊卡的 Entry 行帶回；[]＝清掉；非空＝替換（索引由 write_index 讀落檔後的行）
      ...(Array.isArray(entry) && { entry: entry.map((e) => e.trim()) }),
    });
    if (!br.ok) {
      return reply(`Validation failed: ${br.error}`, true);
    }
    const content = (br.extra || {}).content;
    // 落檔用的是 py 正規化後的 slug 清單（build 回傳），receipt 與 dry-run 文字都用它，
    // 收割核對才對得上檔頭的 Supersedes 行。
    const canonSup = (br.extra || {}).supersedes;
    const supersedesOut = Array.isArray(canonSup) ? canonSup : supersedesFinal;
    if (dry_run) {
      return reply(
        `DRY-RUN (nothing written): would replace ${filePath} (build+validate passed; ` +
        `author=${prevAuthor}, created-at=${hadCreatedAt ? prevCreatedAt : "none (old card has no Created-at; not added)"} preserved` +
        (Array.isArray(supersedes) ? `, supersedes=[${supersedesOut.join(", ")}]`
          : prevSupersedes ? `, supersedes kept=[${supersedesOut.join(", ")}]` : "") + ")");
    }

    fs.mkdirSync(memDir, { recursive: true });
    // 走 lib.atom_io.write_raw funnel
    const wr = await funnelWriteRaw(filePath, content, "mcp", "atom_replace");
    if (!wr.ok) {
      return reply(`funnel write_raw failed: ${wr.error}`, true);
    }

    // 刷 access.json last_used（access 計數自動保留）
    await spawnAtomAccess("set", [filePath, "--field", "last_used",
                                  "--value", today, "--source", "mcp"]);

    // 索引 upsert 直接走 funnel 取回 ok（receipt 要 index_ok；失敗非致命、crashLog 留訊號）
    const ir = await spawnAtomCli("write_index", {
      base_dir: indexDir, slug, rel_path: relPath, triggers, source: "mcp",
      ...(Array.isArray(dependsFinal) && { depends: dependsFinal }),
    });
    if (!ir.ok) crashLog("appendToIndex funnel (json)", ir.error);
    triggerVectorReindex();
    if (scopeLabel === "global" || loc.personal_global) syncMemoryIndex();
    else if (scope === "shared" && !pendingReviewBy) syncMemoryIndex(baseDir);

    // 讀 access 給訊息顯示保留的計數
    const accAfter = readAtomAccess(filePath);
    return reply(
      `Replaced atom: ${slug}.md (${confidence}, preserved conf=${accAfter.confirmations || 0} rh=${accAfter.readhits || 0}, author=${prevAuthor})\n` +
      `MEMORY.md index updated.\n` +
      (grInfo ? `${grInfo}\n` : "") +
      (indexLockLine(ir.extra) ? indexLockLine(ir.extra) + "\n" : "") +
      receiptLine({ op: "replace", ok: true, atom: slug, path: filePath, index_ok: !!ir.ok, supersedes: supersedesOut })
    );
  }

  return reply(`Unknown mode: ${mode}. Use create/append/replace.`, true);
}

// ─── Atom Promote Handler ──────────────────────────────────────────────────

// Locate <atom_name>.md anywhere under memDir; needed because feedback/ etc.
// are valid atom subdirs (mirrors lib/atom_spec.SKIP_DIRS exclusions).
/** 依 atom 名定位既有檔（promote / edit_meta 用）：全交 py locate（global 三址：memory/、
 *  memory/Failures/、memory/_local/（相容期含舊址 _AIDocs/_atoms/）；專案層依 scope 子層）。scope=project（舊語意＝
 *  整個專案 memory 根）依序試 shared → personal(現用者) → role(若給)，不悄悄跨層。
 *  回 {path|null, error?}。 */
async function locateByName(atomName, scope, projectCwd, { role, user } = {}) {
  const tryScope = async (sc, extra = {}) => {
    const lr = await spawnAtomCli("locate", {
      title: atomName, scope: sc, project_cwd: projectCwd, ...extra,
    });
    if (!lr.ok) return { error: lr.error };
    return { path: lr.path || null };
  };
  if (scope === "project") {
    const attempts = [
      ["shared", {}],
      ["personal", { user: user || getCurrentUser() }],
    ];
    if (role) attempts.push(["role", { role }]);
    let lastErr = null;
    for (const [sc, extra] of attempts) {
      const r = await tryScope(sc, extra);
      if (r.path) return r;
      if (r.error) lastErr = r.error;
    }
    return lastErr ? { error: lastErr } : { path: null };
  }
  if (scope === "personal" && !user) user = getCurrentUser();
  return tryScope(scope, { role, user });
}

/** Spawn inline python → lib.atom_index_json.delete_atom（含 _ATOM_INDEX.md mirror
 *  自動 regenerate）。沿用 spawnEditMetadata 慣例：cwd=CODE_DIR、PYTHONIOENCODING、
 *  windowsHide、30s timeout。Returns Promise<{ok, removed?, error?}>。 */
function spawnIndexDelete(memDir, atomName) {
  const inline = [
    "import sys, json",
    "from pathlib import Path",
    "from lib.atom_index_json import delete_atom",
    "removed = delete_atom(Path(sys.argv[1]), sys.argv[2])",
    "print(json.dumps({'ok': True, 'removed': removed}))",
  ].join("\n");
  return new Promise((resolve) => {
    let cp;
    try {
      cp = require("child_process").spawn(
        PYTHON_EXE, ["-c", inline, memDir, atomName],
        { cwd: CODE_DIR, windowsHide: true,   // -c 的 `from lib...` 從 cwd 載：程式碼根
          env: { ...process.env, PYTHONIOENCODING: "utf-8" } },
      );
    } catch (e) {
      return resolve({ ok: false, error: `spawn failed: ${e.message}` });
    }
    let out = "", err = "", timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { cp.kill(); } catch {}
    }, 30000);
    cp.stdout.on("data", (d) => { out += d.toString("utf-8"); });
    cp.stderr.on("data", (d) => { err += d.toString("utf-8"); });
    cp.on("close", () => {
      clearTimeout(timer);
      if (timedOut) return resolve({ ok: false, error: "index delete timeout (30s), killed" });
      try {
        resolve(JSON.parse(out.trim()));
      } catch (e) {
        resolve({ ok: false, error: `parse fail: ${e.message} stderr=${err.slice(0, 200)}` });
      }
    });
    cp.on("error", (e) => {
      clearTimeout(timer);
      resolve({ ok: false, error: `spawn error: ${e.message}` });
    });
  });
}

/** spawn `python -m lib.atom_feedback vote ...`；stdout 一行 JSON；失敗帶 stderr 回報。 */
function spawnAtomFeedback(argv) {
  return new Promise((resolve) => {
    let cp;
    try {
      cp = require("child_process").spawn(
        PYTHON_EXE, ["-m", "lib.atom_feedback", "vote", ...argv],
        { cwd: CODE_DIR, windowsHide: true,   // -m 從 cwd 載 lib：程式碼根
          env: { ...process.env, PYTHONIOENCODING: "utf-8" } },
      );
    } catch (e) {
      return resolve({ ok: false, error: `spawn failed: ${e.message}` });
    }
    let out = "", err = "", timedOut = false;
    const timer = setTimeout(() => { timedOut = true; try { cp.kill(); } catch {} }, 30000);
    cp.stdout.on("data", (d) => { out += d.toString("utf-8"); });
    cp.stderr.on("data", (d) => { err += d.toString("utf-8"); });
    cp.on("close", (code) => {
      clearTimeout(timer);
      if (timedOut) return resolve({ ok: false, error: "atom_feedback timeout (30s), killed" });
      try {
        const res = JSON.parse(out.trim().split("\n").pop() || "null");
        if (res && code === 0) return resolve(res);
        resolve({ ok: false, error: (res && res.error) || err.trim().slice(0, 300) || `exit ${code}` });
      } catch (e) {
        resolve({ ok: false, error: `cli parse fail: ${e.message} exit=${code} stderr=${err.slice(0, 300)}` });
      }
    });
    cp.on("error", (e) => {
      clearTimeout(timer);
      resolve({ ok: false, error: `spawn error: ${e.message}` });
    });
  });
}

async function toolAtomFeedback(id, args) {
  const { atom_name, verdict, scope = "global", project_cwd, role, user } = args;
  const note = typeof args.note === "string" ? args.note.slice(0, 200) : "";
  if (verdict !== "helpful" && verdict !== "misleading") {
    return sendToolResult(id, `atom_feedback: verdict must be "helpful" or "misleading" (got ${JSON.stringify(verdict)})`, true);
  }
  const located = await locateByName(atom_name, scope, project_cwd, { role, user });
  if (located.error) return sendToolResult(id, `atom_feedback: ${located.error}`, true);
  if (!located.path) {
    return sendToolResult(id, `Atom not found: ${atom_name}.md in ${scope} scope`, true);
  }
  const argv = [located.path, "--verdict", verdict, "--source", "mcp"];
  if (note) argv.push("--note", note);
  const r = await spawnAtomFeedback(argv);
  if (!r.ok) return sendToolResult(id, `atom_feedback: ${r.error}`, true);
  let text = `atom_feedback: ${atom_name} ← ${verdict}\n` +
    `α=${r.useful_hits} β=${r.used_fail} n=${r.n} wilson_lb=${r.lower_bound} eligible=${r.promote_eligible}`;
  if (r.promote_eligible === true) text += `\n→ 可用 atom_promote 升級`;
  return sendToolResult(id, text);
}

async function toolAtomPromote(id, args) {
  const { atom_name, scope, project_cwd, execute, role, user, merge_to_preferences } = args;

  const located = await locateByName(atom_name, scope, project_cwd, { role, user });
  if (located.error) return sendToolResult(id, `atom_promote: ${located.error}`, true);
  if (!located.path) {
    return sendToolResult(id, `Atom not found: ${atom_name}.md in ${scope} scope`, true);
  }
  let filePath = located.path;

  let content = fs.readFileSync(filePath, "utf-8");
  if (content.charCodeAt(0) === 0xFEFF) content = content.slice(1);

  const meta = parseAtomMeta(content);
  if (!meta.confidence) {
    return sendToolResult(id, `Cannot parse confidence from ${atom_name}.md`, true);
  }

  // 晉升只看效用 Wilson 下界（Confirmations、ReadHits 都不參與）；[觀]→[固] 同一條下界、證據數要 fix_min_n。
  // SYNC: lib/atom_access.py promote_check（py 鏡像）＋ hooks/wg_atoms_iterate.py _self_iterate_atoms。
  const NEXT_LEVEL = { "[臨]": "[觀]", "[觀]": "[固]", "[固]": null };
  const next = NEXT_LEVEL[meta.confidence];
  if (!next) {
    return sendToolResult(id,
      `${atom_name} is already at ${meta.confidence} — no promotion available.`
    );
  }

  // 有設記憶伺服器：晉升只由伺服器判（本機不判門檻、不寫卡；execute 才排請求）。py lib/atom_io_cli promote_request 判一次；
  // 沒設或問不到 → 照今天往下走（寫卡那步的 write_raw 仍會再問一次 server_proxy，不會變成兩個晉升者）
  // cwd：這場的專案目錄（py 端靠它判這個專案在不在本機排除名單；atom_io_cli 本身以程式碼根為 cwd 起，判不出）
  const srv = await spawnAtomCli("promote_request", { file_path: filePath, to: next, execute: !!execute, cwd: process.cwd() });
  if (srv.ok && srv.extra && srv.extra.server) return sendToolResult(id, srv.extra.message);

  // 計數從 <atom>.access.json 讀，不走 parseAtomMeta（meta.confidence 仍從 .md 抽）
  const access = readAtomAccess(filePath);
  const readhits = access.readhits || 0;
  // 門檻含本機覆寫 config.local.json：和 SessionEnd（wg_core.load_config）、memory-audit、atom_feedback
  //（lib/atom_access.py promote_usefulness_config）同一套分層
  const uconf = (layeredConfig().usefulness) || {};
  const promoteLb = Number(uconf.promote_lb != null ? uconf.promote_lb : 0.6);
  const minN = next === "[固]"
    ? Number(uconf.fix_min_n != null ? uconf.fix_min_n : 10)
    : Number(uconf.min_n != null ? uconf.min_n : 3);
  const wilsonZ = Number(uconf.wilson_z != null ? uconf.wilson_z : 1.28);
  const ustat = usefulnessStats(access, wilsonZ);
  const eligible = ustat.n >= minN && ustat.lowerBound >= promoteLb;
  const method = "usefulness";

  const utilLine =
    `  Usefulness: lb=${ustat.lowerBound.toFixed(3)} (α=${ustat.alpha}, β=${ustat.beta}, n=${ustat.n})` +
    ` — need lb≥${promoteLb} & n≥${minN}\n`;

  if (!eligible) {
    return sendToolResult(id,
      `## Dry-run: ${atom_name}\n` +
      `Current: ${meta.confidence}\n` +
      utilLine +
      t("mcp.atom_tools.readhits_line", { count: readhits }) + "\n" +
      `Required: Usefulness lb ≥ ${promoteLb} AND n ≥ ${minN}\n` +
      `Deficit: n ${Math.max(0, minN - ustat.n)} / lb ${Math.max(0, promoteLb - ustat.lowerBound).toFixed(3)}`
    );
  }

  // Eligible for promotion
  if (!execute) {
    return sendToolResult(id,
      `## Dry-run: ${atom_name}\n` +
      `Current: ${meta.confidence}\n` +
      utilLine +
      `Eligible via: ${method} → ${next}\n` +
      `Set execute=true to apply.`
    );
  }

  // Execute promotion
  // Last-used 不在 .md，只改 Confidence + 知識條目層級的 [臨]/[觀]
  const updated = content
    .replace(/^- Confidence:[ \t]*.+$/m, `- Confidence: ${next}`);   // [ \t]* 不跨行：空欄位不把下一行換掉

  // Also update individual knowledge lines: [臨] → [觀] etc.
  // 只處理 ## 知識 段落內、行首（含縮排）的 `- [X]` 條目——全文全域替換會誤改
  // ## 行動 區與引文中出現的同字樣。段落邊界 = 下一個 `## ` 標題。
  // NB: .replace() 已把 [ ] 跳脫成 \[ \]；若再多寫 `\\` 前綴會產出未閉合字元類。
  const confLineRe = new RegExp(
    `^(\\s*- )${meta.confidence.replace(/[[\]]/g, "\\$&")}`);
  const outLines = updated.split("\n");
  let inKnowledge = false;
  for (let i = 0; i < outLines.length; i++) {
    if (/^## /.test(outLines[i])) {
      inKnowledge = /^## 知識/.test(outLines[i]);
      continue;
    }
    if (inKnowledge) outLines[i] = outLines[i].replace(confLineRe, `$1${next}`);
  }
  const finalContent = outLines.join("\n");

  // 走 lib.atom_io.write_raw funnel
  const wrPromote = await funnelWriteRaw(filePath, finalContent, "mcp", "atom_promote", process.cwd());
  if (!wrPromote.ok) {
    return sendToolResult(id, `funnel write_raw failed: ${wrPromote.error}`, true);
  }

  // 同步寫 access.json 的 last_promoted_at + last_used
  await spawnAtomAccess("record-promotion",
    [filePath, "--target", next, "--source", "mcp"]);

  triggerVectorReindex();

  // Promotion audit log
  try {
    const auditPath = path.join(MEMORY_DIR, "_promotion_audit.jsonl");
    const entry = {
      ts: new Date().toISOString().slice(0, 19),
      action: "manual_promote",
      atom: atom_name,
      from: meta.confidence,
      to: next,
      readhits,
      method,
      scope,
    };
    fs.appendFileSync(auditPath, JSON.stringify(entry) + "\n");
  } catch {}

  // ─── [觀]→[固] 合併流程 ────────────────────────────────
  // 自動提示：只要晉升為 [固]，一律在回覆裡附上「是否合進 preferences.md」提示，
  // 讓 Claude 引導使用者裁決。
  // 自動執行：當 merge_to_preferences=true，立即把 knowledge 追加到 preferences.md、
  // 歸檔本 atom（含 .access.json sidecar）到 _archived/，並從 _atom_index.json
  // 移除條目（mirror 自動 regenerate）。
  const promotedToStable = next === "[固]";
  let mergeReport = "";
  if (promotedToStable && merge_to_preferences) {
    if (scope !== "global") {
      mergeReport = "\n\n" + t("mcp.atom_tools.merge_skipped");
    } else {
      try {
        const knowledgeLines = extractKnowledgeLines(finalContent);
        const prefPath = path.join(MEMORY_DIR, "preferences.md");
        const archiveDir = path.join(MEMORY_DIR, "_archived");
        if (!fs.existsSync(archiveDir)) fs.mkdirSync(archiveDir, { recursive: true });
        const today = new Date().toISOString().slice(0, 10);
        const archivePath = path.join(archiveDir, `${today}-${atom_name}.md`);

        let prefText = fs.existsSync(prefPath) ? fs.readFileSync(prefPath, "utf-8") : "";
        if (prefText.charCodeAt(0) === 0xFEFF) prefText = prefText.slice(1);
        const mergeSection =
          `\n\n### 歸檔合併 · ${atom_name} (${today})\n` +
          `> 自 [觀]→[固] 晉升時合併自 \`${path.basename(filePath)}\`\n\n` +
          knowledgeLines.map(l => `- ${l}`).join("\n") + "\n";
        // 走 lib.atom_io.write_raw funnel
        const wrPref = await funnelWriteRaw(
          prefPath, prefText.trimEnd() + mergeSection, "mcp", "promote_merge_pref"
        );
        if (!wrPref.ok) throw new Error(`funnel write_raw failed: ${wrPref.error}`);

        fs.renameSync(filePath, archivePath);
        // 同步歸檔 .access.json sidecar（遙測跟著 atom 走，不留孤兒）
        const accSrc = filePath.replace(/\.md$/, ".access.json");
        let accMoved = false;
        if (fs.existsSync(accSrc)) {
          fs.renameSync(accSrc, archivePath.replace(/\.md$/, ".access.json"));
          accMoved = true;
        }

        // 從 _atom_index.json（SoT）移除條目；mirror _ATOM_INDEX.md 由
        // lib.atom_index_json.delete_atom 自動 regenerate。
        const idxDel = await spawnIndexDelete(MEMORY_DIR, atom_name);
        let idxLine;
        if (idxDel.ok) {
          idxLine = idxDel.removed
            ? `  - Removed ${atom_name} from _atom_index.json (+mirror regenerated)`
            : t("mcp.atom_tools.idx_not_found", { name: atom_name });
        } else {
          crashLog("merge_to_preferences index delete", idxDel.error);
          idxLine = t("mcp.atom_tools.idx_remove_failed", { error: idxDel.error, name: atom_name });
        }

        mergeReport =
          "\n\n" + t("mcp.atom_tools.merge_done") + "\n" +
          t("mcp.atom_tools.merge_appended", { count: knowledgeLines.length }) + "\n" +
          `  - Archived → ${path.relative(MEMORY_DIR, archivePath)}` +
          (accMoved ? t("mcp.atom_tools.merge_sidecar") : "") + `\n` +
          idxLine;
      } catch (e) {
        mergeReport = "\n\n" + t("mcp.atom_tools.merge_failed", { error: e.message });
      }
    }
  }

  const mergeHint = (promotedToStable && !merge_to_preferences)
    ? "\n\n" + t("mcp.atom_tools.merge_hint", { name: atom_name })
    : "";

  // 依據照 dry-run 報效用下界：Confirmations 不參與晉升，本函式不讀它
  return sendToolResult(id,
    `Promoted ${atom_name}: ${meta.confidence} → ${next} (via ${method})\n` +
    utilLine +
    `Knowledge lines updated to ${next}.` +
    mergeReport +
    mergeHint
  );
}

// ─── Atom Edit-Metadata Handler ────────────────────────────────────────────

/** Spawn inline python that calls lib.atom_io.edit_metadata through the funnel.
 *  list 參數 (triggers/related/tags) 以單一 JSON 字串走 argv 傳入，python 端
 *  json.loads 後展開。沿用 spawnAtomCli/spawnAtomAccess 慣例：cwd=CODE_DIR、
 *  PYTHONIOENCODING=utf-8、windowsHide。回傳 Promise<WriteResult.to_dict()>。
 */
function spawnEditMetadata(filePath, fields) {
  // fields: { triggers?: string[], related?: string[], tags?: string[] }
  const payload = JSON.stringify({ file_path: filePath, ...fields });
  const inline = [
    "import sys, json",
    "from lib.atom_io import edit_metadata",
    "p = json.loads(sys.argv[1])",
    "r = edit_metadata(",
    "    p['file_path'],",
    "    triggers=p.get('triggers'),",
    "    related=p.get('related'),",
    "    tags=p.get('tags'),",
    "    entry=p.get('entry'),",
    "    verified=p.get('verified'),",
    "    source='mcp',",
    ")",
    "print(json.dumps(r.to_dict(), ensure_ascii=False))",
  ].join("\n");
  return new Promise((resolve) => {
    let cp;
    try {
      cp = require("child_process").spawn(
        PYTHON_EXE, ["-c", inline, payload],
        {
          cwd: CODE_DIR,   // -c 的 `from lib...` 從 cwd 載：程式碼根
          windowsHide: true,
          // CLAUDE_PROJECT_DIR：這場的專案目錄（子行程 cwd 是程式碼根）；寫卡插件點 AtomIo.written 的 cwd 取它
          env: { ...process.env, PYTHONIOENCODING: "utf-8", CLAUDE_PROJECT_DIR: process.env.CLAUDE_PROJECT_DIR || process.cwd() },
        }
      );
    } catch (e) {
      return resolve({ ok: false, error: `spawn failed: ${e.message}` });
    }
    let out = "", err = "", timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { cp.kill(); } catch {}
    }, 30000);
    cp.stdout.on("data", (d) => { out += d.toString("utf-8"); });
    cp.stderr.on("data", (d) => { err += d.toString("utf-8"); });
    cp.on("close", () => {
      clearTimeout(timer);
      if (timedOut) return resolve({ ok: false, error: "edit_metadata timeout (30s), killed" });
      try {
        resolve(JSON.parse(out.trim()));
      } catch (e) {
        resolve({ ok: false, error: `cli parse fail: ${e.message} stderr=${err.slice(0, 300)}` });
      }
    });
    cp.on("error", (e) => {
      clearTimeout(timer);
      resolve({ ok: false, error: `spawn error: ${e.message}` });
    });
  });
}

async function toolAtomEditMeta(id, args) {
  const { atom_name, scope, project_cwd, role, user, triggers, related, tags, entry, verified } = args;

  if (!atom_name || !scope) {
    return sendToolResult(id, "atom_edit_meta: atom_name and scope are required", true);
  }
  if (entryInvalid(entry)) {
    return sendToolResult(id, 'atom_edit_meta: entry must be an array of entrypoint ids like ["E04", "E08"] ([] to clear)', true);
  }

  // At least one metadata field must be provided.
  const fields = {};
  const changed = [];
  if (Array.isArray(triggers)) { fields.triggers = triggers; changed.push("trigger"); }
  if (Array.isArray(related))  { fields.related = related;   changed.push("related"); }
  if (Array.isArray(tags))     { fields.tags = tags;         changed.push("tags"); }
  if (Array.isArray(entry))    { fields.entry = entry.map((e) => e.trim()); changed.push("entry"); }
  if (verified === true)       { fields.verified = true;     changed.push("verified"); }
  if (changed.length === 0) {
    return sendToolResult(id,
      "atom_edit_meta: at least one of triggers / related / tags / entry (array of string) or verified=true must be provided.",
      true);
  }

  // 定位同 toolAtomPromote：py locate 單一裁決（global 三址／專案 shared→personal→role）。
  const located = await locateByName(atom_name, scope, project_cwd, { role, user });
  if (located.error) return sendToolResult(id, `atom_edit_meta: ${located.error}`, true);
  if (!located.path) {
    return sendToolResult(id, `Atom not found: ${atom_name}.md in ${scope} scope`, true);
  }
  const filePath = located.path;

  const result = await spawnEditMetadata(filePath, fields);
  if (!result.ok) {
    return sendToolResult(id, `atom_edit_meta failed: ${result.error || "(unknown error)"}`, true);
  }

  triggerVectorReindex();

  return sendToolResult(id,
    `Edited metadata for ${atom_name}.md (fields: ${changed.join(", ")})\n` +
    `audit_id: ${result.audit_id || "(none)"}`
  );
}

// ─── Atom Move Handler ─────────────────────────────────────────────────────

function toolAtomMove(id, args) {
  const { subcommand, atom, dry_run } = args;
  if (!subcommand || !atom) {
    return Promise.resolve(sendToolResult(id, "atom_move: subcommand and atom are required", true));
  }
  const scriptPath = path.join(TOOLS_DIR, "atom-move.py");
  if (!fs.existsSync(scriptPath)) {
    return Promise.resolve(sendToolResult(id, `atom_move: script not found at ${scriptPath}`, true));
  }
  const argv = [scriptPath, subcommand, atom];
  if (subcommand === "move") {
    if (!args.from || !args.to) {
      return Promise.resolve(sendToolResult(id, "atom_move move: --from and --to required", true));
    }
    argv.push("--from", args.from, "--to", args.to);
    // scope 預設沿用索引既有值；明給才覆寫（atom-move.py --scope）
    if (args.scope) argv.push("--scope", args.scope);
    if (typeof args.scope_reason === "string" && args.scope_reason) argv.push("--scope-reason", args.scope_reason);
  } else if (subcommand === "reconcile") {
    if (!args.at) {
      return Promise.resolve(sendToolResult(id, "atom_move reconcile: --at required", true));
    }
    argv.push("--at", args.at);
  } else {
    return Promise.resolve(sendToolResult(id, `atom_move: unknown subcommand '${subcommand}'`, true));
  }
  if (dry_run) argv.push("--dry-run");

  return new Promise((resolve) => {
    const cp = require("child_process").spawn(PYTHON_EXE, argv, {
      windowsHide: true,
      env: { ...process.env, PYTHONIOENCODING: "utf-8" },
    });
    const outChunks = [], errChunks = [];
    const timer = setTimeout(() => { try { cp.kill(); } catch {} }, 30000);
    cp.stdout.on("data", d => { outChunks.push(d); });
    cp.stderr.on("data", d => { errChunks.push(d); });
    cp.on("close", (code) => {
      clearTimeout(timer);
      const out = Buffer.concat(outChunks).toString("utf-8");
      const err = Buffer.concat(errChunks).toString("utf-8");
      const combined = (out || "") + (err ? ("\n[stderr]\n" + err) : "");
      if (code !== 0) {
        sendToolResult(id, `atom_move exited ${code}\n${combined}`, true);
      } else {
        // 本次操作結果與「搬移前就有的索引問題」分開講：exit 0 = 本次成功；
        // index_preexisting_issues 是搬移前就存在的 validate 錯誤（非本次造成），只轉述。
        sendToolResult(id, formatAtomMoveReport(combined));
      }
      resolve();
    });
    cp.on("error", (e) => {
      clearTimeout(timer);
      sendToolResult(id, `atom_move spawn error: ${e.message}`, true);
      resolve();
    });
  });
}

/** atom-move.py 的 JSON 報告 → 人讀摘要（成功行 + 既有索引問題另段）+ 原始 JSON。
 *  非 JSON 輸出原樣回。 */
function formatAtomMoveReport(raw) {
  const text = (raw || "").trim();
  let rep;
  try { rep = JSON.parse(text.split("\n[stderr]\n")[0]); } catch { return text || "(no output)"; }
  if (!rep || typeof rep !== "object") return text;
  const lines = [];
  if (rep.noop) {
    lines.push(`atom_move: ${rep.msg || "no-op"}`);
  } else {
    const mode = rep.mode || "APPLIED";
    const dest = rep.to_rel || rep.rel || rep.to || "?";
    lines.push(`✅ atom_move ${mode}: ${rep.slug} → ${dest} (scope=${rep.scope}` +
      (rep.scope_changed ? ", scope changed" : "") + ")");
    if (rep.scope_header_synced) lines.push(t("mcp.atom_tools.move_scope_synced"));
    if (rep.catalog_sync) {
      for (const [k, v] of Object.entries(rep.catalog_sync)) {
        lines.push(`  - catalog regen ${k}: ${v.ok ? "ok" : "FAILED " + (v.error || "")}`);
      }
    }
    if (Array.isArray(rep.warnings) && rep.warnings.length) {
      lines.push(`  - warnings: ${rep.warnings.join(" | ")}`);
    }
    const pre = rep.index_preexisting_issues || [];
    if (pre.length) {
      lines.push(t("mcp.atom_tools.move_prior_issues", { count: pre.length }));
      for (const e of pre) lines.push(`    - ${e}`);
    }
  }
  lines.push(text);
  return lines.join("\n");
}

// ─── Atom Retire Handler ───────────────────────────────────────────────────

/** 退役：定位＋護欄＋索引/向量/搬移全由 py `atom_io_cli` action=retire 單源執行
 *  （locate → memory-audit.delete_atom(project_dir)）。js 只組 payload、轉述結果、
 *  附 receipt、專案層成功後刷該專案 MEMORY.md catalog。 */
async function toolAtomRetire(id, args) {
  let { atom_name, scope, project_cwd, role, user, reason, dry_run } = args;
  if (!atom_name || !scope) {
    return sendToolResult(id, "atom_retire: atom_name and scope are required", true);
  }
  if (!String(reason || "").trim()) {
    return sendToolResult(id, "atom_retire: reason is required (why this atom is retired)", true);
  }
  if (scope === "personal" && !user) user = getCurrentUser();
  if (scope === "org") {
    const orgRoot = orgMemoryRoot();
    if (!orgRoot) {
      return sendToolResult(id, t("mcp.atom_tools.org_not_joined", { tool: "atom_retire", cmd: orgJoinCmd() }), true);
    }
    scope = "shared";
    project_cwd = orgRoot;
  }
  dry_run = !!dry_run;

  const r = await spawnAtomCli("retire", {
    atom_name, scope, project_cwd, role, user, reason, dry_run,
  });
  // py extra 契約：{op:"retire", atom, old_path, new_path, index_ok, steps_done:[], steps_failed:[]}
  // 缺欄位以已知值補齊（op/atom 由本側、path 取 r.path）。
  const ex = r.extra || {};
  const oldPath = ex.old_path || r.path || null;
  const newPath = ex.new_path || null;
  const stepsDone = Array.isArray(ex.steps_done) ? ex.steps_done : [];
  const stepsFailed = Array.isArray(ex.steps_failed) ? ex.steps_failed : [];

  if (!r.ok) {
    return sendToolResult(id,
      `atom_retire failed: ${r.error || "(unknown error)"}\n` +
      (stepsDone.length ? `steps done: ${stepsDone.join(", ")}\n` : "") +
      (stepsFailed.length ? `steps failed: ${stepsFailed.join(", ")}\n` : "") +
      receiptLine({ op: "retire", ok: false, atom: atom_name, old_path: oldPath,
                    steps_done: stepsDone, steps_failed: stepsFailed }),
      true);
  }
  if (dry_run) {
    return sendToolResult(id,
      `DRY-RUN (nothing changed): would retire ${atom_name}.md\n` +
      `From: ${oldPath}\n` + (newPath ? `To: ${newPath}\n` : "") +
      `Guards passed: [固] / core-protected / referenced-by.`);
  }

  triggerVectorReindex();
  // catalog 同步：global/local → memory/MEMORY.md；專案層 → 該專案 MEMORY.md marker 區塊。
  // 專案 memory 根優先取 py 回的 base_dir/index_root，否則依 project_cwd 組。
  if (scope === "global" || scope === "local") {
    syncMemoryIndex();
  } else {
    const memRoot = ex.base_dir || ex.index_root ||
      path.join(project_cwd || process.cwd(), ".claude", "memory");
    if (fs.existsSync(memRoot)) syncMemoryIndex(memRoot);
  }

  return sendToolResult(id,
    `Retired atom: ${atom_name}.md (scope=${scope})\n` +
    `From: ${oldPath}\n` +
    (newPath ? `To: ${newPath}${t("mcp.atom_tools.retire_restorable")}\n` : "") +
    `Reason: ${reason}\n` +
    (stepsDone.length ? `Steps: ${stepsDone.join(", ")}\n` : "") +
    receiptLine({ op: "retire", ok: true, atom: atom_name, path: oldPath,
                  old_path: oldPath, new_path: newPath, index_ok: ex.index_ok !== false })
  );
}

// ─── Memory Search Handler ─────────────────────────────────────────────────

/** 唯讀查詢：檢索全在 py lib/memory_search（atom_io_cli action=search）；js 只組 payload、排版。
 *  warnings 併入回覆文字；不寫 state、不附 receipt。 */
async function toolMemorySearch(id, args) {
  const { query, cwd, top_k, format } = args;
  if (!String(query || "").trim()) {
    return sendToolResult(id, "memory_search: query is required", true);
  }
  const r = await spawnAtomCli("search", {
    query, cwd: cwd || process.cwd(), top_k: top_k || 8,
  });
  if (!r.ok) {
    return sendToolResult(id, `memory_search failed: ${r.error || "(unknown error)"}`, true);
  }
  const res = r.extra || {};
  if (format === "json") {
    return sendToolResult(id, JSON.stringify(res, null, 2));
  }
  const results = res.results || [];
  const lines = [`[memory_search] mode=${res.mode} hits=${results.length}`];
  for (const w of res.warnings || []) lines.push(`⚠ ${w}`);
  lines.push("name | scope | source | score | excerpt");
  for (const x of results) {
    lines.push(`${x.name} | ${x.scope} | ${x.source} | ${Number(x.score).toFixed(4)} | ${x.excerpt}`);
    lines.push(`    ${x.path}`);
  }
  return sendToolResult(id, lines.join("\n"));
}

// ─── Atom Source Handler ───────────────────────────────────────────────────

/** 唯讀：查一張 atom 的來源（Source 指標＋Quote 原句＋transcript 前後文）。定位與 transcript
 *  回讀全在 py `atom_io_cli` action=source；js 只組 payload、排版。
 *  py extra 契約：{atom, path, source, quote, state: "live"|"quote_only"|"unrecoverable",
 *  context: [{role, ts, text}], warnings: []}。不寫 state、無 receipt。 */
async function toolAtomSource(id, args) {
  const { atom, cwd, format } = args;
  if (!String(atom || "").trim()) {
    return sendToolResult(id, "atom_source: atom is required (atom name or absolute path)", true);
  }
  const r = await spawnAtomCli("source", { atom, cwd: cwd || process.cwd() });
  if (!r.ok) {
    return sendToolResult(id, `atom_source failed: ${r.error || "(unknown error)"}`, true);
  }
  const res = r.extra || {};
  if (format === "json") {
    return sendToolResult(id, JSON.stringify(res, null, 2));
  }
  const lines = [`${res.atom || atom} — ${res.state || "?"}`];
  for (const w of res.warnings || []) lines.push(`⚠ ${w}`);
  lines.push(`Source: ${res.source || "(none)"}`);
  lines.push(`Quote: ${res.quote || "(none)"}`);
  // 狀態原因由 py 的 warnings 帶（B 級「已逾保留期」／非標準 Source／無 Source），不在此硬寫
  for (const c of res.context || []) {
    const text = String(c.text || "").replace(/\s*\n\s*/g, " ");
    lines.push(`[${c.role || "?"} ${c.ts || "?"}] ${[...text].slice(0, 300).join("")}`);
  }
  return sendToolResult(id, lines.join("\n"));
}

function extractKnowledgeLines(content) {
  // 從 atom 檔抓「## 知識」到下個 `## ` 或 EOF 之間，保留以 `- ` 開頭的行（去掉 `- ` 前綴）
  const m = content.match(/^##\s*知識\s*$([\s\S]*?)(?=^##\s|\Z)/m);
  if (!m) return [];
  return m[1]
    .split("\n")
    .map(l => l.trim())
    .filter(l => l.startsWith("- "))
    .map(l => l.slice(2).trim())
    .filter(Boolean);
}

module.exports = { toolAtomWrite, toolAtomPromote, toolAtomFeedback, toolAtomEditMeta, toolAtomMove, toolAtomRetire, toolMemorySearch, toolAtomSource };
