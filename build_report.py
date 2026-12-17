#!/usr/bin/env python3
"""Group analyzed photos into series and build a local review report. Source files are not touched."""
import argparse, base64, collections, csv, functools, html, json, math, re, struct, statistics
from datetime import datetime
from pathlib import Path
import quality
import categories as cat
import cleanup
from categories import ACTIONS as CATEGORY_ACTIONS, MANUAL_ACTION, MANUAL_CATEGORY, NOTE_KINDS

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
ap.add_argument("--keep", type=int, default=3, help="оставлен для совместимости: число кадров в серии больше не ограничивается")
ap.add_argument("--no-html", action="store_true", help="только решения в categories.csv, без страницы отчёта: для пересчёта по ходу разбора")
ap.add_argument("--max-gap", type=float, default=300, help="макс. пауза между кадрами серии, сек")
ap.add_argument("--max-dist", type=float, default=0.6, help="макс. визуальное расстояние соседних кадров")
ap.add_argument("--dup-dist", type=float, default=0.5, help="ближе этого кадры считаются почти копиями (люди, снятые подряд); при 0.5–0.6 разбор 2026-11-28 отменил 6 удалений из 7")
ap.add_argument("--strict-dup-dist", type=float, default=0.45, help="порог почти копии для кадров без людей, а для людей, снятых подряд, при разном числе лиц")
ap.add_argument("--other-camera-dup-dist", type=float, default=0.3, help="строгий порог: разные камеры или формат кадра, люди, снятые не подряд")
ap.add_argument("--burst-gap", type=float, default=10, help="макс. пауза между кадрами с людьми, снятыми подряд, сек")
ap.add_argument("--doc-min-words", type=int, default=20, help="документ считается копией, только если распознано не меньше стольких слов")
ap.add_argument("--doc-same-text", type=float, default=0.7, help="мин. доля общих слов, при которой два снимка документа считаются одной страницей")
ap.add_argument("--max-meters", type=float, default=300, help="макс. расстояние по GPS")
ap.add_argument("--low-aesthetics", type=float, default=-0.3, help="ниже этого кадр считается слабым")
ap.add_argument("--blur", type=float, default=40, help="ниже этого кадр считается размытым")
ap.add_argument("--delete-below", type=float, default=0.4, help="ниже этой эстетики снимок без людей и животных предлагается удалить")
ap.add_argument("--theme-gap", type=float, default=300, help="макс. пауза между кадрами одной темы, сек")
ap.add_argument("--theme-labels", type=float, default=0.5, help="мин. доля общих меток у кадров одной темы")
ap.add_argument("--theme-dist", type=float, default=0.8, help="макс. визуальное расстояние у кадров одной темы")
ap.add_argument("--model-link-labels", type=float, default=0.2, help="связь от модели отбрасывается, если общих меток меньше этой доли")
ap.add_argument("--model-link-dist", type=float, default=0.9, help="и визуальное расстояние больше этого")
ap.add_argument("--notes", help="файл записей, по умолчанию records/notes.jsonl")
ap.add_argument("--stats-only", action="store_true")
opt = ap.parse_args()
out = Path(opt.out)

rows = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines() if l.strip()]
for r in rows:
    # Скрины из мессенджеров теряют метаданные, поэтому учитываем и визуальную метку.
    if not r["screenshot"] and any(label == "screenshot" and conf >= 0.5 for label, conf in r.get("labels") or []):
        r["screenshot"], r["screenshot_reason"] = True, "vision_label"
photos = sorted((r for r in rows if not r["screenshot"]), key=lambda r: r["date"])
shots = sorted((r for r in rows if r["screenshot"]), key=lambda r: -r["date"])


@functools.lru_cache(maxsize=None)
def decode(feature, feature_type):
    raw = base64.b64decode(feature)
    if feature_type == 2:  # VNElementType.double
        return struct.unpack(f"{len(raw) // 8}d", raw)
    return struct.unpack(f"{len(raw) // 4}f", raw)


def vec(r):
    if not r.get("feature"):
        return None
    return decode(r["feature"], r.get("feature_type"))


def dist(a, b):
    va, vb = vec(a), vec(b)
    if va is None or vb is None or len(va) != len(vb):
        return math.inf
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(va, vb)))


def meters(a, b):
    if "lat" not in a or "lat" not in b:
        return 0
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dl = math.radians(b["lon"] - a["lon"])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(h)))


def label_overlap(a, b):
    la = {label for label, conf in a.get("labels") or [] if conf >= 0.3}
    lb = {label for label, conf in b.get("labels") or [] if conf >= 0.3}
    return len(la & lb) / max(1, len(la | lb))


pair_dist = []
parent = {r["id"]: r["id"] for r in photos}


def find(x):
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


for prev, r in zip(photos, photos[1:]):
    gap = r["date"] - prev["date"]
    d = dist(prev, r)
    if gap <= opt.max_gap:
        pair_dist.append(d)
    if gap <= opt.max_gap and d <= opt.max_dist and meters(prev, r) <= opt.max_meters:
        parent[find(r["id"])] = find(prev["id"])
# Модель сравнивала соседние кадры: одна тема важнее визуального расстояния.
pairs_path = out / "pairs.jsonl"
linked_pairs = dropped_links = 0
photo_by_id = {r["id"]: r for r in photos}
if pairs_path.exists():
    for d in map(json.loads, pairs_path.read_text(encoding="utf-8").splitlines()):
        if d["same"] and d["a"] in parent and d["b"] in parent:
            a, b = photo_by_id[d["a"]], photo_by_id[d["b"]]
            # Модель иногда объединяет разные сюжеты: связь через такой кадр склеила бы всю цепочку.
            if label_overlap(a, b) < opt.model_link_labels and dist(a, b) > opt.model_link_dist:
                dropped_links += 1
                continue
            parent[find(d["a"])] = find(d["b"])
            linked_pairs += 1
components = {}
for r in photos:
    components.setdefault(find(r["id"]), []).append(r)
series = sorted(components.values(), key=lambda g: g[0]["date"])


# --- Скриншоты. Эвристика без LLM: текст отчёта остаётся локальным.
TEMP = re.compile(
    r"код подтвержд|verification code|boarding|посадочн|билет|ticket|бронир|booking|\bтрек|tracking|доставк|delivery|"
    r"оплат|payment|чек\b|receipt|заказ|\border\b|рейс|flight|талон|запись на",
    re.I)


def face_score(r):
    return min(r["faces"]) if r.get("faces") else None


