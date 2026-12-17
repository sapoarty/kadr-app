#!/usr/bin/env python3
"""Copy photos into date and city folders. City names come from a local GeoNames file, coordinates stay on this computer."""
import argparse, csv, hashlib, json, math, re, shutil, subprocess, unicodedata, zipfile, urllib.request
from collections import Counter
from datetime import datetime, timedelta
from statistics import median
from pathlib import Path
from local_model import chat, local_server
import categories as cat

HERE = Path(__file__).parent
DB = HERE / "data" / "cities1000.txt"
URL = "https://download.geonames.org/export/dump/cities1000.zip"
REGIONS_DB = HERE / "data" / "admin1CodesASCII.txt"
REGIONS_URL = "https://download.geonames.org/export/dump/admin1CodesASCII.txt"
REGION_WORDS = re.compile(r"\s*\(.*\)|^Republic of\s+|\s+(Oblast'?|oblast|Kray|Krai|Republic|Region|Province|Governorate|Municipality|County|Department|District|State|Prefecture|Voivodeship)$")
SUBURB_RADIUS_KM = 15
BIG_CITY = 1_000_000  # такой город забирает пригороды в радиусе
SUBURB_RATIO = 10  # иначе пункт должен быть в десять раз больше ближайшего
MAX_CITY_KM = 100
NO_CATEGORY = "Прочее"
PHOTO_CATEGORIES = {cat.PHOTOS}
NO_PLACE = "Без места"
# События внутри долгого пребывания. Пребывание в одном регионе делится по месяцам, и поездка на день вперемешку
# с бытовыми кадрами мая получала общую папку и тему. Событие — сеанс съёмки, где снимков резко больше обычного
# или который далеко от привычного места; оно становится отдельной папкой «ГГГГ-ММ-ДД место», а лимит папки на него не действует.
EVENT_SCOPE_DAYS = 7  # короче отрезок и так одна папка
SESSION_GAP = 3 * 3600  # соседние снимки сеанса не дальше друг от друга; сеанс может идти через полночь
EVENT_MIN = 15  # оставляемых снимков во всплеске
BURST = 5  # и во сколько раз больше обычного дня отрезка (медиана по дням со снимками)
FAR_KM = 30  # выезд: половина снимков с геопозицией дальше этого от привычного места
AWAY_MIN = 10
HOME_RADIUS_KM = 15
ATTACH_SECONDS = 3 * 3600  # снимок без геопозиции присоединяется к выезду, если соседний по времени снимок с местом не дальше
OVERNIGHT = 18 * 3600  # события через одну ночь склеиваются
DAY_SHIFT = timedelta(hours=4)  # ночная съёмка относится к прошедшему дню
# Дом: регион, где снимки есть не меньше чем в 4 месяцах из окна ±6 месяцев. Жизнь дома не поездка, даже если снимков много.
HOME_MONTHS = 4
HOME_WINDOW = 6
# Остановка по дороге за границей: перерыв до трёх суток, дома до двух.
TRANSIT_GAP_SECONDS = 3 * 24 * 3600
# Короткий отрезок другого региона между двумя отрезками одного (ехали мимо, заехали на озеро) присоединяется к ним.
SANDWICH_SECONDS = 12 * 3600
THEME_VERSION = "2"  # менять при смене правил темы: готовые ответы тогда спрашиваются заново
# Подпапка серии скриншотов: «Серия 2025-03-21 21.48», а тема дописывается, как у папок по датам.
SERIES_WORD = "Серия"
MAX_IN_FOLDER = 150
# День с таким числом снимков считаем событием: его можно выделить из перегруженного месяца.
BIG_DAY = 50
# Поездка: снимки без перерыва дольше двух суток в одном регионе, не дольше месяца. Такая серия остаётся одной папкой,
# даже если переходит через границу месяца; снимки без геопозиции внутри неё относятся к ней же.
TRIP_GAP_SECONDS = 2 * 24 * 3600
TRIP_MAX_DAYS = 31
TRIP_MIN = 5
# Перерывы в съёмке до недели в том же регионе не разрывают пребывание там.
STAY_GAP_SECONDS = 7 * 24 * 3600
TRIP_CITIES = 2
THEME_SAMPLE = 40
THEME_SHARE = 0.7
# Без места у папки нет другого смысла, поэтому достаточно общей темы у половины снимков.
NO_PLACE_SHARE = 0.5
MIN_FOR_THEME = 3
MODEL_PORT = 8797
TOO_BROAD_CATEGORIES = {cat.PHOTOS, cat.USEFUL, cat.SECRET}
GENERIC_THEME = re.compile(r"^(фото|снимк|снимок|изображен|разное|разн|прочее|город|день|жизнь|быт|повседнев|нет$|без темы|картинк$)", re.I)
THEME_SYSTEM = """Найди, что объединяет снимки одной папки по смыслу: событие, занятие, место или тему. Например: зоопарк, горы, поход, праздник, велопрогулка, пикник, обед, закат, мемы, документы, кошка. Можно не строго, примерно.
theme: 1-3 слова по-русски, нижний регистр, без дат и названий городов. Если в папке две частые темы, назови обе через запятую: «горы, море». Пустая строка, если общего смысла нет.
matching: номера снимков, которые подходят под эту тему. Не включай снимки, которые на самом деле про другое.
Не выбирай пустые слова вроде «фото», «разное», «повседневная жизнь». Ответь только JSON."""


