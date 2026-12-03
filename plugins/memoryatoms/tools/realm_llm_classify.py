#!/usr/bin/env python3
"""realm_llm_classify.py — 詞庫 miss 時喚本地 LLM 從閉合清單選核心範疇（lib.atom_locations.classify_category 的 LLM 那一步）。

複用 atom-heal 的 Ollama 樣板（_extract_json + get_client().generate(format="json")）。
**只由程式寫手的分類路徑（classify_category：決策萃取、記憶伺服器候選卡、/refile、conflict-review）呼叫；永不掛 MCP 寫入熱路徑。**

回 status ∈ {hit, unsure, error}（見 llm_classify_category）。本地區（realm=local）已退場：
本模組不再判 core／local，只在核心範疇（或失敗家族主題）閉合清單裡選。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_CODE_ROOT = Path(__file__).resolve().parent.parent   # 程式碼根
for _p in (_CODE_ROOT, _CODE_ROOT / "tools"):  # lib.* + ollama_client 都要可 import
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from lib.atom_locations import is_core_protected_name  # noqa: E402
from lib.i18n import t  # noqa: E402

# 系統通用詞黑名單：回傳的實例詞**絕不收**這些（核心 atom 滿是這些詞，當實例詞沒有辨識力）。
_GENERIC_TERMS = (
    "server.js", "wg_", "hook", "atom_", "記憶系統", "memory", "guardian",
    "sweep", "index", "classify", "realm", "scope", "session", "config",
    "mcp", "trigger", "frontmatter", "atom",
)
_TERM_MIN_LEN = 2
_TERM_MAX = 5


def _extract_json(s: str) -> str:
    """剝 ```json``` 圍欄 + 取首個 {…}（本地 crack 模型常無視 format=json 而加圍欄）。
    對拍 atom-heal.py:_extract_json。"""
    s = (s or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    i, j = s.find("{"), s.rfind("}")
    return s[i:j + 1] if (i != -1 and j > i) else s


def _validate_terms(terms: Any) -> List[str]:
    """剔系統通用詞 / 過短 / 會誤殺 protected 的詞 → 回乾淨實例詞（lowercase，≤5）。"""
    out: List[str] = []
    for t in (terms or []):
        tl = str(t).strip().lower()
        if len(tl) < _TERM_MIN_LEN:
            continue
        if any(g in tl for g in _GENERIC_TERMS):
            continue
        # 不收「自身當 name 即命中核心保護」的詞
        if is_core_protected_name(tl):
            continue
        if tl not in out:
            out.append(tl)
        if len(out) >= _TERM_MAX:
            break
    return out


# ─── 核心層範疇分類（閉合清單）— 程式寫手的 LLM fallback（lib.atom_locations.classify_category 喚）──

def _build_category_prompt(name: str, triggers: List[str], content_excerpt: str,
                           categories: List[str], layer: str) -> str:
    cats_str = "\n".join(f"  - {c}" for c in categories)
    trig = ", ".join(triggers or [])
    excerpt = (content_excerpt or "").strip()[:800]
    what = t("cli.realm_llm_classify.what_failures") if layer == "failures" else t("cli.realm_llm_classify.what_atom")
    return t("cli.realm_llm_classify.category_prompt", what=what, categories=cats_str, name=name,
              triggers=trig, excerpt=excerpt)


def llm_classify_category(name: str, triggers: Optional[List[str]] = None,
                          content_excerpt: str = "", categories: Optional[List[str]] = None,
                          *, layer: str = "core",
                          config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """喚本地 LLM 從閉合清單選範疇。回 {status: hit|unsure|error, category, confidence, terms, reason}。

    status=error＝基礎設施失敗（連不到 backend／空回應）→ caller 拒寫並標 error（可延後重試）；
    unsure＝LLM 跑了但清單外／判不出／低信心 → caller 拒寫；hit＝category 在清單內
    （casefold 比對，回正名）；信心門檻由 caller（classify_category）依 config 裁。
    """
    triggers = list(triggers or [])
    categories = [str(c) for c in (categories or []) if str(c).strip()]
    if not categories:
        return {"status": "error", "category": None, "confidence": 0.0, "terms": [],
                "reason": "empty category list"}
    prompt = _build_category_prompt(name, triggers, content_excerpt, categories, layer)
    try:
        from ollama_client import get_client
        raw = get_client().generate(prompt, timeout=60, format="json")
    except Exception as e:  # 連不到 backend / 模型錯誤 → 基礎設施失敗
        return {"status": "error", "category": None, "confidence": 0.0, "terms": [],
                "reason": t("cli.realm_llm_classify.llm_unavailable", error=str(e)[:120])}
    if not (raw or "").strip():
        return {"status": "error", "category": None, "confidence": 0.0, "terms": [],
                "reason": t("cli.realm_llm_classify.llm_empty")}
    try:
        obj = json.loads(_extract_json(raw))
        if not isinstance(obj, dict):
            raise ValueError("non-object")
    except (ValueError, TypeError) as e:
        return {"status": "unsure", "category": None, "confidence": 0.0, "terms": [],
                "reason": t("cli.realm_llm_classify.json_failed", error=str(e)[:100])}
    try:
        confidence = max(0.0, min(1.0, float(obj.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    terms = _validate_terms(obj.get("terms", []))
    reason = str(obj.get("reason", ""))[:200]
    raw_cat = str(obj.get("category") or "").strip()
    canon = next((c for c in categories if c.casefold() == raw_cat.casefold()), None)
    if canon is None:
        return {"status": "unsure", "category": None, "confidence": confidence, "terms": terms,
                "reason": t("cli.realm_llm_classify.not_in_list", value=repr(raw_cat)) if raw_cat and raw_cat.lower() != "unsure" else (reason or "unsure")}
    return {"status": "hit", "category": canon, "confidence": confidence, "terms": terms,
            "reason": reason}
