#!/usr/bin/env python3
"""Пересортировать уже разобранную папку по новым правилам. Файлы только перемещаются, ничего не удаляется.

  resort.py --run runs/iphone-…            разобрать заново и показать, что куда переедет
  resort.py --run runs/iphone-… --apply    переместить
  resort.py --run runs/iphone-… --undo     вернуть как было

Работа идёт в <прогон>/resort: прерванный разбор продолжается с того же места."""
import argparse, collections, csv, json, os, shutil, subprocess, sys
from pathlib import Path
import sort_folders as layout

here = Path(__file__).parent
ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--run", required=True, help="папка прогона с out/ и journal.jsonl")
mode = ap.add_mutually_exclusive_group()
mode.add_argument("--apply", action="store_true")
mode.add_argument("--undo", action="store_true")
opt = ap.parse_args()
run = Path(opt.run).resolve()
old_out, work = run / "out", run / "resort"
moves_log, journal = work / "moves.jsonl", run / "journal.jsonl"
SWAPPED = ("llm.jsonl", "categories.csv", "folder_themes.json", "pairs.jsonl", "user_decisions.json", "control.json")


def lines(path):
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] if path.exists() else []


def move(item_id, source, target, log):
    """Сначала запись в журналы, потом перемещение: по ним прерванную пересортировку можно вернуть."""
    target.parent.mkdir(parents=True, exist_ok=True)
    entry = json.dumps({"id": item_id, "from": str(source), "to": str(target)}, ensure_ascii=False) + "\n"
    for path in filter(None, (log, journal)):
        with path.open("a", encoding="utf-8") as f:
            f.write(entry)
    shutil.move(str(source), str(target))


def prune(folder, root):
    while folder != root and root in folder.parents:
        try:
            (folder / ".DS_Store").unlink(missing_ok=True)
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def destination():
    state = run / "state.json"
    if state.exists():
        return Path(json.loads(state.read_text(encoding="utf-8"))["dest"])
    return Path(json.loads((run / "finished.json").read_text(encoding="utf-8"))["dest"])


dest = destination()
if opt.undo:
    entries = lines(moves_log)
    if not entries:
        raise SystemExit("Возвращать нечего")
    back = left = 0
    for e in reversed(entries):
        now, home = Path(e["to"]), Path(e["from"])
        if not now.exists() or home.exists():
            left += 1
            continue
        move(e["id"], now, home, None)
        prune(now.parent, dest)
        back += 1
    for name in SWAPPED:
        saved = work / "before" / name
        if saved.exists():
            shutil.copy2(saved, old_out / name)
    moves_log.rename(moves_log.with_name("moves.undone.jsonl"))
    raise SystemExit(f"Возвращено: {back}, не найдено или занято: {left}")

if moves_log.exists():
    raise SystemExit("Пересортировка уже применена. Сначала верните её: --undo")

# Где файлы лежат сейчас: последняя запись журнала по каждому снимку.
current = {e["id"]: Path(e["to"]) for e in lines(journal)}
rows = [r for r in lines(old_out / "results.jsonl") if r["id"] in current and current[r["id"]].exists()]
if not rows:
    raise SystemExit("Файлы этого разбора не найдены")
