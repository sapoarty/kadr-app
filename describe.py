#!/usr/bin/env python3
"""Classify and describe analyzed images with a local vision model. Nothing leaves 127.0.0.1."""
import argparse, base64, json, math, re, signal, struct, subprocess, sys, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from local_model import DEFAULT_CTX, LLAMA_SERVER, model_files
import categories as cat
from categories import MANUAL_CATEGORY

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
ap.add_argument("--only", help="обработать только файлы, в имени которых есть эта строка")
ap.add_argument("--force", action="store_true", help="не использовать уже готовые ответы")
ap.add_argument("--port", type=int, default=8791)
ap.add_argument("--progress", action="store_true", help="записывать ответ модели по мере появления для живой страницы")
ap.add_argument("--parallel", type=int, default=1, help="сколько снимков разбирать одновременно")
ap.add_argument("--image-max-tokens", type=int, help="ограничить размер изображения для модели")
ap.add_argument("--model", help="файл модели, по умолчанию Qwen3.5 4B")
ap.add_argument("--mmproj", help="файл проектора изображений для --model")
ap.add_argument("--ctx", type=int, default=DEFAULT_CTX, help="размер контекста модели")
ap.add_argument("--no-follow", action="store_true", help="спрашивать модель и о кадрах, снятых там же и тогда же")
ap.add_argument("--no-pairs", action="store_true", help="не сравнивать соседние кадры")
ap.add_argument("--external-model", help="использовать уже запущенный сервер с этой моделью вместо llama-server")
opt = ap.parse_args()
out = Path(opt.out)
store = out / "llm.jsonl"

if opt.model:
    models, mmproj = [opt.model], opt.mmproj
elif opt.external_model:
    models, mmproj = [], None
else:
    weights, mmproj = model_files()
    models = [weights]

PROMPT_VERSION = 4
# Ответы этой и более новых версий не переспрашиваются: прошлая раскладка переводится в новые категории по таблице,
# иначе обновление заставило бы заново разбирать тысячи уже подтверждённых снимков iPhone.
COMPATIBLE_VERSION = 3


def schema_for(screen):
    # Сначала описание, затем выводы: так живая страница показывает ход рассуждения.
    extra = {"topic": {"type": "string", "enum": list(cat.TOPICS)}} if screen else {"worth": {"type": "string", "enum": ["обычное", "примечательное"]}, "worth_reason": {"type": "string"}}
    fields = {"description": {"type": "string"}, "kind": {"type": "string", "enum": cat.SCREEN_KINDS if screen else cat.PHOTO_KINDS},
              **extra, "reason": {"type": "string"}, "confidence": {"type": "number"}}
    return {"type": "object", "properties": fields, "required": list(fields)}


def options(values):
    return "\n".join(f"- {v}" for v in values)


