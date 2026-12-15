#!/bin/bash
# Локальная копия созданных на сервере игр: /srv/games/<id> -> <repo>/games/<id>/
# Плюс история чата: /srv/gamedata/<id>.json -> <repo>/games/<id>/meta.json
# Папка games/ в git не попадает (.gitignore). Запуск: bash hub/sync_games.sh [--prune]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST="${HOST:-cheba}"
DEST="$ROOT/games"
PRUNE=0
[ "${1:-}" = "--prune" ] && PRUNE=1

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
  done
fi

if [ "$PRUNE" = "1" ]; then
  for d in "$DEST"/*/; do
    [ -d "$d" ] || continue
    id="$(basename "$d")"
    case " $IDS " in
      *" $id "*) ;;
      *) rm -rf "$d"; echo "  удалена локальная копия $id (на сервере её нет)" ;;
    esac
  done
fi

echo "готово: $DEST"
