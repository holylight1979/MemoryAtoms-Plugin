"""
handlers/pre_tool_use_scope_gate.py — 記憶範圍異動提交閘

做什麼：`git commit` 前，看這次會提交的 `.claude/MemoryAtomsScope.json`（暫存版對 HEAD 版）；範圍欄有異動
（私人→其他＝提升、其他→私人＝縮小，其餘變更標「變更」）且這份內容還沒被使用者確認，就 deny，
訊息附 confirm-scope（確定）與 restore-scope（改回）兩條指令。改 org／name 不算範圍異動（比對交給 lib/memory_scope.scope_fingerprint）。
誰叫它：handlers.pre_tool_use 的 handle_pre_tool_use（check_scope_change_on_commit）。
fail-open：git 跑不起來、不在 repo、共用模組載不到、任何例外 → 放行，stderr 一行。
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from wg_core import CLAUDE_DIR, CODE_DIR
from wg_platform import no_window_flags, paste_command
import i18n   # lib/：給人看的提示走語言表
from handlers.pre_tool_use_shell import _git_segments, _resolve_run_cwd, _strip_heredoc_bodies, _tool_shell
from handlers.pre_tool_use_smell import _smells_tool

SCOPE_SUFFIX = ".claude/MemoryAtomsScope.json"
_PERSONAL = '{"scope": "personal"}'


def _git_bytes(run_dir: str, args: List[str]) -> Optional[bytes]:
    """跑 git 取原始位元組（不經文字模式轉換，Windows 上不會每行多一個 \\r）；失敗回 None。"""
    try:
        r = subprocess.run(["git", "-C", run_dir, "-c", "core.quotepath=off", *args], capture_output=True, timeout=15,
                           creationflags=no_window_flags())
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _text(raw: Optional[bytes]) -> Optional[str]:
    return None if raw is None else raw.decode("utf-8", "replace")


def _declared_scope(text: Optional[str]) -> str:
    """檔內最上層 scope 欄（給訊息與方向判斷）；讀不出回 personal。"""
    try:
        return str(json.loads(text or _PERSONAL).get("scope") or "personal")
    except (ValueError, AttributeError):
        return "personal"


def _direction(old_text: Optional[str], new_text: str) -> str:
    """up＝私人→其他；down＝其他→私人；其餘 change。"""
    old_s, new_s = _declared_scope(old_text), _declared_scope(new_text)
    if old_s == "personal" and new_s != "personal":
        return "up"
    if old_s != "personal" and new_s == "personal":
        return "down"
    return "change"


def _check_commit(run_cwd: str, tokens: List[str], adds) -> Optional[str]:
    """一個 commit 段：用病形閘／隱私閘共用的 commit_entries 取「這次真的會提交的檔」
    （暫存區、-a、commit <路徑>、同一條指令前面 git add 要加的檔），挑出宣告檔逐個比對 HEAD 版。"""
    import memory_scope   # lib/
    tool = _smells_tool()
    try:
        found = tool.commit_entries(run_cwd, tokens, list(adds))
    except tool.SmellsError:
        return None   # fail-open：判不了這條 commit
    if not found:
        return None
    root, _base, _has_head, entries = found
    for rel, (src, _old) in entries.items():
        if src == "gone" or not rel.endswith(SCOPE_SUFFIX):
            continue
        if src == "work":
            try:
                new_text = (Path(root) / rel).read_text(encoding="utf-8")
            except OSError:
                continue
        else:
            new_text = _text(_git_bytes(run_cwd, ["show", f":{rel}"]))
        if new_text is None:
            continue
        old_text = _text(_git_bytes(run_cwd, ["show", f"HEAD:{rel}"]))   # HEAD 沒有＝新檔，當從私人起算
        new_fp = memory_scope.scope_fingerprint(new_text)
        if new_fp == memory_scope.scope_fingerprint(old_text if old_text is not None else _PERSONAL):
            continue
        if memory_scope.is_confirmed(CLAUDE_DIR, new_fp):
            continue
        words = {"up": i18n.t("hook.pre_tool_use_scope_gate.up"), "down": i18n.t("hook.pre_tool_use_scope_gate.down"),
                 "change": i18n.t("hook.pre_tool_use_scope_gate.change")}
        direction = words[_direction(old_text, new_text)]
        cmd = paste_command(CODE_DIR / "tools" / "memory-scope.py")
        return i18n.t("hook.pre_tool_use_scope_gate.denied", path=(Path(root) / rel).as_posix(), direction=direction,
                      new=_declared_scope(new_text), cmd=cmd)
    return None


def check_scope_change_on_commit(cmd: str, cwd: str, tool_name: str = "Bash") -> Optional[str]:
    """這條指令會 commit，且這次會提交的宣告檔有範圍異動、還沒確認 → 回 deny 訊息；否則 None。"""
    if "git" not in (cmd or "").lower():
        return None   # 快篩：跟其他 commit 前閘同一個
    try:
        shell = _tool_shell(tool_name)
        adds = []
        for repo_cd, tokens in _git_segments(_strip_heredoc_bodies(cmd), {"add", "commit"}, shell, cwd):
            run_cwd = _resolve_run_cwd(repo_cd, cwd, shell)
            if tokens[0].lower() == "add":
                adds.append((run_cwd, tokens))
                continue
            msg = _check_commit(run_cwd, tokens, adds)
            if msg:
                return msg
    except Exception as e:  # noqa: BLE001  fail-open：閘自己壞了不擋提交，但要浮訊號
        try:
            sys.stderr.write(i18n.t("hook.pre_tool_use_scope_gate.check_error_failopen", err=f"{type(e).__name__}: {e}") + "\n")
        except OSError:
            pass
    return None