def rank(group):
    top_sharp = max((p["sharpness"] for p in group), default=1) or 1
    if all(p["semantic"] == cat.DOCS for p in group):
        # Для документа важна читаемость, а не эстетика.
        for p in group:
            parts = {"readability": 0.8 * math.sqrt(min(p["sharpness"] / top_sharp, 1)), "aesthetics": 0.2 * ((p.get("aesthetics") or -1) + 1) / 2}
            p["score"] = p["base_score"] = sum(parts.values())
            p["score_parts"] = parts
        return sorted(group, key=lambda p: -p["score"])
    any_faces = any(p.get("faces") for p in group)
    # Резкость главного объекта сравнима, только если у всех кадров она измерена по одному: по лицу или по объекту.
    comparable = all("subject_sharpness" in p for p in group) and len({"face_luma" in p for p in group}) == 1
    top_subject = max(p["subject_sharpness"] for p in group) if comparable else 0
    extra, detailed = [], []
    for p, adjust in zip(group, quality.adjustments(group)):
        a = ((p.get("aesthetics") or -1) + 1) / 2
        s = math.sqrt(min(p["sharpness"] / top_sharp, 1))
        # Вклад каждого признака в балл: по нему же объясняется, почему кадр хуже оставленного.
        if any_faces:
            f = face_score(p)
            parts = {"aesthetics": 0.45 * a, "sharpness": 0.25 * s, "face": 0.30 * (f if f is not None else 0.2)}
        else:
            parts = {"aesthetics": 0.65 * a, "sharpness": 0.35 * s}
        p["base_score"] = sum(parts.values())
        p["score_parts"] = parts
        full = {**parts, **adjust}
        if top_subject:
            weight = 0.25 if any_faces else 0.35
            full["sharpness"] = weight * s / 2
            full["subject_sharpness"] = weight * math.sqrt(max(p["subject_sharpness"], 0) / top_subject) / 2
        detailed.append(full)
        extra.append(sum(full.values()) - p["base_score"])
    meaningful = max(extra) - min(extra) >= quality.MIN_DIFFERENCE
    for p, full, change in zip(group, detailed, extra):
        p["score"] = p["base_score"] + (change if meaningful else 0)
        if meaningful:
            p["score_parts"] = full
    return sorted(group, key=lambda p: -p["score"])


def weak_reasons(p):
    reasons = []
    if (p.get("aesthetics") if p.get("aesthetics") is not None else 0) < opt.low_aesthetics:
        reasons.append("слабая оценка кадра")
    if p["sharpness"] < opt.blur:
        reasons.append("размыто")
    if p.get("dark", 0) > 0.6:
        reasons.append("слишком темно")
    if p.get("bright", 0) > 0.6:
        reasons.append("пересвечено")
    return reasons


def protected(p):
    # Импорт с iPhone не сообщает об избранном; правку видно только по имени IMG_E1234.
    return p.get("favorite") or p.get("edited") or Path(p["filename"]).name.startswith("IMG_E")


ACTIONS = {**CATEGORY_ACTIONS, MANUAL_CATEGORY: MANUAL_ACTION}
CATEGORIES = list(ACTIONS)
DOC_LABELS = set("document printed_page handwriting passport credit_card checkbook chart diagram whiteboard chalkboard flipchart sticky_note calendar newspaper magazine book map".split())
TEMP_LABELS = set("receipt ticket coupon gift_card".split())
PERSONAL_LABELS = set("people adult child baby teen crowd wedding bride groom animal mammal canine feline dog cat kitten bird".split())
ART_LABELS = set("illustrations art painting".split())
CHAT = re.compile(r"написал|сообщени|message|reply|ответить|в сети|online|печатает|typing|вчера|yesterday", re.I)
RECEIVED_NAME = re.compile(r"telegram|whatsapp|viber|signal|-wa\d|^photo[_ -]\d|^image[_ -]?\d|download|загрузк", re.I)
MEME_NAME = re.compile(r"meme|мем|pinterest|reddit|9gag", re.I)
SCREEN_APPS = re.compile(r"instagram|snapchat|tiktok|facebook", re.I)
BEAUTIFUL_AESTHETICS, BEAUTIFUL_SHARPNESS = 0.4, 150
LOW_CONFIDENCE = 0.6
FEW_WORDS = 15
LOW_VALUE_CATEGORIES = {cat.PHOTOS}
DOCUMENT_CATEGORIES = {cat.SECRET, cat.DOCS, cat.MEDICAL}
MANY_WORDS = 30
NEVER_AUTO_REJECT = {cat.SECRET, cat.DOCS, cat.MEDICAL, cat.PHOTOS}


def label_score(r, ids):
    return sum(conf for label, conf in r.get("labels") or [] if label in ids)


def source_of(r):
    if r.get("screenshot"):
        return "screen"
    if r.get("make") or r.get("model"):
        return "camera"
    return "received"


def categorize(r):
    """Возвращает категорию и объяснение, на каких признаках она основана."""
    text = r.get("text") or ""
    name = Path(r["filename"]).name
    words = len(re.findall(r"\w+", text))
    times = len(re.findall(r"\b\d{1,2}:\d{2}\b", text))
    src = source_of(r)
    area = r.get("text_area", 0)
    doc = label_score(r, DOC_LABELS)
    art = label_score(r, ART_LABELS)
    aesthetics = r.get("aesthetics") if r.get("aesthetics") is not None else 0
    personal = bool(r.get("faces")) or label_score(r, PERSONAL_LABELS) >= 0.5
    r["words"], r["source"] = words, src
    r["sensitive"] = cleanup.looks_secret(text)
    if r["sensitive"]:
        return cat.SECRET, "в тексте похоже на пароль, платёжные или личные данные"
    if src != "camera" and (times >= 3 or (times >= 2 and CHAT.search(text))) and words >= 8:
        return cat.CHATS, f"несколько отметок времени ({times}), нет данных камеры"
    if label_score(r, TEMP_LABELS) >= 0.4 or (src != "camera" and TEMP.search(text)):
        return cat.SHOP, "метка чека или билета либо слова про заказ, оплату, поездку"
    if src == "camera" and (doc >= 0.5 or words >= 30):
        return cat.DOCS, f"снято камерой, много текста или метка документа ({words} слов)"
    if MEME_NAME.search(name):
        return cat.MEMES, "подсказка в названии файла"
    if src != "camera" and art >= 0.4:
        return cat.MEMES, "иллюстрация, нет данных камеры"
    if src == "screen" and not r.get("utility") and words <= 60:
        return cat.MEMES, "скрин с картинкой и коротким текстом"
    if src != "camera" and words >= 25:
        return cat.USEFUL, f"скрин или сохранённая картинка с текстом ({words} слов)"
    if doc >= 0.5:
        return cat.DOCS, "метка документа"
    reasons = weak_reasons(r)
    if len(reasons) >= 2 or (reasons and r.get("utility") and not personal):
        r["junk"] = ", ".join(reasons)
        return cat.PHOTOS, r["junk"]
    if aesthetics >= BEAUTIFUL_AESTHETICS and r["sharpness"] >= BEAUTIFUL_SHARPNESS and not r.get("utility") and words < 5:
        return cat.PHOTOS, f"высокая эстетика ({aesthetics:.2f}) и резкость"
    if personal:
        return cat.PHOTOS, "лица, люди или животные"
    return (cat.USEFUL if src == "screen" else cat.PHOTOS), "признаков недостаточно"


llm_path = out / "llm.jsonl"
llm = {}
if llm_path.exists():
    llm = {d["id"]: d for d in map(json.loads, llm_path.read_text(encoding="utf-8").splitlines())}
for r in rows:
    r["semantic"], r["why"] = categorize(r)
    answer = llm.get(r["id"])
    if not answer:
        continue
    r["description"], r["confidence"] = answer["description"], answer.get("confidence", 1)
    r["kind"] = answer.get("kind", "")
    r["worth"], r["worth_reason"] = answer.get("worth"), answer.get("worth_reason", "")
    r["reading"] = answer.get("topic") == cat.TOPIC_NEWS or answer.get("category") == "Почитать"
    # Правило про чувствительные данные важнее мнения модели: ошибка здесь стоит дороже.
    if r["semantic"] != cat.SECRET:
        category = cat.modern(answer["category"])
        r["semantic"] = category
        r["why"] = answer["reason"] if r["confidence"] >= LOW_CONFIDENCE else f"модель не уверена ({r['confidence']:.2f}): {answer['reason']}"
        r["sensitive"] = category == cat.SECRET
        # Ответ модели заменяет догадку правил: её «мусор» после ответа модели не действует.
        r["junk"] = cat.junk_of(answer, len(r.get("faces") or []))
        if answer["category"] == "Мусор":
            r["junk"] = "модель отнесла снимок к мусору"
    if r["sensitive"]:
        r["description"] = "Описание скрыто: похоже на личные данные."


