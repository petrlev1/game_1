#!/bin/bash
# Локальная копия созданных на сервере игр: /srv/games/<id> -> <repo>/games/<id>/
# Плюс история чата: /srv/gamedata/<id>.json -> <repo>/games/<id>/meta.json
# Если рядом есть локальная витрина (hub/local), игры дублируются и туда — их видит
# локальный запуск (hub/run_local.sh): hub/local/games/<id>/ и hub/local/gamedata/<id>.json.
# Папка games/ и hub/local/ в git не попадают (.gitignore).
# Запуск: bash hub/sync_games.sh [--prune]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${HOST:-cheba}"
DEST="$ROOT/games"
LOCAL_HUB="$ROOT/hub/local"
PRUNE=0
[ "${1:-}" = "--prune" ] && PRUNE=1

winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

mkdir -p "$DEST"
IDS="$(ssh -o BatchMode=yes "$HOST" 'ls -1 /srv/games 2>/dev/null || true')"

if [ -z "$IDS" ]; then
  echo "на сервере нет созданных игр"
else
  for id in $IDS; do
    mkdir -p "$DEST/$id"
    ssh -o BatchMode=yes "$HOST" "tar -C /srv/games/$id -czf - ." | tar -xzf - -C "$DEST/$id"
    scp -o BatchMode=yes -q "$HOST:/srv/gamedata/$id.json" "$DEST/$id/meta.json" 2>/dev/null || true
    echo "  $id -> games/$id ($(ls -1 "$DEST/$id" | wc -l | tr -d ' ') файл.)"

    # дублируем в локальную витрину, чтобы игра была видна в hub/run_local.sh
    if [ -d "$LOCAL_HUB" ]; then
      mkdir -p "$LOCAL_HUB/games" "$LOCAL_HUB/gamedata"
      rm -rf "$LOCAL_HUB/games/$id"
      cp -r "$DEST/$id" "$LOCAL_HUB/games/$id"
      rm -f "$LOCAL_HUB/games/$id/meta.json"
      if [ -f "$DEST/$id/meta.json" ]; then
        # session_id — сессия ассистента на сервере; локально начинаем свою
        python3 - "$(winpath "$DEST/$id/meta.json")" "$(winpath "$LOCAL_HUB/gamedata/$id.json")" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
m["session_id"] = None
m["session"] = None
json.dump(m, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
PY
      fi
      echo "      + hub/local (локальная витрина)"
    fi
  done
fi

if [ "$PRUNE" = "1" ]; then
  # чистим только зеркало games/; в hub/local ничего не удаляем (там могут быть свои игры)
  for d in "$DEST"/*/; do
    [ -d "$d" ] || continue
    id="$(basename "$d")"
    case " $IDS " in
      *" $id "*) ;;
      *) rm -rf "$d"; echo "  удалена локальная копия $id (на сервере её нет)" ;;
    esac
  done
fi

# лог правок с сервера (если он уже есть) — копия в games/edits.jsonl, для локального просмотра
if scp -o BatchMode=yes -q "$HOST:/srv/gamedata/logs/edits.jsonl" "$DEST/edits.jsonl" 2>/dev/null; then
  echo "  лог правок -> games/edits.jsonl ($(wc -l < "$DEST/edits.jsonl" | tr -d ' ') строк)"
fi

echo "готово: $DEST"
