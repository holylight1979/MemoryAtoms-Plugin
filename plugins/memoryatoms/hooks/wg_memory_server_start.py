"""wg_memory_server_start.py — 開場讀記憶伺服器回信快取：給這台的紅字、伺服器太久沒回應的警告，交給 AI。

做什麼（只讀 RemoteServer 的本機快取 <資料根>/workflow/memory-server/，零網路）：
  - red_lines：digest.json 的 reds 每條一行 `[Guardian:MemoryServer] <level>: <text>`（level＝system／env／promote）。
    給不給這一場看在這裡判（存 digest 時只篩了人與機器）：system 級只在工作目錄在資料根（~/.claude）的 session 印，
    env／promote 級任何 session 都印。每條各自去重：鍵＝server_proxy.red_shown_key（紅字 id（沒有就用文字 hash）, level），
    印過記進 reds-shown.json，之後每批回信再送同一條也不重印；被專案 session 略過的 system 級不算看過，之後的 ~/.claude
    session 照印（下一批回信來了也不會蓋掉：存回信時把還沒印過的併進新的 digest）。
    伺服器不再送的那條（最新 digest 裡沒有）鍵就剪掉：紅字解決後同一條再出現，會再印一次。
  - alive_lines：alive.json 的 received_at 距今超過 24 小時 → 一行「伺服器 N 小時沒回應，事件留在佇列」；
    從沒回應過（沒有 alive.json）而佇列最舊一筆已超過 24 小時 → 一行「伺服器從沒回應過」。
  - survey_lines：管理者發的問卷（pending-survey.json，job/survey 套用時寫）每筆一行 `[Guardian:Survey]`：請 AI 在回應使用者
    第一句時一起用 AskUserQuestion 問（不擋那句要做的事、本場只問這一次），選項是伺服器給的加一個「這場先不答」；
    render_lines 非空就先列「原樣印出這幾行」的說明再一行一行附原文（測介面看不看得到）；選了答案就跑
    問卷回答腳本 server_proxy.SURVEY_CLI 回報、選「這場先不答」什麼都不做（下一場再問）。沒答就每場再問，過期的開場清掉。
    回答腳本隨伺服器端附上；這棵程式樹沒有它就整段不出（問了也回報不了）。
    只在新開場注入（handlers/session_start 的 ask_surveys：compact／resume 不插問）；被排除的專案那場不問（回答送不出去）。
  - remote_proxy：這個行程的 ServerProxy 是 RemoteServer 才回它；沒設伺服器（LocalServer）回 None，呼叫端整段不做、不碰任何檔。
誰叫它：handlers/session_start.py 的 _memory_server_lines。
怎麼驗：WG_CLAUDE_DIR=<空目錄> python -X utf8 -m pytest hooks/verify/verify_memory_server_start.py -q
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

import i18n   # lib/：給人看的字走語言表
# lib 套件（程式碼根由 wg_core 放進 sys.path）：同一行程只載一份 lib.server_proxy，hooks 其他處也是這個名字
from lib import server_proxy as sp   # 客端跟記憶伺服器講話的唯一介面
from lib.server_proxy import RemoteServer, get_proxy
from lib.server_proxy import _read_json, _warn, _write_json as _write_json_atomic   # 同一份快取檔的讀寫與 stderr 字樣
from lib.server_proxy import _posix, _rel_under   # 判「這場在不在資料根」同 RemoteServer 身分判 scope global 的比法
from lib.server_proxy import REDS_SHOWN_NAME, red_shown_key   # 「印過了」的檔與鍵：存回信時併紅字也比這一份

ALIVE_STALE_HOURS = 24          # 超過這麼久沒收到回信就提醒（SessionEnd 每場送一次批，一天沒回就是送不上去）
SHOWN_NAME = REDS_SHOWN_NAME    # 已印過的紅字 {"keys": [[紅字 id 或文字 hash, level], ...]}（只留最新一份 digest 還在送的）
ROOT_ONLY_LEVELS = ("system",)  # 只給工作目錄在資料根的 session 看（修得了系統的那種 session）
QUEUE_NAME = "queue.jsonl"      # 同 RemoteServer.queue_path
RED_TEXT_MAX = 300              # 一條紅字最多印幾個字（伺服器那頭的字串，開場不讓一條吃掉版面）


def remote_proxy(cwd: Optional[str] = None) -> Optional[RemoteServer]:
    """這個行程的 ServerProxy 是 RemoteServer 才回；LocalServer 回 None（沒設伺服器＝跟今天沒兩樣）。"""
    proxy = get_proxy(cwd)
    return proxy if isinstance(proxy, RemoteServer) else None


def opening_lines(proxy: RemoteServer, now: Optional[datetime] = None) -> List[str]:
    """開場要多出的行：紅字（同一份 digest 只印一次）＋伺服器太久沒回應。"""
    now = now or datetime.now(timezone.utc)
    return [*red_lines(proxy), *alive_lines(proxy, now)]


def red_lines(proxy: RemoteServer) -> List[str]:
    digest = _read_json(proxy.digest_path)
    if not isinstance(digest, dict):
        return []
    in_root = _in_data_root(proxy)
    all_reds = [r for r in digest.get("reds") or [] if isinstance(r, dict) and r.get("text")]
    reds = [r for r in all_reds if in_root or r.get("level") not in ROOT_ONLY_LEVELS]
    shown_path = proxy.dir / SHOWN_NAME
    shown = _read_json(shown_path)
    old_keys = shown.get("keys") if isinstance(shown, dict) and isinstance(shown.get("keys"), list) else []
    seen = {tuple(k) for k in old_keys if isinstance(k, list)}
    still_sent = {red_shown_key(r) for r in all_reds}
    kept = [list(k) for k in seen if k in still_sent]      # 伺服器不再送的剪掉：同一條之後再來就再印
    lines, new_keys = [], []
    for red in reds:
        key = red_shown_key(red)
        if key in seen:
            continue
        lines.append(i18n.t("hook.memory_server_start.red", level=red.get("level") or "?",
                            text=" ".join(str(red["text"]).split())[:RED_TEXT_MAX]))
        new_keys.append(list(key))
    if new_keys or len(kept) != len(seen):
        _write_json(shown_path, {"keys": kept + new_keys})
    return lines


def survey_lines(proxy: RemoteServer) -> List[str]:
    """還沒答的問卷，每筆一行指示＋（有的話）render_lines 原文一行一行。回答腳本（server_proxy.SURVEY_CLI）不在這棵程式樹
    → 不出（回報不了）。survey_id 不合 server_proxy.survey_id_ok（會拼進要 AI 跑的指令）→ 那筆不出、stderr 一行。"""
    if not sp.SURVEY_CLI.is_file():
        return []
    from wg_platform import paste_command   # lib/：給 AI 跑的指令（直譯器與腳本都是絕對路徑）
    cmd = paste_command(sp.SURVEY_CLI)
    later = i18n.t("hook.memory_server_start.survey_later")
    lines: List[str] = []
    for survey in proxy.pending_surveys():
        if not sp.survey_id_ok(survey.get("survey_id")):
            _warn(f"survey job {survey.get('job_id')} not asked: survey_id is not {sp.SURVEY_ID_RE.pattern}")
            continue
        options = "／".join([*(str(o) for o in survey.get("options") or []), later])
        render = [str(r) for r in survey.get("render_lines") or []]
        lines.append(i18n.t("hook.memory_server_start.survey_ask", question=survey.get("question") or "?", options=options,
                            later=later, cmd=cmd, survey_id=survey["survey_id"]))
        if render:
            lines.append(i18n.t("hook.memory_server_start.survey_render", n=len(render)))
            lines.extend(render)
    return lines


def _in_data_root(proxy: RemoteServer) -> bool:
    """這場的工作目錄在資料根（~/.claude）底下；proxy.cwd 是這個行程建 proxy 時的工作目錄（開場＝這場）。"""
    here = _posix(Path(proxy.cwd or os.getcwd()))
    root = _posix(proxy.data_root)
    return here == root or _rel_under(here, root) is not None


def alive_lines(proxy: RemoteServer, now: datetime) -> List[str]:
    alive = _read_json(proxy.alive_path)
    if isinstance(alive, dict):
        last = _parse_time(alive.get("received_at"))
        hours = _hours_since(last, now)
        if hours is None or hours <= ALIVE_STALE_HOURS:
            return []
        return [i18n.t("hook.memory_server_start.silent", hours=hours, log=_log_path(proxy))]
    oldest = _parse_time(_oldest_queued_ts(proxy.dir / QUEUE_NAME))
    hours = _hours_since(oldest, now)
    if hours is None or hours <= ALIVE_STALE_HOURS:
        return []
    return [i18n.t("hook.memory_server_start.never_replied", hours=hours, log=_log_path(proxy))]


def _log_path(proxy: RemoteServer) -> str:
    """背景送批 worker 的 stderr 落在這（同 RemoteServer.submit_later）。"""
    return (proxy.data_root / "Logs" / "memory-server.log").as_posix()


def _oldest_queued_ts(queue: Path) -> Optional[str]:
    """佇列第一行（最舊一筆）的 ts；佇列不在或讀不出回 None。只讀第一行，不鎖：佇列只從尾巴加、從頭丟。"""
    try:
        with open(queue, encoding="utf-8") as fh:
            first = fh.readline()
    except OSError:
        return None
    try:
        env = json.loads(first)
    except ValueError:
        return None
    return env.get("ts") if isinstance(env, dict) else None


def _parse_time(value: Any) -> Optional[datetime]:
    """ISO 時間字串 → 帶時區的 datetime；沒帶時區當 UTC（RemoteServer 一律寫 UTC）；讀不出回 None。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _hours_since(then: Optional[datetime], now: datetime) -> Optional[int]:
    if then is None:
        return None
    return int((now - then).total_seconds() // 3600)


def _write_json(path: Path, data: Any) -> None:
    """寫不進去 stderr 一行，紅字照印（下一場會再印一次，寧可多響）。"""
    try:
        _write_json_atomic(path, data)
    except OSError as e:
        _warn(f"{path.name} not written (reds will be printed again at the next start): {e}")
