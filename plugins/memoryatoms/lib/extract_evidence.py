"""extract_evidence.py — 萃取策略的「證據」：本場碰過哪些檔，命中策略的 planned／confirmed 樣式就是那個階段的證據。

做什麼：主要來源是本場 transcript 裡 AI 的 tool_use：Read／Edit／Write／MultiEdit／NotebookEdit 取 input.file_path；
Bash／PowerShell 的指令交 hooks 既有的讀檔解析（wg_overview._read_paths，不看 OverviewHub 開關）與寫檔目標解析
（wg_core.write_paths_from_tool，判不出的 UNKNOWN 不算）；Glob／Grep 的 path 不算。輔助來源是讀檔帳
（state["overview_hub"] 各分區的 part_files_read，只有開 OverviewHub 才記）。兩路合併、轉成相對專案根的正斜線路徑、去重。
不看檔案 mtime：svn update／git pull 會把整批檔刷成剛改過，誤判成 confirmed 會落 shared，寧可漏判。
讀取或解析失敗：回空（或 (None, None)），stderr 一行。

誰叫它：使用者端 hooks/user-extract-worker.py（本機萃取）、hooks/handlers/session_end.py（伺服器 full 模式收尾附證據）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from . import i18n
    from .extract_policy import evidence_stage
    from .transcript import parse_records
except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
    import i18n
    from extract_policy import evidence_stage
    from transcript import parse_records

FILE_TOOLS = ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit")   # 取 input.file_path
SHELL_TOOLS = ("Bash", "PowerShell")                                   # 指令交 hooks 既有的讀檔／寫檔解析
_HOOKS_DIR = Path(__file__).resolve().parents[1] / "hooks"


def _shell_parsers():
    """hooks 的兩支解析（讀檔、寫檔目標各只有一份在 hooks）；用到才載，要先把 hooks 放進 sys.path。"""
    if str(_HOOKS_DIR) not in sys.path:
        sys.path.insert(0, str(_HOOKS_DIR))
    from wg_core import write_paths_from_tool
    from wg_overview import _read_paths
    return _read_paths, write_paths_from_tool


def _tool_use_blocks(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """一筆 transcript 紀錄是 assistant 時，回它 content 裡的 tool_use 區塊（依序）；其餘回 []。"""
    msg = rec.get("message") if rec.get("type") == "assistant" else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def _tool_use_paths(block: Dict[str, Any], cwd: str) -> List[str]:
    """一個 tool_use 碰到的檔（絕對或相對 cwd）；Glob／Grep 與其他工具回 []。"""
    name, inp = block.get("name"), block.get("input")
    if not isinstance(inp, dict):
        return []
    if name in FILE_TOOLS:
        fp = inp.get("file_path") or inp.get("notebook_path") or ""
        return [fp] if isinstance(fp, str) and fp else []
    if name not in SHELL_TOOLS:
        return []
    read_paths, write_paths = _shell_parsers()
    writes = [w for w in write_paths(name, inp, cwd or None) if not w.startswith("UNKNOWN")]
    return read_paths(name, inp, cwd) + writes


def _transcript_paths(transcript_path: Path, project_root: Path) -> List[Tuple[str, str]]:
    """transcript 每個 tool_use 碰到的檔 → [(路徑, 那筆紀錄的 cwd)]；紀錄沒帶 cwd 就用專案根。"""
    out: List[Tuple[str, str]] = []
    for rec in parse_records(Path(transcript_path).read_text(encoding="utf-8", errors="replace")):
        cwd = str(rec.get("cwd") or project_root)
        for block in _tool_use_blocks(rec):
            out += [(p, cwd) for p in _tool_use_paths(block, cwd)]
    return out


def _rel_to_root(root: Path, path: str, cwd: str) -> Optional[str]:
    """path（相對的照 cwd 補）相對專案根的正斜線路徑；不在專案根底下回 None。"""
    try:
        full = os.path.abspath(os.path.join(cwd, path))
        rel = os.path.relpath(full, str(root)).replace("\\", "/")
    except ValueError:   # 不同磁碟
        return None
    if rel == ".." or rel.startswith("../"):
        return None
    return rel


def touched_rel_paths(transcript_path: Optional[Path], state: Optional[dict], project_root: Path) -> List[str]:
    """本場碰過的檔（transcript 的 tool_use 為主、讀檔帳為輔）→ 相對專案根的正斜線路徑，去重保序。
    transcript 讀不到或解析出錯：那一路當空、stderr 一行；讀檔帳形狀不對就略過。"""
    pairs: List[Tuple[str, str]] = []
    if transcript_path:
        try:
            pairs = _transcript_paths(Path(transcript_path), project_root)
        except Exception as e:  # noqa: BLE001 — 證據收不到＝少這一路，照讀檔帳與 L2 判
            print(i18n.t("hook.user_extract_worker.transcript_evidence_failed", path=transcript_path, error=e),
                  file=sys.stderr)
    hub = state.get("overview_hub") if isinstance(state, dict) else None
    for rec in (hub.values() if isinstance(hub, dict) else ()):
        if isinstance(rec, dict):
            pairs += [(p, str(project_root)) for p in rec.get("part_files_read") or [] if isinstance(p, str)]
    rels = [_rel_to_root(Path(project_root), p, cwd) for p, cwd in pairs]
    return list(dict.fromkeys(r for r in rels if r))


def session_evidence(view, transcript_path: Optional[Path], state: Optional[dict],
                     project_root: Path) -> Tuple[Optional[str], Optional[str]]:
    """本場證據 → (stage, 相對專案根的路徑)；confirmed 優先於 planned，沒命中 (None, None)。出錯 stderr 一行回 (None, None)。"""
    try:
        return evidence_stage(view, touched_rel_paths(transcript_path, state, project_root))
    except Exception as e:  # noqa: BLE001
        print(i18n.t("hook.user_extract_worker.transcript_evidence_failed", path=transcript_path, error=e),
              file=sys.stderr)
        return None, None