# Одна тема может идти вперемешку с другими кадрами, поэтому сравниваем не только соседей.
theme_links = 0
for i, a in enumerate(photos):
    for b in photos[i + 1:]:
        if b["date"] - a["date"] > opt.theme_gap:
            break
        if (a["semantic"] == b["semantic"] != cat.MEMES and label_overlap(a, b) >= opt.theme_labels
                and dist(a, b) <= opt.theme_dist):
            parent[find(b["id"])] = find(a["id"])
            theme_links += 1
components = {}
for r in photos:
    components.setdefault(find(r["id"]), []).append(r)
series = sorted(components.values(), key=lambda g: g[0]["date"])

# Правки пользователя важнее модели и правил.
corrections_path = Path(__file__).parent / "corrections.json"
corrections = json.loads(corrections_path.read_text(encoding="utf-8")) if corrections_path.exists() else {}
for r in rows:
    fix = corrections.get(Path(r["filename"]).name)
    if fix and fix.get("category"):
        r["model_semantic"], r["semantic"], r["why"] = r["semantic"], fix["category"], f"{fix['note']} Модель считала: {r['semantic']}."

# В серии у всех кадров одна категория, иначе их нельзя сравнивать между собой.
for group in series:
    if len(group) > 1 and not any(r["sensitive"] for r in group):
        common = collections.Counter(r["semantic"] for r in group).most_common(1)[0][0]
        for r in group:
            # Медицинская запись остаётся медицинской, даже если соседние кадры серии названы бланками.
            if r["semantic"] != common and r["semantic"] != cat.MEDICAL:
                r["semantic"], r["why"] = common, f"как у остальных кадров серии. {r['why']}"

# Серии скриншотов одного ролика: одна категория на всю серию, а подпапку по ней строит сортировка по папкам.
for group, category in cat.shot_series(rows):
    label = f"{datetime.fromtimestamp(group[0]['date']):%Y-%m-%d %H.%M}"
    for r in group:
        r["shot_series"] = label
        if r["semantic"] != category:
            r["semantic"], r["why"] = category, f"кадр из серии из {len(group)} скриншотов подряд, как у остальных. {r['why']}"

# Подпапка «Полезного» по теме. Серии скриншотов лежат в своих папках, чувствительное никогда не называет папку.
for r in rows:
    if r["semantic"] == cat.USEFUL and not r.get("shot_series") and not r.get("sensitive"):
        r["useful_topic"] = cat.useful_topic(r.get("description") or "", r.get("text") or "")


def low_value(r):
    """Обычный снимок без людей и животных: только для него низкая эстетика повод предложить удаление."""
    aesthetics = r.get("aesthetics")
    return (aesthetics is not None and aesthetics < opt.delete_below and r["semantic"] in LOW_VALUE_CATEGORIES
            and not r.get("faces") and label_score(r, PERSONAL_LABELS) < 0.5 and r.get("worth") != "примечательное")


def is_document(p):
    """Страницы документов выглядят почти одинаково, а содержимое у них разное."""
    return (p["semantic"] in DOCUMENT_CATEGORIES or p.get("sensitive")
            or label_score(p, DOC_LABELS) >= 0.5 or len(re.findall(r"\w+", p.get("text") or "")) >= MANY_WORDS)


def copy_limit(p, k):
    """Насколько похожими должны быть кадры. Мягче всего к людям, снятым подряд: это явные дубли."""
    strictest = min(opt.other_camera_dup_dist, opt.dup_dist)
    # Другая камера или другая ориентация и формат кадра: это отдельная съёмка.
    if p.get("model") != k.get("model") or round(p["width"] / p["height"], 2) != round(k["width"] / k["height"], 2):
        return strictest
    faces = len(p.get("faces") or []), len(k.get("faces") or [])
    if not any(faces):
        return min(opt.strict_dup_dist, opt.dup_dist)
    # У людей за несколько секунд меняются поза и выражение лица.
    if abs(p["date"] - k["date"]) > opt.burst_gap:
        return strictest
    return opt.dup_dist if faces[0] == faces[1] else min(opt.strict_dup_dist, opt.dup_dist)


def near_copy(p, k):
    """Можно ли удалить p, потому что остаётся k."""
    if dist(p, k) > copy_limit(p, k):
        return False
    if not (is_document(p) or is_document(k)):
        return True
    a, b = (set(re.findall(r"\w{2,}", (x.get("text") or "").lower())) for x in (p, k))
    # Разные развороты паспорта и разные рентгеновские снимки по виду неотличимы,
    # поэтому без достаточного совпадающего текста документ не удаляется.
    return min(len(a), len(b)) >= opt.doc_min_words and len(a & b) / len(a | b) >= opt.doc_same_text


def short_name(r):
    return Path(r["filename"]).name


def compare(p, other):
    parts = [f"резкость {p['sharpness']:.0f} против {other['sharpness']:.0f}"]
    if p.get("aesthetics") is not None and other.get("aesthetics") is not None:
        parts.append(f"эстетика {p['aesthetics']:.2f} против {other['aesthetics']:.2f}")
    if face_score(p) is not None and face_score(other) is not None:
        parts.append(f"лицо {face_score(p):.2f} против {face_score(other):.2f}")
    if "composition_model" in p and "composition_model" in other:
        parts.append(f"композиция {p['composition_model']:.1f} против {other['composition_model']:.1f} из 5")
    return ", ".join(parts)


# Меньший вклад признака в разницу баллов глазом не заметен, и называть его причиной нечестно.
NOTICEABLE = 0.008
# Дефект, уже названный замечанием, не повторяется как признак балла.
DEFECT_PARTS = {"eyes": "закрыты глаза", "backlit": "лицо в тени на светлом фоне", "highlights": "выбиты светлые участки"}


def part_words(name, p, kept):
    """Чем кадр p уступает кадру kept по одному признаку, обычными словами и без точек."""
    if name in ("sharpness", "subject_sharpness"):
        key = name if name in p else "sharpness"
        degree = "заметно" if p[key] < 0.7 * kept[key] else "немного"
        if name == "sharpness":
            return f"снимок {degree} менее резкий"
        return f"{'лицо' if p.get('faces') else 'главное в кадре'} {degree} менее чёткое"
    return {
        "readability": "хуже читается текст",
        "aesthetics": "кадр менее выразительный",
        "face": "лицо менее удачное",
        "composition": "слабее композиция",
        "geometry": "кадр менее ровный",
        "smile": "меньше улыбок",
    }.get(name)