SYSTEM = f"""Ты помогаешь разобрать личную галерею. Опиши снимок и определи, что на нём.
kind, одно из:
{options(cat.PHOTO_KINDS)}
Правила:
- Сначала смотри на само изображение, метаданные и текст только помогают.
- Если в кадре человек и он важен для снимка, это «люди», даже на фоне пейзажа.
- Уличное фото с вывеской, дорожным знаком или рекламой это «пейзаж, город или архитектура».
- «картинка из интернета» только для того, что создано не камерой автора: мем, открытка, рекламный баннер, схема. Отсутствие данных камеры само по себе ничего не значит: мессенджеры удаляют метаданные.
- Рентген, УЗИ, МРТ, бланк анализов, заключение или рецепт врача это «медицинский снимок или результат», а не «документ», даже если снят с экрана монитора или прислан без данных камеры.
- Постер или обложка это «постер или обложка», а не мем и не «картинка из интернета». Афиша на улице, снятая на фоне города, остаётся уличным фото.
- «случайный или неудачный кадр» это снимок, который явно сделан по ошибке или ничего не показывает.
- description: одно короткое предложение по-русски о том, что на изображении. Не повторяй пароли, номера карт и коды.
- worth: стоит ли хранить снимок ради содержания, даже если он неэстетичен.
  «примечательное»: через год будет любопытно это увидеть: непривычная еда или предмет, красивое растение, животное, необычное место или ситуация.
  «обычное»: заурядный бытовой кадр, каких у человека сотни: типовой напиток или блюдо, обычный предмет, товар на полке.
  Большинство бытовых кадров обычные.
- worth_reason и reason: коротко, на чём основан выбор.
- confidence: от 0 до 1.
Ответь только JSON."""
SCREEN_SYSTEM = f"""Ты помогаешь разобрать скриншоты из личной галереи. Отдельно определи, что это за экран, и о чём его содержимое.
kind, что это за экран:
{options(cat.SCREEN_KINDS)}
topic, о чём содержимое:
{options(cat.TOPICS)}
Правила:
- topic определяй по тому, ради чего сделан скрин: что названо крупными буквами, в подписи или в комментариях. Название приложения (Instagram, YouTube, Threads, Telegram) темой не является.
- Если пост, видео или комментарии про фильм, сериал, книгу или музыку, topic «{cat.TOPIC_WATCH}».
- Если рекомендуют вещь, называют артикул, цену или магазин, topic «{cat.TOPIC_GOODS}». Если приложение, нейросеть, сервис, сайт, лайфхак или вакансию, topic «{cat.TOPIC_USEFUL}».
- Кафе, адрес, парк, город, карта, билеты в поездку: «{cat.TOPIC_PLACE}».
- «{cat.TOPIC_TALK}» только для настоящей личной переписки автора, а не комментариев незнакомых людей.
- «{cat.TOPIC_SECRET}» только если на экране действительно виден сам пароль, код, номер карты или паспорта. Остаток на счёте, расходы и цены секретом не являются.
- «{cat.TOPIC_MEDICAL}» только для медицинских записей самого автора или близких: бланк анализов, заключение, снимок, назначение. Советы, статьи и ролики про здоровье это «{cat.TOPIC_USEFUL}».
- «{cat.TOPIC_NONE}» если по скрину нельзя понять, что в нём стоило сохранить: рабочий стол, пустой экран, кадр видео без названия и подписи.
- description: одно короткое предложение по-русски: источник и суть, с названиями, чтобы решить, что делать, не открывая. Не повторяй пароли, номера карт и коды.
- reason: коротко, на чём основан выбор.
- confidence: от 0 до 1.
Ответь только JSON."""
# Модель плохо судит о ценности снимка, но её разногласия полезны. Перед предложением удалить задаём
# один вопрос разными словами: удаление только если все ответы сошлись на заурядном сюжете.
SUBJECTS = ["напиток", "обычная еда", "необычная или незнакомая еда", "морепродукты", "растение или цветок", "животное",
            "необычный предмет", "обычный предмет", "место или вид", "текст или документ", "другое"]