work.mkdir(exist_ok=True)
work.chmod(0o700)
(work / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
for name in ("thumbs", "large"):
    link = work / name
    if (old_out / name).exists() and not link.exists():
        link.symlink_to(old_out / name)
for name in ("pairs.jsonl", "options.json", "user_decisions.json", "folder_themes.json"):
    if (old_out / name).exists() and not (work / name).exists():
        shutil.copy2(old_out / name, work / name)

if not opt.apply:
    print(f"Разбираю заново {len(rows)} снимков, примерно {len(rows) * 6 // 60} мин. Прервать можно в любой момент.", flush=True)
    subprocess.run([sys.executable, str(here / "describe.py"), "--out", str(work)], cwd=here, check=True)

answered = {a["id"] for a in lines(work / "llm.jsonl") if a.get("v", 0) >= 4}
missing = [r["id"] for r in rows if r["id"] not in answered]
if opt.apply and len(missing) > len(rows) * 0.01:
    raise SystemExit(f"Разбор не закончен: нет ответа по {len(missing)} снимкам. Запустите сначала без --apply")
subprocess.run([sys.executable, str(here / "build_report.py"), "--out", str(work), "--notes", str(run / "notes.jsonl")], cwd=here, check=True, stdout=subprocess.DEVNULL)
with (work / "categories.csv").open(encoding="utf-8") as f:
    table = {row["file"]: row for row in csv.DictReader(f)}

# База городов и модель лежат рядом с прогонами, а не обязательно рядом с этим кодом.
root = run.parent.parent
layout.DB, layout.REGIONS_DB = root / "data" / layout.DB.name, root / "data" / layout.REGIONS_DB.name
layout.ensure_db()
rows = [r for r in rows if r["id"] in table]
rejected = {k for k, v in table.items() if v["verdict"] == "reject"}
dated, by_category, _ = layout.build_groups(rows, layout.load_cities(), {k: v["category"] for k, v in table.items()}, ignore=rejected, kinds={k: v.get("kind", "") for k, v in table.items()},
                                          series={k: v["shot_series"] for k, v in table.items() if v.get("shot_series")},
                                          topics={k: v["useful_topic"] for k, v in table.items() if v.get("useful_topic")})
themes = layout.themes_for(dated + layout.series_folders(by_category), work, ignore=rejected)
home = {r["id"]: layout.folder_name(path, themes.get(path)) for path, items in dated + by_category for r in items}
target = layout.delete_layout(home, table)

counts = collections.Counter(t if t.startswith(("К удалению", "Фильмы", "Покупки", "Полезное", "Переписки", "Мемы", "Документы", "Чувствительное", "Медицина", "Без даты съёмки")) else "Папки по датам" for t in target.values())
plan = "".join(f"{n:6}  {name}\n" for name, n in sorted(counts.items()))
(work / "plan.csv").write_text("file;сейчас;станет;почему\n" + "".join(
    f"{k};{current[k].parent.relative_to(dest) if dest in current[k].parents else current[k].parent};{v};{table[k]['verdict_why'].replace(';', ',') if k in rejected else ''}\n"
    for k, v in sorted(target.items(), key=lambda x: x[1])), encoding="utf-8")
print(plan, end="")
if not opt.apply:
    print(f"Ничего не перемещено. Список: {work / 'plan.csv'}\nПереместить: --apply")
    raise SystemExit(0)

before = work / "before"
before.mkdir(exist_ok=True)
for name in SWAPPED:
    if (old_out / name).exists():
        shutil.copy2(old_out / name, before / name)
moved = 0
for item_id, folder in target.items():
    source = current[item_id]
    to = dest / folder / source.name
    if to == source:
        continue
    n = 1
    while to.exists():
        to = dest / folder / f"{source.stem}_{n}{source.suffix}"
        n += 1
    move(item_id, source, to, moves_log)
    prune(source.parent, dest)
    moved += 1
# Приложение показывает категории из этих файлов. Ответы по снимкам, которых уже нет, остаются прежними.
(old_out / "llm.jsonl").write_text((before / "llm.jsonl").read_text(encoding="utf-8") + (work / "llm.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
for name in ("categories.csv", "folder_themes.json", "pairs.jsonl"):
    if (work / name).exists():
        shutil.copy2(work / name, old_out / name)
# Решения, принятые при просмотре пересортировки, приложение должно знать, иначе спросит о них заново.
if (work / "user_decisions.json").exists():
    for name in ("user_decisions.json", "control.json"):
        shutil.copy2(work / "user_decisions.json", old_out / name)
# «Содержимое снимков.md» не переписываем: в нём текст и тех снимков, что уже удалены.
print(f"Перемещено: {moved}. Вернуть: --undo")
