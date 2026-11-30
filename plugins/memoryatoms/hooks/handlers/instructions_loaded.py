"""instructions_loaded.py — InstructionsLoaded（CLAUDE.md、rules、@include 載入）只記帳，不輸出。

做什麼：官方在 CLAUDE.md／`.claude/rules/*.md` 載入時（開場、碰到有 paths: 的規則、壓縮後重載）各觸發一次；
這裡把「哪個檔、為什麼載、哪個 session」追加一行到 Logs/instructions-loaded.jsonl，供週健檢對帳「以為有載」。
官方說這個事件不支援決策、輸出被丟棄，所以什麼都不印。只用標準庫（行程啟動不載 wg_core，目標 <100 ms）。
settings.json 可直接指向本檔（__main__ 讀 stdin），也可由 dispatcher 路由進 handle_instructions_loaded。

規則：INSTRUCTIONS_LOADED_LEDGER（hooks/wg_release_rules.py）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from project_root import claude_data_dir  # noqa: E402
import i18n  # lib/：給人看的提示走語言表

LOG_NAME = "instructions-loaded.jsonl"
_FIELDS = ("file_path", "memory_type", "load_reason", "globs", "trigger_file_path", "parent_file_path", "agent_type")
LOCK_WAIT_S = 2.0   # 帳鎖最多等幾秒（握鎖只有追加一行那一下）


def logs_dir() -> Path:
    override = os.environ.get("WG_TEST_LOGS_DIR")
    return Path(override) if override else claude_data_dir() / "Logs"


def _lock(log: Path):
    """帳的跨行程鎖（旁檔 <log>.lock；Windows msvcrt 鎖 1 byte、其他平台 fcntl.flock，同 wg_read_fast 的 read-log 鎖）。
    要鎖的原因：開場一次載入多份檔，每份各起一支 hook 行程同時追加；Windows 的 append 是「移到檔尾、再寫」兩步，
    撞上就互蓋、切斷中文字。拿不到每 10 ms 再試到 LOCK_WAIT_S，仍拿不到丟 OSError。鎖檔不刪：刪了別人手上的鎖就分成兩把。"""
    fh = open(log.with_name(log.name + ".lock"), "ab")
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if time.monotonic() >= deadline:
                fh.close()
                raise
        time.sleep(0.01)


def _unlock(fh) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    fh.close()


def handle_instructions_loaded(input_data: dict, config: dict | None = None) -> None:
    rec = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "session_id": input_data.get("session_id", "")}
    rec.update({k: input_data[k] for k in _FIELDS if input_data.get(k)})
    data = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace")   # 整行先成位元組，一次寫完
    try:
        d = logs_dir()
        d.mkdir(parents=True, exist_ok=True)
        log = d / LOG_NAME
        try:
            lock = _lock(log)
        except OSError as e:   # 鎖拿不到：寧可冒一行被蓋也不丟整筆，但要浮訊號
            print(i18n.t("hook.instructions_loaded.lock_busy", error=e), file=sys.stderr)
            lock = None
        try:
            with open(log, "ab") as f:
                f.write(data)
        finally:
            if lock is not None:
                _unlock(lock)
    except OSError as e:   # 記帳失敗不能擋載入，但要浮訊號
        print(i18n.t("hook.instructions_loaded.workflow_guardian_instructions_loaded", error=e), file=sys.stderr)


if __name__ == "__main__":
    try:
        data = json.loads(sys.stdin.buffer.read())
    except ValueError:
        sys.exit(0)
    handle_instructions_loaded(data)
