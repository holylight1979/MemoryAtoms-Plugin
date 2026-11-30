"""
searcher.py — 語意搜尋引擎

使用 LanceDB 進行向量搜尋。
ranked_search() 以 intent-aware 多因子排序。
V4: user/roles 參數 → 組 layer SQL clause 過濾可見性（SPEC §8.1）。
vector_pairs() 用表裡已存的向量兩兩比對（不算查詢向量、不打 Ollama），給衝突偵測找候選對。
"""

import json
import re
from datetime import date
from typing import Any, Dict, List, Optional

import indexer
from indexer import NoEmbedderError, OllamaEmbedder, create_embedder, search_vectors

QUERY_EMBED_TIMEOUT_S = 3.0   # 同 config.py DEFAULTS["query_embed_timeout_s"]；呼叫端給的 config 沒這個鍵時用


def _embed_query(embedder: Any, query: str, config: Dict[str, Any]) -> List[float]:
    """搜尋這一句的查詢向量。走 Ollama 的用短逾時（query_embed_timeout_s，預設 3.0 秒，比 hook 等的 3.5 秒短）：
    後端掛住而不是拒連時，失敗在這次查詢內就記進熔斷，下一句不再白等。
    算不出來丟 NoEmbedderError：服務回 503，hook 照沒就緒退 BM25 並記一次 fallback（不再回空結果裝成「查過、沒命中」）。"""
    if isinstance(embedder, OllamaEmbedder):
        vecs = embedder.embed([query], timeout=float(config.get("query_embed_timeout_s", QUERY_EMBED_TIMEOUT_S)))
    else:
        vecs = embedder.embed([query])
    if not vecs or not vecs[0]:
        raise NoEmbedderError("query embedding failed (backend timed out or unavailable)")
    return vecs


# ─── V4 Layer Filter ─────────────────────────────────────────────────────────

_SANE_ID = re.compile(r"^[\w\-]+$")


def _build_v4_layer_clause(
    user: Optional[str],
    roles: Optional[List[str]],
) -> Optional[str]:
    """V4: 依 user + roles 組 LanceDB WHERE clause（SPEC §8.1）。

    回傳：
      - None：user/roles 皆空 → 不過濾（保留給管理職 / indexer 等全量場景）
      - SQL 字串：限定 global + shared:* + role:*:{r}... + personal:*:{user}

    安全：user/roles 只允許 [\\w-]+，不合就丟（防 SQL 注入）。
    """
    user_clean = user if user and _SANE_ID.match(user) else None
    role_clean: List[str] = []
    if roles:
        for r in roles:
            r = (r or "").strip()
            if r and _SANE_ID.match(r):
                role_clean.append(r)

    if not user_clean and not role_clean:
        return None

    clauses = ["layer = 'global'", "layer LIKE 'shared:%'"]
    for r in role_clean:
        clauses.append(f"layer LIKE 'role:%:{r}'")
    if user_clean:
        clauses.append(f"layer LIKE 'personal:%:{user_clean}'")
    return "(" + " OR ".join(clauses) + ")"


_SANE_LAYER = re.compile(r"^[\w\-:]+$")


def _build_layers_clause(layers: Optional[List[str]]) -> Optional[str]:
    """把明確的 layer 標籤清單組成 `layer IN (...)`。

    給呼叫端「只看這幾層」用（例：write-gate 去重只比 global + 當前專案自己的層）。
    標籤只允許 [\\w\\-:]（layer 標籤形如 shared:c--proj / personal:c--proj:user），
    不合的丟掉；全丟光回 None（= 不過濾，呼叫端自行決定是否接受）。
    """
    if not layers:
        return None
    clean = [l.strip() for l in layers if l and _SANE_LAYER.match(l.strip())]
    if not clean:
        return None
    quoted = ", ".join(f"'{l}'" for l in dict.fromkeys(clean))
    return f"layer IN ({quoted})"


# ─── Ranking Constants ───────────────────────────────────────────────────────

CONFIDENCE_SCORE_MAP = {"[固]": 1.0, "[觀]": 0.7, "[臨]": 0.4}

