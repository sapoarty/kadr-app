"""Сжатие видео 4K до 1080p встроенной утилитой macOS. Дата съёмки и место сохраняются."""
import os, shutil, struct, subprocess
from pathlib import Path

AVCONVERT = "/usr/bin/avconvert"
PRESET = "PresetHEVC1920x1080"
# Только эти форматы утилита читает и записывает без смены расширения.
EXTENSIONS = {".mov", ".mp4", ".m4v"}
UHD_WIDTH = 3840


def _boxes(f, start, end):
    """Блоки MP4/MOV внутри отрезка файла: тип, начало и конец содержимого."""
    while start + 8 <= end:
        f.seek(start)
        size, kind = struct.unpack(">I4s", f.read(8))
        header = 8
        if size == 1:
            size, header = struct.unpack(">Q", f.read(8))[0], 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield kind, start + header, start + size
        start += size


def info(path):
    """Длинная сторона кадра и длительность в секундах. None, если файл не читается или обрезан."""
    try:
        with Path(path).open("rb") as f:
            moov = next(((a, b) for k, a, b in _boxes(f, 0, os.fstat(f.fileno()).st_size) if k == b"moov"), None)
            if not moov:
                return None
            side, duration = 0, 0.0
            for kind, a, b in _boxes(f, *moov):
                if kind == b"mvhd":
                    f.seek(a)
                    long = f.read(1) == b"\x01"
                    f.seek(a + (20 if long else 12))
                    scale, length = struct.unpack(">IQ" if long else ">II", f.read(12 if long else 8))
                    duration = length / scale if scale else 0.0
                elif kind == b"trak":
                    for inner, _, d in _boxes(f, a, b):
                        if inner == b"tkhd":
                            # Размер кадра записан последними восемью байтами, у звуковых дорожек он нулевой.
                            f.seek(d - 8)
                            width, height = struct.unpack(">II", f.read(8))
                            side = max(side, width >> 16, height >> 16)
        return (side, duration) if side else None
    except (OSError, struct.error):
        return None


def _time_boxes(f, start, end):
    """Блоки с датой создания: mvhd, tkhd и mdhd, в том числе вложенные."""
    for kind, a, b in list(_boxes(f, start, end)):
        if kind in (b"moov", b"trak", b"mdia"):
            yield from _time_boxes(f, a, b)
        elif kind in (b"mvhd", b"tkhd", b"mdhd"):
            yield kind, a


def times(path):
    """Даты создания и изменения, записанные внутри видео. None, если их нет."""
    with Path(path).open("rb") as f:
        for kind, a in _time_boxes(f, 0, os.fstat(f.fileno()).st_size):
            if kind == b"mvhd":
                f.seek(a)
                version = f.read(4)[0]
                return struct.unpack(">QQ" if version else ">II", f.read(16 if version else 8))


def keep_created(source, copy):
    """Утилита ставит в копию время сжатия. Возвращаем дату из исходника: у части камер другой даты в файле нет."""
    found = times(source)
    if not found:
        return
    created, modified = found
    with Path(copy).open("r+b") as f:
        for _, a in list(_time_boxes(f, 0, os.fstat(f.fileno()).st_size)):
            f.seek(a)
            version = f.read(4)[0]
            if version or max(created, modified) < 2 ** 32:
                f.write(struct.pack(">QQ" if version else ">II", created, modified))


def is_4k(path):
    path = Path(path)
    if path.suffix.lower() not in EXTENSIONS or not path.is_file():
        return False
    found = info(path)
    return bool(found and found[0] >= UHD_WIDTH)


def ready_path(path):
    """Готовая копия лежит рядом с исходником скрытым файлом, пока человек не сравнит их и не подтвердит замену."""
    path = Path(path)
    return path.with_name(f".{path.stem}.1080p.ready{path.suffix}")


def _good_copy(path, copy):
    """Копия годится на замену: читается, той же длины, меньше по кадру и по размеру."""
    before, after = info(path), info(copy)
    return bool(before and after and after[0] < UHD_WIDTH and abs(after[1] - before[1]) <= 0.5 and Path(copy).stat().st_size < Path(path).stat().st_size)


def make_copy(path, spawn=subprocess.Popen):
    """Делает копию 1080p, исходник не трогает. Возвращает путь копии, в том числе готовой с прошлого раза.
    None: сжать не удалось или копия не меньше."""
    path = Path(path)
    before = info(path)
    if not before:
        return None
    ready = ready_path(path)
    if ready.exists():
        if _good_copy(path, ready):
            return ready
        ready.unlink()
    stat = path.stat()
    # Копия не больше исходника, поэтому этого запаса хватает с избытком.
    if shutil.disk_usage(path.parent).free < stat.st_size + 5e8:
        return None
    # Недописанная копия называется иначе: после обрыва её нельзя принять за готовую.
    temp = path.with_name(f".{path.stem}.1080p.part{path.suffix}")
    temp.unlink(missing_ok=True)
    try:
        # Без --disableMetadataFilter утилита убирает из копии место съёмки.
        child = spawn([AVCONVERT, "--source", str(path), "--output", str(temp), "--preset", PRESET, "--disableMetadataFilter"],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if child.wait() != 0 or not _good_copy(path, temp):
            return None
        keep_created(path, temp)
        os.utime(temp, (stat.st_atime, stat.st_mtime))
        temp.rename(ready)
        return ready
    finally:
        # Прерванная утилита оставляет рядом и свои рабочие файлы с тем же началом имени.
        for leftover in [p for p in path.parent.iterdir() if p.name.startswith(temp.name)]:
            leftover.unlink(missing_ok=True)


def match_originals(originals, copies):
    """Пары «исходник 4K — сжатая из него копия» для видео, заменённых раньше. Совпасть должны начало имени
    (Корзина дописывает к повторам время), расширение, дата съёмки внутри файла, длительность и уменьшение размера."""
    found, used = [], set()
    originals = [p for p in map(Path, originals) if is_4k(p)]
    for copy in sorted(map(Path, copies), key=lambda p: p.name):
        small = info(copy) if copy.suffix.lower() in EXTENSIONS else None
        if not small or small[0] >= UHD_WIDTH:
            continue
        for original in originals:
            if (original not in used and original.suffix.lower() == copy.suffix.lower() and (original.stem == copy.stem or original.stem.startswith(copy.stem + " "))
                    and _good_copy(original, copy) and times(original) == times(copy)):
                found.append((original, copy))
                used.add(original)
                break
    return found


def replace(path, copy, trash):
    """Ставит копию на место исходника, исходник отправляет в Корзину. Возвращает, на сколько байт стало меньше.
    None: заменить не получилось, оба файла остаются на месте."""
    path, copy = Path(path), Path(copy)
    if not path.is_file() or not copy.is_file() or not _good_copy(path, copy):
        return None
    saved = path.stat().st_size - copy.stat().st_size
    if trash([path])[0] != 1:
        return None
    copy.rename(path)
    return saved
