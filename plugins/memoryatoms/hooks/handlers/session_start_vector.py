"""
handlers/session_start_vector.py — SessionStart 的向量服務旗標與提示

做什麼：開場時 ping 向量服務，服務活著就立好 vector_ready.flag、死了就拆掉；
服務活著但索引重建失敗／沒有嵌入後端／是別的資料根的服務，或服務沒起且上次啟動失敗 → 開場提示或紅字；
記憶伺服器要求重建本機向量庫（rebuild-vector.flag）→ 排全量重建（_server_rebuild_vector）。
本機向量關著（vector_search.client_vector；接了記憶伺服器的預設）：不 ping、不報服務沒起、不催裝 lancedb、不排重建。
誰叫它：handlers/session_start.py 的 handle_session_start（健檢段與收尾段）。
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from wg_core import CLAUDE_DIR, WORKFLOW_DIR, degraded_notify, vector_service_port
import i18n   # lib/：給人看的提示走語言表
import vector_venv   # lib/：向量套件裝在哪、裝了沒、插件版還是安裝版
from degraded import alert_line   # lib/：開場警告的單一出口（給 state 就記成結構化警告，不給照舊回字串）

RECALL_WITH_VECTOR = "71.4%"      # 換句話問的路標送達率（BRIEF 第 3 節 M 實測）：有向量
RECALL_WITHOUT_VECTOR = "51.8%"   # 同一組題、只剩 trigger＋BM25
VECTOR_FLAG_OFF = "off"           # 開場旗標結果：本機向量關著（vector_search.client_vector），沒 ping 本機服務


def _invite_on(config: Dict[str, Any]) -> bool:
    """插件版的「請說 /memoryatoms:setup-vector」紅字開著沒：vector_search.invite=false 就不印（使用者不想裝）。"""
    return (config.get("vector_search") or {}).get("invite", True) is not False


def _vector_package_notice(config: Dict[str, Any]) -> None:
    """開場：向量套件 lancedb 沒裝 → 紅字。安裝版照舊叫人 pip install；插件版改成邀請說 /memoryatoms:setup-vector
    （套件裝進插件專用 venv，不動系統 Python），附有／沒有向量的送達率；invite=false 時不印。設定關掉向量也不印；
    本機向量關著（vector_search.client_vector；接了記憶伺服器的預設，語意搜尋問伺服器）用不到 lancedb，也不印。"""
    if not config.get("vector_search", {}).get("enabled", True) or vector_venv.lancedb_available():
        return
    from wg_atoms_vector import local_vector_on   # 用到才載：套件都裝好的機器不多花這一步
    if not local_vector_on(config):
        return
    if vector_venv.plugin_edition():
        if _invite_on(config):
            degraded_notify("vector_invite", command=vector_venv.SETUP_COMMAND,
                            with_vector=RECALL_WITH_VECTOR, without_vector=RECALL_WITHOUT_VECTOR)
        return
    degraded_notify("vector_package", package="lancedb", python=re.sub(r"pythonw(?=(\.exe)?$)", "python", sys.executable))


def _refresh_vector_flag(
    config: Dict[str, Any], *, flag_path: Optional[Path] = None
) -> str:
    """SessionStart 冷啟動關窗：服務已暖（health 200）則寫/保留 `vector_ready.flag`，
    首個 prompt 即可用 vector；ping 失敗才拆 flag（fail-closed，防信任指向死服務的舊
    flag——27d 靜默失效的教訓）。回 'kept'（服務活）/ 'cleared'（無回應→拆）。

    下方 fire-and-forget bg subprocess 仍會重啟服務 + 重驗/重建 flag + probe log；
    此僅在服務本就常駐時提前把 flag 立好，消掉「拆→async 重建」之間的 no_flag 空窗
    （該空窗內早期搜尋 fallback 到 keyword）。ping timeout 短：服務活 ~ms、死則
    connection-refused 立即失敗，故對 SessionStart 延遲影響可忽略。
    """
    flag = flag_path or (WORKFLOW_DIR / "vector_ready.flag")
    port = vector_service_port(config)
    try:
        import urllib.request
        urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.0)
    except Exception:
        try:
            flag.unlink(missing_ok=True)
        except OSError:
            pass
        return "cleared"
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("ready", encoding="utf-8", newline="\n")
    except OSError:
        pass
    return "kept"


def _service_json(port: int, path: str) -> Optional[Dict[str, Any]]:
    """GET 向量服務的一個端點（1 秒逾時）；連不上、逾時、回的不是 JSON 物件都回 None。"""
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _vector_index_advisory(config: Dict[str, Any], state: Optional[Dict[str, Any]] = None) -> list:
    """向量服務活著、但上次索引重建失敗 → 一行 advisory；其餘回 []。

    服務活著時 statusline 照亮 vec✓，重建失敗只寫在 /status 的 index_job.error，
    不浮出就是新卡與搬過的卡長期搜不到卻沒人知道。服務沒回應不在這裡報（_notify_vector_down）。
    順帶：服務活著但沒有嵌入後端（Ollama 連不到、備援也不可用），或這個埠上是別的資料根的服務 → 走開場紅字。
    這兩件先問 /health（只讀記憶體，毫秒回）：/status 要開 LanceDB，剛起的服務第一次問要先載 lancedb（實測 4 秒），
    超過 1 秒逾時，整段被吞、紅字就不出（全新安裝重開後的第一場開場就是這樣）。/health 已說沒有嵌入後端就不問 /status：
    索引本來就建不起來，重建失敗那行只是同一件事再講一次。舊版服務的 /health 沒帶 data_root → 照舊從 /status 拿。
    """
    port = vector_service_port(config)
    health = _service_json(port, "/health")
    if health is None:
        return []
    no_embedder = health.get("embedder") == "none" and "data_root" in health
    status = {} if no_embedder else (_service_json(port, "/status") or {})
    service = {**(status.get("service") or {}), **health}   # /health 有的以它為準：不會被冷啟動的 /status 拖住
    if service.get("embedder") == "none":
        model = (config.get("vector_search") or {}).get("embedding_model") or "qwen3-embedding"   # 紅字帶設定裡的模型名；沒設用出廠值
        if not vector_venv.plugin_edition():
            degraded_notify("vector_embedder", log=CLAUDE_DIR / "Logs" / "vector-service.log", model=model)
        elif _invite_on(config):   # 插件版：Ollama 或模型還沒裝，指回 setup-vector 的後兩步
            degraded_notify("vector_embedder_invite", command=vector_venv.SETUP_COMMAND, model=model,
                            with_vector=RECALL_WITH_VECTOR, without_vector=RECALL_WITHOUT_VECTOR)
    served_root = service.get("data_root")
    if served_root and os.path.normcase(os.path.normpath(served_root)) != os.path.normcase(os.path.normpath(str(CLAUDE_DIR))):
        degraded_notify("vector_foreign", port=port, root=served_root)   # 兩套安裝同埠：抄來的 service_port，或雜湊撞埠
    job = status.get("index_job") or {}
    err = job.get("error")
    if not err:
        return []
    line = alert_line(state, "Vector", "vector_index_job", "done", "root", i18n.t("hook.session_start_vector.rebuild_failed", err=str(err)[:120]), i18n.t("hook.phase_alerts.fix.z01"))
    return [line] if line else []


REINDEX_TIMEOUT_S = 2.0   # POST /index 只是排進背景重建（服務回 started 就返回），不等它建完


def _request_full_reindex(port: int) -> str:
    """請向量服務全量重建索引：POST /index，同 /vector reindex（tools/rag-engine.py index）走服務的那一條。
    回服務的 status（started＝排進了；already_running＝已有一次索引在跑，這次沒排進）。連不上、逾時丟 OSError。"""
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}/index", data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=REINDEX_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("status") or "") if isinstance(data, dict) else ""


def _server_rebuild_vector(config: Dict[str, Any], flag: Path, vector_flag: Optional[str]) -> list:
    """記憶伺服器回信要重建本機向量庫（旗標 workflow/memory-server/rebuild-vector.flag，嵌入模型指紋跟伺服器的不同）
    → 走 _request_full_reindex。排進了刪旗標、一行；排不進（服務沒回應、已有索引在跑、請求失敗）留旗標、一行說為什麼，
    下一場再試。旗標不在、使用者關掉向量搜尋、或本機向量關著（vector_flag＝VECTOR_FLAG_OFF；沒有本機向量庫可重建，
    旗標留著，哪天開回本機向量才重建）回 []。
    vector_flag 是同一場 _refresh_vector_flag 的結果：kept＝服務活著才送請求。"""
    if not flag.exists() or not config.get("vector_search", {}).get("enabled", True) or vector_flag == VECTOR_FLAG_OFF:
        return []
    if vector_flag != "kept":
        return [i18n.t("hook.session_start_vector.server_rebuild_deferred",
                       reason=i18n.t("hook.session_start_vector.server_rebuild_no_service", port=vector_service_port(config)))]
    try:
        status = _request_full_reindex(vector_service_port(config))
    except (OSError, ValueError) as e:   # URLError、逾時、回的不是 JSON
        return [i18n.t("hook.session_start_vector.server_rebuild_deferred", reason=f"{type(e).__name__}: {e}"[:200])]
    if status != "started":
        return [i18n.t("hook.session_start_vector.server_rebuild_deferred",
                       reason=i18n.t("hook.session_start_vector.server_rebuild_busy", status=status or "?"))]
    try:
        flag.unlink()
    except OSError as e:   # 刪不掉：下一場會再排一次全量重建，多花時間不出錯
        print(f"[memory-server] rebuild-vector.flag not removed: {e}", file=sys.stderr)
    return [i18n.t("hook.session_start_vector.server_rebuild_queued")]


SHUTDOWN_TIMEOUT_S = 1.0   # 請舊服務結束：只送請求不等它退（服務回完話 0.5 秒後自己退出，starter._stop_service 同一個端點）


def _stop_stale_local_service(config: Dict[str, Any]) -> Optional[str]:
    """本機向量關著、舊的本機向量服務還活著（開關剛關、或關之前就起著）→ 送一次 POST /shutdown 放掉它的記憶體，回一行；
    沒在跑、是別的資料根的服務、正在索引（交給它跑完）回 None。只送不等（SHUTDOWN_TIMEOUT_S）；就緒旗標一起拆，免得誰以為服務還在。
    只在就緒旗標 vector_ready.flag 還在時才探埠（旗標不在＝上次就沒有活著的本機服務，開場不連線）；探不到就拆旗標。"""
    flag = WORKFLOW_DIR / "vector_ready.flag"
    if not flag.exists():
        return None
    port = vector_service_port(config)
    health = _service_json(port, "/health")
    if health is None:
        _drop_flag(flag)
        return None
    if health.get("indexing"):
        return None
    served_root = health.get("data_root")
    if served_root and os.path.normcase(os.path.normpath(served_root)) != os.path.normcase(os.path.normpath(str(CLAUDE_DIR))):
        return None   # 同埠是別的資料根的服務：不碰
    try:
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{port}/shutdown", data=b"{}",
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=SHUTDOWN_TIMEOUT_S).close()
    except Exception as e:   # 請不掉：下一場再試，只少放掉那 600 MB
        print(f"[vector] stale local vector service not stopped: {type(e).__name__}: {e}", file=sys.stderr)
        return None
    _drop_flag(flag)
    return i18n.t("hook.session_start_vector.stale_service_stopped")


def _drop_flag(flag: Path) -> None:
    """拆就緒旗標；拆不掉只 stderr 一行（下一場再拆，期間只是每句多看一次旗標）。"""
    try:
        flag.unlink(missing_ok=True)
    except OSError as e:
        print(f"[vector] {flag.name} not removed: {e}", file=sys.stderr)


def local_vector_off_lines(config: Dict[str, Any], cwd: Optional[str]) -> list:
    """本機向量關著（vector_search.client_vector）時開場要印的行：舊的本機向量服務還在跑就請它結束；這場整場沒有語意搜尋
    （沒設伺服器又關、排除／私人／沒宣告的工作區、上次查詢時伺服器還沒收這個專案）就印一行原因並指 client_vector=true。不打記憶伺服器。"""
    lines = []
    stopped = _stop_stale_local_service(config)
    if stopped:
        lines.append(stopped)
    try:
        from lib import server_proxy as sp
        reason = sp.ServerProxy.from_config(cwd=cwd).vector_blind_reason()
    except Exception as e:   # 判不出原因只少這一行
        print(f"[vector] semantic search reason unavailable: {type(e).__name__}: {e}", file=sys.stderr)
        return lines
    if not reason:
        return lines
    plain = {sp.VECTOR_NO_SERVER: i18n.t("hook.session_start_vector.blind_no_server"),   # 原因 → 開場那行的白話
             sp.VECTOR_EXCLUDED: i18n.t("hook.session_start_vector.blind_excluded"),
             sp.VECTOR_UNINDEXED: i18n.t("hook.session_start_vector.blind_unindexed")}
    lines.append(i18n.t("hook.session_start_vector.no_semantic_search", reason=plain.get(reason, reason)))
    return lines


VECTOR_SPAWN_LOCK_TTL_S = 150.0   # 同 tools/memory-vector-service/starter.py SPAWN_LOCK_TTL_S：這段時間內有人正在起服務


def _notify_vector_down(config: Dict[str, Any]) -> None:
    """服務沒回應時才問（_refresh_vector_flag 回 cleared）：上一次啟動已跑完而且失敗、現在也沒人正在起 → 開場紅字。
    從沒起過、或正在自動啟動都不算缺。使用者自己關掉向量（vector_search.enabled=false）也不算。"""
    if not config.get("vector_search", {}).get("enabled", True):
        return
    if vector_venv.plugin_edition() and not vector_venv.lancedb_available():
        return   # 插件版還沒裝套件：starter 不起服務，邀請那行已經講了
    try:
        tail = (CLAUDE_DIR / "Logs" / "vector-observation-probe.log").read_text(encoding="utf-8", errors="ignore").splitlines()
        if not tail or json.loads(tail[-1]).get("flag_state") != "no_flag":
            return
    except (OSError, ValueError, AttributeError):
        return
    try:
        if time.time() - (WORKFLOW_DIR / "vector_starting.lock").stat().st_mtime < VECTOR_SPAWN_LOCK_TTL_S:
            return
    except OSError:
        pass
    degraded_notify("vector_service", port=vector_service_port(config), log=CLAUDE_DIR / "Logs" / "vector-service.log")