ORDINARY_SUBJECTS = {"напиток", "обычная еда", "обычный предмет"}
SUBJECT_PROMPTS = (
    "Посмотри на снимок и определи, что на нём главное. Выбери один вариант из списка.",
    "Определи главный объект этого снимка из галереи и выбери подходящий вариант из списка.",
    "Что изображено на снимке в первую очередь? Выбери ровно один вариант списка. Морепродукты и незнакомая еда, в том числе в банке, это не обычная еда.",
)
SUBJECT_TEMPERATURES = (0, 0.1)
DELETE_BELOW = 0.4
CHAT_TOPICS = {
    "фильм или видео": cat.WATCH,
    "книга или статья": cat.WATCH,
    "обучение": cat.USEFUL,
    "программа или сервис": cat.USEFUL,
    "место или поездка": cat.SHOP,
    "товар или покупка": cat.SHOP,
}
CHAT_SCHEMA = {"type": "object", "properties": {
    "kept_for": {"type": "string", "enum": ["само общение", *CHAT_TOPICS]},
    "reason": {"type": "string"},
}, "required": ["kept_for", "reason"]}
CHAT_SYSTEM = """Это скриншот переписки. Люди редко сохраняют переписку ради самой переписки, чаще ради того, что в ней прислали или посоветовали.
Реши, ради чего сохранён скрин.
Если в сообщениях называют, советуют или обсуждают конкретный фильм, сериал, видео, книгу, статью, курс, программу, сервис, место или товар, выбери эту тему, даже если это выглядит как обычный диалог.
Выбирай «само общение» только если никакой такой конкретной вещи нет и важен сам разговор: договорённости, чувства, личные новости.
Иногда это не переписка, а рилс или другое видео с кнопкой пересылки. Тогда выбирай по тому, о чём ролик: ролик о программе, деньгах, здоровье или технике это не «фильм или видео».
reason: коротко, что именно упомянуто. Ответь только JSON."""
PAIR_SCHEMA = {"type": "object", "properties": {"same": {"type": "boolean"}, "reason": {"type": "string"}}, "required": ["same", "reason"]}
PAIR_SYSTEM = """Перед тобой два снимка из личной галереи, снятые рядом по времени или с соседними номерами файлов.
Реши, нужно ли автору сравнивать их друг с другом и выбирать лучшие. same=true, если у них один предмет или одна тема: один закат или небо с одной прогулки, одно место, один человек или животное в одной ситуации, один документ, блюдо или вещь, даже если ракурс, кадрирование или цвет заметно отличаются.
same=false, если снимки про разное и один не заменяет другой, например разные страницы с разным содержанием или разные места.
reason: коротко по-русски. Ответь только JSON."""


def is_screen(r):
    return r["screenshot"] or any(label == "screenshot" and conf >= 0.5 for label, conf in r.get("labels") or [])


def context(r):
    text = (r.get("text") or "").strip()[:1500]
    labels = ", ".join(l for l, c in (r.get("labels") or []) if c >= 0.3)
    return (f"Имя файла: {r['filename']}\nСкрин по метаданным: {'да' if r['screenshot'] else 'нет'}\n"
            f"Камера: {r.get('make') or 'нет данных'} {r.get('model') or ''}\nРазмер: {r.get('width')}x{r.get('height')}, {round(r.get('file_size', 0) / 1024)} КБ\n"
            f"Дата съёмки в метаданных: {'есть' if r.get('date_source') == 'exif' else 'нет'}\nGPS: {'есть' if 'lat' in r else 'нет'}\n"
            f"Лиц найдено: {len(r.get('faces') or [])}\nМетки классификатора: {labels or 'нет'}\n"
            f"Эстетика от -1 до 1: {r.get('aesthetics')}\nРаспознанный текст:\n{text or 'нет'}")


def post(payload):
    if opt.external_model:
        payload = {"model": opt.external_model, **payload}
    req = urllib.request.Request(f"http://127.0.0.1:{opt.port}/v1/chat/completions", json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.load(resp)


def message_text(data):
    message = data["choices"][0]["message"]
    return message.get("content") or message.get("reasoning_content") or message.get("reasoning") or ""


progress_lock = threading.Lock()
progress = {}
timings_lock = threading.Lock()


def write_progress():
    if not opt.progress:
        return
    target = out / "live_progress.json"
    with progress_lock:
        data = json.dumps(progress, ensure_ascii=False)
        temp = target.with_suffix(".tmp")
        temp.write_text(data, encoding="utf-8")
        temp.replace(target)


class UserDecided(Exception):
    pass


control_state = {"mtime": None, "decisions": {}}


def user_decision(item_id):
    """Решение пользователя со страницы: модель сразу бросает этот снимок."""
    path = out / "control.json"
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None
    if mtime != control_state["mtime"]:
        control_state["mtime"] = mtime
        try:
            control_state["decisions"] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return control_state["decisions"].get(item_id)


def post_stream(payload, item_id):
    """Ответ модели по частям: страница видит его сразу, а не после окончания."""
    req = urllib.request.Request(f"http://127.0.0.1:{opt.port}/v1/chat/completions", json.dumps({**payload, "stream": True}).encode(), {"Content-Type": "application/json"})
    text, timings, last, began = "", None, 0, time.time()
    progress[item_id] = ""
    write_progress()
    with urllib.request.urlopen(req, timeout=600) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            if user_decision(item_id):
                raise UserDecided()
            chunk = json.loads(line[6:])
            timings = chunk.get("timings") or timings
            choices = chunk.get("choices") or []
            delta = choices[0].get("delta", {}) if choices else {}
            # LM Studio может отдавать ответ в поле рассуждений, если шаблон модели включает его.
            piece = delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning") or ""
            text += piece
            if piece and time.time() - last > 0.12:
                last = time.time()
                progress[item_id] = text
                write_progress()
    progress[item_id] = text
    write_progress()
    with timings_lock, (out / "timings.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": item_id, "wall": round(time.time() - began, 2), **(timings or {})}) + "\n")
    return text