def ensure_db():
    if not REGIONS_DB.exists():
        DB.parent.mkdir(exist_ok=True)
        urllib.request.urlretrieve(REGIONS_URL, REGIONS_DB)
    if DB.exists():
        return
    DB.parent.mkdir(exist_ok=True)
    archive = DB.with_suffix(".zip")
    urllib.request.urlretrieve(URL, archive)
    with zipfile.ZipFile(archive) as z:
        z.extract(DB.name, DB.parent)
    archive.unlink()


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(min(1, math.sqrt(h)))


def region_name(name):
    short = REGION_WORDS.sub("", name).strip()
    return short or name


def load_cities():
    regions = {}
    if REGIONS_DB.exists():
        with REGIONS_DB.open(encoding="utf-8") as f:
            for line in f:
                c = line.rstrip("\n").split("\t")
                regions[c[0]] = region_name(c[2])
    cities = []
    with DB.open(encoding="utf-8") as f:
        for line in f:
            c = line.rstrip("\n").split("\t")
            # В базе варианты названий не размечены по языку, поэтому берём стандартное название.
            cities.append((float(c[4]), float(c[5]), c[1], c[8], int(c[14] or 0), regions.get(f"{c[8]}.{c[10]}")))
    return cities


def find_city(lat, lon, cities):
    """Пригород относим к крупному городу рядом, иначе берём ближайший населённый пункт."""
    near, best, best_km = [], None, MAX_CITY_KM
    for c in cities:
        if abs(c[0] - lat) > 2:
            continue
        km = distance_km(lat, lon, c[0], c[1])
        if km <= SUBURB_RADIUS_KM:
            near.append(c)
        if km < best_km:
            best, best_km = c, km
    if near:
        big = max(near, key=lambda c: c[4])
        # Пригород отдаём крупному городу, а соседний сопоставимый посёлок не забирает чужие снимки.
        if big[4] >= BIG_CITY or big[4] >= SUBURB_RATIO * max(best[4], 1):
            best = big
    return (best[2], best[3], best[5]) if best else None


def safe(name):
    return re.sub(r'[\\/:*?"<>|]', " ", name).strip()


def place_of(r, cities):
    city = find_city(r["lat"], r["lon"], cities) if "lat" in r and "lon" in r else None
    if not city:
        return NO_PLACE, None
    name, country, region = city
    # Регион подсказывает, где это, если город маленький; у столиц он повторяет название.
    if region and region.lower() not in name.lower() and name.lower() not in region.lower():
        return f"{safe(region)}, {safe(name)}, {country}", city
    return f"{safe(name)}, {country}", city


def folder_name(path, theme):
    """Тема дописывается к папке; у папки без места тема заменяет слова «Без места»."""
    if not theme:
        return path
    if path.endswith(" " + NO_PLACE):
        return path[: -len(NO_PLACE)] + theme
    return f"{path} — {theme}"


