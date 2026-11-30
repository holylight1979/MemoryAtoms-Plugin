"""
wg_atoms_selfreport.py — 注入卡的「同一回合尾端自報」：AI 在回覆最後一行寫明這回合用到哪幾張卡。

格式（只在這裡定義）：空文字的 Markdown 連結帶標題，行內連結沒有可見文字，VS Code 擴充、Claude 桌面 App 都不顯示；前面要空一行，
否則會被併進上一段。卡用編號寫：注入區塊裡 [Atom:卡名] 標頭依出現順序編 1..N（turn_injected 也排成這個順序）。
    [](# "atoms: used: 1, 3; unused: 2")
    [](# "atoms: used: none")                 （一張都沒用到）
相容期仍認的舊寫法（舊回覆、舊機器）：連結參照定義 [atoms]: # (used: 1, 3; unused: 2)——實測在 VS Code 擴充與桌面 App 會原樣顯示，
指令不再教它；編號處寫卡名原字、或 HTML 註解 <!-- atoms used: 卡名; unused: 卡名 -->（VS Code 會把 HTML 註解當字露出）。
多種並存時以最後一個為準。
卡名不含括號、逗號、分號，可直接切。

誰叫它：
- 注入端 handlers/user_prompt_submit.py：order_by_appearance() 把 turn_injected 排成出現順序；這回合有送出卡、
  且 usefulness.self_report 開著 → 把 instruction() 接在注入區塊最後。
- 結算端 handlers/stop_usefulness.py：parse() 讀最後一則回覆；有自報就當「用了沒」的第一手證據，沒有才退回字詞重疊的猜法。
"""

import re
from typing import Any, Dict, Iterable, List, Optional

import i18n  # lib/（wg_core 已放進 sys.path）

# 一行自報：used 段必有；unused 段可省（沒寫到的卡一律算沒用到）
_NOTE_RE = re.compile(
    r"(?:^[ \t]*\[\][ \t]*\([ \t]*#[ \t]+\"[ \t]*atoms[ \t]*:[ \t]*used[ \t]*:(?P<used_t>[^;\"\n]*)(?:;[ \t]*unused[ \t]*:(?P<unused_t>[^\"\n]*))?\"[ \t]*\)"
    r"|^[ \t]*\[atoms\]:[ \t]*#[ \t]*\([ \t]*used[ \t]*:(?P<used>[^;)\n]*)(?:;[ \t]*unused[ \t]*:(?P<unused>[^)\n]*))?\)"
    r"|<!--\s*atoms\s+used\s*:(?P<used_old>[^;>]*?)(?:;\s*unused\s*:(?P<unused_old>[^>]*?))?\s*-->)",
    re.IGNORECASE | re.MULTILINE,
)
_NAME_SPLIT_RE = re.compile(r"\s*[,，、]\s*")
_NONE_WORDS = {"", "none", "無", "-"}
_ATOM_HEAD_RE = re.compile(r"^\[Atom:(\S+)\]")   # 與 handlers/ups_inject 認卡標頭的寫法相同


def enabled(config: Optional[Dict[str, Any]]) -> bool:
    """開關：usefulness.self_report（讀不到鍵＝關，同出廠值）；整個效用結算關掉時也不要求自報。"""
    uconf = (config or {}).get("usefulness", {}) or {}
    return bool(uconf.get("enabled", True)) and bool(uconf.get("self_report", False))


def instruction() -> str:
    """給注入區塊尾端的那句指令（不重列卡名：AI 用卡在上方出現的序號回報）。"""
    return i18n.t("hook.wg_atoms_selfreport.instruction")


def order_by_appearance(entries: List[Dict[str, Any]], lines: List[str]) -> List[Dict[str, Any]]:
    """把 turn_injected 排成卡標頭在最終注入區塊裡出現的順序（編號 1..N 就是這個順序）；標頭找不到的排最後。"""
    seen: Dict[str, int] = {}
    for entry in lines:
        m = _ATOM_HEAD_RE.match(entry or "")
        if m and m.group(1) not in seen:
            seen[m.group(1)] = len(seen)
    return sorted(entries, key=lambda e: seen.get(e.get("name", ""), len(seen)))


def _split(segment: Optional[str]) -> List[str]:
    if segment is None:
        return []
    raw = [n.strip().strip("`[]").removeprefix("Atom:").strip() for n in _NAME_SPLIT_RE.split(segment.strip())]
    return [n for n in raw if n.lower() not in _NONE_WORDS]


def _resolve(token: str, cards: List[str]) -> Optional[str]:
    """一個回報項目 → 卡名：1..N 的編號對回 cards 的順序；卡名原字照收；都對不上回 None。"""
    if token.isdigit():
        i = int(token)
        return cards[i - 1] if 1 <= i <= len(cards) else None
    return token if token in cards else None


def parse(text: str, card_names: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """從回覆文字抓最後一個自報（空文字連結新格式、連結參照定義舊格式、HTML 註解都認）。

    card_names：這回合 turn_injected 的卡名、依出現順序（編號對回它）。
    回 {"found": bool, "used": [卡名...], "unused": [卡名...], "unknown": [原字...]}：
    found＝有一行合格的自報；對不上的編號或名字不進 used／unused，改放 unknown（只供記錄）。
    """
    notes = list(_NOTE_RE.finditer(text or ""))
    if not notes:
        return {"found": False, "used": [], "unused": [], "unknown": []}
    last = notes[-1]
    g = last.groupdict()
    if g["used_t"] is not None:
        used_seg, unused_seg = g["used_t"], g["unused_t"]
    elif g["used"] is not None:
        used_seg, unused_seg = g["used"], g["unused"]
    else:
        used_seg, unused_seg = g["used_old"], g["unused_old"]
    used_raw = _split(used_seg)
    unused_raw = _split(unused_seg)
    if card_names is None:
        return {"found": True, "used": used_raw, "unused": unused_raw, "unknown": []}
    cards = list(card_names)
    result: Dict[str, Any] = {"found": True, "used": [], "unused": [], "unknown": []}
    for key, tokens in (("used", used_raw), ("unused", unused_raw)):
        for tok in tokens:
            name = _resolve(tok, cards)
            if name is None:
                result["unknown"].append(tok)
            elif name not in result[key]:
                result[key].append(name)
    return result