def to_url(r):
    return "data:image/jpeg;base64," + base64.b64encode((out / r["thumb"]).read_bytes()).decode()


def ask_pair(a, b):
    data = post({"messages": [
        {"role": "system", "content": PAIR_SYSTEM},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": to_url(a)}},
            {"type": "image_url", "image_url": {"url": to_url(b)}},
            {"type": "text", "text": f"Снимок 1: {a['filename']}, {answers[a['id']]['description']}\nСнимок 2: {b['filename']}, {answers[b['id']]['description']}\nМежду ними секунд: {round(abs(a['date'] - b['date']))}"},
        ]}],
        "temperature": 0.1, "max_tokens": 200,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "pair", "schema": PAIR_SCHEMA}},
    })
    return json.loads(re.sub(r"^.*</think>", "", message_text(data), flags=re.S))


def file_number(r):
    m = re.match(r"^(.*?)(\d+)\.\w+$", Path(r["filename"]).name)
    return (m.group(1).lower(), int(m.group(2))) if m else None


def neighbours(items):
    """Кандидаты на одну серию: рядом по времени или по номеру файла."""
    found = set()
    ordered = sorted(items, key=lambda r: r["date"])
    for a, b in zip(ordered, ordered[1:]):
        if b["date"] - a["date"] <= MAX_PAIR_GAP:
            found.add((a["id"], b["id"]))
    numbered = sorted((x for x in items if file_number(x)), key=file_number)
    for a, b in zip(numbered, numbered[1:]):
        na, nb = file_number(a), file_number(b)
        if na[0] == nb[0] and nb[1] - na[1] <= MAX_NUMBER_GAP and abs(a["date"] - b["date"]) <= MAX_NUMBERED_GAP:
            found.add((a["id"], b["id"]))
    return sorted(found)


def needs_value_check(r, answer):
    aesthetics = r.get("aesthetics")
    return (answer.get("worth") == "обычное" and "subject_check" not in answer and not r.get("faces")
            and aesthetics is not None and aesthetics < DELETE_BELOW and answer["category"] == cat.PHOTOS)


def ask_subject(r, prompt, temperature):
    schema = {"type": "object", "properties": {"object": {"type": "string"}, "subject": {"type": "string", "enum": SUBJECTS}}, "required": ["object", "subject"]}
    data = post({"messages": [
        {"role": "system", "content": prompt + " Текстовое поле до 10 слов. Ответь только JSON."},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": to_url(r)}}, {"type": "text", "text": "Реши по изображению."}]}],
        "temperature": temperature, "seed": 1, "max_tokens": 250,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "subject", "schema": schema}},
    })
    return json.loads(re.sub(r"^.*</think>", "", message_text(data), flags=re.S))["subject"]


def check_value(r, answer):
    """Снимок остаётся обычным, только если все ответы единодушно называют заурядный сюжет."""
    votes = [ask_subject(r, prompt, t) for prompt in SUBJECT_PROMPTS for t in SUBJECT_TEMPERATURES]
    answer = {**answer, "subject_check": votes}
    if not all(v in ORDINARY_SUBJECTS for v in votes):
        answer.update(worth="примечательное", worth_reason="модель не уверена, что сюжет заурядный, поэтому снимок оставлен")
    return answer


