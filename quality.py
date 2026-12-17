"""Композиция и дефекты кадра по измерениям анализатора.

Эти оценки только выбирают лучший кадр серии и объясняют выбор. Сами по себе они не повод удалять:
каждая из них ошибается чаще, чем общие признаки слабого кадра.
У разборов, сделанных до появления измерений, полей нет, и оценки на них не влияют.

Всё проверено на настоящих снимках. Наклон берётся с датчика телефона: оценка горизонта по Apple Vision
ошибалась в большинстве случаев. Грязный объектив не проверяется: системная оценка и локальная модель
принимали за него туман, дымку и ночное небо. Проваленные тени тоже не считаются: темнота почти всегда
оказывалась замыслом, это ночь, силуэт или вид из тёмной комнаты. Тёмное лицо ловит отдельный признак.
"""

# Глаза считаются закрытыми, когда согласны оба способа: контур глаза и отдельный детектор моргания.
# Очень узкий контур достаточен и сам: сквозь очки детектор моргания закрытые глаза пропускает.
# В обоих случаях голова не опущена: опущенный взгляд по самим глазам от закрытых почти не отличается.
EYES_CLOSED_BELOW, EYES_SHUT_BELOW = 0.15, 0.08
HEAD_DOWN_FROM = 0.27  # радианы, положительные вниз
# Наклон кадра в градусах: ниже первого не отличить от дрожания рук, выше последнего это приём или съёмка лёжа.
TILT_FROM, TILT_FULL, TILT_REMARK, TILT_INTENDED = 4.0, 10.0, 5.0, 15.0
CLIPPED_HIGH = 0.1
# На снимке с текстом белое это бумага или фон страницы, а не пересвет.
MANY_WORDS = 12
FACE_DARK_BELOW, FACE_BEHIND_FRAME = 70, 35
# Крупный объект занимает кадр целиком, и говорить о его месте у края бессмысленно.
LARGE_SUBJECT = 0.35
# Балл композиции нейросети идёт от 1 до 5. Вес мал: на слепой проверке она угадала выбор пользователя
# в двух третях пар, где разница была заметна.
MODEL_WEIGHT, MODEL_LIMIT = 0.05, 0.06
EDGE, NEAR_EDGE = 0.005, 0.15
# Главными и обрезанными считаются только крупные лица: мелкие это прохожие, отражения и экраны.
MAIN_FACE_WIDTH = 0.15
# Меньшая разница поправок внутри серии это шум измерений: порядок кадров не меняется.
MIN_DIFFERENCE = 0.02

PENALTY_EYES, PENALTY_COMPOSITION = 0.15, 0.12
PENALTY_BACKLIT, PENALTY_HIGHLIGHTS = 0.05, 0.06
BONUS_SMILE = 0.015


def faces_of(r):
    return r.get("face_details") or []


def main_faces(r):
    return [f for f in faces_of(r) if f["box"][2] >= MAIN_FACE_WIDTH]


def main_box(r):
    """Главное в кадре: все крупные лица вместе, без них небольшой заметный объект."""
    boxes = [f["box"] for f in main_faces(r)]
    if boxes:
        left, bottom = min(b[0] for b in boxes), min(b[1] for b in boxes)
        return [left, bottom, max(b[0] + b[2] for b in boxes) - left, max(b[1] + b[3] for b in boxes) - bottom]
    subject = r.get("subject")
    return subject if subject and subject[2] * subject[3] < LARGE_SUBJECT else None


def near_edge(r):
    box = main_box(r)
    if box is None:
        return False
    x = box[0] + box[2] / 2
    return min(x, 1 - x) < NEAR_EDGE


def face_cut(r):
    """Лицо упирается в боковой или верхний край. Нижний не считается: так выглядит обычный крупный портрет."""
    return any(b[0] <= EDGE or b[0] + b[2] >= 1 - EDGE or b[1] + b[3] >= 1 - EDGE for b in (f["box"] for f in main_faces(r)))


def tilt_amount(r):
    """От 0 до 1 по замеру датчика. Без замера и при намеренном наклоне 0."""
    tilt = abs(r.get("roll") or 0)
    if tilt > TILT_INTENDED:
        return 0.0
    return min(1.0, max(0.0, (tilt - TILT_FROM) / (TILT_FULL - TILT_FROM)))


def geometry(r, cut=True, level=True):
    """Доля штрафа за обрезанное лицо и наклон, от 0 до 1. Флаги отключают несравнимые части."""
    penalty = 0.0
    if cut and face_cut(r):
        penalty += 0.4
    if level:
        penalty += 0.4 * tilt_amount(r)
    return min(1.0, penalty)


def eyes_closed(r):
    return any(f.get("eyes", 1) < (EYES_CLOSED_BELOW if f.get("blink") else EYES_SHUT_BELOW)
               and f.get("pitch", 0) < HEAD_DOWN_FROM for f in faces_of(r))


def backlit(r):
    luma = r.get("face_luma")
    return luma is not None and luma < FACE_DARK_BELOW and r.get("mean_luma", 0) - luma > FACE_BEHIND_FRAME


def blown_out(r):
    return r.get("clip_high", 0) > CLIPPED_HIGH and len((r.get("text") or "").split()) < MANY_WORDS


def defects(r):
    """Замечания человеческими словами. Без точек и скобок: страница разбирает по ним пояснение."""
    found = []
    if eyes_closed(r):
        found.append("закрыты глаза")
    if face_cut(r):
        found.append("лицо обрезано краем кадра")
    elif near_edge(r):
        found.append("главный объект прижат к краю")
    if tilt_amount(r) > 0 and abs(r["roll"]) >= TILT_REMARK:
        found.append(f"кадр наклонён на {abs(r['roll']):.0f}°")
    if backlit(r):
        found.append("лицо в тени на светлом фоне")
    if blown_out(r):
        found.append("выбиты светлые участки")
    return found


def adjustments(group):
    """Поправки к баллам кадров серии по признакам, в том же порядке: словарь «признак: прибавка».

    Признак учитывается, только когда измерен у всех кадров одинаково: иначе кадр, где лицо
    не нашлось, выигрывал бы у такого же кадра с найденным лицом.
    """
    # Серия из разбора, начатого до обновления: часть строк без измерений.
    if not all("face_details" in r for r in group):
        return [{} for _ in group]
    faces = all(faces_of(r) for r in group)
    level = all(r.get("roll") is not None for r in group)
    scored = all("composition_model" in r for r in group)
    best = max(r["composition_model"] for r in group) if scored else None
    found = []
    for r in group:
        parts = {"geometry": -PENALTY_COMPOSITION * geometry(r, cut=faces, level=level)}
        if best is not None:
            parts["composition"] = -min(MODEL_LIMIT, MODEL_WEIGHT * (best - r["composition_model"]))
        if blown_out(r):
            parts["highlights"] = -PENALTY_HIGHLIGHTS
        if faces:
            if eyes_closed(r):
                parts["eyes"] = -PENALTY_EYES
            if backlit(r):
                parts["backlit"] = -PENALTY_BACKLIT
            parts["smile"] = BONUS_SMILE * sum(bool(f.get("smile")) for f in faces_of(r)) / len(faces_of(r))
        found.append(parts)
    return found
