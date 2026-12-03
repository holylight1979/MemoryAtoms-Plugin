"""
wg_atoms_realm.py — 記憶卡的雜項讀端小工具：載入 tools/ 單檔工具、讀卡摘要、判「未確認的自動萃取碎片」。

誰叫它：hooks/wg_atoms_iterate（晉升掃描擋未確認碎片）、hooks/wg_atoms 的 re-export。
本地區（realm=local）已退場：SessionEnd 自動歸本地的搬移掃描與記憶伺服器的搬移預覽（plan_realm_moves）已拆掉，
任何路徑都不再把卡搬進 memory/_local/。
"""

from typing import Any, Dict
from wg_core import CLAUDE_DIR, CODE_DIR, _atom_debug_error


def _load_tool_module(filename: str, mod_name: str):
    """以 spec_from_file_location 載 tools/ 下單檔模組（self-sufficient sys.path）。失敗→None。"""
    try:
        import importlib.util
        p = CODE_DIR / "tools" / filename
        spec = importlib.util.spec_from_file_location(mod_name, p)
        if spec is None or spec.loader is None:
            return None
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception as e:
        _atom_debug_error(f"realm:load_{mod_name}", e)
        return None


def _read_atom_excerpt(rel_path: str, limit: int = 800) -> str:
    """讀 atom 內文摘要供 LLM 判定（utf-8-sig 容 BOM）。失敗→''。"""
    try:
        return (CLAUDE_DIR / rel_path).read_text(encoding="utf-8-sig")[:limit]
    except OSError:
        return ""


def _is_unconfirmed_autocapture(entry: Dict[str, Any]) -> bool:
    """index entry 是否為『未確認的 auto-capture 萃取碎片』（索引版判法；全文版是 _autocapture_unconfirmed_from_text，規則同源）。

    auto-captured 碎片本是未經人確認的 [臨] 萃取，不該被當成穩定的卡自動處理（自動晉升、自動搬移都一樣），
    待人工確認 / 晉升（[臨]→[觀]）後才正常處理。

    判定（index-only 優先，零 file I/O）：triggers 含 'auto-capture'（extract-worker 預設標籤，
    涵蓋現存全部污染）。次判（frontmatter，非熱路徑）：Author==auto-captured 且 Confidence==[臨]
    ——catch『domain_tags 已填、trigger 非預設』但仍未確認的碎片；晉升後 Confidence 變 → 不再 defer。
    """
    for t in (entry.get("triggers") or []):
        if "auto-capture" in str(t).lower():
            return True
    author = conf = ""
    for line in _read_atom_excerpt(entry.get("path") or "", limit=400).splitlines():
        s = line.strip()
        if s.startswith("- Author:"):
            author = s.split(":", 1)[1].strip().lower()
        elif s.startswith("- Confidence:"):
            conf = s.split(":", 1)[1].strip()
        if author and conf:
            break
    return author == "auto-captured" and conf == "[臨]"


def _autocapture_unconfirmed_from_text(text: str) -> bool:
    """body 全文判『未確認 auto-capture 碎片』（晉升掃描面用，零額外 file I/O）。

    規則與 _is_unconfirmed_autocapture **同一條**，只是輸入適配器不同（index entry vs 已載入
    body 全文）：① `- Trigger:` 行含 'auto-capture'（index triggers 即由此行建，已實證 byte-mirror
    → 等價）；② Author==auto-captured 且 Confidence==[臨]。兩者皆 catch 未經人確認的 [臨] 萃取碎片。
    改動判定規則時兩函式須同步（adapter 並存、規則單源）。
    """
    trig = author = conf = ""
    for line in text.splitlines():
        s = line.strip()
        if not trig and s.startswith("- Trigger:"):
            trig = s.split(":", 1)[1].lower()
        elif not author and s.startswith("- Author:"):
            author = s.split(":", 1)[1].strip().lower()
        elif not conf and s.startswith("- Confidence:"):
            conf = s.split(":", 1)[1].strip()
        if trig and author and conf:
            break
    if "auto-capture" in trig:
        return True
    return author == "auto-captured" and conf == "[臨]"
