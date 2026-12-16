#!/bin/bash
# Развёртывание хаба play.proaibro.ru на Чебе.
# Запускать под sudo на сервере (обычно через hub/deploy.sh с локальной машины).
set -euo pipefail

HUB=/home/cheba/gamehub

echo "== 1. каталоги =="
mkdir -p /srv/games /srv/gamedata /srv/gametemplate
chown cheba:cheba /srv/games /srv/gamedata /srv/gametemplate
chmod 755 /srv/games /srv/gamedata /srv/gametemplate

echo "== 2. базовая игра -> /srv/gametemplate =="
# обновляется только шаблон для новых игр; уже созданные игры не трогаем
cp "$HUB/game/index.html" "$HUB/game/three.min.js" "$HUB/game/AGENTS.md" /srv/gametemplate/
chown -R cheba:cheba /srv/gametemplate
ls -la /srv/gametemplate

echo "== 3. venv + зависимости =="
if [ ! -x "$HUB/venv/bin/uvicorn" ]; then
  runuser -u cheba -- python3 -m venv "$HUB/venv"
  runuser -u cheba -- "$HUB/venv/bin/pip" install -q --upgrade pip
  runuser -u cheba -- "$HUB/venv/bin/pip" install -q fastapi "uvicorn[standard]"
fi
runuser -u cheba -- "$HUB/venv/bin/python" -c "import fastapi, uvicorn; print('fastapi', fastapi.__version__, 'uvicorn', uvicorn.__version__)"

echo "== 4. логин/пароль =="
if [ ! -f "$HUB/auth.json" ]; then
  PW=$(python3 -c 'import secrets; print(secrets.token_urlsafe(9))')
  python3 - "$PW" <<'PY'
import sys, json, secrets, hashlib
pw = sys.argv[1]
salt = secrets.token_bytes(16)
h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200000).hex()
auth = {"user": "petr", "salt": salt.hex(), "hash": h, "secret": secrets.token_hex(32)}
open("/home/cheba/gamehub/auth.json", "w").write(json.dumps(auth, indent=1))
PY
  chown cheba:cheba "$HUB/auth.json"
  chmod 600 "$HUB/auth.json"
  echo "AUTH_USER=petr AUTH_PASSWORD=$PW"
else
  echo "auth.json уже есть — пароль не меняю"
fi
chown -R cheba:cheba "$HUB"
chmod 600 "$HUB/auth.json"

if [ ! -f /home/cheba/gamehub/ai_bin.txt ] && [ -z "${GAMEHUB_AI_BIN:-}" ]; then
  echo "ВНИМАНИЕ: нет /home/cheba/gamehub/ai_bin.txt — чат с ИИ не заработает (нужна команда CLI ассистента)"
fi

echo "== 5. systemd unit =="
cat > /etc/systemd/system/gamehub.service <<'UNIT'
[Unit]
Description=Game hub backend (play.proaibro.ru)
After=network.target

[Service]
Type=simple
User=cheba
Group=cheba
WorkingDirectory=/home/cheba/gamehub
Environment=HOME=/home/cheba
Environment=PYTHONUNBUFFERED=1
Environment=PATH=/home/cheba/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/home/cheba/gamehub/venv/bin/uvicorn app:app --host 127.0.0.1 --port 8090 --workers 1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable gamehub >/dev/null 2>&1 || true
systemctl restart gamehub
sleep 2
echo "gamehub active: $(systemctl is-active gamehub)"
curl -s -o /dev/null -w "backend local: / -> %{http_code}\n" http://127.0.0.1:8090/
curl -s -o /dev/null -w "backend local: /api/me -> %{http_code} (ждём 401)\n" http://127.0.0.1:8090/api/me

echo "== 6. Caddyfile =="
cp -a /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak-hub-$(date +%Y%m%d-%H%M%S)"
python3 - <<'PY'
p = "/etc/caddy/Caddyfile"
s = open(p).read()
if "reverse_proxy 127.0.0.1:8090" in s:
    print("caddy: уже настроено")
else:
    marker = "play.proaibro.ru:80 {"
    i = s.find(marker)
    if i < 0:
        raise SystemExit("НЕ НАЙДЕН блок play.proaibro.ru")
    head = s[:i].rstrip("\n")
    lines = head.split("\n")
    if lines and lines[-1].lstrip().startswith("#"):
        lines = lines[:-1]
    block = """

# ── Игра «Открытый мир»: витрина + чат с ИИ (бэкенд 127.0.0.1:8090, файлы /srv/games) ──
play.proaibro.ru:80 {
\tredir https://play.proaibro.ru{uri} permanent
}

https://play.proaibro.ru {
\ttls {
\t\ton_demand
\t}
\tencode zstd gzip

\thandle_path /g/* {
\t\troot * /srv/games
\t\tfile_server {
\t\t\thide *.md .*
\t\t}
\t\theader Cache-Control "no-store"
\t}

\thandle {
\t\treverse_proxy 127.0.0.1:8090
\t}
}
"""
    open(p, "w").write("\n".join(lines).rstrip("\n") + "\n" + block)
    print("caddy: блок заменён")
PY
caddy validate --config /etc/caddy/Caddyfile 2>&1 | tail -2
systemctl reload caddy
sleep 2
echo "caddy active: $(systemctl is-active caddy)"

echo "== 7. проверка через Caddy =="
curl -s -o /dev/null -w "local https play -> %{http_code}\n" --resolve play.proaibro.ru:443:127.0.0.1 https://play.proaibro.ru/
curl -s -o /dev/null -w "local https /api/me -> %{http_code} (ждём 401)\n" --resolve play.proaibro.ru:443:127.0.0.1 https://play.proaibro.ru/api/me
