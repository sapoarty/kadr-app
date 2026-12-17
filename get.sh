#!/bin/zsh
# Установка одной командой из Терминала: скачивает «Кадр» без браузера и запускает установщик.
set -e
folder=$(mktemp -d)
echo "Скачиваю «Кадр»…"
curl -fsSL --retry 3 -o "$folder/kadr.zip" "https://github.com/sapoarty/kadr-app/archive/refs/heads/main.zip"
ditto -x -k "$folder/kadr.zip" "$folder/src"
KADR_NO_PAUSE=1 zsh "$(echo "$folder"/src/*/)Установить Кадр.command"
rm -rf "$folder"
