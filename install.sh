#!/bin/zsh
# Установка: проверяет Mac, собирает анализатор, скачивает модель и создаёт значок.
set -e
cd "$(dirname "$0")"
APP_DIR="${KADR_APP_DIR:-$HOME/Applications}"
LLAMA_TAG="b12110"
LLAMA_SHA="4f5b8de12e0b9516658ca6a5764c6ffb3d7c659c3dd538556b1413c7b4050662"
COMPOSITION_TAG="composition-model-1"
COMPOSITION_FILE="kadr-composition-model-1.zip"
COMPOSITION_SHA="10413a30e9ef82e6fbc80b7d1607a670d8761b32bf8638991082f1f1161b50a8"
say_step() { print -P "\n%B$1%b" }

[ "$(uname -m)" = "arm64" ] || { echo "Нужен Mac на Apple Silicon (M1 или новее)."; exit 1 }
major=$(sw_vers -productVersion | cut -d. -f1)
[ "$major" -ge 15 ] || echo "Внимание: на macOS старше 15 нет оценки эстетики, отбор будет хуже."
memory=$(( $(sysctl -n hw.memsize) / 1073741824 ))
[ "$memory" -ge 16 ] || echo "Внимание: $memory ГБ памяти. На Mac с 8 ГБ работа не проверялась и может быть медленной."
free=$(( $(df -k . | tail -1 | awk '{print $4}') / 1048576 ))
[ "$free" -ge 6 ] || { echo "Нужно минимум 6 ГБ свободного места, сейчас $free ГБ."; exit 1 }

if ! xcode-select -p >/dev/null 2>&1; then
  echo "Нужны инструменты разработчика Apple (это системный компонент, он нужен один раз)."
  echo "Нажмите «Установить» в появившемся окне и дождитесь окончания: установка продолжится сама."
  xcode-select --install >/dev/null 2>&1 || true
  for _ in {1..360}; do
    xcode-select -p >/dev/null 2>&1 && break
    sleep 5
  done
  xcode-select -p >/dev/null 2>&1 || { echo "Инструменты разработчика не установились. Запустите установку ещё раз."; exit 1 }
fi

say_step "1 из 5. Собираю анализатор"
./build.sh

say_step "2 из 5. Скачиваю движок модели (17 МБ)"
if [ ! -x bin/llama-server ] || [ "$(cat bin/.version 2>/dev/null)" != "$LLAMA_TAG" ]; then
  archive=$(mktemp -t llama)
  curl -fL --progress-bar --retry 5 --retry-all-errors -C - -o "$archive" "https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_TAG/llama-$LLAMA_TAG-bin-macos-arm64.tar.gz"
  echo "$LLAMA_SHA  $archive" | shasum -a 256 -c - >/dev/null || { echo "Контрольная сумма не совпала, файл не использован."; rm -f "$archive"; exit 1 }
  rm -rf bin
  mkdir bin
  tar -xzf "$archive" -C bin --strip-components=1
  rm -f "$archive"
  echo "$LLAMA_TAG" > bin/.version
fi

say_step "3 из 5. Скачиваю модель (3,4 ГБ) и базу городов (11 МБ)"
/usr/bin/python3 -c "import local_model, sort_folders; local_model.model_files(progress=True); sort_folders.ensure_db()"

say_step "4 из 5. Скачиваю нейросеть композиции (67 МБ)"
# Без неё приложение работает, поэтому неудача здесь не прерывает установку.
if [ ! -d models/composition.mlmodelc ] || [ "$(cat models/composition.version 2>/dev/null)" != "$COMPOSITION_TAG" ]; then
  folder=$(mktemp -d)
  curl -fsL --retry 3 -o "$folder/$COMPOSITION_FILE" "https://github.com/sapoarty/kadr-app/releases/download/$COMPOSITION_TAG/$COMPOSITION_FILE" 2>/dev/null || true
  if [ -f "$folder/$COMPOSITION_FILE" ] && echo "$COMPOSITION_SHA  $folder/$COMPOSITION_FILE" | shasum -a 256 -c - >/dev/null 2>&1; then
    mkdir -p models
    rm -rf models/composition.mlmodelc
    ditto -x -k "$folder/$COMPOSITION_FILE" models
    echo "$COMPOSITION_TAG" > models/composition.version
  else
    echo "Не получилось скачать нейросеть композиции: приложение работает, но оценки композиции не будет. Запустите установку ещё раз при подключении к интернету."
  fi
  rm -rf "${folder:?}"
fi

say_step "5 из 5. Создаю значок"
mkdir -p "$APP_DIR"
osacompile -o "$APP_DIR/Кадр.app" -e "do shell script quoted form of \"$PWD/start.sh\""

rm -rf __pycache__
print -P "\n%BГотово.%b Значок «Кадр» лежит в папке $APP_DIR."
[ "$1" = "--no-start" ] || ./start.sh