def ask_chat(r):
    data = post({"messages": [
        {"role": "system", "content": CHAT_SYSTEM},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": to_url(r)}},
            {"type": "text", "text": "Распознанный текст:\n" + (r.get("text") or "нет")[:4000]},
        ]}],
        "temperature": 0.1, "max_tokens": 200,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "chat", "schema": CHAT_SCHEMA}},
    })
    return json.loads(re.sub(r"^.*</think>", "", message_text(data), flags=re.S))


def ask(r):
    screen = is_screen(r)
    image = base64.b64encode((out / r["thumb"]).read_bytes()).decode()
    text = post_stream({**({"model": opt.external_model} if opt.external_model else {}), "messages": [
        {"role": "system", "content": SCREEN_SYSTEM if screen else SYSTEM},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
            {"type": "text", "text": context(r)},
        ]}],
        "temperature": 0.1, "max_tokens": 400,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "triage", "schema": schema_for(screen)}},
    }, r["id"])
    answer = json.loads(re.sub(r"^.*</think>", "", text, flags=re.S))
    if answer.get("kind") not in (cat.SCREEN_KINDS if screen else cat.PHOTO_KINDS):
        raise ValueError("unknown kind")
    # Предложение удалить не сохраняется: отчёт выводит его из вида и темы по текущим правилам.
    return {**answer, "category": cat.classify(screen, answer)[0]}


rows = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines() if l.strip()]
done = {}
if store.exists() and not opt.force:
    done = {d["id"]: d for d in map(json.loads, store.read_text().splitlines()) if "error" not in d}
def outdated(r):
    stored = done.get(r["id"])
    if not stored:
        return True
    return stored.get("v", 0) < COMPATIBLE_VERSION


todo = [r for r in rows if outdated(r) and (not opt.only or opt.only in r["id"])]

# Кадр той же сцены, снятый рядом и сразу после уже разобранного, получает его ответ без модели.
FOLLOW_SECONDS, FOLLOW_METERS, FOLLOW_DIST, FOLLOW_LABELS = 120, 100, 0.6, 0.5
FOLLOW_CATEGORIES = {cat.PHOTOS}
PEOPLE_LABELS = {"people", "adult", "child", "baby", "teen", "portrait", "selfie"}
rows_by_id = {r["id"]: r for r in rows}


def vec(r):
    raw = base64.b64decode(r["feature"])
    return struct.unpack(f"{len(raw) // 8}d", raw) if r.get("feature_type") == 2 else struct.unpack(f"{len(raw) // 4}f", raw)


def has_people(r):
    return bool(r.get("faces")) or any(label in PEOPLE_LABELS and conf >= 0.3 for label, conf in r.get("labels") or [])


def same_scene(a, b):
    if is_screen(a) or is_screen(b) or a.get("date_source") != "exif" or b.get("date_source") != "exif":
        return False
    if abs(a["date"] - b["date"]) > FOLLOW_SECONDS or "lat" not in a or "lat" not in b:
        return False
    p1, p2, dl = math.radians(a["lat"]), math.radians(b["lat"]), math.radians(b["lon"] - a["lon"])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    if 6371000 * 2 * math.asin(min(1, math.sqrt(h))) > FOLLOW_METERS:
        return False
    # Кадры с людьми смотрит модель: чувствительность может меняться от кадра к кадру даже в одной серии.
    if not a.get("feature") or not b.get("feature") or has_people(a) or has_people(b):
        return False
    va, vb = vec(a), vec(b)
    if len(va) != len(vb) or math.sqrt(sum((x - y) ** 2 for x, y in zip(va, vb))) > FOLLOW_DIST:
        return False
    la = {label for label, conf in a.get("labels") or [] if conf >= 0.3}
    lb = {label for label, conf in b.get("labels") or [] if conf >= 0.3}
    return len(la & lb) / max(1, len(la | lb)) >= FOLLOW_LABELS