def split_by_time(items, ignore=frozenset()):
    """Месяц; если снимков больше лимита, из месяца выделяются большие дни (событие), а если и без них много,
    остаток делится на недели, а затем на дни. Возвращает пары: подпись времени и снимки.
    ignore: снимки, предложенные к удалению, в лимит не входят, ведь в папке они не останутся."""
    size = lambda group: sum(r["id"] not in ignore for r, _ in group)
    months = {}
    for r, day in items:
        months.setdefault(day.strftime("%Y-%m"), []).append((r, day))
    groups = []
    for month, in_month in months.items():
        if size(in_month) <= MAX_IN_FOLDER:
            groups.append((month, in_month))
            continue
        days = {}
        for r, day in in_month:
            days.setdefault(day.date(), []).append((r, day))
        rest = list(in_month)
        for d, in_day in sorted(days.items(), key=lambda x: -size(x[1])):
            if size(rest) <= MAX_IN_FOLDER or size(in_day) < BIG_DAY:
                break
            groups.append((f"{d:%Y-%m-%d}", in_day))
            rest = [x for x in rest if x[1].date() != d]
        if size(rest) <= MAX_IN_FOLDER:
            if rest:
                groups.append((month, rest))
            continue
        weeks = {}
        for r, day in rest:
            weeks.setdefault(day.isocalendar()[:2], []).append((r, day))
        for in_week in weeks.values():
            week_days = sorted({day.date() for _, day in in_week})
            if size(in_week) <= MAX_IN_FOLDER:
                label = f"{week_days[0]:%Y-%m-%d}" if len(week_days) == 1 else f"{week_days[0]:%Y-%m-%d}..{week_days[-1]:%d}"
                groups.append((label, in_week))
                continue
            for d in week_days:
                groups.append((f"{d:%Y-%m-%d}", [(r, day) for r, day in in_week if day.date() == d]))
    return groups


def region_of(city):
    return (city[2] or city[0], city[1]) if city else None


def split_trips(items):
    """Снимки по порядку времени; новая серия начинается после перерыва или в другом регионе."""
    groups, current, region = [], [], None
    for r, day, city in sorted(items, key=lambda x: x[1]):
        here = region_of(city)
        if current and ((day - current[-1][1]).total_seconds() > TRIP_GAP_SECONDS or (here and region and here != region)):
            groups.append(current)
            current, region = [], None
        current.append((r, day, city))
        region = region or here
    if current:
        groups.append(current)
    return groups


def group_region(group):
    found = Counter(region_of(c) for _, _, c in group if c)
    return found.most_common(1)[0][0] if found else None


def gap(a, b):
    return (b[0][1] - a[-1][1]).total_seconds()


def span_days(*groups):
    return (groups[-1][-1][1] - groups[0][0][1]).days


def is_trip(group):
    return len(group) >= TRIP_MIN and span_days(group) <= TRIP_MAX_DAYS


def home_regions(items):
    """Функция «дата → домашние регионы» по всем снимкам с местом."""
    months = {}
    for _, day, city in items:
        if city:
            months.setdefault(region_of(city), set()).add(day.year * 12 + day.month - 1)

    def at(day):
        m = day.year * 12 + day.month - 1
        return {region for region, found in months.items() if sum(abs(x - m) <= HOME_WINDOW for x in found) >= HOME_MONTHS}
    return at


def is_home(group, home):
    region = group_region(group)
    return bool(region) and region in home(group[0][1]) and region in home(group[-1][1])


def trip_like(group, home):
    """Поездка: короткая съёмка не дома. Дома снимают раз в два дня, и порог перерыва разрезал бы месяцы случайно."""
    return is_trip(group) and not is_home(group, home)


def group_country(group):
    found = Counter(c[1] for _, _, c in group if c)
    return found.most_common(1)[0][0] if found else None


def absorb_sandwiched(segments):
    """Короткий отрезок другого региона между двумя отрезками одного региона и близкими по времени входит в них:
    ближайший пункт у озера мог оказаться за границей."""
    segments = [list(s) for s in segments]
    changed = True
    while changed:
        changed = False
        for i in range(1, len(segments) - 1):
            a, b, c = segments[i - 1], segments[i], segments[i + 1]
            ra, rb, rc = group_region(a), group_region(b), group_region(c)
            if (ra and rb and ra == rc != rb and (b[-1][1] - b[0][1]).total_seconds() < SANDWICH_SECONDS
                    and gap(a, b) < SANDWICH_SECONDS and gap(b, c) < SANDWICH_SECONDS):
                segments[i - 1:i + 2] = [a + b + c]
                changed = True
                break
    return segments


