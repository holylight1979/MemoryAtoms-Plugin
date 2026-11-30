"""identity.py — 本人是誰：全系統唯一的取法。

做什麼：current_user() 取 env CLAUDE_USER（去頭尾空白，空白視同未設）→ OS 登入帳號 → "unknown"。
誰用：hooks/wg_roles.get_current_user（personal/<u>/ 路徑、可見性）與 lib/server_proxy.Identity.user
（送伺服器事件的 who.user）；兩邊必須同一個值，伺服器回信才寄得到本人。
"""
import getpass
import os

DEFAULT_USER = "unknown"   # env 與 OS 都問不出身分時的中性值，不是任何人的帳號


def current_user() -> str:
    u = (os.environ.get("CLAUDE_USER") or "").strip()
    if u:
        return u
    try:
        u = getpass.getuser()
    except Exception:  # noqa: BLE001
        u = ""
    return u or DEFAULT_USER