def visual_dist(a, b):
    if not a.get("feature") or not b.get("feature"):
        return math.inf
    va, vb = vec(a), vec(b)
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(va, vb))) if len(va) == len(vb) else math.inf


def meters(a, b):
    if "lat" not in a or "lat" not in b:
        return 0
    p1, p2, dl = math.radians(a["lat"]), math.radians(b["lat"]), math.radians(b["lon"] - a["lon"])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(h)))


def label_share(a, b):
    la = {label for label, conf in a.get("labels") or [] if conf >= 0.3}
    lb = {label for label, conf in b.get("labels") or [] if conf >= 0.3}
    return len(la & lb) / max(1, len(la | lb))


# Пороги build_report.py по умолчанию: такие пары он объединяет без модели или не примет её ответ.
SERIES_GAP, SERIES_DIST, SERIES_METERS, FAR_LABELS, FAR_DIST = 300, 0.6, 300, 0.2, 0.9


def pair_matters(a, b):
    """Модель нужна только для спорных пар: очевидную серию и явно разные кадры отчёт решает сам."""
    d = visual_dist(a, b)
    if abs(b["date"] - a["date"]) <= SERIES_GAP and d <= SERIES_DIST and meters(a, b) <= SERIES_METERS:
        return False
    return not (label_share(a, b) < FAR_LABELS and d > FAR_DIST)


def follow(r):
    """Ответ соседнего кадра, если сцена та же. Сравниваем только с кадрами, которые видела модель, чтобы не копить ошибку."""
    if opt.no_follow:
        return None
    for other_id, a in list(done.items()):
        other = rows_by_id.get(other_id)
        if other and not a.get("follows") and not cat.junk_of(a) and cat.modern(a.get("category")) in FOLLOW_CATEGORIES and same_scene(r, other):
            return {**{k: v for k, v in a.items() if k not in ("id", "v", "user_decision")},
                    "reason": f"снят там же и сразу после {other['filename']}, та же сцена", "follows": other_id}
    return None
pairs_store = out / "pairs.jsonl"
MAX_PAIR_GAP, MAX_NUMBER_GAP, MAX_NUMBERED_GAP = 1800, 3, 6 * 3600