def join_trips(segments, home=None):
    """Отрезки одного региона с перерывом до недели склеиваем в пребывание; короткие отрезки по дороге
    рядом с поездкой (не дальше двух суток) относим к ней."""
    at = home or (lambda day: set())
    stays = []
    for seg in segments:
        prev = stays[-1] if stays else None
        regions = {group_region(prev), group_region(seg)} - {None} if prev else set()
        if prev and len(regions) <= 1 and gap(prev, seg) <= STAY_GAP_SECONDS:
            prev.extend(seg)
        else:
            stays.append(list(seg))
    joined = list(stays)
    # Повторяем, пока что-то присоединяется: остановки по дороге идут цепочкой.
    changed = True
    while changed:
        changed = False
        for i, seg in enumerate(joined):
            if len(seg) >= TRIP_MIN:
                continue
            country = group_country(seg)
            abroad = bool(country) and country not in {c for _, c in at(seg[0][1])}
            limit = TRANSIT_GAP_SECONDS if abroad else TRIP_GAP_SECONDS
            near = [joined[j] for j in (i - 1, i + 1) if 0 <= j < len(joined) and is_trip(joined[j])]
            # Остановка по дороге не бывает в другой стране: три снимка из другой страны не часть поездки по своей.
            near = [n for n in near if not (country and group_country(n) and group_country(n) != country)
                    and min(abs(gap(seg, n)), abs(gap(n, seg))) <= limit
                    and span_days(*sorted([seg, n], key=lambda g: g[0][1])) <= TRIP_MAX_DAYS]
            if near:
                target = min(near, key=lambda n: min(abs(gap(seg, n)), abs(gap(n, seg))))
                target.extend(seg)
                target.sort(key=lambda x: x[1])
                del joined[i]
                changed = True
                break
    return joined


def trip_place(group):
    """Регион и самые частые города поездки в том же виде, что у папки одного города."""
    placed = [city for _, _, city in group if city]
    if not placed:
        return NO_PLACE
    region, country = Counter(region_of(c) for c in placed).most_common(1)[0][0]
    counts = Counter(c[0] for c in placed if region_of(c) == (region, country))
    names = sorted(counts, key=lambda n: (-counts[n], n))[:TRIP_CITIES]
    parts = [] if any(region.lower() in n.lower() or n.lower() in region.lower() for n in names) else [region]
    return ", ".join(safe(x) for x in parts + names + [country])


def trip_label(first, last):
    if (first.year, first.month) == (last.year, last.month):
        return f"{first:%Y-%m}"
    # Полные даты с обеих сторон: «2025-01–02» читается как 2 января. Начало впереди, так папки идут по порядку.
    return f"{first:%Y-%m} – {last:%Y-%m}"


def has_gps(r):
    return "lat" in r and "lon" in r


def home_place(group):
    """Привычное место отрезка: снимок с геопозицией, рядом с которым (15 км) больше всего разных дней съёмки."""
    gps = [(r, day) for r, day, _ in group if has_gps(r)]
    if not gps:
        return None
    candidates, seen = [], set()
    for r, _ in gps:
        key = (round(r["lat"], 2), round(r["lon"], 2))
        if key not in seen:
            seen.add(key)
            candidates.append(r)
    best, best_days = None, -1
    for c in candidates:
        days = {(day - DAY_SHIFT).date() for r, day in gps if distance_km(c["lat"], c["lon"], r["lat"], r["lon"]) <= HOME_RADIUS_KM}
        if len(days) > best_days:
            best, best_days = c, len(days)
    return best["lat"], best["lon"]


def shooting_sessions(group):
    result, current = [], []
    for x in group:
        if current and (x[1] - current[-1][1]).total_seconds() > SESSION_GAP:
            result.append(current)
            current = []
        current.append(x)
    if current:
        result.append(current)
    return result