def why_worse(p, kept):
    """Почему из двух почти одинаковых кадров остаётся kept, а не p."""
    # Градусы наклона у кадров разные, поэтому сравниваем замечания без чисел.
    shared = {x.split(" на ")[0] for x in quality.defects(kept)}
    found = [x for x in quality.defects(p) if x.split(" на ")[0] not in shared]
    mine, theirs = p["score_parts"], kept["score_parts"]
    gaps = {k: theirs.get(k, 0) - mine.get(k, 0) for k in {*mine, *theirs}}
    for name, gap in sorted(gaps.items(), key=lambda x: (-x[1], x[0])):
        if gap < NOTICEABLE or len(found) >= 3:
            break
        if DEFECT_PARTS.get(name) in found:
            continue
        # Закрытые глаза объясняют неудачное лицо, а общая оценка нужна, только когда сказать больше нечего.
        if (name == "face" and "закрыты глаза" in found) or (name == "aesthetics" and found):
            continue
        # Наклон и обрезанное лицо уже названы точнее.
        if name == "geometry" and any("наклонён" in x or "обрезано" in x for x in found):
            continue
        words = part_words(name, p, kept)
        if words:
            found.append(words)
    if protected(kept) and p["score"] >= kept["score"]:
        return "он отредактирован или в избранном"
    if not found:
        return "по качеству кадры почти равны"
    text = found[0] if len(found) == 1 else f"{', '.join(found[:-1])} и {found[-1]}"
    return f"здесь {text}"


def junk_reason(p):
    """Причина удалить снимок сам по себе. Людей, документы, чувствительное и правленое она не касается."""
    if not p.get("junk") or p.get("sensitive") or p["semantic"] in (cat.SECRET, cat.DOCS, cat.MEDICAL, cat.MEMES) or protected(p):
        return ""
    return "" if p.get("faces") and not p.get("screen") else p["junk"]


def single_verdict_why(p):
    aesthetics = p.get("aesthetics")
    issues = weak_reasons(p) + quality.defects(p)
    if p["verdict"] == "reject":
        if junk_reason(p):
            return junk_reason(p)
        if low_value(p):
            reason = p.get("worth_reason") or "ничем не примечательный кадр"
            return f"обычный снимок без особой ценности: {reason}. Эстетика {aesthetics:.2f} ниже {opt.delete_below}, людей и животных нет"
        return f"предложено удалить: {p['why']}"
    if p["semantic"] == cat.SECRET:
        why = "чувствительные данные нужно убрать вручную, а не просто удалить"
    elif p["semantic"] == cat.MEMES:
        why = "мемы автоматически не удаляются, решение за вами"
    elif p.get("faces") or label_score(p, PERSONAL_LABELS) >= 0.5:
        why = "в кадре люди или животные, поэтому низкие оценки не повод удалять"
    elif p.get("worth") == "примечательное":
        why = f"примечательный снимок, поэтому эстетика {aesthetics:.2f} не важна: {p.get('worth_reason', '')}"
    elif p["semantic"] in LOW_VALUE_CATEGORIES:
        why = f"эстетика {aesthetics:.2f} не ниже порога {opt.delete_below}" if aesthetics is not None else "оценки эстетики нет"
    else:
        why = "здесь важно содержание, а не эстетика"
    return f"{why}. Но есть замечание: {', '.join(issues)}" if issues else why


decisions_path = out / "user_decisions.json"
user_decisions = json.loads(decisions_path.read_text(encoding="utf-8")) if decisions_path.exists() else {}

multi, singles = [], []
for group in series:
    if len(group) == 1:
        p = group[0]
        reasons = weak_reasons(p)
        p["reasons"] = reasons
        # Для одиночного кадра нужно два признака: одиночная плохая оценка слишком ненадёжна.
        if low_value(p):
            reasons.insert(0, f"эстетика ниже {opt.delete_below}, нет людей и животных")
        p["verdict"] = "reject" if junk_reason(p) or low_value(p) else "keep"
        p["score"] = ((p.get("aesthetics") or -1) + 1) / 2
        p["verdict_why"] = single_verdict_why(p)
        singles.append(p)
        continue
    ranked = sorted(rank(group), key=lambda p: not protected(p))
    best = ranked[0]
    # Композиция и дефекты выбирают кадр, но не решают, слабая ли вся серия: это судит прежний балл.
    base_best = max(group, key=lambda p: p["base_score"])
    no_good_frames = all(low_value(p) for p in group)
    all_bad = no_good_frames or (all(weak_reasons(p) for p in group) and not any(protected(p) or p["semantic"] in NEVER_AUTO_REJECT for p in group))
    kept = []
    for p in ranked:
        p["reasons"] = weak_reasons(p)
        # Чек или случайный кадр не нужен, даже если он в серии один такой.
        if junk_reason(p):
            p["verdict"], p["verdict_why"] = "reject", junk_reason(p)
            continue
        if all_bad:
            p["verdict"] = "reject"
            problem = ", ".join(weak_reasons(base_best)) or f"эстетика {base_best.get('aesthetics', 0):.2f} ниже порога {opt.delete_below}"
            p["verdict_why"] = f"даже лучший кадр серии слабый: {problem}"
            if p is not best:
                p["compare_with"] = best["id"]
            continue
        # Серия склеивается по цепочке и может уйти далеко от первого кадра, поэтому
        # удалить можно только то, у чего есть свой почти такой же оставленный кадр.
        twins = [] if protected(p) else [k for k in kept if near_copy(p, k)]
        if twins:
            twin = min(twins, key=lambda k: dist(p, k))
            p["verdict"], p["duplicate"] = "reject", True
            p["reasons"].insert(0, "почти копия лучшего кадра")
            p["compare_with"] = twin["id"]
            p["verdict_why"] = f"почти копия {short_name(twin)} (расстояние {dist(p, twin):.2f} при пороге {copy_limit(p, twin)}). Причина: {why_worse(p, twin)}. Балл {p['score']:.2f} против {twin['score']:.2f}. Сравнение: {compare(p, twin)}"
            continue
        p["verdict"] = "keep"
        if not kept and protected(p):
            p["verdict_why"] = "отредактированный или избранный снимок"
        elif not kept and p is ranked[0]:
            document = all(x["semantic"] == cat.DOCS for x in group)
            p["verdict_why"] = ("самый читаемый кадр серии документа: " if document else "лучший кадр серии по сумме оценок: ") + (compare(p, ranked[1]) + f" у {short_name(ranked[1])}")
        elif not kept:
            p["verdict_why"] = "лучшие кадры серии вы удалили, поэтому остаётся этот"
        else:
            near = min(kept, key=lambda k: dist(p, k))
            p["compare_with"] = near["id"]
            if protected(p):
                p["verdict_why"] = "отредактированный или избранный снимок"
            else:
                p["verdict_why"] = f"заметно отличается от оставленных кадров серии: ближайший {short_name(near)} (расстояние {dist(p, near):.2f}, порог копии {copy_limit(p, near)}" + (", для документов нужен ещё совпадающий текст)" if is_document(p) else ")")
        # Удалённый вручную кадр не остаётся, поэтому ради него не удаляется ни одна копия.
        if user_decisions.get(p["id"]) != "reject":
            kept.append(p)
    multi.append({"items": ranked, "all_bad": all_bad})

# Скрины для чтения удаляем только когда у них уже есть запись: что прочитать и почему.
records_path = Path(opt.notes) if opt.notes else Path(__file__).parent / "records" / "notes.jsonl"
notes = {}
if records_path.exists():
    notes = {(d["id"], d["category"]): d for d in map(json.loads, records_path.read_text(encoding="utf-8").splitlines())}
for s in photos:
    s["record"] = notes.get((s["id"], s["semantic"]))
