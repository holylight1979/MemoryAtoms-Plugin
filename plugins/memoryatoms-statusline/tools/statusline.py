#!/usr/bin/env python3
"""statusline.py — Claude Code statusLine 渲染器（Guardian 常駐可觀測層）。

settings.json `statusLine` 指到本檔：stdin 吃 CC 的 status JSON（session_id /
model / context_window / prompt_cache…），stdout 回一行 ANSI 上色狀態列。
prompt_cache（CC ≥2.1.251）只取 hit_ratio＋warm 顯示 `cache91%`，首次回應前缺欄不顯示。chat 內純資訊性注入
（UPS [Guardian] Reminder）由此取代——零 token 常駐可見。

資料源（全部本地檔讀取、無 subprocess、pure stdlib）：
  - workflow/state-<session_id>.json → 改檔數 / 讀檔數 / 知識佇列
    （accessed_files 由 Stop 端從 transcript 尾段回收，更新頻率 = 每 turn 一次）
  - workflow/vector_ready.flag      → vector 服務健康（SessionStart 健檢寫入）；旗標不在時再問
    lib/server_proxy 本機向量開不開（vector_search.client_vector）：關著、這場問得到記憶伺服器 → vec→srv
  - workflow/aec-report/<sid>-t*.json（最大 turn）→ 本輪 AEC severity

Fail-open 必告知：state 缺失/壞檔 → 顯示 `WG:?`（不裝沒事）；stdin 壞 → 印最小
降級行。本檔永遠印出一行，絕不拋例外（statusLine 靜默失敗 = 可觀測層自身失明）。
"""
from __future__ import annotations

import os
import json
import re
import sys
from pathlib import Path

CODE_DIR = Path(os.environ.get("WG_CORE_ROOT") or Path(__file__).resolve().parents[3])   # 程式碼根（extensions/statusline/tools/ 往上）
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))
from lib.project_root import claude_data_dir  # noqa: E402
from lib.i18n import t  # noqa: E402
CLAUDE_DIR = claude_data_dir()   # 使用者資料根（WG_CLAUDE_DIR 或 ~/.claude），和 hooks 同一支算法
WORKFLOW_DIR = CLAUDE_DIR / "workflow"

# ANSI（Windows Terminal / VSCode 終端皆支援）
RESET = "\x1b[0m"
DIM = "\x1b[2m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
RED = "\x1b[31;1m"
CYAN = "\x1b[36m"

_SEV_STYLE = {"routine": DIM + GREEN, "notable": YELLOW, "real-evasion": RED}


def _ctx_segment(data: dict) -> str:
    cw = data.get("context_window") or {}
    pct = cw.get("used_percentage")
    if pct is None:
        return ""
    color = GREEN if pct < 60 else (YELLOW if pct < 85 else RED)
    return f"{color}ctx{pct:.0f}%{RESET}"


def _cache_segment(data: dict) -> str:
    """`prompt_cache`（CC ≥2.1.251；主對話首次 API 回應前沒有這欄）→ `cache91%`：
    hit_ratio 百分比，warm 綠、冷（TTL 已過）dim。缺欄或 hit_ratio 不是數字 → 空字串不顯示。"""
    pc = data.get("prompt_cache") or {}
    ratio = pc.get("hit_ratio")
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        return ""
    color = GREEN if pc.get("warm") else DIM
    return f"{color}cache{ratio * 100:.0f}%{RESET}"


def _vector_segment(cwd: str | None) -> str:
    """vec✓＝本機向量服務就緒（vector_ready.flag）；旗標不在、本機向量關著、這場問得到記憶伺服器 → vec→srv
    （語意搜尋走伺服器，不是壞了）；其餘 vec✗。"""
    if (WORKFLOW_DIR / "vector_ready.flag").exists():
        return f"{GREEN}vec✓{RESET}"
    if _vector_via_server(cwd):
        return f"{GREEN}vec→srv{RESET}"
    return f"{RED}vec✗{RESET}"


