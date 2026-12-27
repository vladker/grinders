"""Ссылки на веб-борд с подписанным initData — для просмотра борда в браузере.

На сервере (рядом с `.env`):

    .venv\\Scripts\\python.exe preview_link.py

Пишет `preview_links.txt` (строка = @username + ссылка). Ссылка = временный
ключ доступа к борду этого человека, в git не класть.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from urllib.parse import quote_plus, urlencode

from tgkanban.db import connect


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def sign(token: str, payload: dict[str, str]) -> str:
    """Подпись initData по схеме Telegram: HMAC(SHA256) ключом из «WebAppData» + токен."""
    check = "\n".join(f"{k}={payload[k]}" for k in sorted(payload))
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()


def main() -> None:
    env = load_env(Path(".env"))
    token = env["TG_BOT_TOKEN"]
    port = env.get("TGKANBAN_API_PORT", "8787")
    host = env.get("TGKANBAN_PREVIEW_HOST", "127.0.0.1")
    conn = connect(env.get("TGKANBAN_DB", "data/kanban.sqlite3"))
    rows = conn.execute("SELECT tg_user_id, username, full_name FROM users ORDER BY tg_user_id").fetchall()
    ts = int(time.time())
    out = []
    for row in rows:
        payload = {
            "auth_date": str(ts),
            "user": json.dumps(
                {
                    "id": int(row["tg_user_id"]),
                    "first_name": row["full_name"] or "user",
                    "username": row["username"] or "",
                },
                ensure_ascii=False,
            ),
        }
        digest = sign(token, payload)
        tma = urlencode({**payload, "hash": digest})
        # funnel/worker слушают только 443, поэтому для ts.net и workers.dev — https без порта
        public = host.endswith("ts.net") or host.endswith("workers.dev")
        base = f"https://{host}" if public else f"http://{host}:{port}"
        out.append(f"{row['username']}\t{base}/?tma={quote_plus(tma)}")
    Path("preview_links.txt").write_text("\n".join(out), encoding="utf-8")
    print(f"ok: {len(out)} ссылок в preview_links.txt")


if __name__ == "__main__":
    main()