options_path = out / "options.json"
delete_read_screens = bool(json.loads(options_path.read_text(encoding="utf-8")).get("delete_read_screens")) if options_path.exists() else False
# Скрины: пустые, временные и повторные предлагаются к удалению.
for s in shots:
    s["screen"] = True
redundant = cleanup.redundant_shots(shots, dist, user_decisions)
# Папка «Копии» нужна и тем повторам, удаление которых вы подтвердили сами.
copies = set(redundant) | {k for k in cleanup.redundant_shots(shots, dist, {}) if user_decisions.get(k) == "reject"}
for s in shots:
    reason = redundant.get(s["id"]) or junk_reason(s)
    s["verdict"], s["verdict_why"] = ("reject", reason) if reason else ("", "")
    s["duplicate"] = s["id"] in copies
for s in shots:
    if s["semantic"] not in NOTE_KINDS:
        continue
    s["record"] = notes.get((s["id"], s["semantic"]))
    if s["verdict"] == "reject" or s["semantic"] != cat.WATCH or not s.get("reading"):
        continue
    # Для удаления скрина достаточно сохранённого текста: подробная запись теперь по запросу.
    words = len(re.findall(r"\w+", s.get("text") or ""))
    if s.get("record") or words >= FEW_WORDS:
        # Узкий случай: удалять скрин ради текста в Markdown можно только по отдельному согласию на странице.
        s["read_screen"] = True
        if not delete_read_screens:
            s["verdict"] = "keep"
            s["verdict_why"] = f"скрин для чтения, текст ({words} слов) сохранён в «Содержимое снимков.md»; сам скрин остаётся, пока не включено удаление таких скринов"
            continue
        s["verdict"] = "reject"
        s["verdict_why"] = f"скрин для чтения, текст ({words} слов) сохранён в «Содержимое снимков.md», поэтому сам скрин не нужен"
    else:
        s["verdict"] = "keep"
        s["verdict_why"] = f"на скрине мало текста ({words} слов), важна может быть сама картинка"

# Решения со страницы важнее всего, что предложили модель и правила.
for r in rows:
    if user_decisions.get(r["id"]) in ("keep", "reject"):
        r["model_verdict"], r["verdict"] = r.get("verdict", ""), user_decisions[r["id"]]
        r["verdict_why"] = "ваше решение"

for p in photos + shots:
    fix = corrections.get(Path(p["filename"]).name)
    if fix and fix.get("verdict"):
        p["model_verdict"], p["verdict"], p["verdict_why"] = p["verdict"], fix["verdict"], f"твоя правка: {fix['note']}"

for s in shots:
    if s["sensitive"]:
        s["text"] = ""  # текст не попадает в отчёт

q = lambda vals, n: round(statistics.quantiles(vals, n=100)[n - 1], 3) if len(vals) > 1 else None
finite = [d for d in pair_dist if d != math.inf]
aes = [p["aesthetics"] for p in photos if p.get("aesthetics") is not None]
sharp = [p["sharpness"] for p in photos]
stats = {
    "photos": len(photos), "screens": len(shots),
    "series": len(multi), "series_photos": sum(len(m["items"]) for m in multi), "singles": len(singles),
    "keep": sum(1 for p in photos if p.get("verdict") == "keep"),
    "reject": sum(1 for p in photos if p.get("verdict") == "reject"),
    "all_bad_series": sum(1 for m in multi if m["all_bad"]),
    "single_rejects": sum(1 for p in singles if p["verdict"] == "reject"),
    "photos_without_exif_date": sum(1 for p in photos if p.get("date_source") != "exif"),
    "screen_reasons": {k: sum(1 for s in shots if s.get("screenshot_reason") == k) for k in ("folder", "exif", "filename", "png_no_camera", "vision_label")},
    "no_aesthetics": sum(1 for r in rows if r.get("aesthetics") is None),
    "with_faces": sum(1 for p in photos if p.get("faces")),
    "utility_photos": sum(1 for p in photos if p.get("utility")),
    "utility_shots": sum(1 for s in shots if s.get("utility")),
    "protected": sum(1 for p in photos if protected(p)),
    "categories": {c: sum(1 for r in rows if r["semantic"] == c) for c in CATEGORIES},
    "sources": {k: sum(1 for r in rows if r["source"] == k) for k in ("camera", "screen", "received")},
    "with_description": sum(1 for r in rows if r.get("description")),
    "low_confidence": sum(1 for r in rows if r.get("confidence", 1) < LOW_CONFIDENCE),
    "note_records": sum(1 for s in shots if s.get("record")),
    "reading_rejects": sum(1 for s in shots if s.get("verdict") == "reject"),
    "corrections_applied": sum(1 for r in rows if "model_semantic" in r or "model_verdict" in r),
    "notable_photos": sum(1 for p in photos if p.get("worth") == "примечательное"),
    "ordinary_photos": sum(1 for p in photos if p.get("worth") == "обычное"),
    "linked_pairs": linked_pairs,
    "dropped_model_links": dropped_links,
    "theme_links": theme_links,
    "low_value_rejects": sum(1 for p in singles if low_value(p)),
    "duplicate_rejects": sum(1 for p in photos if "почти копия лучшего кадра" in p.get("reasons", [])),
    "pair_dist_p10_50_90": [q(finite, 10), q(finite, 50), q(finite, 90)],
    "aesthetics_p5_25_50_75_95": [q(aes, n) for n in (5, 25, 50, 75, 95)],
    "sharpness_p5_25_50_75_95": [q(sharp, n) for n in (5, 25, 50, 75, 95)],
}
print(json.dumps(stats, ensure_ascii=False, indent=1))
if opt.stats_only:
    raise SystemExit


def e(v):
    return html.escape(str(v), quote=True)


def when(ts):
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M:%S") if ts else "без даты"


def frames(n):
    tens, ones = n % 100, n % 10
    if 11 <= tens <= 14 or ones == 0 or ones >= 5:
        return f"{n} кадров"
    return f"{n} кадр" if ones == 1 else f"{n} кадра"


def cat_select(r):
    options = "".join(f'<option{" selected" if c == r["semantic"] else ""}>{e(c)}</option>' for c in CATEGORIES)
    return f'<select class="catsel" aria-label="Категория" data-original="{e(r["semantic"])}">{options}</select><small class="act">{e(ACTIONS[r["semantic"]])}</small><small class="why"><b>Почему эта категория:</b> {e(r["why"])}</small>'


def describe(r):
    return f'<span class="desc">{e(r["description"])}</span>' if r.get("description") else ""


def zoom(r):
    name = Path(r["filename"]).name
    return (f'<button class="zoom" type="button" data-src="{e(r.get("large") or r["thumb"])}" data-name="{e(name)}" data-desc="{e(r.get("description", ""))}" aria-label="Увеличить {e(name)}">'
            f'<img loading="lazy" src="{e(r["thumb"])}" alt="{e(name)}"></button>')