def _vector_via_server(cwd: str | None) -> bool:
    """本機向量關著（lib/server_proxy.ServerProxy.local_vector_on，hooks 同一個判法）而且這場有伺服器可問
    （vector_blind_reason 回空：不是沒設伺服器、不是排除／私人工作區、伺服器也沒說沒收這個專案）。判不出回 False（照舊紅 vec✗）。"""
    try:
        if not _server_configured():
            return False   # 沒設伺服器：不載 lib/server_proxy
        from lib.edition import layered_config
        from lib.server_proxy import ServerProxy
        proxy = ServerProxy.from_config(CLAUDE_DIR, cwd=cwd)
        vector_config = layered_config(WORKFLOW_DIR / "config.json").get("vector_search") or {}
        return not proxy.local_vector_on(vector_config) and proxy.vector_blind_reason() == ""
    except Exception:  # noqa: BLE001  狀態列不能炸：判不出就當沒走伺服器，紅 vec✗ 照樣看得到
        return False


def _server_configured() -> bool:
    """資料根設了記憶伺服器（lib/server_config.server_configured：只讀設定檔，跟 lib/server_proxy.read_server_config 同一支）。
    沒設＝ServerProxy 必是 LocalServer，不必載 lib/server_proxy（每次刷新都是新行程，載它要多花幾十毫秒）。"""
    from lib.server_config import server_configured
    return server_configured(CLAUDE_DIR)


def _guardian_segments(session_id: str, cwd: str | None = None) -> list[str]:
    """讀 Guardian state / vector flag / AEC report → 各段字串。壞檔即 WG:?。cwd＝這場的工作目錄（判 vec→srv 用）。"""
    segs: list[str] = []
    state_path = WORKFLOW_DIR / f"state-{session_id}.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        mod = len(state.get("modified_files") or [])
        acc = len(state.get("accessed_files") or [])
        kq = len(state.get("knowledge_queue") or [])
        mod_color = YELLOW if mod else DIM
        segs.append(f"{mod_color}{t('ext.statusline.modified', count=mod)}{RESET} {DIM}{t('ext.statusline.read', count=acc)}{RESET}")
        if kq:
            segs.append(f"{YELLOW}{t('ext.statusline.queue', count=kq)}{RESET}")
    except (OSError, ValueError):
        segs.append(f"{RED}WG:?{RESET}")  # state 不可讀 → 降級可見，不裝沒事

    segs.append(_vector_segment(cwd))

    sev = _latest_aec_severity(session_id)
    if sev:
        segs.append(f"{_SEV_STYLE.get(sev, YELLOW)}AEC:{sev}{RESET}")
    return segs


def _latest_aec_severity(session_id: str) -> str | None:
    """本 session 最大 turn 的 aec-report severity；無報告（尚未收尾）→ None。"""
    d = WORKFLOW_DIR / "aec-report"
    best_turn, best_path = -1, None
    try:
        for p in d.glob(f"{session_id}-t*.json"):
            m = re.search(r"-t(\d+)\.json$", p.name)
            if m and int(m.group(1)) > best_turn:
                best_turn, best_path = int(m.group(1)), p
        if best_path is None:
            return None
        return json.loads(best_path.read_text(encoding="utf-8")).get("severity")
    except (OSError, ValueError):
        return None


def main() -> None:
    # Claude Code 餵 UTF-8 JSON、狀態列含中文與「·」：主控台預設 cp950 時兩端都要先換成 UTF-8，否則整行變成 except 的紅字
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    try:
        data = json.load(sys.stdin)
    except ValueError:
        print(f"{DIM}statusline: no input{RESET}")
        return
    parts: list[str] = []
    model = (data.get("model") or {}).get("display_name")
    if model:
        parts.append(f"{CYAN}{model}{RESET}")
    for seg in (_ctx_segment(data), _cache_segment(data)):
        if seg:
            parts.append(seg)
    cwd = data.get("cwd") or (data.get("workspace") or {}).get("current_dir") or None
    parts.extend(_guardian_segments(data.get("session_id") or "", cwd))
    print(f" {DIM}·{RESET} ".join(parts))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # 最外層兜底：任何未預期錯誤仍印一行（不失明）
        print(f"{RED}statusline err: {type(e).__name__}{RESET}")
