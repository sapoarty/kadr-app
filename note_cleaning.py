"""Remove app interface text and unsupported claims from model records."""
import re

UI_LINE = re.compile(r"^(отправить в чат|отправить|поделиться|ответить|ответ|переслать|подписаться|подписки|подписан\w*|сохранить|сохранено|нравится|лайк\w*|комментари\w*|читать далее|ещё|еще|показать (ещё|еще|больше)|share|reply|forward|send|subscribe|follow|following|like|likes|save|saved|comment|comments|more|вчера|сегодня|yesterday|today|\d{1,2}:\d{2}|\d+([.,]\d+)?\s*(к|тыс\.?|млн|k|m)?)[\s.!:]*$", re.I)
UI_PHRASE = re.compile(r"отправить в чат|поделиться|кнопк|подписаться|\bлайк|нажать|нажмите|в приложении|на экране|скриншот", re.I)
MIN_SUPPORT = 0.3


def _stems(text):
    return [word.lower()[:5] for word in re.findall(r"[\wёЁ]{4,}", text)]


def support(text, source):
    known = set(_stems(source))
    words = _stems(text)
    return sum(w in known for w in words) / max(1, len(words))


def normalize_tags(tags, limit=8):
    """Вид, который принимает Obsidian: нижний регистр, без пробелов и знаков, не только цифры."""
    seen = []
    for tag in tags:
        tag = re.sub(r"[^\wёЁ/-]+", "-", tag.strip().lstrip("#").lower()).strip("-_/")
        if tag and not tag.isdigit() and tag not in seen and not UI_PHRASE.search(tag):
            seen.append(tag)
    return seen[:limit]


LINK = re.compile(r"https?://[^\s<>\"')\]]+|www\.[^\s<>\"')\]]+|(?<![@\w.-])[\w-]+(?:\.[\w-]+)*\.(?:com|ru|org|net|io|ai|app|dev|me|tv|gg|co|рф|su|edu|gov|info|xyz)(?:/[^\s<>\"')\]]*)?", re.I)


def find_links(text):
    seen = []
    for match in LINK.findall(text):
        link = match.rstrip(".,;:!?")
        if link.lower() not in (x.lower() for x in seen):
            seen.append(link)
    return seen


def unsupported_numbers(text, source):
    known = set(re.findall(r"\d+", source))
    return sorted({n for n in re.findall(r"\d+", text) if n not in known})


def clean_record(record, screen=True):
    """Текст и ссылки только из распознавания, а выводы модели проверяются по этому же тексту."""
    source = record.get("ocr_text") or ""
    # Отдельные числа в документе могут быть данными, а не счётчиками интерфейса.
    lines = [line for line in source.splitlines() if not (screen and UI_LINE.match(line.strip()))]
    record["content_text"] = "\n".join(lines).strip()
    record["links"] = find_links(source)
    record["tags"] = normalize_tags(record.get("tags") or [])
    kept = [p for p in record["key_points"] if not UI_PHRASE.search(p) and support(p, source) >= MIN_SUPPORT and not unsupported_numbers(p, source)]
    record["dropped_points"] = len(record["key_points"]) - len(kept)
    record["key_points"] = kept
    record["ocr_words"] = len(_stems(source))
    record["unverified_numbers"] = unsupported_numbers(f"{record['what']} {record['why']}", source)
    return record
