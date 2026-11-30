#!/usr/bin/env python3
"""memory-effect-report.py — 記憶注入效果報表（唯讀，零模型判斷）。

彙總四資料源，回答「注入的記憶到底有沒有用」：
  1. <atom>.access.json — 曝光（read_hits/timestamps）+ 效用 α/β（Wilson 下界）
  2. Logs/rescue-log.jsonl — 工具呼叫命中注入 token 的直接使用證據
  3. Logs/recall-miss.jsonl — 失念證據（踩坑時庫有可防 atom 但未被注入）
  4. memory/_atom_index.json — atom 清單 + trigger（SoT）

輸出四清單 + 30 天週趨勢：
  A. top 有用（α/β 證據 + rescue 命中）
  B. 高曝光零使用（token 稅，附 trigger 收斂建議）
  C. 零曝光死重候選
  D. 失念（該想起而未想起，附 trigger 補詞建議）
  E. 按來源分組（trigger／vector／bm25／related…各送了幾次全文、幾次一行、helpful 票、有用率）
  F. trigger 從沒命中、卻被其他來源注入 ≥N 次的卡（卡名｜注入次｜主要來源｜helpful）
E/F 只讀 injection-turns.jsonl 每回合的 cards 欄（舊紀錄沒有這欄，樣本自第一筆有 cards 的日期起算）。
接入點：/memory health 與 tools/health-weekly.py 週健檢。
session_numbers(session_id)：一場的注入全文／一行顆數、token 稅卡數、失念卡數，給記憶伺服器 health/report（lib/server_proxy）。

用法：python tools/memory-effect-report.py [--json] [--days 30] [--top 10] [--min-inject 5]
注意：timestamps 上限 50 筆/atom，超高頻 atom 的窗內曝光為下限估計。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent   # 程式碼根（本檔所在的樹）
sys.path.insert(0, str(CODE_DIR / "lib"))
sys.path.insert(0, str(CODE_DIR))
from lib.atom_index_json import load_personal_rows  # noqa: E402
from lib.project_root import claude_data_dir  # noqa: E402
from lib.i18n import t  # noqa: E402
CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法

from lib.atom_access import USEFULNESS_PRIOR, wilson_lower_bound  # noqa: E402

ATOM_INDEX = CLAUDE_DIR / "memory" / "_atom_index.json"
RESCUE_LOG = CLAUDE_DIR / "Logs" / "rescue-log.jsonl"
RECALL_MISS_LOG = CLAUDE_DIR / "Logs" / "recall-miss.jsonl"
INJECTION_TURNS_LOG = CLAUDE_DIR / "Logs" / "injection-turns.jsonl"  # ups_inject 每 turn 一行


def _load_injection_turns(since_ts: float) -> list[dict]:
    """讀 injection-turns.jsonl 窗內記錄（每回合 ok/fallback/skip/cold 顆數）。缺檔/壞行計為零。"""
    if not INJECTION_TURNS_LOG.exists():
        return []
    out: list[dict] = []
    with INJECTION_TURNS_LOG.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                ts = datetime.fromisoformat(rec["at"]).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            if ts >= since_ts:
                rec["_ts"] = ts
                out.append(rec)
    return out

EXPOSURE_TAX_MIN = 10   # 窗內曝光 ≥ 此值且零使用證據 → token 稅
TOP_N_DEFAULT = 10
MIN_INJECT_DEFAULT = 5  # F 段門檻：trigger 零命中、注入 ≥ 此次數才列
FULL_FORM = "ok"        # cards[].form 為 ok = 全文送達；其餘（skip/dropped/tech_line…）算一行


def _card_stats(turn_recs: list[dict], helpful_by_name: dict[str, float],
                min_inject: int) -> dict:
    """E 按來源分組 + F trigger 零命中的高注入卡。資料只取每回合的 cards 欄（舊紀錄沒有，略過）。

    helpful 票沒有記是哪個來源送的，所以來源的 helpful = 經該來源注入過的不同卡的票數加總，
    有用率 = 其中有 helpful 票的卡數 ÷ 經該來源注入過的不同卡數。
    """
    with_cards = [tr for tr in turn_recs if isinstance(tr.get("cards"), list)]
    if not with_cards:
        return {"since": None, "turns": 0, "truncated": 0, "by_source": [], "trigger_zero": []}

    by_source: dict[str, dict] = {}
    per_card: dict[str, dict[str, int]] = {}   # 卡名 → {來源: 次數}
    for tr in with_cards:
        for c in tr["cards"]:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            name, src = str(c["name"]), str(c.get("source") or "?")
            s = by_source.setdefault(src, {"source": src, "full": 0, "line": 0, "_cards": set()})
            s["full" if c.get("form") == FULL_FORM else "line"] += 1
            s["_cards"].add(name)
            counts = per_card.setdefault(name, {})
            counts[src] = counts.get(src, 0) + 1

    src_rows = []
    for s in by_source.values():
        cards = s.pop("_cards")
        voted = [n for n in cards if helpful_by_name.get(n, 0) > 0]
        s["cards"] = len(cards)
        s["helpful"] = round(sum(helpful_by_name.get(n, 0) for n in cards), 2)
        s["useful_rate"] = round(len(voted) / len(cards), 2)
        src_rows.append(s)
    src_rows.sort(key=lambda s: (-(s["full"] + s["line"]), s["source"]))

    trigger_zero = []
    for name, counts in per_card.items():
        total = sum(counts.values())
        if "trigger" in counts or total < min_inject:
            continue
        top_src = max(sorted(counts), key=lambda k: counts[k])   # 同次數取字母序第一個，結果穩定
        trigger_zero.append({"name": name, "injections": total, "main_source": top_src,
                             "helpful": round(helpful_by_name.get(name, 0), 2)})
    trigger_zero.sort(key=lambda r: (-r["injections"], r["name"]))

    first = min(with_cards, key=lambda tr: tr["_ts"])
    return {
        "since": datetime.fromtimestamp(first["_ts"]).strftime("%Y-%m-%d"),
        "turns": len(with_cards),
        "truncated": sum(int(tr.get("cards_truncated") or 0) for tr in with_cards),
        "by_source": src_rows,
        "trigger_zero": trigger_zero,
        "min_inject": min_inject,
    }


def _load_atoms() -> list[dict]:
    try:
        data = json.loads(ATOM_INDEX.read_text(encoding="utf-8"))
        return data.get("atoms", []) + load_personal_rows(ATOM_INDEX.parent)
    except Exception:
        return []


def _load_rescue_hits(since_ts: float) -> dict[str, list[dict]]:
    hits: dict[str, list[dict]] = {}
    if not RESCUE_LOG.exists():
        return hits
    try:
        for line in RESCUE_LOG.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if float(rec.get("ts", 0)) >= since_ts:
                hits.setdefault(str(rec.get("atom", "")), []).append(rec)
    except OSError:
        pass
    return hits


def _load_recall_misses(since_ts: float) -> list[dict]:
    """讀 recall-miss.jsonl 窗內記錄（"at" 為 ISO 字串）。缺檔/壞行計為零。"""
    recs: list[dict] = []
    if not RECALL_MISS_LOG.exists():
        return recs
    try:
        for line in RECALL_MISS_LOG.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                ts = datetime.fromisoformat(str(rec.get("at", ""))).timestamp()
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
            if ts >= since_ts:
                recs.append(rec)
    except OSError:
        pass
    return recs


def _aggregate_recall_misses(recs: list[dict]) -> list[dict]:
    """atom × 次數 × 最近 evidence × 命中 trigger 聯集，依次數降冪。

    次數口徑 = distinct session 數：偵測端每 (session, atom) 一筆，但 resume 後
    多次 SessionEnd 的舊 log 可能同 session 重複落檔——聚合端以 session 去重，
    避免「同 session 記兩輪」呈現成兩次獨立失念。
    """
    agg: dict[str, dict] = {}
    for i, rec in enumerate(recs):
        atom = str(rec.get("atom", ""))
        if not atom:
            continue
        row = agg.setdefault(atom, {
            "atom": atom, "_sessions": set(), "matched_triggers": set(),
            "last_at": "", "last_evidence": "", "last_source": "",
        })
        # 無 session_id 的異常記錄以序號代替，退回逐筆計數
        row["_sessions"].add(str(rec.get("session_id") or f"_rec{i}"))
        row["matched_triggers"].update(rec.get("matched_triggers") or [])
        at = str(rec.get("at", ""))
        if at >= row["last_at"]:  # ISO 字串序 == 時間序
            row["last_at"] = at
            row["last_evidence"] = str(rec.get("evidence", ""))
            row["last_source"] = str(rec.get("source", ""))
    for r in agg.values():
        r["count"] = len(r.pop("_sessions"))
    rows = sorted(agg.values(), key=lambda r: (-r["count"], r["atom"]))
    for r in rows:
        r["matched_triggers"] = sorted(r["matched_triggers"])
    return rows


def exposure_tax(rows: list[dict]) -> list[dict]:
    """B 段 token 稅：窗內曝光 ≥ EXPOSURE_TAX_MIN、α/β 零證據、rescue 零命中，曝光多的在前。"""
    return sorted(
        (r for r in rows
         if r["exposures_window"] >= EXPOSURE_TAX_MIN
         and r["evidence_n"] == 0 and r["rescue_hits"] == 0),
        key=lambda r: r["exposures_window"], reverse=True,
    )


def inject_counts(turn_recs: list[dict]) -> tuple[int, int]:
    """(全文顆數, 一行顆數)：全文＝ok；一行＝fallback＋skip（週趨勢的熱 atom 全文率分母扣掉全文那部分）。"""
    full = sum(int(t.get("ok", 0)) for t in turn_recs)
    oneline = sum(int(t.get("fallback", 0)) + int(t.get("skip", 0)) for t in turn_recs)
    return full, oneline


def session_numbers(session_id: str, days: int = 30) -> dict:
    """一場 session 的效果數字（記憶伺服器 health/report 用，lib/server_proxy.health_numbers 呼叫）：
    inject_full／inject_oneline＝這場每回合注入的全文／一行顆數加總（inject_counts）；
    token_tax_cards＝這場注入過、且在窗內 token 稅清單（exposure_tax）上的卡數；
    recall_misses＝這場的失念卡數（_aggregate_recall_misses 的列數）。"""
    since = time.time() - days * 86400
    turns = [tr for tr in _load_injection_turns(since) if tr.get("session_id") == session_id]
    full, oneline = inject_counts(turns)
    injected = {str(c.get("name")) for tr in turns for c in (tr.get("cards") or []) if isinstance(c, dict)}
    tax_names = {r["name"] for r in collect(days)["exposure_tax"]} if injected else set()
    misses = _aggregate_recall_misses([r for r in _load_recall_misses(since) if r.get("session_id") == session_id])
    return {"inject_full": full, "inject_oneline": oneline,
            "token_tax_cards": len(injected & tax_names), "recall_misses": len(misses)}


def collect(days: int = 30, top_n: int = TOP_N_DEFAULT,
            min_inject: int = MIN_INJECT_DEFAULT) -> dict:
    now = time.time()
    since = now - days * 86400
    rescue = _load_rescue_hits(since)
    rows: list[dict] = []
    for entry in _load_atoms():
        name = entry.get("name", "")
        rel = entry.get("path", "")
        md = CLAUDE_DIR / rel if rel else None
        acc: dict = {}
        if md is not None:
            sidecar = md.with_suffix(".access.json")
            try:
                acc = json.loads(sidecar.read_text(encoding="utf-8"))
            except Exception:
                acc = {}
        stamps = [t for t in (acc.get("timestamps") or []) if t >= since]
        alpha = float(acc.get("useful_hits") or USEFULNESS_PRIOR)
        beta = float(acc.get("used_fail") or USEFULNESS_PRIOR)
        succ = max(0.0, alpha - USEFULNESS_PRIOR)
        fail = max(0.0, beta - USEFULNESS_PRIOR)
        n = succ + fail
        rows.append({
            "name": name,
            "triggers": entry.get("triggers", []),
            "read_hits_total": int(acc.get("read_hits") or 0),
            "exposures_window": len(stamps),
            "stamps": stamps,
            "alpha": round(alpha, 3),
            "beta": round(beta, 3),
            "evidence_n": round(n, 2),
            "wilson_lb": round(wilson_lower_bound(succ, n), 3) if n > 0 else 0.0,
            "rescue_hits": len(rescue.get(name, [])),
            "last_used": acc.get("last_used"),
        })

    # A. top 有用：有效用證據或 rescue 命中者，依 (wilson_lb, rescue_hits) 排序
    useful = sorted(
        (r for r in rows if r["evidence_n"] > 0 or r["rescue_hits"] > 0),
        key=lambda r: (r["wilson_lb"], r["rescue_hits"], r["exposures_window"]),
        reverse=True,
    )[:top_n]

    # B. 高曝光零使用（token 稅）：窗內曝光高、α/β 零證據、rescue 零命中
    tax = exposure_tax(rows)

    # C. 零曝光死重候選：窗內完全未注入
    dead = sorted(
        (r for r in rows if r["exposures_window"] == 0),
        key=lambda r: (r["last_used"] or ""),
    )

    # 30 天週趨勢：曝光 / rescue 命中（各 bucket 為 7 天，最舊在前）
    n_buckets = max(1, (days + 6) // 7)
    trend = []
    all_rescue_ts = [float(rec["ts"]) for hits in rescue.values() for rec in hits]
    turn_recs = _load_injection_turns(since)
    for b in range(n_buckets):
        lo = since + b * 7 * 86400
        hi = min(lo + 7 * 86400, now + 1)
        wk = [t for t in turn_recs if lo <= t["_ts"] < hi]
        n_turns = len(wk)
        full, oneline = inject_counts(wk)
        hot = full + oneline
        redundant = sum(int(t.get("redundant", 0)) for t in wk)  # 同題去冗降節錄顆數（不計入全文率分母）
        trend.append({
            "week_of": datetime.fromtimestamp(lo).strftime("%m-%d"),
            "exposures": sum(1 for r in rows for t in r["stamps"] if lo <= t < hi),
            "rescue_hits": sum(1 for t in all_rescue_ts if lo <= t < hi),
            # 每回合平均全文注入顆數 / 熱 atom 全文率（ok ÷ (ok+fallback+skip)）；無紀錄 → None
            "turns": n_turns,
            "full_per_turn": round(full / n_turns, 2) if n_turns else None,
            "full_rate": round(full / hot, 2) if hot else None,
            "redundant": redundant,
        })

    # D. 失念：踩坑時庫有可防 atom（trigger 命中失敗證據 ≥2 詞）但未被注入
    recall_miss = _aggregate_recall_misses(_load_recall_misses(since))

    # E/F：helpful 票 = α 扣掉 prior（和 A 段同一個數）
    helpful_by_name = {r["name"]: max(0.0, r["alpha"] - USEFULNESS_PRIOR) for r in rows}
    card_stats = _card_stats(turn_recs, helpful_by_name, min_inject)

    for r in rows:
        r.pop("stamps", None)
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "window_days": days,
        "atom_count": len(rows),
        "top_useful": useful,
        "exposure_tax": tax,
        "dead_candidates": dead,
        "recall_miss": recall_miss,
        "trend_weekly": trend,
        "by_source": card_stats["by_source"],
        "trigger_zero": card_stats["trigger_zero"],
        "cards_meta": {k: card_stats[k] for k in ("since", "turns", "truncated")} | {"min_inject": min_inject},
        "caveat": t("cli.memory_effect_report.caveat"),
    }


def render_md(result: dict) -> str:
    L = [t("cli.memory_effect_report.title", days=result['window_days'], atoms=result['atom_count'], at=result['generated_at']), ""]

    L.append(t("cli.memory_effect_report.a_title"))
    if result["top_useful"]:
        L.append(t("cli.memory_effect_report.a_head"))
        L.append("|------|-----------|-------|-----|-----------|---------|")
        for r in result["top_useful"]:
            L.append(f"| {r['name']} | {r['wilson_lb']} | {r['evidence_n']} "
                     f"| {r['alpha']}/{r['beta']} | {r['rescue_hits']} "
                     f"| {r['exposures_window']} |")
    else:
        L.append(t("cli.memory_effect_report.a_none"))

    L.append("")
    L.append(t("cli.memory_effect_report.b_title", min=EXPOSURE_TAX_MIN))
    if result["exposure_tax"]:
        for r in result["exposure_tax"]:
            trig = ", ".join(r["triggers"][:6])
            L.append(t("cli.memory_effect_report.b_row", name=r['name'], exposures=r['exposures_window'], trig=trig))
    else:
        L.append(t("cli.memory_effect_report.none"))

    L.append("")
    L.append(t("cli.memory_effect_report.c_title"))
    if result["dead_candidates"]:
        for r in result["dead_candidates"]:
            L.append(t("cli.memory_effect_report.c_row", name=r['name'], last_used=r['last_used'] or t("cli.memory_effect_report.never"), total=r['read_hits_total']))
    else:
        L.append(t("cli.memory_effect_report.none"))

    L.append("")
    L.append(t("cli.memory_effect_report.d_title"))
    if result.get("recall_miss"):
        L.append(t("cli.memory_effect_report.d_head"))
        L.append("|------|------|-------------|--------------|")
        for r in result["recall_miss"]:
            trig = ", ".join(r["matched_triggers"][:5])
            ev = r["last_evidence"][:60].replace("|", "\\|").replace("\n", " ")
            L.append(f"| {r['atom']} | {r['count']} | {trig} | {ev} |")
        L.append("")
        L.append(t("cli.memory_effect_report.d_hint"))
    else:
        L.append(t("cli.memory_effect_report.none"))

    meta = result.get("cards_meta") or {}
    L.append("")
    L.append(t("cli.memory_effect_report.e_title"))
    if not meta.get("since"):
        L.append(t("cli.memory_effect_report.no_cards"))
    else:
        L.append(t("cli.memory_effect_report.since_turns", since=meta['since'], turns=meta['turns']))
        L.append(t("cli.memory_effect_report.e_head"))
        L.append("|------|------|------|-------|---------|-------|")
        for s in result["by_source"]:
            L.append(f"| {s['source']} | {s['full']} | {s['line']} | {s['cards']} "
                     f"| {s['helpful']:g} | {int(round(s['useful_rate'] * 100))}% |")
        L.append("")
        L.append(t("cli.memory_effect_report.e_note"))
        if meta.get("truncated"):
            L.append(t("cli.memory_effect_report.e_truncated", count=meta['truncated']))

    L.append("")
    L.append(t("cli.memory_effect_report.f_title", min=meta.get('min_inject', MIN_INJECT_DEFAULT)))
    if not meta.get("since"):
        L.append(t("cli.memory_effect_report.no_cards"))
    elif result["trigger_zero"]:
        L.append(t("cli.memory_effect_report.since", since=meta['since']))
        L.append(t("cli.memory_effect_report.f_head"))
        L.append("|------|-------|---------|---------|")
        for r in result["trigger_zero"]:
            L.append(f"| {r['name']} | {r['injections']} | {r['main_source']} | {r['helpful']:g} |")
    else:
        L.append(t("cli.memory_effect_report.f_none", since=meta['since']))

    L.append("")
    L.append(t("cli.memory_effect_report.trend_title"))
    L.append(t("cli.memory_effect_report.trend_head"))
    L.append("|------|------|------------|-----------|----------|--------------|---------|")
    for wk in result["trend_weekly"]:
        fpt = "—" if wk.get("full_per_turn") is None else f"{wk['full_per_turn']:.2f}"
        fr = "—" if wk.get("full_rate") is None else f"{int(round(wk['full_rate'] * 100))}%"
        L.append(f"| {wk['week_of']} | {wk['exposures']} | {wk['rescue_hits']} | {wk.get('turns', 0)} | {fpt} | {fr} | {wk.get('redundant', 0)} |")
    L.append("")
    L.append(t("cli.memory_effect_report.trend_note"))
    L.append("")
    L.append(f"> {result['caveat']}")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description=t("cli.memory_effect_report.desc"))
    ap.add_argument("--json", action="store_true", help=t("cli.memory_effect_report.arg_json"))
    ap.add_argument("--days", type=int, default=30, help=t("cli.memory_effect_report.arg_days"))
    ap.add_argument("--top", type=int, default=TOP_N_DEFAULT, help=t("cli.memory_effect_report.arg_top"))
    ap.add_argument("--min-inject", type=int, default=MIN_INJECT_DEFAULT,
                    help=t("cli.memory_effect_report.arg_min_inject"))
    args = ap.parse_args()
    result = collect(days=args.days, top_n=args.top, min_inject=args.min_inject)
    # 兩種輸出都含中文；Windows 主控台/排程器 stdout 預設 cp950，不重設會 UnicodeEncodeError
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(render_md(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
