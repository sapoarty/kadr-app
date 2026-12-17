#!/bin/zsh
# Запускает страницу сортировки, если она ещё не запущена, и открывает её.
cd "$(dirname "$0")"
PORT="${KADR_PORT:-8795}"
URL="http://127.0.0.1:$PORT/"
if ! curl -s -o /dev/null --max-time 1 "$URL"; then
  mkdir -p runs
  nohup /usr/bin/python3 sorter.py --port "$PORT" --no-open > runs/server.log 2>&1 &
  disown
  for _ in {1..40}; do
    curl -s -o /dev/null --max-time 1 "$URL" && break
    sleep 0.25
  done
fi
[ -n "$KADR_NO_OPEN" ] || open "$URL"
