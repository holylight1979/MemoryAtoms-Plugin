"""extract_staging.py — 萃取策略「發想」階段的落點：不寫卡，追加一行到本人暫存主題檔。

做什麼：<記憶目錄>/personal/<本人>/<staging_dir>/<主題>.md；檔不存在就建，第一行 `# <主題>`；
每條追加 `- <決策> <!-- src: <來源> -->`，同一句已在檔裡就不重寫。整檔經 lib/atom_io.write_raw 寫回（走稽核帳與允許清單）。
_staging 任意深度不進索引（tools/sync-atom-index.py 的 EXCLUDED_DIR_PARTS）。
list_topics 列本人既有的主題檔名（新→舊），給 L2 提示詞讓模型沿用同名主題，同一串發想不因措辭不同開新檔。
模型沿用同名不穩，所以寫入前再做一次確定性歸併（match_topic）：主題名跟既有主題近似就寫進那個檔，否則新開。

誰叫它：使用者端 hooks/user-extract-worker.py（本機萃取）、lib/server_proxy._apply_job_candidate_staging（伺服器回的 candidate_staging 工作）。
"""
from __future__ import annotations

from difflib import SequenceMatcher
from pathlib import Path
from typing import List, Optional

try:
    from .atom_io import write_raw
    from .extract_policy import staging_file, topic_slug
    from .memory_layout import assert_memory_path_allowed
except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
    from atom_io import write_raw
    from extract_policy import staging_file, topic_slug
    from memory_layout import assert_memory_path_allowed

SOURCE = "hook:user-extract"
OP = "staging_append"
TOPICS_LIMIT = 20   # 餵進 L2 提示詞、寫入前歸併比對的既有主題最多幾個（新→舊）
MATCH_RATIO = 0.6         # 兩個主題名的相似度（difflib.SequenceMatcher.ratio）到這裡算同一串
MATCH_SUBSTRING_MIN = 4   # 或短的那個是長的那個的子字串、且至少這麼多字


def list_topics(memory_dir: Path, user: str, staging_dir: str, limit: int = TOPICS_LIMIT) -> List[str]:
    """本人暫存主題檔名（去 .md），依修改時間新→舊取前 limit 個；資料夾不存在回 []。"""
    folder = staging_file(Path(memory_dir), user, staging_dir, "_").parent
    if not folder.is_dir():
        return []
    files = sorted(folder.glob("*.md"), key=lambda f: f.stat().st_mtime, reverse=True)
    return [f.stem for f in files[:limit]]


def match_topic(slug: str, existing: List[str]) -> Optional[str]:
    """slug 跟既有主題名近似（相似度 ≥ MATCH_RATIO，或一方是另一方的子字串且短的 ≥ MATCH_SUBSTRING_MIN 字）就回最像的那個名字；
    都不像回 None。同名直接回它。"""
    best, best_ratio = None, 0.0
    for name in existing:
        if name == slug:
            return name
        short, long = sorted((slug, name), key=len)
        ratio = SequenceMatcher(None, slug, name).ratio()
        similar = ratio >= MATCH_RATIO or (len(short) >= MATCH_SUBSTRING_MIN and short in long)
        if similar and (best is None or ratio > best_ratio):
            best, best_ratio = name, ratio
    return best


def append_staging_line(memory_dir: Path, user: str, staging_dir: str, topic: str, statement: str, src: str,
                        fallback_slug: str) -> Path:
    """追加一條到暫存主題檔，回實際寫入的檔案路徑（同一句已在檔裡＝不重寫，照樣回路徑）。
    主題名跟既有主題近似（match_topic）就寫進那個既有檔（標題行不動、只追加一行），否則新開。
    topic 空：檔名與標題都用 fallback_slug。寫不進去（允許清單拒絕、讀寫失敗、內容被擋）丟 OSError，訊息帶路徑與原因。"""
    topic = (topic or "").strip()
    slug = topic_slug(topic, fallback=fallback_slug)
    slug = match_topic(slug, list_topics(memory_dir, user, staging_dir)) or slug
    path = staging_file(Path(memory_dir), user, staging_dir, slug)
    if not assert_memory_path_allowed(path):   # stderr 已印一行
        raise PermissionError(f"memory path not allowed: {path}")
    try:
        old = path.read_text(encoding="utf-8") if path.exists() else f"# {topic or fallback_slug}\n"
    except UnicodeDecodeError as e:   # 讀檔的 OSError 照原樣往上丟
        raise OSError(f"{path}: {e!r}") from e
    if f"- {statement} <!-- src:" in old:
        return path
    if not old.endswith("\n"):
        old += "\n"
    try:
        res = write_raw(path, f"{old}- {statement} <!-- src: {src} -->\n", source=SOURCE, op=OP)
    except Exception as e:  # noqa: BLE001 — 衝突標記等落檔例外統一成 OSError
        raise OSError(f"{path}: {e!r}") from e
    if not res.ok:
        raise OSError(f"{path}: {res.error}")
    return path
