#!/bin/bash
# Деплой хаба на Чебу: заливает hub/ и базовую игру, затем запускает deploy_hub.sh под sudo.
# Пароль sudo спрашивается интерактивно. Запуск из любой папки: bash hub/deploy.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${HOST:-cheba}"

echo "== upload -> $HOST =="
ssh -o BatchMode=yes "$HOST" "mkdir -p ~/gamehub/web ~/gamehub/game"
scp -o BatchMode=yes -q "$ROOT/hub/app.py" "$ROOT/hub/deploy_hub.sh" "$HOST:~/gamehub/"
scp -o BatchMode=yes -q "$ROOT/hub/web/hub.html" "$ROOT/hub/web/game.html" "$HOST:~/gamehub/web/"
scp -o BatchMode=yes -q "$ROOT/index.html" "$ROOT/three.min.js" "$ROOT/hub/AGENTS.md" "$HOST:~/gamehub/game/"

echo "== remote deploy (sudo) =="
ssh -t "$HOST" "sudo bash /home/cheba/gamehub/deploy_hub.sh"

if [ "${NO_SYNC:-0}" != "1" ]; then
  echo "== локальная копия созданных игр =="
  bash "$ROOT/hub/sync_games.sh"
fi
