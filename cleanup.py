"""Что в снимках секретно и какие скрины повторяют друг друга."""
import re
from pathlib import Path

# Одно слово «баланс», «паспорт» или «токен» встречается в статьях и приложениях учёта расходов,
# поэтому нужно само значение: пароль после двоеточия, номер документа или карты.
SECRET = re.compile(
    r"(парол\w*|password|passcode|пин-?код|\bpin\b)\s*[:=]\s*(?=\S*\d)\S{4,}"
    r"|\bc[vc][vc]2?\b\D{0,6}\d{3}\b"
    r"|(seed|recovery) (phrase|code)s?\s*[:=]|резервн\w+ код\w*\s*[:=]"
    r"|(api[ _-]?key|secret[ _-]?key|access[ _-]?token|токен)\s*[:=]\s*[\"']?(?=\S*\d)[A-Za-z0-9_\-.]{16,}"
    r"|\bsk-[A-Za-z0-9_-]{20,}|\bghp_[A-Za-z0-9]{30,}"
    r"|(снилс)\D{0,20}\d{3}[- ]?\d{3}[- ]?\d{3}"
    r"|(\bинн\b)\D{0,10}\d{10,12}\b"
    r"|\bIBAN\b\W{0,5}[A-Z]{2}\d{2}[ A-Z0-9]{11,}"
    r"|код подтверждения\D{0,15}\b\d{4,8}\b|verification code\D{0,15}\b\d{4,8}\b",
    re.I)
# Паспорт: само слово и где-то рядом серия с номером, машиночитаемая строка или код подразделения.
PASSPORT = re.compile(r"паспорт|passport|выдан\w* .{0,40}(уфмс|мвд)|уфмс", re.I | re.S)
PASSPORT_VALUE = re.compile(r"\b\d{2} ?\d{2} ?№? ?\d{6}\b|\b\d{2} №? ?\d{7}\b|P<[A-Z]{3}|\b\d{3}-\d{3}\b")


def luhn_card(text):
    for m in re.finditer(r"\b(?:\d[ -]?){13,19}\b", text):
        digits = [int(c) for c in m.group() if c.isdigit()]
        total = sum(x if i % 2 == 0 else (x * 2 - 9 if x * 2 > 9 else x * 2) for i, x in enumerate(reversed(digits)))
        # Первая цифра настоящих карт 2–6: иначе под проверку попадают номера заказов и штрихкоды.
        if total % 10 == 0 and 2 <= digits[0] <= 6 and len(set(digits)) > 1:
            return True
    return False


def looks_secret(text):
    return bool(SECRET.search(text) or (PASSPORT.search(text) and PASSPORT_VALUE.search(text)) or luhn_card(text))


# Повторные скрины: тот же экран, снятый ещё раз вскоре после первого.
REPEAT_SECONDS = 600
REPEAT_DIST, REPEAT_TEXT = 0.3, 0.9
# Без текста сравнивать нечего, поэтому картинка должна совпадать заметно точнее.
WORDLESS_DIST, FEW_WORDS = 0.15, 5
EDITED = re.compile(r"^(.*?)_E(\d+)\.\w+$", re.I)


def words(shot):
    # Часы и заряд в строке состояния меняются между одинаковыми скринами, поэтому числа не считаем.
    return {w for w in re.findall(r"[^\W\d_]{3,}", (shot.get("text") or "").lower())}


def same_screen(a, b, dist):
    if abs(a["date"] - b["date"]) > REPEAT_SECONDS:
        return False
    wa, wb = words(a), words(b)
    if len(wa) < FEW_WORDS and len(wb) < FEW_WORDS:
        return dist(a, b) <= WORDLESS_DIST
    return dist(a, b) <= REPEAT_DIST and len(wa & wb) / max(1, len(wa | wb)) >= REPEAT_TEXT


def redundant_shots(shots, dist, decisions):
    """Скрины, у которых остаётся замена: {id: причина}. Чувствительные не трогаем, а ради удалённого
    вручную кадра не удаляется ни один другой."""
    found = {}
    pool = [s for s in shots if not s.get("sensitive") and decisions.get(s["id"]) != "reject"]
    # Обрезанный на iPhone скрин приходит парой IMG_1234 и IMG_E1234: нужен обрезанный.
    edited = {}
    for s in pool:
        match = EDITED.match(Path(s["filename"]).name)
        if match:
            edited[(match.group(1).lower(), match.group(2), int(s["date"]))] = s
    for s in pool:
        match = re.match(r"^(.*?)_(\d+)\.\w+$", Path(s["filename"]).name)
        twin = edited.get((match.group(1).lower(), match.group(2), int(s["date"]))) if match else None
        if twin:
            found[s["id"]] = f"есть обрезанная вами версия {Path(twin['filename']).name}"
    kept = []
    for s in sorted(pool, key=lambda s: -s["date"]):
        if s["id"] in found:
            continue
        twin = next((k for k in kept if same_screen(s, k, dist)), None)
        if twin:
            found[s["id"]] = f"повтор скрина {Path(twin['filename']).name}"
        else:
            kept.append(s)
    return found