# (atom_category, intent) → boost multiplier (0.5-1.5)
INTENT_WEIGHT = {
    ("pitfall", "debug"): 1.5, ("pitfall", "build"): 1.0,
    ("pitfall", "design"): 0.8, ("pitfall", "recall"): 1.0,
    ("decision", "debug"): 0.8, ("decision", "build"): 1.0,
    ("decision", "design"): 1.3, ("decision", "recall"): 1.5,
    ("procedural", "debug"): 0.8, ("procedural", "build"): 1.5,
    ("procedural", "design"): 0.8, ("procedural", "recall"): 0.8,
    ("architecture", "debug"): 0.7, ("architecture", "build"): 1.0,
    ("architecture", "design"): 1.5, ("architecture", "recall"): 1.0,
    ("preference", "debug"): 0.5, ("preference", "build"): 0.8,
    ("preference", "design"): 1.0, ("preference", "recall"): 1.0,
}

# atom_type-level intent bonus (additive)
TYPE_INTENT_BONUS = {
    ("procedural", "build"): 0.05, ("procedural", "recall"): 0.03,
}


def _classify_atom_category(hit: Dict[str, Any]) -> str:
    """Classify atom into a category for intent boosting (rule-based)."""
    tags = hit.get("tags", "").lower()
    atom_type = hit.get("atom_type", "")
    name = hit.get("atom_name", "").lower()

    if any(k in tags for k in ("pitfall", "陷阱", "坑")):
        return "pitfall"
    if any(k in tags for k in ("architecture", "架構")):
        return "architecture"
    if atom_type == "procedural" or any(k in tags for k in ("操作", "recipe", "procedural")):
        return "procedural"
    if any(k in tags for k in ("decision", "決策")) or "decision" in name:
        return "decision"
    if any(k in tags for k in ("preference", "偏好")) or "preference" in name:
        return "preference"
    return "general"


def _compute_final_score(hit: Dict[str, Any], intent: str) -> Dict[str, Any]:
    """Compute weighted final score. Returns breakdown dict."""
    semantic = hit.get("score", 0.0)

    # Recency
    last_used = hit.get("last_used", "")
    if last_used:
        try:
            days = (date.today() - date.fromisoformat(last_used)).days
            recency = max(0.0, 1.0 - days / 90)
        except ValueError:
            recency = 0.5
    else:
        recency = 0.5

    # Intent boost
    cat = _classify_atom_category(hit)
    intent_boost = INTENT_WEIGHT.get((cat, intent), 1.0)

    # Type-level bonus
    atom_type = hit.get("atom_type", "semantic")
    type_bonus = TYPE_INTENT_BONUS.get((atom_type, intent), 0.0)

    # Confidence
    conf = CONFIDENCE_SCORE_MAP.get(hit.get("confidence", ""), 0.5)

    # Confirmations
    confirms = hit.get("confirmations", 0)
    if isinstance(confirms, str):
        try:
            confirms = int(confirms)
        except ValueError:
            confirms = 0
    confirm_score = min(0.2, confirms * 0.05)

    final = (0.45 * semantic
             + 0.15 * recency
             + 0.20 * intent_boost
             + 0.10 * conf
             + 0.10 * (confirm_score + type_bonus))

    return {
        "final_score": round(final, 4),
        "semantic": round(semantic, 4),
        "recency": round(recency, 4),
        "intent_boost": round(intent_boost, 2),
        "type_bonus": round(type_bonus, 4),
        "confidence_score": round(conf, 2),
        "confirm_score": round(confirm_score, 4),
        "category": cat,
        "atom_type": atom_type,
    }


