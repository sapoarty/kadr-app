#!/usr/bin/env python3
"""Export sorted files as plain Markdown notes that any notes app can open. No GPS, no sensitive files."""
import argparse, csv, json, re
from pathlib import Path

SENSITIVE = "Чувствительное"


def load_text(out):
    rows = {}
    for line in (out / "results.jsonl").read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            rows[r["id"]] = r
    return rows


def load_notes(store):
    notes = {}
    if store and Path(store).exists():
        for line in Path(store).read_text(encoding="utf-8").splitlines():
            d = json.loads(line)
            notes[d["id"]] = d
    return notes


def safe_name(text):
    return re.sub(r'[\\/:*?"<>|#^\[\]]', " ", text).strip()[:80]


def content_summary(out, dest, store=None):
    """Один файл с текстом всех снимков. Его находит Spotlight, и он остаётся после удаления скринов."""
    rows = load_text(out)
    notes = load_notes(store)
    with (out / "categories.csv").open(encoding="utf-8") as f:
        table = list(csv.DictReader(f))
    parts = ["# Содержимое снимков", "", "Описания и распознанный текст. Файл создан автоматически.", ""]
    for row in sorted(table, key=lambda x: (x["category"], x["file"])):
        if row["category"] == SENSITIVE:
            continue
        r = rows.get(row["file"], {})
        text = (r.get("text") or "").strip()
        note = notes.get(row["file"])
        if not text and not row["description"] and not note:
            continue
        name = Path(row["file"]).name
        parts += [f"## {name}", f"Категория: {row['category']}" + (" · удалён" if row["verdict"] == "reject" else "")]
        if row["description"]:
            parts += ["", row["description"]]
        if note:
            parts += ["", f"**{note['what']}**", note["why"], *([", ".join(note["links"])] if note["links"] else [])]
        if text:
            parts += ["", "```", text, "```"]
        parts.append("")
    target = Path(dest) / "Содержимое снимков.md"
    target.write_text("\n".join(parts), encoding="utf-8")
    return target


def export(out, dest, current, store=None):
    """По заметке на файл, сгруппировано по категориям. current: где сейчас лежит каждый файл."""
    rows = load_text(out)
    notes = load_notes(store)
    with (out / "categories.csv").open(encoding="utf-8") as f:
        table = list(csv.DictReader(f))
    root = Path(dest) / "Заметки"
    count = 0
    for row in table:
        if row["category"] == SENSITIVE:
            continue
        name = Path(row["file"]).stem
        note, r = notes.get(row["file"]), rows.get(row["file"], {})
        title = note["what"] if note else (row["description"] or name)
        tags = note.get("tags", []) if note else []
        folder = root / safe_name(row["category"])
        folder.mkdir(parents=True, exist_ok=True)
        body = ["---", f"title: {json.dumps(title, ensure_ascii=False)}", f"category: {json.dumps(row['category'], ensure_ascii=False)}", f"source_file: {json.dumps(Path(row['file']).name, ensure_ascii=False)}",
                f"tags: {json.dumps(tags, ensure_ascii=False)}", "---", "", f"# {title}", ""]
        where = current.get(row["file"]) if current else None
        if row["verdict"] != "reject" and where and Path(where).exists():
            body += [f"Файл: {Path(where).relative_to(dest)}", ""]
        if row["description"] and note:
            body += [row["description"], ""]
        if note:
            body += [f"**Зачем:** {note['why']}", ""]
            if note["links"]:
                body += ["**Ссылки:** " + ", ".join(note["links"]), ""]
            if note["key_points"]:
                body += ["## Главное", *[f"- {p}" for p in note["key_points"]], ""]
        text = (note["content_text"] if note and note["content_text"].strip() else r.get("text") or "").strip()
        if text:
            body += ["## Текст", text, ""]
        (folder / f"{safe_name(name)}.md").write_text("\n".join(body), encoding="utf-8")
        count += 1
    return root, count


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument("--notes")
    opt = ap.parse_args()
    root, count = export(Path(opt.out), Path(opt.dest), {}, opt.notes)
    print(f"Заметок: {count}, папка: {root}")
