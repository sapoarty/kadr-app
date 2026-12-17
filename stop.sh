#!/bin/zsh
# Останавливает страницу сортировки и модель, если она работает.
here=${0:A:h}
stopped=0
pkill -f "sorter.py --port" && stopped=1
# Модель и связь с iPhone запущены страницей, но при её остановке могут остаться работать.
pkill -f "$here/bin/llama-server" && stopped=1
pkill -f "$here/iphone_bridge" && stopped=1
# Модель посреди ответа может не завершиться по обычному сигналу.
for i in {1..10}; do
  pgrep -f "$here/bin/llama-server" > /dev/null || break
  sleep 0.5
done
pkill -9 -f "$here/bin/llama-server"
(( stopped )) && echo "Остановлено." || echo "Не было запущено."
