#!/usr/bin/env python3
"""Build short "what and why" records for screens worth keeping as text. Nothing leaves this computer."""
import argparse, base64, csv, json, re, signal, sys, time
from pathlib import Path
from categories import NOTE_KINDS
from local_model import chat, local_server
from note_cleaning import clean_record

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
ap.add_argument("--port", type=int, default=8793)
ap.add_argument("--force", action="store_true")
ap.add_argument("--category", action="append", help="только эти категории")
ap.add_argument("--ids", help="файл JSON со списком снимков, только для них")
ap.add_argument("--kept-only", action="store_true", help="не делать записи для файлов, предложенных к удалению")
ap.add_argument("--store", help="файл записей, по умолчанию records/notes.jsonl")
opt = ap.parse_args()
out = Path(opt.out)
store = Path(opt.store) if opt.store else Path(__file__).parent / "records" / "notes.jsonl"
store.parent.mkdir(parents=True, exist_ok=True)

# Текст и ссылки берём из распознавания Apple: модель, пересказывая текст, зацикливалась и выдумывала.
SCHEMA = {"type": "object", "properties": {
    "what": {"type": "string", "maxLength": 200},
    "why": {"type": "string", "maxLength": 320},
    "key_points": {"type": "array", "items": {"type": "string", "maxLength": 220}, "maxItems": 5},
    "tags": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 8},
}, "required": ["what", "why", "key_points", "tags"]}
ATTEMPTS = 2


def system(kind):
    return f"""Сделай короткую запись по скриншоту, чтобы сам скриншот можно было удалить. Это материал вида «{kind['title']}».
what: {kind['what']}. Конкретное название, автор или источник, если видны. Без слов вроде «скриншот» и «на экране».
why: {kind['why']}. Одно предложение по сути темы, исходя из содержания.
key_points: до 5 главных мыслей или фактов из самого материала. Пустой список, если их нет.
tags: 3-8 тегов для поиска по-русски: тема, предметная область, названия и имена собственные. Одно-два слова в теге. Без общих слов вроде «скриншот», «фото», «текст».
Строго не включай ни в одно поле: кнопки и действия приложения («Отправить в чат», «Поделиться», «Ответить», «Подписаться», «Сохранить»), меню, вкладки, статус-бар и время телефона, счётчики лайков и просмотров, рекламу, имена аккаунтов, если они не автор материала.
Не давай советов, что нажать или сделать. Не додумывай того, чего нет на изображении. Пиши по-русски, названия сохраняй как в оригинале.
Ответь только JSON."""


def ask(r, kind):
    """Повторяем при сбое: ответ изредка обрывается, а второй запрос обычно проходит."""
    for attempt in range(ATTEMPTS):
        try:
            return ask_once(r, kind, attempt)
        except ValueError:
            if attempt == ATTEMPTS - 1:
                raise


def ask_once(r, kind, seed):
    image = base64.b64encode((out / (r.get("large") or r["thumb"])).read_bytes()).decode()
    return chat(opt.port, {"messages": [
        {"role": "system", "content": system(kind)},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
            {"type": "text", "text": "Текст, распознанный системой, может содержать ошибки и элементы интерфейса:\n" + (r.get("text") or "нет")[:6000]},
        ]}],
        "temperature": 0.1, "seed": seed + 1, "max_tokens": 700,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "note", "schema": SCHEMA}},
    })


def is_screen(r):
    return r["screenshot"] or any(label == "screenshot" and conf >= 0.5 for label, conf in r.get("labels") or [])


rows = {r["id"]: r for r in map(json.loads, (out / "results.jsonl").read_text().splitlines())}
with (out / "categories.csv").open(encoding="utf-8") as f:
    wanted = [(r["file"], r["category"]) for r in csv.DictReader(f) if r["category"] in NOTE_KINDS and (not opt.category or r["category"] in opt.category) and not (opt.kept_only and r["verdict"] == "reject")]
if opt.ids:
    chosen = set(json.loads(Path(opt.ids).read_text(encoding="utf-8")))
    wanted = [item for item in wanted if item[0] in chosen]
done = set()
if store.exists() and not opt.force:
    done = {(d["id"], d["category"]) for d in map(json.loads, store.read_text(encoding="utf-8").splitlines())}
todo = [item for item in wanted if item not in done]
if not todo:
    print("Новых записей нет")
    raise SystemExit
# При остановке нужно завершить и модель: finally в local_server сработает только так.
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
errors = 0
with local_server(opt.port, ctx=8192), store.open("a", encoding="utf-8") as f:
    store.chmod(0o600)
    for name, category in todo:
        start = time.time()
        try:
            answer = ask(rows[name], NOTE_KINDS[category])
        except Exception as exc:
            errors += 1
            print(f"{name}: ошибка {type(exc).__name__}", flush=True)
            continue
        f.write(json.dumps(clean_record({"id": name, "category": category, "ocr_text": rows[name].get("text") or "", **answer}, screen=is_screen(rows[name])), ensure_ascii=False) + "\n")
        f.flush()
        print(f"{name}: {time.time() - start:.0f}с", flush=True)
print(f"Готово: записей {len(todo) - errors}, ошибок {errors}")