def split_events(group, ignore, home=None):
    """События долгого пребывания и остаток, который остаётся в папках по месяцам.
    Поездка (is_trip) уже одна папка, её не дробим; тем более короткий отрезок."""
    group = sorted(group, key=lambda x: x[1])
    if trip_like(group, home or (lambda day: set())) or span_days(group) <= EVENT_SCOPE_DAYS:
        return [], group
    kept = lambda xs: sum(r["id"] not in ignore for r, _, _ in xs)
    per_day = Counter((day - DAY_SHIFT).date() for r, day, _ in group if r["id"] not in ignore)
    background = max(1, median(per_day.values())) if per_day else 1
    home = home_place(group)
    far = lambda r: has_gps(r) and home and distance_km(home[0], home[1], r["lat"], r["lon"]) > FAR_KM
    events = []
    for session in shooting_sessions(group):
        placed = [r for r, _, _ in session if has_gps(r)]
        away = placed and sum(far(r) for r in placed) * 2 >= len(placed)
        if kept(session) >= EVENT_MIN and kept(session) >= BURST * background:
            # Событие определено временем, поэтому в него входит весь сеанс.
            events.append(list(session))
        elif away:
            # На выезде остаются снимки далеко от дома и снимки без места рядом с ними по времени.
            located = [(day, far(r)) for r, day, _ in session if has_gps(r)]

            def joins(x):
                r, day, _ = x
                if has_gps(r):
                    return far(r)
                moment, is_far = min(located, key=lambda g: abs((g[0] - day).total_seconds()))
                return is_far and abs((moment - day).total_seconds()) <= ATTACH_SECONDS
            part = [x for x in session if joins(x)]
            if kept(part) >= AWAY_MIN:
                events.append(part)
    merged = []
    for event in events:
        if merged and (event[0][1] - merged[-1][-1][1]).total_seconds() <= OVERNIGHT:
            merged[-1].extend(event)
        else:
            merged.append(list(event))
    taken = {r["id"] for event in merged for r, _, _ in event}
    return merged, [x for x in group if x[0]["id"] not in taken]


def event_label(event):
    first, last = (event[0][1] - DAY_SHIFT).date(), (event[-1][1] - DAY_SHIFT).date()
    if first == last:
        return f"{first:%Y-%m-%d}"
    return f"{first:%Y-%m-%d}..{last:%d}" if first.month == last.month else f"{first:%Y-%m-%d}..{last:%m-%d}"


def build_groups(rows, cities, categories, place_cache=None, ignore=frozenset(), kinds=None, series=None, topics=None):
    """Фото раскладываем по поездкам, а в остальное время по месяцам и городам; остальное по категориям.
    Долгое пребывание: события (всплеск съёмки или выезд далеко от дома) идут в свои папки с датой.
    Скриншоты одной серии (series: id снимка → метка серии) лежат в подпапке своей категории.
    Возвращает папки с датой, папки категорий и города."""
    by_category, places, dated_items = {}, {}, []
    series = series or {}
    topics = topics or {}
    cache = place_cache if place_cache is not None else {}
    for r in rows:
        if r["id"] not in cache:
            cache[r["id"]] = place_of(r, cities)
        place, city = cache[r["id"]]
        places[r["id"]] = city
        category = cat.modern(categories.get(r["id"]) or NO_CATEGORY)
        # Дата файла означает дату экспорта, а не съёмки, поэтому такие снимки остаются в своей категории.
        # Скриншот с датой съёмки не фотография места: он остаётся в своей категории.
        if category in PHOTO_CATEGORIES and r.get("date_source") == "exif" and r.get("date") and not r.get("screenshot"):
            dated_items.append((r, datetime.fromtimestamp(r["date"]), city))
        elif r["id"] in series:
            by_category.setdefault(f"{safe(category)}/{SERIES_WORD} {series[r['id']]}", []).append(r)
        elif category == cat.USEFUL and topics.get(r["id"]):
            by_category.setdefault(f"{safe(category)}/{safe(topics[r['id']])}", []).append(r)
        else:
            by_category.setdefault(safe(category), []).append(r)
    by_category = split_useful(by_category, kinds or {}, ignore)
    by_category = split_undated(by_category, kinds or {}, ignore)
    dated, stays = {}, {}
    home = home_regions(dated_items)
    for group in join_trips(absorb_sandwiched(split_trips(dated_items)), home):
        events, group = split_events(group, ignore, home)
        for event in events:
            label = event_label(event)
            dated.setdefault(f"{label[:4]}/{label} {trip_place(event)}", []).extend(r for r, _, _ in event)
        if not group:
            continue
        first, last = group[0][1], group[-1][1]
        if trip_like(group, home):
            label = trip_label(first, last)
            key = f"{label[:4]}/{label} {trip_place(group)}"
            # Две разные поездки с одним названием не должны слиться в одну папку.
            if key in dated:
                key = f"{first:%Y}/{event_label(group)} {trip_place(group)}"
            dated.setdefault(key, []).extend(r for r, _, _ in group)
            continue
        # Долгое пребывание в одном регионе делим по месяцам, а не по районам и пригородам:
        # иначе месяц на одном месте распадается на несколько папок. Снимки без геопозиции остаются в нём же.
        region = group_region(group)
        for label, in_group in split_by_time([(r, day) for r, day, _ in group], ignore):
            stays.setdefault((label, region), []).extend((r, day, cache[r["id"]][1]) for r, day in in_group)
    # Отрезки одного месяца и региона называем вместе, иначе порядок городов в названии может разойтись.
    for (label, _), items in stays.items():
        dated.setdefault(f"{label[:4]}/{label} {trip_place(items)}", []).extend(r for r, _, _ in items)
    return list(dated.items()), list(by_category.items()), places


