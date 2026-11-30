"""server_config.py — 這台設了記憶伺服器沒：只讀設定檔的輕量判法（不載 lib/server_proxy）。

做什麼：
  - read_server_config(資料根)：組織層 repo 的 config/memory-server.json（有 host 才算）；本機 workflow/config.local.json 的
    memory_server.org_config_path 覆寫優先。lib/server_proxy 的同名函式就是這一支（判 Remote／Local 的唯一來源）。
  - server_configured(資料根)：上面那支有沒有回設定。False＝ServerProxy.from_config 一定回 LocalServer（＝沒有伺服器的舊行為），
    hook 熱路徑先問這支，沒設就不載 lib/server_proxy（它連帶載入範圍宣告、協定、探測等模組，每個行程多幾十毫秒）。
  - client_vector_on(vector_search 段, 預設)：本機向量開不開的開關判法（ServerProxy.local_vector_on 與沒設伺服器時的 hooks 同一支）。
  只用標準庫、只讀小檔；檔不在回 None，壞檔 stderr 一行回 None（同 lib/server_proxy 的讀法與字樣）。
怎麼跑：被 import 用；行為驗證 hooks/verify/verify_server_config.py。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

SERVER_CONFIG_REL = Path("config") / "memory-server.json"     # 組織層 repo 根底下
ORG_LOCAL_REL = Path("workflow") / "org-memory.local.json"     # 資料根底下：這台接上的組織層 repo 在哪
MACHINE_CONFIG_REL = Path("workflow") / "config.local.json"    # machine_id、memory_server 本機覆寫都在這裡
TAG = "[memory-server]"
CLIENT_VECTOR_KEY = "client_vector"       # vector_search.client_vector："auto"（預設）｜true｜false
CLIENT_VECTOR_AUTO = "auto"
VECTOR_NO_SERVER = "no memory server configured"   # 向量沒問伺服器的原因之一：開關強制關、又沒設伺服器


def warn(text: str) -> None:
    """stderr 一行；pythonw 底下沒有 stderr 也不炸。"""
    try:
        if sys.stderr:
            sys.stderr.write(f"{TAG} {text}\n")
    except (OSError, ValueError):
        pass


def read_json(path: Path) -> Any:
    """讀 JSON；檔不在回 None，壞檔 stderr 一行回 None。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        warn(f"unreadable {path}: {e}")
        return None


def org_entry(data_root: Path) -> Dict[str, Any]:
    """workflow/org-memory.local.json 的 roots[0]；沒接或檔壞回空 dict。"""
    cfg = read_json(Path(data_root) / ORG_LOCAL_REL)
    roots = (cfg or {}).get("roots") if isinstance(cfg, dict) else None
    return roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], dict) else {}


def org_root(data_root: Path) -> Optional[Path]:
    """這台接上的組織層 repo 根：workflow/org-memory.local.json 的 roots[0].root；沒接回 None。"""
    root = org_entry(data_root).get("root")
    return Path(root) if root else None


def read_server_config(data_root: Path) -> Optional[Dict[str, Any]]:
    """這台接的組織層 repo 的 config/memory-server.json；沒接組織層、檔不在、壞檔、沒有 host 都回 None。
    判 Remote／Local（ServerProxy.from_config）與嵌入後端（tools/ollama_client.effective_backends）都讀這支。"""
    local = read_json(Path(data_root) / MACHINE_CONFIG_REL)
    override = ((local.get("memory_server") or {}) if isinstance(local, dict) else {}).get("org_config_path")
    if override:
        # 本機覆寫（開發期對一台測試伺服器用）：指向任一份 memory-server.json，不必動組織層 repo
        cfg = read_json(Path(str(override)).expanduser())
        return cfg if isinstance(cfg, dict) and cfg.get("host") else None
    org = org_root(Path(data_root))
    cfg = read_json(org / SERVER_CONFIG_REL) if org else None
    return cfg if isinstance(cfg, dict) and cfg.get("host") else None


def server_configured(data_root: Optional[Path] = None) -> bool:
    """這台設了記憶伺服器（read_server_config 有回設定）。data_root 省略＝這個行程的資料根（同 lib/server_proxy.get_proxy）。"""
    if data_root is None:
        try:
            from .project_root import claude_data_dir
        except ImportError:   # 頂層模組載入（hooks／CLI 把 lib 加進 sys.path）
            from project_root import claude_data_dir
        data_root = claude_data_dir()
    return read_server_config(Path(data_root)) is not None


def client_vector_on(vector_config: Optional[Dict[str, Any]], default: bool) -> bool:
    """本機向量（本機向量服務＋本機向量庫）開不開：vector_search.client_vector 是 true／false 就照它；
    "auto"（預設）或沒寫 → default（沒設伺服器 True＝今天的行為；設了伺服器 False）。其他值 stderr 一行、當 "auto"。"""
    value = (vector_config or {}).get(CLIENT_VECTOR_KEY, CLIENT_VECTOR_AUTO)
    if isinstance(value, bool):
        return value
    if value != CLIENT_VECTOR_AUTO:
        warn(f"vector_search.{CLIENT_VECTOR_KEY}={value!r} is not \"auto\", true or false; treated as \"auto\"")
    return default
