#!/bin/bash
# Локальный запуск витрины (как https://play.proaibro.ru/, но на этом компьютере).
#   bash hub/run_local.sh            → http://127.0.0.1:8090/
#   PORT=8091 bash hub/run_local.sh  → другой порт
# Всё состояние локального запуска лежит в hub/local/ (в git не попадает):
#   games/     — игры, созданные локально
#   gamedata/  — их мета и история чата
#   template/  — шаблон новой игры (копия index.html + three.min.js + hub/AGENTS.md)
#   auth.json  — локальный логин/пароль (генерируется при первом запуске)
#   venv/      — fastapi + uvicorn для запуска
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOCAL="$ROOT/hub/local"
PORT="${PORT:-8090}"
ADDR="${ADDR:-127.0.0.1}"

winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

mkdir -p "$LOCAL/games" "$LOCAL/gamedata" "$LOCAL/template"

# 1) venv с fastapi + uvicorn
if [ -x "$LOCAL/venv/Scripts/python.exe" ]; then
  PYBIN="$LOCAL/venv/Scripts/python.exe"
elif [ -x "$LOCAL/venv/bin/python" ]; then
  PYBIN="$LOCAL/venv/bin/python"
else
  echo "== создаю venv: $LOCAL/venv =="
  python3 -m venv "$(winpath "$LOCAL/venv")"
  PYBIN="$LOCAL/venv/Scripts/python.exe"; [ -x "$PYBIN" ] || PYBIN="$LOCAL/venv/bin/python"
fi
if ! "$PYBIN" -c "import fastapi, uvicorn" 2>/dev/null; then
  echo "== ставлю fastapi + uvicorn =="
  "$PYBIN" -m pip install -q --upgrade pip
  "$PYBIN" -m pip install -q fastapi "uvicorn"
fi

# 2) шаблон новой игры = текущая базовая игра из репозитория
cp "$ROOT/index.html" "$ROOT/three.min.js" "$ROOT/hub/AGENTS.md" "$LOCAL/template/"

# 3) локальный логин/пароль (один раз)
if [ ! -f "$LOCAL/auth.json" ]; then
  "$PYBIN" - "$(winpath "$LOCAL/auth.json")" <<'PY'
import sys, json, secrets, hashlib
salt = secrets.token_bytes(16)
pw = secrets.token_urlsafe(9)
h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000).hex()
json.dump({"user": "mail@proaibro.ru", "salt": salt.hex(), "hash": h, "secret": secrets.token_hex(32)},
          open(sys.argv[1], "w", encoding="utf-8"), indent=1)
open(sys.argv[1] + ".password.txt", "w", encoding="utf-8").write(pw + "\n")
PY
fi
AUTH_JSON="$(winpath "$LOCAL/auth.json")"
LOGIN_USER="$("$PYBIN" -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["user"])' "$AUTH_JSON")"
LOGIN_PASS="$(cat "$LOCAL/auth.json.password.txt")"

# 4) Hermes CLI (чат с ИИ). Можно задать свой: GAMEHUB_HERMES_BIN=/path/to/hermes
if [ -z "${GAMEHUB_HERMES_BIN:-}" ]; then
  for cand in "$HOME/AppData/Local/hermes/hermes-agent/.hermes/bin/hermes.exe" "$HOME/.local/bin/hermes" "$(command -v hermes 2>/dev/null || true)"; do
    if [ -n "$cand" ] && [ -f "$cand" ]; then GAMEHUB_HERMES_BIN="$(winpath "$cand")"; break; fi
  done
fi
if [ -z "${GAMEHUB_HERMES_BIN:-}" ]; then
  echo "ВНИМАНИЕ: hermes не найден — витрина запустится, но чат с ИИ работать не будет."
  echo "          задай путь: GAMEHUB_HERMES_BIN=/путь/к/hermes bash hub/run_local.sh"
  GAMEHUB_HERMES_BIN="hermes"
fi

export GAMEHUB_GAMES_DIR="$(winpath "$LOCAL/games")"
export GAMEHUB_DATA_DIR="$(winpath "$LOCAL/gamedata")"
export GAMEHUB_TEMPLATE_DIR="$(winpath "$LOCAL/template")"
export GAMEHUB_AUTH_FILE="$AUTH_JSON"
export GAMEHUB_HERMES_BIN
export GAMEHUB_HERMES_HOME="${GAMEHUB_HERMES_HOME:-}"
export GAMEHUB_COOKIE_SECURE=0

echo
echo "  Витрина: http://$ADDR:$PORT/"
echo "  Логин:   $LOGIN_USER"
echo "  Пароль:  $LOGIN_PASS   (hub/local/auth.json.password.txt)"
echo "  Игры:    $LOCAL/games"
echo "  Стоп:    Ctrl+C"
echo
cd "$ROOT/hub"
exec "$PYBIN" -m uvicorn app:app --host "$ADDR" --port "$PORT"
