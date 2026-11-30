"""memory_server_probe.py — 伺服器管理者發的探測（job/probe）：白名單裡每一項怎麼算、值怎麼遮。

做什麼：
  - PROBES＝{探測名: 函式}，名字與 lib/memory_server_protocol.PROBE_NAMES 同一組；不在表裡的不跑（不執行任意指令）。
  - 每支函式只吃一包「事實」facts（呼叫端收集好的環境變數、平台、版本檔、hooks 設定、git 分支），回一個小物件：
      env_claude     鍵名含 CLAUDE 或 ANTHROPIC 的環境變數 {鍵: 值}；值過 mask_value（像密碼的鍵、像 token 的值一律 ***，其餘前 24 字）
      platform       {system, release, machine, python}
      edition        {guardian, atom_memory, edition, branch}（version.json 兩個版本號、plugin／full／productivity、git 分支；取不到是空字串）
      hooks_version  {guardian, events[], commands, hash}：settings.json 的 hooks 段掛了哪些事件、幾條指令、整段的 sha1 前 8 碼
                     （比得出兩台掛的 hook 是不是同一套，不送路徑本身）；沒有 hooks 段回 {error}
      ui_hint        {present[], TERM_PROGRAM?, CLAUDE_CODE_ENTRYPOINT?, TERM?}：判介面型態（VS Code、終端機、桌面版）的線索變數
                     有哪些，與這三個的值（同樣過 mask_value）
  - run_probes(names, facts) 逐項跑；單項丟例外只記 {error: 類別與訊息}，不擋其他項。
  純函式：不讀檔、不碰網路、不起子行程；事實由宿主收（lib/server_proxy.RemoteServer._probe_facts）。

怎麼跑：被 import 用。自測：python -X utf8 -m pytest hooks/verify/verify_memory_server_probe_survey.py -q
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Dict, List, Mapping

VALUE_MAX = 24          # 環境變數值最多送幾個字
MASK = "***"
ENV_KEY_WORDS = ("CLAUDE", "ANTHROPIC")
# 鍵名含這些字的值一律遮（API key、OAuth token、代理密碼……）
SECRET_KEY_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "AUTH", "CREDENTIAL", "COOKIE")
# 值長得像 token：常見前綴，或一長串沒有路徑分隔與空白的字元
SECRET_VALUE_RE = re.compile(r"^(sk-|ghp_|gho_|github_pat_|glpat-|xox[abpr]-|eyJ)|[A-Za-z0-9_\-+=]{32,}")
UI_HINT_KEYS = ("TERM_PROGRAM", "TERM_PROGRAM_VERSION", "TERM", "WT_SESSION", "VSCODE_PID", "VSCODE_IPC_HOOK_CLI",
                "VSCODE_GIT_IPC_HANDLE", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT",
                "SSH_CONNECTION", "TMUX")
UI_HINT_PREFIXES = ("VSCODE_", "CLAUDE_CODE_")     # 這兩類另列「有哪些鍵」（只列鍵名）
UI_HINT_VALUES = ("TERM_PROGRAM", "CLAUDE_CODE_ENTRYPOINT", "TERM")


def mask_value(key: str, value: Any) -> str:
    """環境變數值能不能送：鍵名像密碼、值像 token → MASK；其餘前 VALUE_MAX 字。"""
    text = str(value)
    upper = key.upper()
    if any(word in upper for word in SECRET_KEY_WORDS) or SECRET_VALUE_RE.search(text):
        return MASK
    return text[:VALUE_MAX]


def env_claude(facts: Mapping[str, Any]) -> Dict[str, str]:
    environ = facts.get("environ") or {}
    return {k: mask_value(k, v) for k, v in sorted(environ.items()) if any(w in k.upper() for w in ENV_KEY_WORDS)}


def platform_info(facts: Mapping[str, Any]) -> Dict[str, str]:
    info = facts.get("platform") or {}
    return {k: str(info.get(k) or "") for k in ("system", "release", "machine", "python")}


def edition_info(facts: Mapping[str, Any]) -> Dict[str, str]:
    version = facts.get("version") or {}
    return {"guardian": str(version.get("guardian") or ""), "atom_memory": str(version.get("atom_memory") or ""),
            "edition": str(facts.get("edition") or ""), "branch": str(facts.get("branch") or "")}


def _command_count(entries: Any) -> int:
    """settings.json 一個事件底下的指令條數（[{matcher?, hooks:[{type, command}]}]）。"""
    if not isinstance(entries, list):
        return 0
    return sum(len(e.get("hooks") or []) for e in entries if isinstance(e, dict))


def hooks_version(facts: Mapping[str, Any]) -> Dict[str, Any]:
    hooks = facts.get("hooks")
    if not isinstance(hooks, dict) or not hooks:
        return {"error": "no hooks section in settings.json"}
    digest = hashlib.sha1(json.dumps(hooks, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return {"guardian": str((facts.get("version") or {}).get("guardian") or ""), "events": sorted(hooks),
            "commands": sum(_command_count(v) for v in hooks.values()), "hash": digest}


def ui_hint(facts: Mapping[str, Any]) -> Dict[str, Any]:
    environ = facts.get("environ") or {}
    out: Dict[str, Any] = {"present": [k for k in UI_HINT_KEYS if k in environ]}
    for prefix in UI_HINT_PREFIXES:
        out[prefix + "*"] = sorted(k for k in environ if k.startswith(prefix))
    for key in UI_HINT_VALUES:
        if key in environ:
            out[key] = mask_value(key, environ[key])
    return out


PROBES: Dict[str, Callable[[Mapping[str, Any]], Dict[str, Any]]] = {
    "env_claude": env_claude,
    "platform": platform_info,
    "edition": edition_info,
    "hooks_version": hooks_version,
    "ui_hint": ui_hint,
}


def run_probes(names: List[str], facts: Mapping[str, Any]) -> Dict[str, Any]:
    """逐項跑白名單裡的探測；不認的名字跳過（協定已擋），單項失敗記 {error}。"""
    results: Dict[str, Any] = {}
    for name in names:
        func = PROBES.get(name)
        if func is None:
            continue
        try:
            results[name] = func(facts)
        except Exception as e:  # noqa: BLE001 — 一項壞了不擋其他項，原因照實送回
            results[name] = {"error": f"{type(e).__name__}: {e}"[:200]}
    return results