def split_undated(by_category, kinds, ignore=frozenset()):
    """Фото без даты съёмки лежат в одной папке, а внутри неё делятся по виду снимка. Малые группы остаются в корне."""
    photos = by_category.pop(safe(cat.PHOTOS), [])
    groups = {}
    for r in photos:
        groups.setdefault(cat.PHOTO_SUBFOLDERS.get(kinds.get(r["id"], "")), []).append(r)
    root = list(groups.pop(None, []))
    for sub, items in groups.items():
        # Предложенные к удалению в папке не останутся, поэтому в минимум не входят.
        if sum(r["id"] not in ignore for r in items) >= cat.PHOTO_SUBFOLDER_MIN:
            by_category[f"{cat.PHOTO_FOLDER}/{sub}"] = items
        else:
            root.extend(items)
    if root:
        by_category[cat.PHOTO_FOLDER] = root
    return by_category


def split_useful(by_category, kinds, ignore=frozenset()):
    """Подпапки «Полезного» по теме: малые темы сливаются в «Прочее», слишком большая делится по виду экрана.
    Папки серий остаются как есть."""
    prefix = f"{safe(cat.USEFUL)}/"
    kept = lambda items: sum(r["id"] not in ignore for r in items)
    topics = {k: v for k, v in by_category.items() if k.startswith(prefix) and "/" + SERIES_WORD + " " not in k}
    other = f"{prefix}{cat.USEFUL_OTHER}"
    for key, items in topics.items():
        if key != other and kept(items) < cat.USEFUL_TOPIC_MIN:
            by_category.pop(key)
            by_category.setdefault(other, []).extend(items)
        elif kept(items) > cat.USEFUL_TOPIC_MAX:
            screens = [r for r in items if kinds.get(r["id"], "") == cat.SCREEN_FORM]
            posts = [r for r in items if r not in screens]
            # Делим, только если обе части не пустяк, иначе папка остаётся целой.
            if kept(screens) >= cat.USEFUL_TOPIC_MIN and kept(posts) >= cat.USEFUL_TOPIC_MIN:
                by_category.pop(key)
                by_category[f"{key}/{cat.USEFUL_SCREENS}"] = screens
                by_category[f"{key}/{cat.USEFUL_POSTS}"] = posts
    return by_category


def delete_layout(home, table):
    """Всё предложенное к удалению лежит в отдельной папке, разделённой по причине."""
    target = dict(home)
    for item_id in home:
        row = table[item_id]
        if row["verdict"] != "reject":
            continue
        kind = cat.DELETE_COPIES if row.get("duplicate") == "1" else cat.DELETE_SCREENS if row["source"] == "screen" else cat.DELETE_PHOTOS
        target[item_id] = f"{cat.DELETE_FOLDER}/{kind}"
    return target