# При остановке сервера страницы нужно завершить и модель: finally ниже сработает только так.
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
server = None if opt.external_model else subprocess.Popen([LLAMA_SERVER, "-m", models[0], "--mmproj", mmproj, "--host", "127.0.0.1", "--port", str(opt.port),
                           "-c", str(opt.ctx * opt.parallel), "-np", str(opt.parallel), "-ngl", "99", "--jinja", "--no-webui", "--log-disable",
                           *(["--image-max-tokens", str(opt.image_max_tokens)] if opt.image_max_tokens else [])],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(0 if opt.external_model else 300):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{opt.port}/health", timeout=2) as resp:
                if resp.status == 200:
                    break
        except OSError:
            time.sleep(1)
        if server.poll() is not None:
            raise SystemExit(f"Сервер модели завершился с кодом {server.returncode}")
    else:
        if not opt.external_model:
            raise SystemExit("Сервер модели не запустился")
    errors = 0
    store_lock = threading.Lock()
    with store.open("a", encoding="utf-8") as f:
        store.chmod(0o600)

        def handle(item):
            global errors
            i, r = item
            start = time.time()
            try:
                if user_decision(r["id"]):
                    raise UserDecided()
                answer = follow(r) or ask(r)
            except UserDecided:
                answer = {"category": MANUAL_CATEGORY, "description": "", "reason": "решение принято вручную", "confidence": 1, "user_decision": user_decision(r["id"])}
            except Exception as exc:
                with store_lock:
                    errors += 1
                print(f"{i + 1}/{len(todo)} ошибка: {type(exc).__name__}", flush=True)
                return
            with store_lock:
                f.write(json.dumps({"id": r["id"], "v": PROMPT_VERSION, **answer}, ensure_ascii=False) + "\n")
                f.flush()
                done[r["id"]] = answer
            progress.pop(r["id"], None)
            write_progress()
            print(f"{i + 1}/{len(todo)} {time.time() - start:.1f}с", flush=True)

        with ThreadPoolExecutor(opt.parallel) as pool:
            list(pool.map(handle, enumerate(todo)))
    print(f"Готово: обработано {len(todo) - errors}, ошибок {errors}")
    if opt.progress:
        (out / "live_phase.txt").write_text("Проверяю переписки и сравниваю соседние кадры", encoding="utf-8")
    with store.open("a", encoding="utf-8") as f:
        for r in rows:
            answer = done.get(r["id"])
            if not answer or is_screen(r) or not needs_value_check(r, answer):
                continue
            try:
                answer = check_value(r, answer)
            except Exception as exc:
                # Без проверки снимок нельзя считать обычным: удалить его было бы рискованно.
                answer = {**answer, "worth": "примечательное", "worth_reason": "проверка ценности не удалась, снимок оставлен"}
                print(f"ценность: ошибка {type(exc).__name__}", flush=True)
            answer.setdefault("v", PROMPT_VERSION)
            f.write(json.dumps({"id": r["id"], **answer}, ensure_ascii=False) + "\n")
            f.flush()
            done[r["id"]] = answer
    # Вторая проверка только для переписок: дёшево и не трогает остальные классы.
    with store.open("a", encoding="utf-8") as f:
        for r in rows:
            answer = done.get(r["id"])
            if not answer or not is_screen(r) or cat.modern(answer["category"]) != cat.CHATS or "chat_check" in answer:
                continue
            try:
                check = ask_chat(r)
            except Exception as exc:
                print(f"переписка: ошибка {type(exc).__name__}", flush=True)
                continue
            answer = {**answer, "chat_check": check["kept_for"]}
            if check["kept_for"] in CHAT_TOPICS:
                answer["category"], answer["reason"] = CHAT_TOPICS[check["kept_for"]], check["reason"]
            answer.setdefault("v", PROMPT_VERSION)
            f.write(json.dumps({"id": r["id"], **answer}, ensure_ascii=False) + "\n")
            f.flush()
            done[r["id"]] = answer
    if opt.no_pairs:
        raise SystemExit
    answers = done
    by_id = {r["id"]: r for r in rows}
    candidates = [r for r in rows if not is_screen(r) and r["id"] in answers and cat.modern(answers[r["id"]]["category"]) not in (cat.MEMES, MANUAL_CATEGORY)]
    asked = set()
    if pairs_store.exists():
        asked = {(d["a"], d["b"]) for d in map(json.loads, pairs_store.read_text(encoding="utf-8").splitlines())}
    pending = [p for p in neighbours(candidates) if p not in asked and pair_matters(by_id[p[0]], by_id[p[1]])]
    pair_progress = out / "pairs_progress.json"
    pair_progress.write_text(json.dumps({"done": 0, "total": len(pending)}), encoding="utf-8")
    pair_errors = 0
    with pairs_store.open("a", encoding="utf-8") as f:
        pairs_store.chmod(0o600)
        for i, (a, b) in enumerate(pending):
            start = time.time()
            try:
                verdict = ask_pair(by_id[a], by_id[b])
            except Exception as exc:
                pair_errors += 1
                print(f"пара {i + 1}/{len(pending)} ошибка: {type(exc).__name__}", flush=True)
                continue
            f.write(json.dumps({"a": a, "b": b, **verdict}, ensure_ascii=False) + "\n")
            f.flush()
            pair_progress.write_text(json.dumps({"done": i + 1, "total": len(pending), "seconds": time.time() - start}), encoding="utf-8")
            print(f"пара {i + 1}/{len(pending)} {time.time() - start:.1f}с", flush=True)
    print(f"Пары: проверено {len(pending) - pair_errors}, ошибок {pair_errors}")
finally:
    if server:
        server.terminate()
        server.wait(timeout=30)
