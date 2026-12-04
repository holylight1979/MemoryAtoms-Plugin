"""root_publish.py — 這台會不會把根層記憶推出去；不會的話，根層進版控的衍生檔（索引、目錄、計數）這台一律不改寫。

為什麼：從發佈 repo clone 來的 ~/.claude 是那個 repo 的複本，根層只由維護者改。複本上每寫一張卡就改寫進版控的索引與計數，
上游也一直改同一批檔：不提交，升級（tools/install.py --upgrade 要求程式樹乾淨）被擋；提交了，升級時要合併、每次都撞。
所以不推根層的機器不碰那些檔，自己寫的卡登記進不進版控的本機索引（lib/atom_index_json 的 memory/_machine_index.json）。

判法：資料根是 git 複本（<資料根>/.git 在），而且背景同步不會把根層推出去——vcs_sync 的 enabled、push 其一是 false，
或 root_pathspecs 是空清單——就是「不推根層」。沒寫的鍵照 hooks/wg_vcs_sync.DEFAULTS（開、推、有根層）；
vcs_sync 整段沒寫時照它的舊鍵 self_iteration.auto_commit_promotions／auto_push_promotions（同 wg_vcs_sync.vcs_sync_config）。
資料根不是 git 複本（插件版的 ~/.memoryatoms、測試的暫存資料根）沒有上游可撞，照舊改寫。
設定讀 <資料根>/workflow/config.json 疊 config.local.json（lib/edition.layered_config）。

誰叫它：lib/atom_index_json（索引寫入分流）、tools/sync-memory-index.py（根層目錄與計數）、tools/install.py（升級前還原衍生檔）；
檔尾的 migrate_install_sync_off（舊安裝器的「同步整個關掉」轉成只關根層與專案層）由 hooks/handlers/session_start_vcs.py 開場呼叫。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

try:
    from .edition import layered_config
    from .project_root import claude_data_dir
except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
    from edition import layered_config
    from project_root import claude_data_dir


def _sync_section(config: Dict[str, Any]) -> Dict[str, Any]:
    """vcs_sync 段；整段沒寫時換成舊鍵的等值寫法（同 hooks/wg_vcs_sync.vcs_sync_config）。"""
    vs = config.get("vcs_sync")
    if isinstance(vs, dict):
        return vs
    si = config.get("self_iteration") or {}
    return {"enabled": si.get("auto_commit_promotions", True), "push": si.get("auto_push_promotions", True)}


def publishes_root(data_root: Optional[Path] = None) -> bool:
    """這台會把根層推出去（或資料根不是 git 複本）→ True：根層衍生檔照舊改寫。False＝不推根層的複本，那些檔不動。"""
    root = Path(data_root) if data_root is not None else claude_data_dir()
    if not (root / ".git").exists():
        return True
    vs = _sync_section(layered_config(root / "workflow" / "config.json"))
    return bool(vs.get("enabled", True)) and bool(vs.get("push", True)) and bool(vs.get("root_pathspecs", True))


# ─── 舊安裝器的「同步整個關掉」轉成只關根層與專案層（每台只判一次） ─────────────────────

# 新安裝寫進 config.local.json 的 vcs_sync：根層、專案層不同步，組織層（vcs_sync.org_pathspecs）照常；也是根層不推（publishes_root 為假）
NEW_INSTALL_SYNC: Dict[str, Any] = {"root_pathspecs": [], "project_pathspecs": []}
# 判過一次的標記（相對資料根）：放 workflow/vcs-sync/，那裡已在 .gitignore、也在 workflow 保留表的永久區
SYNC_SCOPE_MARKER = Path("workflow") / "vcs-sync" / "sync-scope-migrated.json"


def migrate_install_sync_off(data_root: Optional[Path] = None) -> bool:
    """舊安裝器在 config.local.json 寫的 vcs_sync 是 {"enabled": false}：總開關一關，組織層記憶 repo 也不拉不推，這台收不到組織層的新卡。
    安裝版、資料根是 git 複本、還沒判過（沒有 SYNC_SCOPE_MARKER）才看：vcs_sync 恰好只有 enabled=false 這一個鍵 → 換成 NEW_INSTALL_SYNC
    （同檔其他段原樣保留），回 True；其他寫法（含沒寫 vcs_sync、沒有這個檔）不動、回 False。判完就留標記、之後不再判：
    日後有人自己寫 {"enabled": false} 要三層都關，不會被開場又改回去。
    讀寫設定失敗 → stderr 一行、回 False、不留標記（下次開場再試）；設定已轉好、只是標記寫不進去 → stderr 一行、照樣回 True
    （下次開場再判一次，形狀已不是舊的，不會再改）。插件版與不是 git 複本的資料根沒有舊安裝器寫的設定，不看。"""
    import json
    import sys
    try:
        from . import i18n
        from .edition import INSTALL, edition
    except ImportError:  # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
        import i18n
        from edition import INSTALL, edition

    def say_failed(path: Path, error: BaseException) -> None:
        try:
            if sys.stderr:   # pythonw 下 sys.stderr 可能是 None
                sys.stderr.write(i18n.t("hook.root_publish.sync_scope_failed", path=path, error=error) + "\n")
        except (OSError, ValueError):
            pass

    root = Path(data_root) if data_root is not None else claude_data_dir()
    marker = root / SYNC_SCOPE_MARKER
    if edition() != INSTALL or not (root / ".git").exists() or marker.exists():
        return False
    path = root / "workflow" / "config.local.json"
    try:
        local = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        vs = local.get("vcs_sync") if isinstance(local, dict) else None
        converted = isinstance(vs, dict) and list(vs) == ["enabled"] and vs["enabled"] is False
        if converted:
            _write_json(path, {**local, "vcs_sync": dict(NEW_INSTALL_SYNC)})   # 鍵已在：換值不換位置
    except (OSError, ValueError) as e:   # ValueError 含 JSON 壞與 UTF-8 解不開
        say_failed(path, e)
        return False
    try:
        _write_json(marker, {"converted": converted})
    except OSError as e:
        say_failed(marker, e)
    return converted


def _write_json(path: Path, data: Any) -> None:
    """暫存檔 + os.replace，中斷不留半截檔（同 tools/install.write_json）；換不過去就刪掉暫存檔再丟出（workflow/ 的暫存名不在 .gitignore）。"""
    import json
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