def theme_key(items):
    return hashlib.sha256((THEME_VERSION + "|" + "|".join(sorted(r["id"] for r in items))).encode()).hexdigest()


def clean_theme(theme):
    theme = safe(re.sub(r"\s+", " ", theme or "")).strip(" .,-—")
    if not theme or len(theme) > 40 or len(theme.split()) > 4 or GENERIC_THEME.search(theme):
        return None
    return theme.lower()


def theme_sample(items):
    """Выборка для вопроса о теме: с каждого дня берётся не больше доли всей выборки, поэтому один большой день
    не задаёт тему папке, а маленький день, где снимков и так мало, не весит больше своих снимков."""
    days = {}
    for r in sorted(items, key=lambda r: r.get("date") or 0):
        key = (datetime.fromtimestamp(r["date"]) - DAY_SHIFT).date() if r.get("date") else None
        days.setdefault(key, []).append(r)
    # Дней больше выборки: берём равномерно разбросанные дни, иначе описания не поместятся в контекст модели.
    keys = list(days)
    if len(keys) > THEME_SAMPLE:
        step = len(keys) / THEME_SAMPLE
        keys = [keys[int(i * step)] for i in range(THEME_SAMPLE)]
    per_day = max(1, THEME_SAMPLE // len(keys))
    return [r for key in keys for r in days[key][::max(1, -(-len(days[key]) // per_day))][:per_day]]


def ask_theme(items, descriptions, port=MODEL_PORT, share=THEME_SHARE):
    picked = theme_sample(items)
    known = [(i + 1, descriptions[r["id"]]) for i, r in enumerate(picked) if r["id"] in descriptions]
    if len(known) < MIN_FOR_THEME:
        return None
    text = "\n".join(f"{i}. {d[:220]}" for i, d in known)
    schema = {"type": "object", "properties": {"theme": {"type": "string"}, "matching": {"type": "array", "items": {"type": "integer"}}}, "required": ["theme", "matching"]}
    answer = chat(port, {"messages": [
        {"role": "system", "content": THEME_SYSTEM},
        {"role": "user", "content": "Описания снимков одной папки:\n" + text},
    ], "temperature": 0, "seed": 1, "max_tokens": 500, "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_schema", "json_schema": {"name": "theme", "schema": schema}}})
    theme = clean_theme(answer["theme"])
    valid = {i for i, _ in known}
    matched = {i for i in answer["matching"] if i in valid}
    # Долю считаем сами: модели нельзя доверять в подсчёте, а снимки без описания идут в знаменатель.
    return theme if theme and len(matched) / len(picked) >= share else None


def themes_for(folders, out, ignore=frozenset()):
    """Темы папок. Готовые ответы не запрашиваются повторно, пока состав папки не изменится.
    ignore: снимки, предложенные к удалению. Тема описывает то, что в папке останется."""
    folders = [(path, [r for r in items if r["id"] not in ignore] or items) for path, items in folders]
    cache_path = out / "folder_themes.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    descriptions = {}
    store = out / "llm.jsonl"
    if store.exists():
        for line in store.read_text(encoding="utf-8").splitlines():
            a = json.loads(line)
            if cat.modern(a.get("category")) == cat.SECRET:
                descriptions.pop(a["id"], None)
            else:
                descriptions[a["id"]] = a.get("description") or ""
    todo = [(path, items) for path, items in folders if len(items) >= MIN_FOR_THEME and theme_key(items) not in cache and any(r["id"] in descriptions for r in items)]
    if todo:
        with local_server(MODEL_PORT):
            for path, items in todo:
                try:
                    cache[theme_key(items)] = ask_theme(items, descriptions, share=share_for(path))
                except Exception as exc:
                    print(f"тема папки: ошибка {type(exc).__name__}", flush=True)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        cache_path.chmod(0o600)
    categories = {}
    table = out / "categories.csv"
    if table.exists():
        with table.open(encoding="utf-8") as f:
            categories = {row["file"]: row["category"] for row in csv.DictReader(f)}
    return {path: cache.get(theme_key(items)) or category_theme(items, categories) for path, items in folders}


def series_folders(by_category):
    """Папки серий скриншотов: им, как и папкам по датам, нужна тема."""
    return [(path, items) for path, items in by_category if f"/{SERIES_WORD} " in path]


def share_for(path):
    return NO_PLACE_SHARE if path.endswith(" " + NO_PLACE) or f"/{SERIES_WORD} " in path else THEME_SHARE


def category_theme(items, categories):
    """Запасной вариант: описания могут не называть тему прямо, а категория у снимков уже есть."""
    if len(items) < MIN_FOR_THEME:
        return None
    top, count = Counter(categories.get(r["id"]) for r in items).most_common(1)[0]
    if not top or top in TOO_BROAD_CATEGORIES or count / len(items) < THEME_SHARE:
        return None
    return clean_theme(top.split(",")[0])


def normal(path):
    # Файловая система может хранить «ё» и «й» в другой форме Unicode, чем индекс.
    return unicodedata.normalize("NFC", str(path))


def remove_previous(dest):
    """Удаляет прошлую раскладку, только если там нет ничего, кроме файлов из её индекса."""
    index = dest / "index.csv"
    if not dest.exists():
        return
    if not index.exists():
        if any(dest.iterdir()):
            raise SystemExit(f"В {dest} есть файлы без индекса, ничего не меняю")
        return
    with index.open(encoding="utf-8") as f:
        known = {normal(Path(row["folder"]) / Path(row["file"]).name) for row in csv.DictReader(f)}
    actual = {normal(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file() and p.name not in ("index.csv", ".DS_Store")}
    extra = actual - known
    if extra:
        raise SystemExit(f"В {dest} есть посторонние файлы ({len(extra)}), ничего не меняю")
    shutil.rmtree(dest)


def clone(src, dst):
    """На APFS копия не занимает места, пока файл не изменён."""
    if subprocess.run(["cp", "-c", str(src), str(dst)], capture_output=True).returncode != 0:
        shutil.copy2(src, dst)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, help="папка с исходными фото")
    ap.add_argument("--out", default=str(HERE / "out"))
    ap.add_argument("--dest", default=str(HERE / "sorted"))
    opt = ap.parse_args()
    ensure_db()
    source, dest = Path(opt.source).expanduser(), Path(opt.dest).expanduser()
    rows = [json.loads(line) for line in (Path(opt.out) / "results.jsonl").read_text().splitlines() if line.strip()]
    cities = load_cities()
    present = [r for r in rows if (source / r["id"]).exists()]
    table = Path(opt.out) / "categories.csv"
    if not table.exists():
        raise SystemExit(f"Нет {table}: сначала нужны категории, запустите build_report.py")
    with table.open(encoding="utf-8") as f:
        saved = list(csv.DictReader(f))
    categories = {row["file"]: row["category"] for row in saved}
    dated, by_category, places = build_groups(present, cities, categories, kinds={row["file"]: row.get("kind", "") for row in saved},
                                              series={row["file"]: row["shot_series"] for row in saved if row.get("shot_series")},
                                              topics={row["file"]: row["useful_topic"] for row in saved if row.get("useful_topic")})
    themes = themes_for(dated + series_folders(by_category), Path(opt.out))
    folders = dated + by_category
    remove_previous(dest)
    dest.mkdir(parents=True, exist_ok=True)
    dest.chmod(0o700)
    index, copied = [], 0
    for path, items in folders:
        name = folder_name(path, themes.get(path))
        for r in items:
            target = dest / name / Path(r["id"]).name
            target.parent.mkdir(parents=True, exist_ok=True)
            clone(source / r["id"], target)
            copied += 1
            city = places[r["id"]]
            index.append({"file": r["id"], "folder": name, "city": city[0] if city else "", "country": city[1] if city else ""})
    with (dest / "index.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["file", "folder", "city", "country"])
        w.writeheader()
        w.writerows(index)
    (dest / "index.csv").chmod(0o600)
    print(f"Скопировано {copied}, нет исходника {len(rows) - len(present)}. Папок: {len(folders)}, с темой: {sum(1 for t in themes.values() if t)}")


if __name__ == "__main__":
    main()