def card(p):
    bits = []
    if p.get("aesthetics") is not None:
        bits.append(f"эстетика {p['aesthetics']:.2f}")
    bits.append(f"резкость {p['sharpness']:.0f}")
    if p.get("faces"):
        bits.append(f"лица {min(p['faces']):.2f}")
    if "composition_model" in p:
        bits.append(f"композиция {p['composition_model']:.1f} из 5")
    bits.extend(quality.defects(p))
    if protected(p):
        bits.append("★ защищено")
    verdict = p["verdict"]
    title = "Почему предложено удалить" if verdict == "reject" else "Почему предложено оставить"
    sens = " sensitive" if p.get("sensitive") else ""
    return (
        f'<div class="cardwrap{sens}" data-cat="{e(p["semantic"])}" data-id="{e(p["id"])}">'
        f'<div class="card" data-id="{e(p["id"])}" data-verdict="{verdict}">'
        f'{zoom(p)}'
        f'<span class="badge"></span>{describe(p)}{record_block(p)}'
        f'<div class="decide" role="group" aria-label="Решение"><button type="button" data-set="keep">Оставить</button><button type="button" data-set="reject">Удалить</button></div>'
        f'<span class="meta"><b>{e(p.get("filename", ""))}</b><br>{e(when(p["date"]))}<br>{e(" · ".join(bits))}</span><small class="vwhy"><b>{title}:</b> {e(p["verdict_why"])}</small></div>{cat_select(p)}</div>'
    )


def series_block(m):
    start = when(m["items"][0]["date"])
    note = '<p class="warn">Кандидат на удаление всей серии: даже лучший кадр слабый. Проверьте особенно внимательно.</p>' if m["all_bad"] else ""
    cls = "group allbad" if m["all_bad"] else "group"
    return (f'<section class="{cls}"><h3>{e(start)} · {frames(len(m["items"]))} · оставить {sum(1 for p in m["items"] if p["verdict"] == "keep")}</h3>{note}'
            f'<div class="grid">{"".join(card(p) for p in m["items"])}</div></section>')


def shot_decision(s):
    if not s.get("verdict"):
        return ""
    title = "Почему предложено удалить" if s["verdict"] == "reject" else "Почему предложено оставить"
    return (f'<div class="card shotcard" data-id="{e(s["id"])}" data-verdict="{s["verdict"]}"><div class="decide" role="group" aria-label="Решение">'
            f'<button type="button" data-set="keep">Оставить</button><button type="button" data-set="reject">Удалить</button></div>'
            f'<small class="vwhy"><b>{title}:</b> {e(s["verdict_why"])}</small></div>')


def record_block(s):
    record = s.get("record")
    if not record:
        return ""
    kind = NOTE_KINDS[record["category"]]
    links = f'<p><b>Ссылка:</b> {e(", ".join(record["links"]))}</p>' if record["links"] else ""
    warn = f'<p class="warn">Сверьте со снимком числа: {e(", ".join(record["unverified_numbers"]))}</p>' if record.get("unverified_numbers") else ""
    tags = f'<p class="tags">{e(" ".join("#" + t for t in record.get("tags", [])))}</p>' if record.get("tags") else ""
    points = "<ul>" + "".join(f"<li>{e(x)}</li>" for x in record["key_points"]) + "</ul>" if record["key_points"] else ""
    text = f'<details><summary>Текст материала</summary><pre>{e(record["content_text"])}</pre></details>' if record["content_text"].strip() else ""
    return f'<div class="record"><p><b>{e(kind["label"])}:</b> {e(record["what"])}</p><p><b>Почему:</b> {e(record["why"])}</p>{warn}{links}{tags}{points}{text}</div>'


def shot_block(s):
    blur = " sensitive" if s["sensitive"] else ""
    if s["sensitive"]:
        body = '<p class="hint">Текст скрыт: похоже на пароль, платёжные или личные данные. Такие скрины не должны попадать в заметки.</p>'
    else:
        # В записи только суть, а сырой текст со скрина показываем лишь там, где записи нет.
        body = "" if s.get("record") else f'<pre>{e(s.get("text") or "текст не распознан")}</pre>'
    return (f'<article class="shot cardwrap{blur}" data-cat="{e(s["semantic"])}" data-id="{e(s["id"])}"><div class="shot-img">{zoom(s)}</div>'
            f'<div>{describe(s)}{shot_decision(s)}{record_block(s)}{cat_select(s)}<small>{e(s["filename"])} · {e(when(s["date"]))} · {s["words"]} слов</small>{body}</div></article>')


all_bad = [m for m in multi if m["all_bad"]]
normal = [m for m in multi if not m["all_bad"]]
def screens_block(name):
    items = [s for s in shots if s["semantic"] == name]
    if not items:
        return ""
    return (f'<section class="catsection"><h3 class="cattitle">{e(name)} · {len(items)}</h3><p class="hint">{e(ACTIONS[name])}</p>'
            f'{"".join(shot_block(s) for s in items)}</section>')


def category_block(name):
    items = [p for p in singles if p["semantic"] == name]
    if not items:
        return ""
    return (f'<section class="catsection"><h3 class="cattitle">{e(name)} · {len(items)}</h3><p class="hint">{e(ACTIONS[name])}</p>'
            f'<div class="group"><div class="grid">{"".join(card(p) for p in sorted(items, key=lambda x: x["verdict"] == "keep"))}</div></div></section>')


