#!/usr/bin/env python3
"""Save chosen images to an Obsidian vault: compressed copy plus a searchable note. Never overwrites, never stores GPS."""
import argparse, csv, json, re, shutil, subprocess, tempfile
from datetime import datetime
from pathlib import Path
from note_cleaning import normalize_tags

ap = argparse.ArgumentParser()
ap.add_argument("names", nargs="+", help="имена файлов, например IMG_0001.HEIC")
ap.add_argument("--vault", required=True, help="папка хранилища Obsidian")
ap.add_argument("--dest", default="Галерея", help="папка внутри хранилища")
ap.add_argument("--source", required=True, help="папка с исходными фото")
ap.add_argument("--out", default=str(Path(__file__).parent / "out"))
ap.add_argument("--quality", type=int, default=75, help="качество AVIF")
opt = ap.parse_args()

out, vault, source = Path(opt.out), Path(opt.vault).expanduser(), Path(opt.source).expanduser()
if not (vault / ".obsidian").is_dir():
    raise SystemExit(f"Это не хранилище Obsidian: {vault}")
rows = {r["id"]: r for r in map(json.loads, (out / "results.jsonl").read_text().splitlines())}
with (out / "categories.csv").open(encoding="utf-8") as f:
    categories = {r["file"]: r for r in csv.DictReader(f)}
notes_path = Path(__file__).parent / "records" / "notes.jsonl"
notes = {}
for line in notes_path.read_text(encoding="utf-8").splitlines():
    record = json.loads(line)
    notes[record["id"]] = record


def slug(text):
    return re.sub(r"[^\wёЁ-]+", "-", text.lower()).strip("-")


def safe_title(text):
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|#^\[\]]', " ", text)).strip()[:80].rstrip(" .")


def unverified_numbers(record):
    known = set(re.findall(r"\d+", record.get("ocr_text") or ""))
    claims = [record["what"], record["why"], *record["key_points"], *record["links"]]
    return sorted({n for c in claims for n in re.findall(r"\d+", c) if n not in known})


def compress(src, dst, quality):
    with tempfile.TemporaryDirectory() as tmp:
        png = Path(tmp) / "image.png"
        subprocess.run(["sips", "-s", "format", "png", str(src), "--out", str(png)], check=True, capture_output=True)
        # Метаданные убираем, чтобы GPS и камера не попали в синхронизацию хранилища.
        subprocess.run(["avifenc", "-q", str(quality), "-s", "4", "--ignore-exif", "--ignore-xmp", str(png), str(dst)], check=True, capture_output=True)


items = []
for name in opt.names:
    if name not in rows or name not in notes:
        raise SystemExit(f"Для {name} нет анализа или записи: сначала запусти describe.py и notes.py")
    if categories[name]["category"] == "Чувствительное":
        raise SystemExit(f"{name} отмечен как чувствительный, в хранилище не записываю")
    items.append((name, f"{safe_title(notes[name]['what']) or Path(name).stem} ({Path(name).stem})"))

target = vault / opt.dest
media = target / "медиа"
media.mkdir(parents=True, exist_ok=True)
for name, note_name in items:
    stem = Path(name).stem
    note_path, image_path = target / f"{note_name}.md", media / f"{stem}.avif"
    if image_path.exists() or list(target.glob(f"*({stem}).md")):
        print(f"{name}: уже есть в хранилище, пропускаю")
        continue
    r, record, row = rows[name], notes[name], categories[name]
    compress(source / name, image_path, opt.quality)
    tags = normalize_tags(["галерея", f"галерея/{slug(row['category'])}", *record.get("tags", [])], limit=10)
    front = {"title": record["what"], "date": datetime.fromtimestamp(r["date"]).strftime("%Y-%m-%d"), "category": row["category"], "source_file": name, "tags": tags}
    body = ["---", *(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in front.items()), "---", "", f"# {record['what']}", "",
            f"**Зачем:** {record['why']}", "", f"![[медиа/{stem}.avif]]", ""]
    if row.get("description"):
        body += [f"**Описание:** {row['description']}", ""]
    if record["links"]:
        body += ["**Ссылки:** " + ", ".join(record["links"]), ""]
    if record["key_points"]:
        body += ["## Главное", *[f"- {p}" for p in record["key_points"]], ""]
    related = [other for other, _ in items if other != name]
    if related:
        titles = dict(items)
        body += ["## Связанные снимки", *[f"- [[{titles[o]}]]" for o in related], ""]
    bad = unverified_numbers(record)
    if bad:
        body += [f"> [!warning] Сверь со снимком\n> Этих чисел нет в распознанном тексте: {', '.join(bad)}", ""]
    if record["content_text"].strip():
        body += ["## Текст", record["content_text"], ""]
    if r.get("text") and row["source"] != "screen":
        body += ["> [!note]- Полный распознанный текст", *[f"> {line}" for line in r["text"].splitlines()], ""]
    note_path.write_text("\n".join(body), encoding="utf-8")
    print(f"{name}: {(source / name).stat().st_size // 1024} КБ -> {image_path.stat().st_size // 1024} КБ, тегов {len(tags)}, чисел на сверку {len(bad)}")
