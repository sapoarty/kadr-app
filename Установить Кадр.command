#!/bin/zsh
# Двойной щелчок: ставит или обновляет «Кадр» в папке ~/Kadr и запускает его.
src=${0:A:h}
dest="$HOME/Kadr"
echo "Устанавливаю «Кадр». Это займёт несколько минут, окно можно не трогать."
xattr -dr com.apple.quarantine "$src" 2>/dev/null
if [ "$src" != "$dest" ]; then
  mkdir -p "$dest"
  # Код обновляется, а модель, прошлые разборы и ваши поправки остаются на месте.
  /usr/bin/rsync -a --exclude '.git' --exclude '/runs' --exclude '/models' --exclude '/bin' --exclude '/data' \
    --exclude '/out' --exclude '/records' --exclude '/corrections.json' --exclude '/decisions.json' "$src/" "$dest/"
fi
"$dest/install.sh"
code=$?
if [ $code -ne 0 ]; then
  echo
  echo "Установка не завершилась. Прочитайте сообщение выше, исправьте причину и запустите этот файл ещё раз."
  [ -n "$KADR_NO_PAUSE" ] || read -k 1 "?Нажмите любую клавишу, чтобы закрыть окно."
  exit $code
fi
echo
echo "Готово. Это окно можно закрыть."