no_date = sum(1 for p in photos if p.get("date_source") != "exif")
date_warning = f'<p class="warn">У {no_date} фото нет даты съёмки в метаданных: для них взята дата файла, поэтому серии могут быть неточными.</p>' if no_date else ""
meta = {"photos": len(photos), "generated": datetime.now().isoformat(timespec="seconds"), "keep_per_series": opt.keep}
page = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Отбор фотографий</title><style>
:root{{--bg:#f6f5f2;--fg:#1d1c1a;--mut:#67635c;--card:#fff;--line:#dedad2;--keep:#237a4b;--rej:#b5382a;--acc:#2f5fb3}}
@media (prefers-color-scheme:dark){{:root{{--bg:#171614;--fg:#eeeae3;--mut:#a8a297;--card:#23211e;--line:#3a3732;--keep:#57b884;--rej:#e8796b;--acc:#86aaf0}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,system-ui,sans-serif}}
header{{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 16px}}
h1{{font-size:20px;margin:0 0 4px}}main{{max-width:1280px;margin:auto;padding:16px}}h2{{margin:28px 0 4px}}h3{{font-size:14px;margin:0 0 8px;color:var(--mut);font-weight:600}}
.bar{{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center}}.stat b{{font-size:16px}}.btn{{font:inherit;padding:6px 12px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);cursor:pointer}}
nav{{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}}nav a{{color:var(--acc);text-decoration:none;font-size:14px;margin-right:10px}}
.hint{{color:var(--mut);margin:4px 0 12px}}.warn{{color:var(--rej);margin:0 0 8px;font-weight:600}}
.group{{padding:12px;border:1px solid var(--line);border-radius:12px;margin:12px 0;background:color-mix(in srgb,var(--card) 60%,transparent)}}.allbad{{border-color:var(--rej)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px}}
.card{{position:relative;display:block;padding:0;text-align:left;font:inherit;color:inherit;background:var(--card);border:3px solid var(--keep);border-radius:10px;overflow:hidden}}
.zoom{{display:block;width:100%;padding:0;border:0;background:none;cursor:zoom-in}}.zoom:focus-visible,.decide button:focus-visible{{outline:3px solid var(--acc);outline-offset:-3px}}.badge{{pointer-events:none}}
.decide{{display:grid;grid-template-columns:1fr 1fr;gap:6px;padding:8px 8px 0}}.decide button,.lb-decide button,.lb-nav button{{font:inherit;font-size:13px;font-weight:600;padding:7px 4px;border:1px solid var(--line);border-radius:7px;background:transparent;color:var(--fg);cursor:pointer}}
[data-set=keep][aria-pressed=true]{{background:var(--keep);border-color:var(--keep);color:var(--bg)}}[data-set=reject][aria-pressed=true]{{background:var(--rej);border-color:var(--rej);color:var(--bg)}}
.shotcard{{margin:0 0 8px;border-width:2px}}.record{{padding:8px 10px;margin:0 0 8px;border:1px solid var(--line);border-radius:8px;font-size:14px;overflow-wrap:anywhere}}.record p{{margin:0 0 4px}}.tags{{color:var(--acc);font-size:13px}}.vwhy{{display:block;padding:0 8px 8px;font-size:12px;line-height:1.35;color:var(--fg);overflow-wrap:anywhere}}.why b{{font-weight:600}}
dialog{{width:min(96vw,1400px);max-width:96vw;height:94vh;max-height:94vh;padding:0;border:0;border-radius:12px;background:var(--card);color:var(--fg)}}dialog::backdrop{{background:rgba(0,0,0,.8)}}
.lb{{display:grid;grid-template-rows:minmax(0,1fr) auto;height:100%}}.lb-stage{{min-height:0;display:flex;align-items:center;justify-content:center;background:#000}}.lb-stage img{{max-width:100%;max-height:100%;object-fit:contain;display:block}}
.lb-panel{{padding:10px 14px;display:grid;gap:8px}}.lb-desc{{font-size:14px;overflow-wrap:anywhere}}.lb-row{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between}}.lb-nav,.lb-decide{{display:flex;gap:6px}}.lb-nav button,.lb-decide button{{padding:7px 12px}}.lb-hint{{font-size:12px;color:var(--mut)}}
.card[data-state=reject]{{border-color:var(--rej)}}.card[data-state=reject] img{{opacity:.55}}.card[data-changed=true]{{outline:3px dashed var(--acc);outline-offset:1px}}
.chips{{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}}.chip{{font:inherit;font-size:13px;padding:3px 10px;border:1px solid var(--line);border-radius:999px;background:var(--card);color:var(--fg);cursor:pointer}}.chip[aria-pressed=true]{{background:var(--acc);border-color:var(--acc);color:var(--bg)}}
.cardwrap,.shot>div{{min-width:0}}.catsel{{max-width:100%;font:inherit;font-size:12px;width:100%;margin-top:4px;padding:3px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}}.act,.why{{display:block;font-size:12px;margin-top:3px;overflow-wrap:anywhere}}.act{{color:var(--acc);font-weight:600}}.why{{color:var(--mut)}}.actions{{width:100%;border-collapse:collapse;margin:8px 0 16px}}.actions td,.actions th{{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left}}.actions button{{font:inherit;border:0;background:none;color:var(--acc);cursor:pointer;padding:0;text-align:left}}.cardwrap.sensitive .card img{{filter:blur(16px)}}.cardwrap.sensitive .card:hover img{{filter:none}}.shot .zoom img{{max-height:280px;object-fit:contain}}[hidden]{{display:none!important}}
.card img{{display:block;width:100%;height:170px;object-fit:cover;background:var(--line)}}.desc{{display:block;padding:6px 8px 0;font-size:13px;line-height:1.35;color:var(--fg);overflow-wrap:anywhere}}.shot .desc{{padding:0 0 6px;font-size:15px;font-weight:600}}.catsection{{margin-top:24px}}.meta{{display:block;padding:6px 8px;font-size:12px;color:var(--mut);overflow-wrap:anywhere}}.meta b{{color:var(--fg);font-weight:500}}
.badge{{position:absolute;top:6px;left:6px;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;color:#fff;background:var(--keep)}}.card[data-state=reject] .badge{{background:var(--rej)}}
.badge::after{{content:"Оставить"}}.card[data-state=reject] .badge::after{{content:"Удалить"}}
.shot{{display:grid;grid-template-columns:160px 1fr;gap:12px;padding:12px;border:1px solid var(--line);border-radius:12px;background:var(--card);margin:10px 0}}.shot-img img{{width:100%;max-height:280px;object-fit:contain;display:block}}
.shot.sensitive .shot-img img{{filter:blur(16px)}}.shot.sensitive .shot-img:hover img{{filter:none}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.4 ui-monospace,Menlo,monospace;max-height:220px;overflow:auto;margin:8px 0 0}}
@media (max-width:560px){{.shot{{grid-template-columns:1fr}}.grid{{grid-template-columns:repeat(2,minmax(0,1fr))}}}}
</style></head><body>
<header><h1>Отбор фотографий</h1><div class="bar">
<span class="stat"><b>{len(photos)}</b> фото</span><span class="stat">оставить: <b id="nKeep">0</b></span><span class="stat">удалить: <b id="nRej">0</b></span>
<span class="stat">ваших исправлений: <b id="nChanged">0</b></span><span class="stat">спасено от удаления: <b id="nSaved">0</b></span>
<button class="btn" id="export" type="button">Сохранить решения</button></div>
<nav><a href="#bad">Серии целиком ({len(all_bad)})</a><a href="#series">Серии ({len(normal)})</a><a href="#singles">Одиночные по категориям ({len(singles)})</a><a href="#shots">Скриншоты ({len(shots)})</a></nav><div id="chips" class="chips" role="group" aria-label="Фильтр по категориям"></div></header>
<main>{date_warning}<p class="hint">Исходные файлы не менялись, это только предложения. Нажмите на снимок, чтобы увеличить его. Решение меняется кнопками «Оставить» и «Удалить» под снимком или в режиме просмотра. В серии остаётся до {opt.keep} заметно разных кадров, почти копии предлагаются к удалению. Одиночный снимок без людей и животных предлагается удалить при эстетике ниже {opt.delete_below}. {"Категории и описания предложила локальная модель с учётом изображения, текста и метаданных" if llm else "Категории определены правилами"}, их можно менять вручную.</p>
<h2 id="todo">Что делать</h2><table class="actions"><thead><tr><th>Категория</th><th>Сколько</th><th>Действие</th></tr></thead><tbody id="actionRows"></tbody></table>
<h2 id="bad">Кандидаты на удаление всей серии</h2><p class="hint">Здесь ошибка стоит дороже всего.</p>{"".join(series_block(m) for m in all_bad) or '<p class="hint">Таких серий нет.</p>'}
<h2 id="series">Серии: лучшие кадры и остальные</h2><p class="hint">В каждой серии кадры идут от лучшего к худшему.</p>{"".join(series_block(m) for m in normal) or '<p class="hint">Серий нет.</p>'}
<h2 id="singles">Одиночные кадры по категориям</h2><p class="hint">Кадры с предложением удалить идут первыми в каждой категории.</p>{"".join(category_block(c) for c in CATEGORIES)}
<h2 id="shots">Скриншоты</h2><p class="hint">Картинки чувствительных скринов размыты, при наведении видны.</p>{"".join(screens_block(c) for c in CATEGORIES) or '<p class="hint">Скриншотов нет.</p>'}
</main><dialog id="lb" aria-label="Просмотр снимка"><div class="lb"><div class="lb-stage"><img id="lbImg" alt=""></div><div class="lb-panel"><div class="lb-desc"><b id="lbName"></b> <span id="lbDesc"></span></div><div class="lb-row"><div class="lb-nav"><button type="button" id="lbPrev">← Назад</button><button type="button" id="lbNext">Вперёд →</button><button type="button" id="lbClose">Закрыть</button></div><div class="lb-decide" id="lbDecide" role="group" aria-label="Решение"><button type="button" data-set="keep">Оставить</button><button type="button" data-set="reject">Удалить</button></div></div><div class="lb-hint">Клавиши: ← → листать, 1 оставить, 2 удалить, Esc закрыть</div></div></div></dialog><script>
const META={json.dumps(meta)};const KEY='phototriage:decisions';const CKEY='phototriage:categories:v2';const ACTIONS={json.dumps(ACTIONS, ensure_ascii=False)};let saved={{}},cats={{}};
try{{saved=JSON.parse(localStorage.getItem(KEY)||'{{}}');cats=JSON.parse(localStorage.getItem(CKEY)||'{{}}')}}catch(_){{}}
const cards=[...document.querySelectorAll('.card')];
function paint(c){{const v=saved[c.dataset.id]||c.dataset.verdict;c.dataset.state=v;c.querySelectorAll('[data-set]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.set===v));c.dataset.changed=v!==c.dataset.verdict}}
function decide(c,v){{if(v===c.dataset.verdict)delete saved[c.dataset.id];else saved[c.dataset.id]=v;try{{localStorage.setItem(KEY,JSON.stringify(saved))}}catch(_){{}}paint(c);totals();syncViewer()}}
function totals(){{let k=0,r=0,ch=0,sv=0;cards.forEach(c=>{{const v=c.dataset.state;v==='keep'?k++:r++;if(c.dataset.changed==='true'){{ch++;if(v==='keep')sv++}}}});nKeep.textContent=k;nRej.textContent=r;nChanged.textContent=ch;nSaved.textContent=sv}}
const wraps=[...document.querySelectorAll('.cardwrap')];const chips=document.getElementById('chips');let filter=null;
function applyFilter(){{wraps.forEach(w=>{{w.hidden=filter!==null&&w.dataset.cat!==filter}});document.querySelectorAll('.group,.catsection').forEach(g=>{{const inner=[...g.querySelectorAll('.cardwrap')];g.hidden=filter!==null&&inner.length>0&&inner.every(w=>w.hidden)}})}}
function renderChips(){{const n={{}};wraps.forEach(w=>{{n[w.dataset.cat]=(n[w.dataset.cat]||0)+1}});chips.replaceChildren();const add=(label,val,count)=>{{const b=document.createElement('button');b.type='button';b.className='chip';b.textContent=label+' '+count;b.setAttribute('aria-pressed',filter===val);b.addEventListener('click',()=>{{filter=val;renderChips();applyFilter()}});chips.append(b)}};add('Все',null,wraps.length);Object.keys(n).sort((a,b)=>n[b]-n[a]).forEach(k=>add(k,k,n[k]));const rows=document.getElementById('actionRows');rows.replaceChildren();Object.keys(ACTIONS).filter(k=>n[k]).forEach(k=>{{const tr=document.createElement('tr');const c=document.createElement('td');const b=document.createElement('button');b.type='button';b.textContent=k;b.addEventListener('click',()=>{{filter=k;renderChips();applyFilter()}});c.append(b);const m=document.createElement('td');m.textContent=n[k];const a=document.createElement('td');a.textContent=ACTIONS[k];tr.append(c,m,a);rows.append(tr)}})}}
wraps.forEach(w=>{{const s=w.querySelector('.catsel');const act=w.querySelector('.act');if(cats[w.dataset.id]){{s.value=cats[w.dataset.id];w.dataset.cat=s.value;act.textContent=ACTIONS[s.value]}}s.addEventListener('change',()=>{{w.dataset.cat=s.value;act.textContent=ACTIONS[s.value];if(s.value===s.dataset.original)delete cats[w.dataset.id];else cats[w.dataset.id]=s.value;try{{localStorage.setItem(CKEY,JSON.stringify(cats))}}catch(_){{}}renderChips();applyFilter()}})}});renderChips();
const lb=document.getElementById('lb');const lbImg=document.getElementById('lbImg');const lbDecide=document.getElementById('lbDecide');let current=null;
function visibleZooms(){{return [...document.querySelectorAll('.zoom')].filter(z=>!z.closest('.cardwrap').hidden)}}
function syncViewer(){{if(!current)return;const c=current.closest('.cardwrap').querySelector('.card');lbDecide.hidden=!c;if(c)lbDecide.querySelectorAll('[data-set]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.set===c.dataset.state))}}
function show(z){{current=z;lbImg.src=z.dataset.src;lbImg.alt=z.dataset.name;document.getElementById('lbName').textContent=z.dataset.name;document.getElementById('lbDesc').textContent=z.dataset.desc;syncViewer();if(!lb.open)lb.showModal()}}
function step(d){{const list=visibleZooms();const i=list.indexOf(current);if(list.length)show(list[(i+d+list.length)%list.length])}}
document.querySelectorAll('.zoom').forEach(z=>z.addEventListener('click',()=>show(z)));
document.getElementById('lbPrev').addEventListener('click',()=>step(-1));document.getElementById('lbNext').addEventListener('click',()=>step(1));document.getElementById('lbClose').addEventListener('click',()=>lb.close());
lb.addEventListener('click',ev=>{{if(ev.target===lb)lb.close()}});lb.addEventListener('close',()=>{{if(current)current.focus();current=null;lbImg.removeAttribute('src')}});
lbDecide.querySelectorAll('[data-set]').forEach(b=>b.addEventListener('click',()=>{{const c=current&&current.closest('.cardwrap').querySelector('.card');if(c)decide(c,b.dataset.set)}}));
document.addEventListener('keydown',ev=>{{if(!lb.open)return;if(ev.key==='ArrowLeft')step(-1);else if(ev.key==='ArrowRight')step(1);else if(ev.key==='1'||ev.key==='2'){{const c=current&&current.closest('.cardwrap').querySelector('.card');if(c)decide(c,ev.key==='1'?'keep':'reject')}}}});
cards.forEach(c=>{{paint(c);c.querySelectorAll('[data-set]').forEach(b=>b.addEventListener('click',()=>decide(c,b.dataset.set)))}});totals();
document.getElementById('export').addEventListener('click',()=>{{const data={{meta:META,proposed:cards.length,overrides:saved,category_overrides:cats,items:wraps.length,saved_from_trash:Object.values(saved).filter(v=>v==='keep').length}};const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,1)],{{type:'application/json'}}));a.download='decisions.json';a.click()}});
</script></body></html>"""
if not opt.no_html:
    (out / "report.html").write_text(page, encoding="utf-8")
with (out / "categories.csv").open("w", encoding="utf-8", newline="") as f:
    w = csv.writer(f)
    w.writerow(["file", "source", "category", "action", "description", "why", "confidence", "verdict", "verdict_why", "date", "compare_with", "read_screen", "duplicate", "kind", "shot_series", "useful_topic"])
    for r in photos + shots:
        w.writerow([r["id"], r["source"], r["semantic"], ACTIONS[r["semantic"]], r.get("description", ""), r["why"], r.get("confidence", ""), r.get("verdict", ""), r.get("verdict_why", ""), when(r["date"]), r.get("compare_with", ""), "1" if r.get("read_screen") else "", "1" if r.get("duplicate") else "", r.get("kind", ""), r.get("shot_series", ""), r.get("useful_topic", "")])
print("report:", out / "report.html")