def search(
    query: str,
    config: Dict[str, Any],
    top_k: int = 5,
    min_score: float = 0.65,
    layer_filter: Optional[str] = None,
    include_distant: bool = False,
    embedder=None,
    user: Optional[str] = None,
    roles: Optional[List[str]] = None,
    layers: Optional[List[str]] = None,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Semantic search across indexed atoms.

    strict：True 時向量庫查詢出錯往上丟（POST /search 用，讓記憶伺服器回 vector_error）；預設吞掉回空。

    Returns list of results sorted by score (descending):
    [{"atom_name", "title", "section", "text", "score", "confidence", "file_path", "layer", "line_number"}, ...]

    V4: 若傳 user/roles → 組 role-filter clause 過濾可見性。
    layers：明確的 layer 標籤清單，只搜這幾層（優先於 user/roles 與 layer_filter）。
    """
    if not query.strip():
        return []

    if embedder is None:
        embedder = create_embedder(config)

    # Embed query
    query_vec = _embed_query(embedder, query, config)

    # 明確 layers 清單 > V4 role-based clause > layer_filter
    layer_clause = _build_layers_clause(layers) or _build_v4_layer_clause(user, roles)

    # Search LanceDB
    # LanceDB cosine metric: _distance = 1 - cosine_similarity
    raw_results = search_vectors(
        query_vec[0],
        top_k=top_k * 3,  # Fetch more for dedup
        layer_filter=layer_filter,
        layer_clause=layer_clause,
        raise_errors=strict,
    )

    if not raw_results:
        return []

    # Process and dedup by atom
    hits: List[Dict[str, Any]] = []
    seen_atoms: Dict[str, float] = {}

    for row in raw_results:
        distance = row.get("_distance", 1.0)
        score = 1.0 - distance  # cosine similarity

        if score < min_score:
            continue

        atom_key = f"{row.get('layer', '')}:{row.get('atom_name', '')}"

        # Post-filter for "project" layer
        if layer_filter == "project" and not row.get("layer", "").startswith("project:"):
            continue

        # Dedup: keep highest scoring chunk per atom
        if atom_key in seen_atoms:
            if score <= seen_atoms[atom_key]:
                continue
        seen_atoms[atom_key] = score
        hits = [h for h in hits if f"{h['layer']}:{h['atom_name']}" != atom_key]

        hits.append({
            "atom_name": row.get("atom_name", ""),
            "title": row.get("title", ""),
            "section": row.get("section", ""),
            "text": row.get("text", ""),
            "score": round(score, 4),
            "confidence": row.get("confidence", ""),
            "file_path": row.get("file_path", ""),
            "layer": row.get("layer", ""),
            "line_number": int(row.get("line_number", 0)),
        })

    hits.sort(key=lambda x: x["score"], reverse=True)
    return hits[:top_k]


def ranked_search(
    query: str,
    config: Dict[str, Any],
    intent: str = "general",
    top_k: int = 5,
    min_score: float = 0.50,
    layer_filter: Optional[str] = None,
    embedder=None,
    user: Optional[str] = None,
    roles: Optional[List[str]] = None,
    layers: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Intent-aware ranked search.

    Uses multi-factor scoring: 0.45*Semantic + 0.15*Recency + 0.20*IntentBoost
    + 0.10*Confidence + 0.10*Confirmation.

    V4: 若傳 user/roles → 組 role-filter clause 過濾可見性（SPEC §8.1）。
    """
    if not query.strip():
        return []

    if embedder is None:
        embedder = create_embedder(config)

    query_vec = _embed_query(embedder, query, config)

    # 明確 layers 白名單（呼叫端可見性）> V4 role clause
    layer_clause = _build_layers_clause(layers) or _build_v4_layer_clause(user, roles)

    raw_results = search_vectors(
        query_vec[0],
        top_k=top_k * 4,  # Fetch extra for dedup + re-ranking
        layer_filter=layer_filter,
        layer_clause=layer_clause,
    )
    if not raw_results:
        return []

    # Dedup by atom (keep best semantic chunk per atom)
    hits: List[Dict[str, Any]] = []
    seen_atoms: Dict[str, float] = {}

    for row in raw_results:
        distance = row.get("_distance", 1.0)
        score = 1.0 - distance

        if score < min_score:
            continue

        atom_key = f"{row.get('layer', '')}:{row.get('atom_name', '')}"

        if layer_filter == "project" and not row.get("layer", "").startswith("project:"):
            continue

        if atom_key in seen_atoms:
            if score <= seen_atoms[atom_key]:
                continue
        seen_atoms[atom_key] = score
        hits = [h for h in hits if f"{h['layer']}:{h['atom_name']}" != atom_key]

        hits.append({
            "atom_name": row.get("atom_name", ""),
            "title": row.get("title", ""),
            "section": row.get("section", ""),
            "text": row.get("text", ""),
            "score": round(score, 4),
            "confidence": row.get("confidence", ""),
            "file_path": row.get("file_path", ""),
            "layer": row.get("layer", ""),
            "line_number": int(row.get("line_number", 0)),
            "last_used": row.get("last_used", ""),
            "confirmations": row.get("confirmations", 0),
            "atom_type": row.get("atom_type", "semantic"),
            "tags": row.get("tags", ""),
        })

    # Apply multi-factor ranking
    for hit in hits:
        breakdown = _compute_final_score(hit, intent)
        hit["final_score"] = breakdown["final_score"]
        hit["score_breakdown"] = breakdown

    hits.sort(key=lambda x: x["final_score"], reverse=True)
    return hits[:top_k]


def ranked_search_sections(
    query: str,
    config: Dict[str, Any],
    intent: str = "general",
    top_k: int = 5,
    max_sections: int = 3,
    min_score: float = 0.50,
    layer_filter: Optional[str] = None,
    embedder=None,
    user: Optional[str] = None,
    roles: Optional[List[str]] = None,
    layers: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Intent-aware ranked search preserving section-level detail.

    Same scoring as ranked_search(), but dedup groups by atom and keeps
    top-N chunks per atom instead of collapsing to 1.

    Returns: [{atom_name, file_path, final_score, layer,
               sections: [{section, text, score, line_number}]}]

    V4: 若傳 user/roles → 組 role-filter clause 過濾可見性（SPEC §8.1）。
    """
    if not query.strip():
        return []

    if embedder is None:
        embedder = create_embedder(config)

    query_vec = _embed_query(embedder, query, config)

    layer_clause = _build_layers_clause(layers) or _build_v4_layer_clause(user, roles)

    raw_results = search_vectors(
        query_vec[0],
        top_k=top_k * 4,
        layer_filter=layer_filter,
        layer_clause=layer_clause,
    )
    if not raw_results:
        return []

    # Group chunks by atom, compute per-chunk score
    from collections import defaultdict
    atom_chunks: Dict[str, Dict[str, Any]] = {}   # atom_key → atom meta
    chunk_map: Dict[str, List[Dict]] = defaultdict(list)  # atom_key → chunks

    for row in raw_results:
        distance = row.get("_distance", 1.0)
        score = 1.0 - distance
        if score < min_score:
            continue

        atom_key = f"{row.get('layer', '')}:{row.get('atom_name', '')}"

        if layer_filter == "project" and not row.get("layer", "").startswith("project:"):
            continue

        if atom_key not in atom_chunks:
            atom_chunks[atom_key] = {
                "atom_name": row.get("atom_name", ""),
                "file_path": row.get("file_path", ""),
                "layer": row.get("layer", ""),
                "score": score,
                "last_used": row.get("last_used", ""),
                "confirmations": row.get("confirmations", 0),
                "atom_type": row.get("atom_type", "semantic"),
                "tags": row.get("tags", ""),
                "confidence": row.get("confidence", ""),
            }
        else:
            # Track best semantic score for the atom (used in final_score)
            if score > atom_chunks[atom_key]["score"]:
                atom_chunks[atom_key]["score"] = score

        chunk_map[atom_key].append({
            "section": row.get("section", ""),
            "text": row.get("text", ""),
            "score": round(score, 4),
            "line_number": int(row.get("line_number", 0)),
        })

    # Sort chunks per atom by score desc, keep top max_sections
    results: List[Dict[str, Any]] = []
    for atom_key, meta in atom_chunks.items():
        chunks = sorted(chunk_map[atom_key], key=lambda c: c["score"], reverse=True)
        chunks = chunks[:max_sections]

        # Compute final_score using best chunk score
        breakdown = _compute_final_score(meta, intent)
        results.append({
            "atom_name": meta["atom_name"],
            "file_path": meta["file_path"],
            "layer": meta["layer"],
            "final_score": breakdown["final_score"],
            "score_breakdown": breakdown,
            "sections": chunks,
        })

    results.sort(key=lambda x: x["final_score"], reverse=True)
    return results[:top_k]


def search_raw(
    query: str,
    config: Dict[str, Any],
    top_k: int = 10,
    min_score: float = 0.5,
    embedder=None,
) -> List[Dict[str, Any]]:
    """Raw search without atom-level dedup. Used by reranker."""
    if not query.strip():
        return []

    if embedder is None:
        embedder = create_embedder(config)

    query_vec = _embed_query(embedder, query, config)

    raw_results = search_vectors(query_vec[0], top_k=top_k)

    hits = []
    for row in raw_results:
        distance = row.get("_distance", 1.0)
        score = 1.0 - distance
        if score < min_score:
            continue
        hits.append({
            "atom_name": row.get("atom_name", ""),
            "title": row.get("title", ""),
            "section": row.get("section", ""),
            "text": row.get("text", ""),
            "score": round(score, 4),
            "confidence": row.get("confidence", ""),
            "file_path": row.get("file_path", ""),
            "layer": row.get("layer", ""),
            "line_number": int(row.get("line_number", 0)),
        })

    return hits


# ─── 已存向量兩兩比對 ─────────────────────────────────────────────────────────

PAIR_SIDE_FIELDS = ("atom_name", "layer", "text", "confidence")
PAIRS_BLOCK_ROWS = 1024   # 一次拿多少列跟全表算相似度（區塊列數 × 列數 的 float32 矩陣）；改這個數字矩陣乘法的捨入跟著變，分數末位會動
PAIRS_SELECT_ROWS = 128   # 區塊裡每次挑幾列的「最像的 k 列」：每列只看自己那一列，切多細結果都一樣，只是工作區小


def _pair_side(row: Dict[str, Any]) -> Dict[str, Any]:
    return {f: row.get(f, "") for f in PAIR_SIDE_FIELDS}


def _side_key(side: Dict[str, Any]) -> tuple:
    return (side["layer"], side["atom_name"], side["text"])


def pairs_from_vectors(rows: List[Dict[str, Any]], vectors: Any, top_k: int = 2,
                       min_score: float = 0.75, max_score: float = 0.95) -> List[Dict[str, Any]]:
    """rows[i] 的向量是 vectors[i]（numpy 二維陣列）。每一列在「別張卡」（atom_name 或 layer 不同）的列裡取餘弦相似度最高的
    top_k 列，再只留分數在 [min_score, max_score] 的；同一張卡的列不佔名額。a／b 依 (layer, atom_name, text) 排序、同一對只留一筆。
    回 [{a, b, score}]，依分數高到低（同分依 a、b 排）。"""
    import numpy as np

    if len(rows) < 2 or top_k <= 0:
        return []
    mat = np.array(vectors, dtype=np.float32)            # 自己的一份：下一步就地正規化，不動呼叫端的陣列
    _normalize_rows(mat)
    return _pairs_from_unit_vectors(rows, mat, top_k, min_score, max_score)


def _normalize_rows(mat: Any) -> None:
    """就地把每列除以自己的長度（零向量照舊：相似度全 0，不會進區間）。"""
    import numpy as np

    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    np.divide(mat, np.where(norms == 0, 1.0, norms), out=mat)


def _pairs_from_unit_vectors(rows: List[Dict[str, Any]], mat: Any, top_k: int,
                             min_score: float, max_score: float) -> List[Dict[str, Any]]:
    """pairs_from_vectors 的本體：mat 已逐列正規化（float32 二維陣列）。"""
    import numpy as np

    n = len(rows)
    card_of: Dict[tuple, int] = {}
    card_ids = np.array([card_of.setdefault((r.get("layer", ""), r.get("atom_name", "")), len(card_of)) for r in rows])
    k = min(top_k, n - 1)
    sides = [_pair_side(r) for r in rows]
    best: Dict[tuple, Dict[str, Any]] = {}
    for start in range(0, n, PAIRS_BLOCK_ROWS):
        stop = min(start + PAIRS_BLOCK_ROWS, n)
        sims = mat[start:stop] @ mat.T                    # (區塊列數, n)
        sims[card_ids[start:stop, None] == card_ids[None, :]] = -np.inf   # 同一張卡（含自己）不算
        for sub in range(start, stop, PAIRS_SELECT_ROWS):
            part = sims[sub - start:sub - start + PAIRS_SELECT_ROWS]
            top = np.argpartition(-part, k - 1, axis=1)[:, :k]
            local_rows = np.repeat(np.arange(len(part)), k)   # 攤平成一列一個 (小段內列, 最像的那列)
            cols = top.ravel()
            scores = part[local_rows, cols].astype(np.float64)   # 跟門檻用雙精度比（同舊寫法 float(...)）
            in_window = (scores >= min_score) & (scores <= max_score)
            _keep_best(best, sub, sides, local_rows[in_window], cols[in_window], scores[in_window])
        del sims
    return sorted(best.values(), key=lambda p: (-p["score"], _side_key(p["a"]), _side_key(p["b"])))


def _keep_best(best: Dict[tuple, Dict[str, Any]], first_row: int, sides: List[Dict[str, Any]],
               local_rows: Any, cols: Any, scores: Any) -> None:
    """把一小段的候選對併進 best：a／b 照 _side_key 排，同一對留分數高的。"""
    for local, j, score in zip(local_rows, cols, scores):
        a, b = sorted((sides[first_row + int(local)], sides[int(j)]), key=_side_key)
        key = (_side_key(a), _side_key(b))
        if key not in best or float(score) > best[key]["score"]:
            best[key] = {"a": a, "b": b, "score": round(float(score), 4)}


def vector_pairs(top_k: int = 2, min_score: float = 0.75, max_score: float = 0.95) -> Dict[str, Any]:
    """讀整張向量表（每列＝索引時的一個條目：卡裡一個頂層條列連同縮排子列，演化日誌以外的段落都有），
    用已存的向量兩兩比對。回 {pairs, rows, elapsed_ms}。表打不開照丟例外（服務回 500，呼叫端不能當成沒有候選對）。"""
    import time as _time
    import numpy as np

    t0 = _time.time()
    table = indexer._get_db().open_table(indexer.TABLE_NAME)
    count = table.count_rows()
    # 整表向量只留一份：一批一批讀進預先開好的 float32 矩陣（之後就地正規化），不同時握著 arrow 整表與它的副本
    reader = table.search().select(list(PAIR_SIDE_FIELDS) + ["vector"]).limit(max(1, count)).to_batches()
    rows: List[Dict[str, Any]] = []
    mat = None
    for batch in reader:
        block = batch.column("vector").flatten().to_numpy(zero_copy_only=False).reshape(batch.num_rows, -1)
        if mat is None:
            mat = np.empty((count, block.shape[1]), dtype=np.float32)
        mat[len(rows):len(rows) + batch.num_rows] = block
        rows.extend(batch.select(list(PAIR_SIDE_FIELDS)).to_pylist())
    n = len(rows)
    mat = mat[:n] if mat is not None else None
    if n < 2 or top_k <= 0:
        pairs: List[Dict[str, Any]] = []
    else:
        _normalize_rows(mat)
        pairs = _pairs_from_unit_vectors(rows, mat, top_k, min_score, max_score)
    del mat
    return {"pairs": pairs, "rows": n, "elapsed_ms": int((_time.time() - t0) * 1000)}


if __name__ == "__main__":
    import sys
    from config import load_config

    import argparse
    _ap = argparse.ArgumentParser(description="Run one query against the vector index and print the top 5 hits as JSON.")
    _ap.add_argument("query", nargs="*", help="query text (default: a built-in sample query)")
    _a = _ap.parse_args()
    query_text = " ".join(_a.query) if _a.query else "測試搜尋"
    cfg = load_config()
    results = search(query_text, cfg, top_k=5, min_score=0.5)
    print(json.dumps(results, indent=2, ensure_ascii=False))
