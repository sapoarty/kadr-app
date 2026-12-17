#!/usr/bin/env python3
"""Sorting screen: files leave a central folder for new folders around it, on screen and on disk. Serves only on 127.0.0.1."""
import argparse, atexit, csv, hashlib, json, os, queue, re, shutil, signal, subprocess, sys, threading, time, webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import categories as cat
from categories import MANUAL_CATEGORY, MANUAL_ACTION, ACTIONS, NOTE_KINDS
import sort_folders as layout
import export_md, finder_tags, video
from video_queue import RecheckQueue, VideoQueue
from local_model import local_server

ap = argparse.ArgumentParser()
ap.add_argument("--source", help="сразу разобрать эту папку, файлы будут перемещены")
ap.add_argument("--files", nargs="+", help="сразу разобрать эти файлы, они будут перемещены")
ap.add_argument("--out", help="только показать готовые результаты, файлы не перемещаются")
ap.add_argument("--port", type=int, default=8795)
ap.add_argument("--keep", type=int, default=2)
ap.add_argument("--no-open", action="store_true")
ap.add_argument("--phone-limit", type=int, help="для проверки: сколько новых снимков брать с iPhone за раз")
opt = ap.parse_args()
here = Path(__file__).parent
# Папка прогонов может быть ссылкой, а анализатор выдаёт настоящие пути: с разными путями имена снимков получаются пустыми.
runs_dir = (here / "runs").resolve()

MEDIA = re.compile(r"^/(thumbs|large)/\d{5}\.jpg$")
VIDEO_URL = re.compile(r"^/video/(\d{1,6})/(original|copy|thumb)$")
IMAGE_EXTENSIONS = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".dng", ".webp", ".gif", ".bmp"}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".3gp"}
VIDEO_FOLDER = "Видео"
MAX_UPLOAD = 500 * 1024 * 1024
ALLOWED_ORIGINS = {f"http://127.0.0.1:{opt.port}", f"http://localhost:{opt.port}"}
ACTION_BY_CATEGORY = {**ACTIONS, MANUAL_CATEGORY: MANUAL_ACTION}

changed = threading.Condition()
control_lock = threading.Lock()
state = {"events": [], "generation": 0, "busy": False, "phase": "idle", "out": None, "upload": None, "children": [], "mover": None,
         "decisions": {}, "restorable": False, "stop": threading.Event(), "resume": threading.Event(), "abandon": False, "confirm": threading.Event(), "recheck": threading.Event(), "run": None, "dest": None, "records": None, "videos": None}


def publish(kind, data):
    with changed:
        state["events"].append((kind, json.dumps(data, ensure_ascii=False)))
        changed.notify_all()


def set_phase(name, text=""):
    state["phase"] = name
    publish("phase", {"name": name, "text": text})


def status(text):
    publish("status", {"text": text})


def reset_all():
    with changed:
        state.update(events=[], phase="idle", out=None, upload=None, mover=None, decisions={}, abandon=False, run=None, dest=None, records=None, videos=None, restorable=False)
        state["generation"] += 1
        state["stop"].clear()
        state["resume"].clear()
        state["confirm"].clear()
        state["recheck"].clear()
        changed.notify_all()
    publish_idle()
    publish_phone()


class Mover:
    """Перемещает файлы и ведёт журнал, по которому всё можно вернуть на место."""

    def __init__(self, dest, journal):
        self.dest, self.journal = dest, journal
        self.original, self.current = {}, {}
        self.lock = threading.Lock()

    def add(self, item_id, path):
        self.original[item_id] = path
        self.current[item_id] = path

    def _free_path(self, folder, name):
        target = folder / name
        stem, suffix, n = Path(name).stem, Path(name).suffix, 1
        while target.exists():
            target = folder / f"{stem}_{n}{suffix}"
            n += 1
        return target

    def place(self, item_id, folder_name):
        with self.lock:
            now = self.current[item_id]
            folder = self.dest / folder_name
            if now.parent == folder or not now.exists():
                return
            folder.mkdir(parents=True, exist_ok=True)
            target = self._free_path(folder, self.original[item_id].name)
            with self.journal.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"id": item_id, "from": str(now), "to": str(target)}, ensure_ascii=False) + "\n")
            shutil.move(str(now), str(target))
            self.current[item_id] = target
            self._prune(now.parent)

    def _prune(self, folder):
        while folder != self.dest and self.dest in folder.parents:
            try:
                (folder / ".DS_Store").unlink(missing_ok=True)
                folder.rmdir()
            except OSError:
                return
            folder = folder.parent

    def restore(self):
        """Возвращает всё, что ещё лежит в новых папках. Ничего не перезаписывает."""
        back, left = 0, 0
        with self.lock:
            for item_id, now in self.current.items():
                home = self.original[item_id]
                if now == home:
                    continue
                if not now.exists() or home.exists():
                    left += 1
                    continue
                home.parent.mkdir(parents=True, exist_ok=True)
                with self.journal.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"id": item_id, "from": str(now), "to": str(home)}, ensure_ascii=False) + "\n")
                shutil.move(str(now), str(home))
                finder_tags.clear(home)
                self.current[item_id] = home
                self._prune(now.parent)
                back += 1
            (self.dest / ".DS_Store").unlink(missing_ok=True)
            try:
                self.dest.rmdir()
            except OSError:
                pass
        return back, left


def is_screen(r):
    return r["screenshot"] or any(label == "screenshot" and conf >= 0.5 for label, conf in r.get("labels") or [])


def spawn(args, **kwargs):
    child = subprocess.Popen(args, cwd=here, **kwargs)
    state["children"].append(child)
    return child


def read_progress(out):
    try:
        return json.loads((out / "live_progress.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def partial_fields(text):
    """Поля из ещё не законченного JSON: страница дополняет текст по мере ответа модели."""
    fields = {}
    for key in ("description", "category", "reason", "worth_reason"):
        match = re.search(rf'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)("?)', text)
        if not match or (key == "category" and not match.group(2)):
            continue
        raw = match.group(1)
        try:
            fields[key] = json.loads(f'"{raw}"')
        except ValueError:
            fields[key] = raw.rstrip("\\")
    return fields


def first_folder(r, category, cities):
    """Папка сразу после ответа модели: дробление и темы появятся, когда видны все снимки."""
    category = cat.modern(category)
    if category in layout.PHOTO_CATEGORIES and r.get("date_source") == "exif" and r.get("date"):
        place, _ = layout.place_of(r, cities)
        day = datetime.fromtimestamp(r["date"])
        return f"{day:%Y}/{day:%Y-%m} {place}"
    return cat.PHOTO_FOLDER if category == cat.PHOTOS else layout.safe(category)


def sort_event(item_id, folder, category, row=None, answer=None, final=False, elapsed=None):
    source = row or {}
    category = cat.modern(category)
    return {"id": item_id, "folder": folder, "category": category, "action": ACTION_BY_CATEGORY.get(category, ""),
            "description": source.get("description") or (answer or {}).get("description", ""),
            "why": source.get("why") or (answer or {}).get("reason", ""),
            "verdict": source.get("verdict", ""), "verdict_why": source.get("verdict_why", ""), "final": final, "elapsed": elapsed,
            # Кадр серии получил ответ соседа без модели: в скорость разбора его не считаем.
            "quick": bool((answer or {}).get("follows")),
            # Оставленный кадр той же серии: страница показывает его рядом, чтобы можно было сравнить.
            "compare": source.get("compare_with") or "",
            "readable": source.get("read_screen") == "1"}


def model_stage(out, rows_by_id, cities):
    """Разбор моделью. Папка видна на странице сразу после ответа, а сами файлы переедут только после «Применить».
    Возвращает False, если разбор отменён."""
    store = out / "llm.jsonl"
    position = 0
    if store.exists():
        # Ответы прошлого запуска показываются сразу, без анимации.
        for line in store.read_text(encoding="utf-8").splitlines(keepends=True):
            if not line.endswith("\n"):
                break
            position += len(line.encode("utf-8"))
            answer = json.loads(line)
            if answer["id"] in rows_by_id:
                folder = first_folder(rows_by_id[answer["id"]], answer["category"], cities)
                publish("sort", sort_event(answer["id"], folder, answer["category"], answer=answer, final=True))
    while True:
        for stale in ("live_progress.json", "live_phase.txt"):
            (out / stale).unlink(missing_ok=True)
        started = time.time()
        worker = spawn([sys.executable, str(here / "describe.py"), "--out", str(out), "--progress"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shown, phase_shown = {}, False
        while True:
            finished = worker.poll() is not None
            if state["stop"].is_set() and not finished:
                worker.terminate()
                worker.wait()
                break
            for item_id, text in read_progress(out).items():
                if shown.get(item_id) != text:
                    shown[item_id] = text
                    publish("thinking", {"id": item_id, **partial_fields(text)})
            phase = out / "live_phase.txt"
            if not phase_shown and phase.exists():
                phase_shown = True
                status("Проверяю переписки и сравниваю соседние кадры")
            if store.exists():
                with store.open(encoding="utf-8") as f:
                    f.seek(position)
                    while True:
                        line = f.readline()
                        if not line.endswith("\n"):
                            break
                        position = f.tell()
                        answer = json.loads(line)
                        r = rows_by_id.get(answer["id"])
                        if r is None:
                            continue
                        folder = first_folder(r, answer["category"], cities)
                        publish("sort", sort_event(answer["id"], folder, answer["category"], answer=answer, elapsed=round(time.time() - started, 1)))
            if finished:
                break
            time.sleep(0.1)
        if not state["stop"].is_set():
            return True
        status("Остановлено")
        publish("stopped", {})
        state["resume"].wait()
        state["resume"].clear()
        state["stop"].clear()
        if state["abandon"]:
            return False
        status("Продолжаю разбор")


def build_report(out, notes_store, live=False):
    return subprocess.run([sys.executable, str(here / "build_report.py"), "--out", str(out), "--keep", str(opt.keep), "--notes", str(notes_store)] + (["--no-html"] if live else []),
                          cwd=here, capture_output=True).returncode == 0


class LiveVerdicts:
    """Решения «удалить / оставить» по ходу разбора: после порции правила пересчитываются за пару секунд,
    а странице уходят только изменившиеся снимки. Подтверждение всё равно одно, в конце."""

    def __init__(self, out, notes_store):
        self.out, self.notes_store, self.shown = out, notes_store, {}

    @staticmethod
    def value(row):
        return (row["verdict"], row["verdict_why"], row.get("compare_with") or "", row.get("read_screen") == "1")

    def update(self):
        write_user_decisions(self.out)
        if not build_report(self.out, self.notes_store, live=True):
            return
        changed = []
        for item_id, row in read_categories(self.out).items():
            value = self.value(row)
            if self.shown.get(item_id) != value:
                self.shown[item_id] = value
                changed.append([item_id, *value])
        if changed:
            publish("verdicts", {"items": changed})


def wait_confirm(out, notes_store):
    """Ждёт «Подтвердить», а пока пересчитывает серии после решений: вместо удалённого вручную кадра
    может остаться его копия, и это должно быть видно до подтверждения."""
    verdicts = LiveVerdicts(out, notes_store)
    verdicts.shown = {item_id: verdicts.value(row) for item_id, row in read_categories(out).items()}
    while not state["confirm"].wait(0.5):
        if state["recheck"].is_set():
            state["recheck"].clear()
            verdicts.update()


def read_options(out):
    path = out / "options.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def read_categories(out):
    with (out / "categories.csv").open(encoding="utf-8") as f:
        return {row["file"]: row for row in csv.DictReader(f)}


def final_layout(out, rows, cities, table):
    """Папки с датами, городами и темами: дробим и называем, когда известны все снимки."""
    categories = {k: v["category"] for k, v in table.items()}
    rejected = {k for k, v in table.items() if v["verdict"] == "reject"}
    dated, by_category, _ = layout.build_groups(rows, cities, categories, ignore=rejected, kinds={k: v.get("kind", "") for k, v in table.items()},
                                                series={k: v["shot_series"] for k, v in table.items() if v.get("shot_series")},
                                                topics={k: v["useful_topic"] for k, v in table.items() if v.get("useful_topic")})
    themes = layout.themes_for(dated + layout.series_folders(by_category), out, ignore=rejected)
    target = {}
    for path, items in dated + by_category:
        name = layout.folder_name(path, themes.get(path))
        for r in items:
            target[r["id"]] = name
    return target


def apply_run(mover, home, table, skip=()):
    """«Применить»: оставленное переезжает в свои папки, отклонённое уходит в Корзину прямо оттуда, где лежит."""
    ids = [k for k in table if k in mover.current and k not in skip]
    rejected = [k for k in ids if table[k]["verdict"] == "reject"]
    placed = [k for k in ids if table[k]["verdict"] != "reject" and k in home]
    for item_id in placed:
        mover.place(item_id, home[item_id])
    trashed, failed = trash_files([mover.current[k] for k in rejected])
    for item_id in rejected:
        mover._prune(mover.current[item_id].parent)
    return rejected, trashed, failed, {k for k in rejected if mover.current[k].exists()}, len(placed)


def replay_journal(mover, journal):
    """Где файлы лежат сейчас. Запись делается до перемещения, поэтому прерванное на середине проверяем по диску."""
    if not journal.exists():
        return
    for line in journal.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if entry["id"] in mover.current and Path(entry["to"]).exists():
            mover.current[entry["id"]] = Path(entry["to"])


def load_session(run):
    try:
        return json.loads((run / "session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_session(run, session):
    temp = run / "session.tmp"
    temp.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
    temp.replace(run / "session.json")


def open_runs():
    """Незаконченные разборы папок: их можно продолжить после перезапуска."""
    found = []
    for path in runs_dir.glob("*/session.json"):
        session = load_session(path.parent)
        if not session or session["status"] in ("done", "dismissed"):
            continue
        # Отклонённые и уже переложенные файлы могут отсутствовать, а без исходной папки продолжать нечего.
        if not Path(session["source"]).is_dir() and not any(Path(f).exists() for f in session.get("files") or []):
            continue
        results = path.parent / "out" / "results.jsonl"
        count = sum(1 for _ in results.open(encoding="utf-8")) if results.exists() else 0
        found.append({"id": path.parent.name, "name": Path(session["source"]).name, "count": count, "status": session["status"], "when": session["created"]})
    for path in runs_dir.glob("*/redo.json"):
        marker = read_json_file(path, None)
        if not marker or marker["status"] in ("done", "dismissed"):
            continue
        results = path.parent / "redo" / "results.jsonl"
        count = sum(1 for _ in results.open(encoding="utf-8")) if results.exists() else 0
        found.append({"id": "redo:" + path.parent.name, "name": marker["name"] + " — заново", "count": count, "status": marker["status"], "when": marker["created"]})
    return sorted(found, key=lambda r: -r["when"])


def apply_labels(mover, table, rows_by_id):
    """Метки и текст для Spotlight: снимки находятся поиском без других приложений."""
    for item_id, row in table.items():
        path = mover.current.get(item_id)
        if not path or not path.exists():
            continue
        if row["category"] == "Чувствительное":
            finder_tags.label(path, [row["category"]])
            continue
        # Снимок, на который модель не ответила, выпадает из списка разбора, но в таблице остаётся.
        comment = " ".join(x for x in (row["description"], rows_by_id.get(item_id, {}).get("text") or "") if x)
        finder_tags.label(path, [row["category"]], comment)


def search_results(out, query):
    query = query.strip().lower()
    if not query or not out:
        return []
    rows = {json.loads(line)["id"]: json.loads(line) for line in (out / "results.jsonl").read_text().splitlines() if line.strip()}
    table = read_categories(out) if (out / "categories.csv").exists() else {}
    found = []
    for item_id, r in rows.items():
        row = table.get(item_id, {})
        if row.get("category") == "Чувствительное":
            continue
        text = r.get("text") or ""
        haystack = " ".join((item_id, row.get("category", ""), row.get("description", ""), text)).lower()
        if query not in haystack:
            continue
        at = text.lower().find(query)
        snippet = " ".join(text[max(0, at - 40):at + 80].split()) if at >= 0 else ""
        found.append({"id": item_id, "thumb": "/" + r["thumb"], "category": row.get("category", ""), "description": row.get("description", ""), "snippet": snippet, "deleted": row.get("verdict") == "reject"})
    return found[:60]


def write_user_decisions(out):
    with control_lock:
        decisions = dict(state["decisions"])
    (out / "user_decisions.json").write_text(json.dumps(decisions, ensure_ascii=False), encoding="utf-8")


def analyze(source, out):
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o700)
    binary = here / "phototriage"
    if not binary.exists():
        raise RuntimeError("Анализатор не собран: запустите ./build.sh")
    set_phase("analyze", "Читаю папку")
    child = spawn([str(binary), "--in", str(source), "--out", str(out)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    last = ""
    for line in child.stdout:
        last = line.strip()
        match = re.fullmatch(r"(\d+)/(\d+)", last)
        if match:
            status(f"Читаю снимки: {match.group(1)} из {match.group(2)}")
    if child.wait() != 0 or not (out / "results.jsonl").exists():
        raise RuntimeError(last or "Не удалось прочитать папку")
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines() if line.strip()]
    if not rows:
        raise RuntimeError("В папке нет снимков, которые удалось прочитать")
    return rows


def unique_dest(source):
    base = source.parent / f"{source.name} — сортировка"
    dest, n = base, 2
    while dest.exists():
        dest = source.parent / f"{base.name} {n}"
        n += 1
    return dest


def stage_files(paths, staging):
    """Анализатор читает папку, поэтому выбранные файлы показываем ему клонами. Настоящие файлы перемещает Mover."""
    staging.mkdir(parents=True, exist_ok=True)
    originals, videos = {}, []
    for path in paths:
        suffix = path.suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            videos.append(path)
            continue
        if suffix not in IMAGE_EXTENSIONS or not path.is_file():
            continue
        name, n = path.name, 1
        while name in originals:
            name = f"{path.stem}_{n}{path.suffix}"
            n += 1
        originals[name] = path
        layout.clone(path, staging / name)
    return originals, videos


def videos_to_compress(paths):
    """Что сжимать после подтверждения: путь и размер каждого видео 4K."""
    return [(path, path.stat().st_size) for path in paths if video.is_4k(path)]


def start_compression(todo, done=lambda path: None, keep_copies=False):
    """Сжатие начинается сразу после сортировки и идёт, пока человек проверяет решения."""
    if not todo:
        return None
    queue_ = VideoQueue(sorted((path for path, _ in todo), key=lambda p: p.name), publish, spawn, trash_files, done,
                        lambda: notify("Видео сжаты: сравните качество и подтвердите замену"), keep_copies)
    state["videos"] = queue_
    queue_.start()
    return queue_


def wait_videos(queue_):
    """Разбор подтверждён: ждём, пока по каждому видео примут решение или пока не начнут новый разбор."""
    queue_.settled.wait()
    publish("videos_done", queue_.totals())


def compress_summary(todo):
    return {"count": len(todo), "size": sum(size for _, size in todo)}


def run_folder(source, copies, files=None, compress=True, resume=None):
    """Весь сценарий: анализ, разбор моделью, проверка и одно применение. До «Применить» файлы не трогаются."""
    run = runs_dir / (resume or datetime.now().strftime("%Y%m%d-%H%M%S"))
    out = run / "out"
    notes_store = run / "notes.jsonl"
    state["run"] = run
    compression = session = None
    try:
        if resume:
            session = load_session(run)
            source, copies, compress = Path(session["source"]), session["copies"], session["compress"]
            files = [Path(f) for f in session["files"]] if session.get("files") else None
        else:
            run.mkdir(parents=True, exist_ok=True)
            shown = files[0].parent / "Выбранные файлы" if files else source
            dest = (run / "сортировка") if copies else unique_dest(shown)
            session = {"source": str(files[0].parent if files else source), "files": [str(f) for f in files] if files else None, "dest": str(dest),
                       "copies": copies, "compress": compress, "created": time.time(), "status": "analyzing", "analyzed": False}
            save_session(run, session)
        if not session["analyzed"]:
            originals, picked_videos = None, []
            if files:
                staging = run / "выбранные"
                shutil.rmtree(staging, ignore_errors=True)
                originals, picked_videos = stage_files(files, staging)
                rows = analyze(staging, out) if originals else []
                shutil.rmtree(staging, ignore_errors=True)
            else:
                rows = analyze(source, out)
                picked_videos = [p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and not p.name.startswith(".")] if not copies else []
            session.update(analyzed=True, videos=[str(v) for v in picked_videos],
                           originals={r["id"]: str(originals[r["id"]] if originals else source / r["id"]) for r in rows})
            save_session(run, session)
        else:
            rows = [json.loads(line) for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        shown_source = Path(session["source"]) / "Выбранные файлы" if files else source
        state["out"] = out
        dest = Path(session["dest"])
        state["dest"] = dest
        mover = Mover(dest, run / "journal.jsonl")
        for r in rows:
            mover.add(r["id"], Path(session["originals"][r["id"]]))
        videos = [Path(v) for v in session["videos"]]
        for v in videos:
            mover.add(str(v), v)
        replay_journal(mover, run / "journal.jsonl")
        state["mover"] = mover
        # Решения, принятые до перезапуска, не теряются.
        control = out / "control.json"
        if control.exists():
            state["decisions"].update(json.loads(control.read_text(encoding="utf-8")))
        rows_by_id = {r["id"]: r for r in rows}
        layout.ensure_db()
        cities = layout.load_cities()
        publish("init", {"items": items_payload(rows), "source": shown_source.name, "copies": copies, "live": True})
        for item_id, verdict in list(state["decisions"].items()):
            publish("decision", {"id": item_id, "verdict": verdict})
        set_phase("sort", "Загружаю модель")
        if not model_stage(out, rows_by_id, cities):
            session["status"] = "dismissed"
            save_session(run, session)
            return
        set_phase("prepare", "Собираю серии и решения")
        if not build_report(out, notes_store):
            raise RuntimeError("Не удалось собрать решения")
        write_user_decisions(out)
        if not build_report(out, notes_store):
            raise RuntimeError("Не удалось собрать решения")
        status("Называю папки")
        table = read_categories(out)
        home = final_layout(out, rows, cities, table)
        for item_id, folder in home.items():
            publish("sort", sort_event(item_id, folder, table[item_id]["category"], row=table[item_id], final=True))
        todo = videos_to_compress([mover.current[str(v)] for v in videos]) if compress else []
        session["status"] = "review"
        save_session(run, session)
        set_phase("review", "Отбираю кандидатов на удаление")
        order = sorted(table, key=lambda k: (home.get(k, ""), table[k]["verdict"] != "reject"))
        publish("review", {"order": order, "videos": len(videos), "compress": compress_summary(todo), "delete_read": bool(read_options(out).get("delete_read_screens"))})
        wait_confirm(out, notes_store)
        if state["abandon"]:
            session["status"] = "dismissed"
            save_session(run, session)
            return
        set_phase("finish", "Раскладываю по папкам и отправляю лишнее в Корзину")
        write_user_decisions(out)
        if not build_report(out, notes_store):
            raise RuntimeError("Не удалось пересчитать решения, файлы не тронуты")
        table = read_categories(out)
        home = final_layout(out, rows, cities, table)
        dest.mkdir(parents=True, exist_ok=True)
        _, trashed, failed, left, placed = apply_run(mover, home, table)
        for v in videos:
            mover.place(str(v), VIDEO_FOLDER)
        status("Ставлю метки Finder для поиска")
        apply_labels(mover, table, rows_by_id)
        export_md.content_summary(out, dest, notes_store)
        state["records"] = {"out": out, "store": notes_store, "child": None, "stopped": False}
        state["restorable"] = not copies
        # С неперемещёнными в Корзину файлами разбор остаётся открытым: на стартовом экране его можно повторить.
        session["status"] = "review" if left else "done"
        save_session(run, session)
        if not left:
            (run / "finished.json").write_text(json.dumps({"dest": str(dest), "finished_at": datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False), encoding="utf-8")
        todo = videos_to_compress([mover.current[str(v)] for v in videos]) if compress else []
        compression = start_compression(todo)
        set_phase("done", "Готово")
        publish("finished", {"trashed": trashed, "failed": failed, "placed": placed, "folder": dest.name, "note_categories": list(NOTE_KINDS), "restorable": not copies})
        if compression:
            compression.confirm()
            wait_videos(compression)
    except Exception as exc:
        publish("failed", {"text": str(exc)})
    finally:
        if compression:
            compression.cancel()
        state["busy"] = False


def read_lines(path):
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def read_json_file(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_file(path, data):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def run_result(run):
    """Состояние завершённого разбора: у iPhone это state.json, у папки finished.json."""
    for name in ("state.json", "finished.json"):
        if (run / name).exists():
            return run / name, read_json_file(run / name, {})
    return None, {}


def current_files(run):
    """Где сейчас лежат файлы разбора: последняя запись журнала по каждому, если файл на месте."""
    current = {}
    for line in read_lines(run / "journal.jsonl"):
        entry = json.loads(line)
        current[entry["id"]] = Path(entry["to"])
    return {k: path for k, path in current.items() if path.exists()}


def redo_ready(run):
    """Заново разбирается только подтверждённый разбор: у незаконченного есть своя кнопка."""
    path, saved = run_result(run)
    if not path or not saved.get("dest") or not saved.get("finished_at") or not Path(saved["dest"]).is_dir():
        return False
    if path.name == "state.json" and review_pending(saved):
        return False
    session = load_session(run)
    if session and session["status"] != "done":
        return False
    marker = read_json_file(run / "redo.json", None)
    if marker and marker["status"] not in ("done", "dismissed"):
        return False
    return all((run / "out" / n).exists() for n in ("results.jsonl", "llm.jsonl")) and (run / "journal.jsonl").exists()


def prepare_redo(run, reset):
    """Рабочая копия разбора: прежние ответы модели берутся с собой, поэтому заново спрашивается только недостающее."""
    out, work = run / "out", run / "redo"
    if work.exists():
        work.rename(run / f"redo-{datetime.now():%Y%m%d-%H%M%S}")
    work.mkdir()
    work.chmod(0o700)
    files = current_files(run)
    rows = [r for r in map(json.loads, filter(str.strip, read_lines(out / "results.jsonl"))) if r["id"] in files]
    if not rows:
        raise RuntimeError("Файлы этого разбора не найдены на своих местах")
    ids = {r["id"] for r in rows}
    (work / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    (work / "llm.jsonl").write_text("".join(line + "\n" for line in read_lines(out / "llm.jsonl") if line.strip() and json.loads(line)["id"] in ids), encoding="utf-8")
    for name in ("thumbs", "large"):
        if (out / name).exists():
            (work / name).symlink_to((out / name).resolve())
    for name in ("pairs.jsonl", "options.json", "folder_themes.json"):
        if (out / name).exists():
            shutil.copy2(out / name, work / name)
    saved = read_json_file(out / "control.json", None)
    if saved is None:
        saved = read_json_file(out / "user_decisions.json", {})
    kept = {} if reset else {k: v for k, v in saved.items() if k in ids}
    write_json_file(work / "control.json", kept)
    write_json_file(work / "user_decisions.json", kept)


def merge_decisions(run, ids):
    """Решения нового разбора заменяют прежние по тем же файлам, остальные не трогаются."""
    out = run / "out"
    old = read_json_file(out / "control.json", None)
    if old is None:
        old = read_json_file(out / "user_decisions.json", {})
    new = read_json_file(run / "redo" / "user_decisions.json", {})
    for item_id in ids:
        old.pop(item_id, None)
        if item_id in new:
            old[item_id] = new[item_id]
    for name in ("control.json", "user_decisions.json"):
        write_json_file(out / name, old)


def merge_answers(run):
    out, work = run / "out", run / "redo"
    for name in ("llm.jsonl", "pairs.jsonl"):
        known = set(read_lines(out / name))
        fresh = [line for line in read_lines(work / name) if line.strip() and line not in known]
        if fresh:
            with (out / name).open("a", encoding="utf-8") as f:
                f.write("".join(line + "\n" for line in fresh))
    if (work / "folder_themes.json").exists():
        write_json_file(out / "folder_themes.json", {**read_json_file(out / "folder_themes.json", {}), **read_json_file(work / "folder_themes.json", {})})


def run_redo(name, reset=False, resume=False):
    """Разобрать заново уже разложенную папку по нынешним правилам. Как и в первый раз, до «Применить» файлы не трогаются."""
    run = runs_dir / name
    out, work, marker_path = run / "out", run / "redo", run / "redo.json"
    notes_store = run / "notes.jsonl"
    state["run"] = run
    marker = None
    try:
        _, saved = run_result(run)
        dest = Path(saved["dest"])
        if resume:
            marker = read_json_file(marker_path, None)
        else:
            prepare_redo(run, reset)
            marker = {"status": "analyzing", "created": time.time(), "name": dest.name}
            write_json_file(marker_path, marker)
        state.update(out=work, dest=dest)
        every = [json.loads(line) for line in read_lines(work / "results.jsonl") if line.strip()]
        files = current_files(run)
        rows = [r for r in every if r["id"] in files]
        mover = Mover(dest, run / "journal.jsonl")
        for r in rows:
            mover.add(r["id"], files[r["id"]])
        state["mover"] = mover
        state["decisions"].update(read_json_file(work / "control.json", {}))
        rows_by_id = {r["id"]: r for r in rows}
        layout.ensure_db()
        cities = layout.load_cities()
        publish("init", {"items": items_payload(rows), "source": dest.name, "copies": False, "live": True})
        for item_id, verdict in list(state["decisions"].items()):
            publish("decision", {"id": item_id, "verdict": verdict})
        set_phase("sort", "Пересматриваю по нынешним правилам")
        if not model_stage(work, rows_by_id, cities):
            marker["status"] = "dismissed"
            write_json_file(marker_path, marker)
            return
        set_phase("prepare", "Собираю серии и решения")
        write_user_decisions(work)
        if not build_report(work, notes_store):
            raise RuntimeError("Не удалось собрать решения")
        status("Называю папки")
        table = {k: v for k, v in read_categories(work).items() if k in rows_by_id}
        home = final_layout(work, rows, cities, table)
        for item_id, folder in home.items():
            publish("sort", sort_event(item_id, folder, table[item_id]["category"], row=table[item_id], final=True))
        marker["status"] = "review"
        write_json_file(marker_path, marker)
        set_phase("review", "Отбираю кандидатов на удаление")
        publish("review", {"order": sorted(table, key=lambda k: (home.get(k, ""), table[k]["verdict"] != "reject")), "videos": 0,
                           "delete_read": bool(read_options(work).get("delete_read_screens"))})
        wait_confirm(work, notes_store)
        if state["abandon"]:
            marker["status"] = "dismissed"
            write_json_file(marker_path, marker)
            return
        set_phase("finish", "Раскладываю по папкам и отправляю лишнее в Корзину")
        write_user_decisions(work)
        if not build_report(work, notes_store):
            raise RuntimeError("Не удалось пересчитать решения, файлы не тронуты")
        table = {k: v for k, v in read_categories(work).items() if k in rows_by_id}
        home = final_layout(work, rows, cities, table)
        # Решения записываются до перемещений: прерванное применение их не потеряет.
        merge_decisions(run, [r["id"] for r in every])
        merge_answers(run)
        rejected, trashed, failed, left, placed = apply_run(mover, home, table)
        status("Ставлю метки Finder для поиска")
        apply_labels(mover, table, rows_by_id)
        if not build_report(out, notes_store):
            raise RuntimeError("Файлы разложены, но отчёт не пересчитался")
        path, saved = run_result(run)
        if path.name == "state.json":
            # Сюда входят и отправленные в Корзину при прерванном применении: их файлов уже нет.
            present = current_files(run)
            verdicts = read_categories(work)
            gone = {r["id"] for r in every if r["id"] not in present and verdicts.get(r["id"], {}).get("verdict") == "reject"}
            saved["trashed"] = sorted(set(saved["trashed"]) | gone)
        saved["finished_at"] = datetime.now().isoformat(timespec="seconds")
        write_json_file(path, saved)
        marker["status"] = "review" if left else "done"
        write_json_file(marker_path, marker)
        state["records"] = {"out": out, "store": notes_store, "child": None, "stopped": False}
        state["restorable"] = True
        set_phase("done", "Готово")
        publish("finished", {"trashed": trashed, "failed": failed, "placed": placed, "folder": dest.name, "note_categories": list(NOTE_KINDS), "restorable": True})
    except Exception as exc:
        publish("failed", {"text": str(exc)})
    finally:
        state["busy"] = False


def start_redo(name, reset=False, resume=False):
    with changed:
        if state["busy"]:
            return False
        state["busy"] = True
    threading.Thread(target=with_awake, args=(run_redo, name, reset, resume), daemon=True).start()
    return True


def records_left(out, notes_store, ids=None):
    done = set()
    if notes_store.exists():
        done = {(d["id"], d["category"]) for d in map(json.loads, notes_store.read_text(encoding="utf-8").splitlines())}
    return [(k, v["category"]) for k, v in read_categories(out).items() if v["category"] in NOTE_KINDS and v["verdict"] != "reject" and (k, v["category"]) not in done and (ids is None or k in ids)]


def latest_record(notes_store, item_id):
    found = None
    for line in notes_store.read_text(encoding="utf-8").splitlines():
        d = json.loads(line)
        if d["id"] == item_id:
            found = d
    return found


def run_records(out, notes_store, ids=None):
    """Подробные записи по запросу. Остановка не теряет готовое, при продолжении они не повторяются."""
    left = records_left(out, notes_store, ids)
    state["records"].update(child=None, stopped=False, ids=ids)
    if not left:
        publish("records", {"state": "done", "done": 0, "total": 0})
        return
    total = len(left)
    publish("records", {"state": "running", "done": 0, "total": total})
    args = [sys.executable, str(here / "notes.py"), "--out", str(out), "--store", str(notes_store), "--kept-only"]
    if ids is not None:
        ids_path = out / "records_ids.json"
        ids_path.write_text(json.dumps(sorted(ids), ensure_ascii=False), encoding="utf-8")
        args += ["--ids", str(ids_path)]
    child = spawn(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    state["records"]["child"] = child
    done, started = 0, time.time()
    for line in child.stdout:
        if line.strip().endswith("с"):
            done += 1
            per = (time.time() - started) / done
            item_id = line.strip().rsplit(":", 1)[0]
            record = latest_record(notes_store, item_id)
            if record:
                publish("record", {"id": item_id, "what": record["what"], "why": record["why"], "links": record["links"], "key_points": record["key_points"]})
            publish("records", {"state": "running", "done": done, "total": total, "left": round((total - done) * per)})
    child.wait()
    build_report(out, notes_store)
    export_md.content_summary(out, state["dest"] or out.parent, notes_store)
    publish("records", {"state": "stopped" if state["records"]["stopped"] else "done", "done": done, "total": total})


def trash_files(paths):
    trashed, failed = 0, 0
    for path in paths:
        if not path.exists():
            continue
        # Команда trash есть не во всех версиях macOS, запасной путь через Finder.
        command = ["/usr/bin/trash", str(path)] if Path("/usr/bin/trash").exists() else ["osascript", "-e", f'tell application "Finder" to delete POSIX file {json.dumps(str(path), ensure_ascii=False)}']
        if subprocess.run(command, capture_output=True).returncode == 0:
            trashed += 1
        else:
            failed += 1
    return trashed, failed


# ---------- iPhone: копирование порциями. Прогресс сохраняется после каждого снимка, с телефона ничего не удаляется.
PHONE_BATCH = 12
PHONE_MODEL_PORT = 8790
DOWNLOAD_TIMEOUT = 180
phone = {"proc": None, "connected": False, "locked": False, "uid": None, "name": "", "catalog": None, "responses": queue.Queue(), "change": threading.Event(), "finish": False, "lock": threading.Lock(), "icloud": False, "snapshot": None}


def phone_dir(uid):
    return runs_dir / ("iphone-" + hashlib.sha256(uid.encode()).hexdigest()[:12])


def phone_state(uid):
    path = phone_dir(uid) / "state.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"uid": uid, "name": "", "first_seen": None, "last_seen": None, "visits": 0, "ids": {}, "done": {}, "trashed": [], "videos": {}, "to_compress": [], "finished_at": None, "dest": None, "last_done": 0}


def save_phone_state(st):
    folder = phone_dir(st["uid"])
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    temp = folder / "state.tmp"
    temp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    temp.replace(folder / "state.json")


def review_pending(st):
    """Есть разобранные фото, проверку которых ещё не подтвердили, или файлы, не переместившиеся в Корзину."""
    if st.get("trash_failed"):
        return True
    # У разборов, подтверждённых до появления счётчика, он неизвестен: считаем подтверждённым всё готовое.
    confirmed = st.get("confirmed_done", len(st["done"]) if st.get("finished_at") else 0)
    return len(st["done"]) > confirmed


def split_catalog(files):
    # iPhone может отдать один и тот же файл дважды: без этого он скопировался бы два раза.
    seen = set()
    files = [f for f in files if not (f["key"] in seen or seen.add(f["key"]))]
    images = [f for f in files if Path(f["name"]).suffix.lower() in IMAGE_EXTENSIONS]
    stems = {Path(f["name"]).stem for f in images}
    videos, live = [], []
    for f in files:
        if Path(f["name"]).suffix.lower() in VIDEO_EXTENSIONS:
            (live if Path(f["name"]).stem in stems else videos).append(f)
    return images, videos, live


def seconds_per_photo(uid):
    timings = phone_dir(uid) / "out" / "timings.jsonl"
    if timings.exists():
        walls = [json.loads(l)["wall"] for l in timings.read_text().splitlines()[-40:] if l.strip()]
        if walls:
            return sum(walls) / len(walls) + 0.5
    return 7.0


def cleared_range(images, videos, st):
    """Дни, за которые все фото уже разобраны и лежат на Mac: идём от новых к старым до первого неразобранного.
    День этого снимка не входит, ведь в нём могут быть и разобранные, и нет."""
    newest_first = sorted((f for f in images if f["date"]), key=lambda f: -f["date"])
    if not newest_first or newest_first[0]["key"] not in st["done"]:
        return None
    gap = next((f for f in newest_first if f["key"] not in st["done"]), None)
    if gap:
        start = datetime.combine(datetime.fromtimestamp(gap["date"]).date() + timedelta(days=1), datetime.min.time()).timestamp()
    else:
        start = newest_first[-1]["date"]
    inside = [f for f in newest_first if f["date"] >= start]
    if not inside:
        return None
    missing = [f for f in videos if f["date"] and f["date"] >= start and f["key"] not in st["videos"]]
    return {"from": start, "to": newest_first[0]["date"], "photos": len(inside), "videos_missing": len(missing)}


def known_catalog():
    return phone["catalog"] if phone["catalog"] is not None else phone["snapshot"]


def saved_catalog(uid):
    try:
        return json.loads((phone_dir(uid) / "catalog.json").read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError):
        return []


def offline_phone():
    """Последний iPhone, все фото которого уже на Mac, а разбор не закончен. Для него iPhone больше не нужен."""
    best = None
    for state_path in runs_dir.glob("iphone-*/state.json"):
        folder = state_path.parent
        snap = folder / "catalog.json"
        if not snap.exists():
            continue
        st = json.loads(state_path.read_text(encoding="utf-8"))
        catalog = json.loads(snap.read_text(encoding="utf-8"))
        images = split_catalog(catalog["files"])[0]
        pending = json.loads((folder / "pending.json").read_text(encoding="utf-8")) if (folder / "pending.json").exists() else {}
        on_mac = set(st["ids"]) | set(pending)
        # С пустым списком разбор «закончился» бы, не взяв ни одного фото и видео.
        if not images or any(f["key"] not in on_mac for f in images):
            continue
        left = sum(f["key"] not in st["done"] for f in images)
        pending_review = review_pending(st)
        if not left and st.get("finished_at") and not pending_review and not st.get("to_compress"):
            continue
        if not best or (st.get("last_seen") or "") > best["last_seen"]:
            best = {"uid": st["uid"], "name": catalog["name"], "left": left, "review": pending_review, "photos": len(images), "last_seen": st.get("last_seen") or "", "files": catalog["files"]}
    return best


def cleared_now(st):
    """Последний известный отрезок: при отключении каталога нет, но прогресс от этого не меняется."""
    if known_catalog() is not None:
        images, videos, _ = split_catalog(known_catalog())
        phone["cleared"] = cleared_range(images, videos, st)
    return phone.get("cleared")


def cleared_text(c):
    if not c:
        return ""
    day = lambda t: datetime.fromtimestamp(t).strftime("%d.%m.%Y")
    text = f"Фото с {day(c['from'])} по {day(c['to'])} уже на Mac, их можно удалить с iPhone."
    return text + (f" Видео за эти дни не копировались: {c['videos_missing']}." if c["videos_missing"] else "")


def phone_summary():
    summary = {"connected": phone["connected"], "locked": phone["locked"], "name": phone["name"], "reading": False, "running": state["busy"]}
    if not phone["connected"] or not phone["uid"]:
        offline = None if state["busy"] else offline_phone()
        if offline:
            summary["offline"] = {k: offline[k] for k in ("name", "left", "review", "photos")}
            summary["offline"]["to_compress"] = len(phone_state(offline["uid"]).get("to_compress", []))
        return summary
    st = phone_state(phone["uid"])
    summary.update(returning=st["visits"] > 1, visits=st["visits"], first_seen=st["first_seen"], last_seen=st.get("previous_seen"), finished_at=st["finished_at"], known_done=len(st["done"]), review=review_pending(st))
    if phone["catalog"] is None:
        summary["reading"] = True
        return summary
    images, videos, live = split_catalog(phone["catalog"])
    left = [f for f in images if f["key"] not in st["done"]]
    video_left = [f for f in videos if f["key"] not in st["videos"]]
    dates = sorted(f["date"] for f in images if f["date"])
    per = seconds_per_photo(phone["uid"])
    left_size = sum(f["size"] for f in left)
    free = shutil.disk_usage(Path.home()).free
    summary.update(to_compress=len(st.get("to_compress", [])))
    summary.update(photos=len(images), videos=len(videos), live=len(live), screens=sum(Path(f["name"]).suffix.lower() == ".png" for f in images),
                   done=len(images) - len(left), left=len(left), photos_size=sum(f["size"] for f in images), video_size=sum(f["size"] for f in videos), left_size=left_size,
                   video_left=len(video_left), video_left_size=sum(f["size"] for f in video_left), date_from=dates[0] if dates else None, date_to=dates[-1] if dates else None,
                   eta=round(len(left) * per + left_size / 30e6), free=free, enough=free > left_size + 2e9, on_battery="Battery" in subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout.split("\n")[0], icloud=phone["icloud"],
                   cleared=cleared_range(images, videos, st), dest=(st["dest"] and Path(st["dest"]).name) or default_phone_dest(phone["name"]).name, new_since_finish=bool(st["finished_at"] and left))
    return summary


def publish_phone():
    publish("phone", phone_summary())


def default_phone_dest(name):
    return Path.home() / "Pictures" / f"{layout.safe(name) or 'iPhone'} — сортировка"


def bridge_loop():
    # Карточка сразу: даже без iPhone можно продолжить разбор, если все фото уже на Mac.
    publish_phone()
    binary = here / "iphone_bridge"
    if not binary.exists():
        return
    while True:
        proc = spawn([str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        phone["proc"] = proc
        for line in proc.stdout:
            try:
                handle_bridge(json.loads(line))
            except ValueError:
                continue
        handle_bridge({"event": "disconnected"})
        time.sleep(2)


def handle_bridge(ev):
    kind = ev.get("event")
    if kind == "connected":
        phone.update(connected=True, locked=ev.get("locked", False), uid=ev["uid"], name=ev["name"], catalog=None)
        st = phone_state(ev["uid"])
        today = datetime.now().isoformat(timespec="seconds")
        st.update(name=ev["name"], first_seen=st["first_seen"] or today, previous_seen=st["last_seen"], last_seen=today, visits=st["visits"] + 1)
        save_phone_state(st)
    elif kind == "catalog":
        # iPhone иногда отдаёт пустой список вместо настоящего. Если раньше файлы были, не верим ему и ждём следующий.
        if not ev["files"] and phone["uid"] and saved_catalog(phone["uid"]):
            return
        phone.update(catalog=ev["files"], locked=False, icloud=ev.get("icloud", False), snapshot=None)
        if phone["uid"]:
            # Каталог запоминаем: если все фото уже на Mac, разбор можно продолжить и без iPhone.
            path = phone_dir(phone["uid"]) / "catalog.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps({"name": phone["name"], "files": ev["files"]}, ensure_ascii=False), encoding="utf-8")
            temp.replace(path)
    elif kind == "locked":
        phone["locked"] = True
    elif kind == "unlocked":
        phone["locked"] = False
    elif kind == "session_error":
        phone["locked"] = True
    elif kind == "disconnected":
        phone.update(connected=False, locked=False, catalog=None)
        phone["responses"].put({"event": "disconnected"})
    elif kind == "downloaded":
        phone["responses"].put(ev)
        return
    phone["change"].set()
    publish_phone()


def phone_download(key, folder, name):
    while not phone["responses"].empty():
        phone["responses"].get_nowait()
    phone["proc"].stdin.write(json.dumps({"cmd": "download", "key": key, "dir": str(folder), "name": name}) + "\n")
    phone["proc"].stdin.flush()
    deadline = time.time() + DOWNLOAD_TIMEOUT
    while time.time() < deadline:
        try:
            ev = phone["responses"].get(timeout=1)
        except queue.Empty:
            if not phone["connected"]:
                return False
            continue
        if ev.get("event") == "disconnected":
            return False
        if ev.get("key") == key:
            return ev.get("ok", False)
    return False


class ModelHolder:
    """Модель держим загруженной только пока есть что разбирать, чтобы Mac не грелся в ожидании."""

    def __init__(self):
        self.cm = None

    def start(self):
        if not self.cm:
            self.cm = local_server(PHONE_MODEL_PORT)
            self.cm.__enter__()

    def stop(self):
        if self.cm:
            self.cm.__exit__(None, None, None)
            self.cm = None


def phone_model_batch(out, rows_by_id, cities, st, id_to_key, cursor, started, names):
    store = out / "llm.jsonl"
    worker = spawn([sys.executable, str(here / "describe.py"), "--out", str(out), "--progress", "--port", str(PHONE_MODEL_PORT), "--external-model", "local"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shown = {}
    while True:
        finished = worker.poll() is not None
        if state["stop"].is_set() and not finished:
            worker.terminate()
            worker.wait()
            finished = True
        for item_id, text in read_progress(out).items():
            if shown.get(item_id) != text:
                shown[item_id] = text
                publish("thinking", {"id": item_id, **partial_fields(text)})
        if store.exists():
            with store.open(encoding="utf-8") as f:
                f.seek(cursor["position"])
                while True:
                    line = f.readline()
                    if not line.endswith("\n"):
                        break
                    cursor["position"] = f.tell()
                    answer = json.loads(line)
                    if answer["id"] not in rows_by_id:
                        continue
                    folder = names.folder(rows_by_id[answer["id"]], answer["category"], cities)
                    st["done"][id_to_key[answer["id"]]] = answer["id"]
                    save_phone_state(st)
                    cursor["count"] += 1
                    publish("sort", sort_event(answer["id"], folder, answer["category"], answer=answer, elapsed=round(time.time() - started, 1)))
        if finished:
            return
        time.sleep(0.1)


class LiveNames:
    """Папки с датой во время долгого импорта. После каждой порции раскладку пересчитываем по тем же правилам,
    что и в конце (поездки, месяцы и города), а тему спрашиваем, когда папка выросла вдвое (5, 10, 20...)."""

    FIRST = 5

    def __init__(self, st):
        self.themes = st.setdefault("themes", {})
        self.asked = st.setdefault("theme_asked", {})
        self.places = {}
        self.assigned = {}

    def folder(self, r, category, cities):
        if r["id"] in self.assigned:
            return self.assigned[r["id"]]
        base = first_folder(r, category, cities)
        return layout.folder_name(base, self.themes.get(base))

    def revise(self, out, rows_by_id, cities, st, quiet=False):
        """quiet: при продолжении модель ещё не загружена, а страница получит папки отдельно."""
        answers = {}
        store = out / "llm.jsonl"
        if store.exists():
            for line in store.read_text(encoding="utf-8").splitlines():
                a = json.loads(line)
                answers[a["id"]] = a
        rows = [rows_by_id[i] for i in st["done"].values() if i in rows_by_id and i in answers and i not in st["trashed"]]
        dated, _, _ = layout.build_groups(rows, cities, {k: a["category"] for k, a in answers.items()}, self.places)
        descriptions = {k: a.get("description") or "" for k, a in answers.items() if cat.modern(a.get("category")) != cat.SECRET}
        for path, items in dated:
            if not quiet and len(items) >= max(self.FIRST, 2 * self.asked.get(path, 0)):
                self.asked[path] = len(items)
                try:
                    self.themes[path] = layout.ask_theme(items, descriptions, port=PHONE_MODEL_PORT, share=layout.share_for(path))
                except Exception:
                    pass
            name = layout.folder_name(path, self.themes.get(path))
            moved = [r for r in items if self.assigned.get(r["id"]) != name]
            if moved and not quiet and any(self.assigned.get(r["id"]) for r in moved):
                status(f"Уточняю папку: {name.split('/')[-1]}")
            for r in moved:
                self.assigned[r["id"]] = name
                if not quiet:
                    a = answers[r["id"]]
                    publish("sort", sort_event(r["id"], name, a["category"], answer=a))
        save_phone_state(st)


def items_payload(rows):
    return [{"id": r["id"], "thumb": "/" + r["thumb"], "large": "/" + (r.get("large") or r["thumb"]), "screen": is_screen(r), "size": r.get("file_size", 0)} for r in rows]


def phone_wait(reason, done, total, holder, st):
    """Ждём iPhone. Модель выгружаем, прогресс уже сохранён."""
    holder.stop()
    publish("wait", {"reason": reason, "done": done, "total": total, "cleared": cleared_now(st)})
    notify("Разблокируйте iPhone, разбор на паузе" if reason == "locked" else "iPhone отключён, прогресс сохранён")
    phone["change"].clear()
    while True:
        if phone["finish"] or state["abandon"]:
            return False
        if phone["connected"] and not phone["locked"] and phone["catalog"] is not None:
            publish("resumed", {"name": phone["name"], "again": True})
            return True
        phone["change"].wait(1)
        phone["change"].clear()


class Puller:
    """Копирует все фото с iPhone заранее, если на Mac хватает места: после этого iPhone можно отключить,
    а модель продолжает разбирать снимки с диска. Сам разбор берёт файлы отсюда порциями."""

    def __init__(self, folder, wanted, st, include_video, dest, total):
        self.pending, self.incoming = folder / "pending", folder / "incoming"
        self.path = folder / "pending.json"
        self.lock = threading.Lock()
        self.progress = threading.Event()
        self.halt = threading.Event()
        self.files = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.files = {k: v for k, v in self.files.items() if (self.pending / v).exists() and k not in st["ids"]}
        shutil.rmtree(self.incoming, ignore_errors=True)
        self.st, self.total, self.dest, self.wanted = st, total, dest, wanted
        self.todo = [f for f in wanted if f["key"] not in st["ids"] and f["key"] not in self.files]
        self.videos = [f for f in split_catalog(known_catalog() or [])[1] if f["key"] not in st["videos"]] if include_video else []
        need = sum(f["size"] for f in self.todo) + sum(f["size"] for f in self.videos)
        self.active = bool(self.todo or self.files) and shutil.disk_usage(Path.home()).free > need + 2e9
        self.thread, self.video_done, self.failures, self.copied_any = None, {}, {}, False
        if self.active:
            self.pending.mkdir(exist_ok=True)
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def have(self):
        # Только снимки этого разбора: удалённые с iPhone после прошлого импорта в счёт не идут.
        return sum(f["key"] in self.st["ids"] or f["key"] in self.files for f in self.wanted)

    def report(self, complete=False):
        copied = self.videos_copied()
        publish("pulled", {"have": self.have(), "total": self.total, "videos_have": len(copied), "videos_total": len(self.videos),
                           "videos_size": sum(f["size"] for f in self.videos), "videos_size_have": sum(f["size"] for f in self.videos if f["key"] in copied), "complete": complete})

    def videos_copied(self):
        with self.lock:
            return dict(self.video_done)

    def has(self, key):
        with self.lock:
            return key in self.files

    def take(self, key):
        with self.lock:
            name = self.files.pop(key, None)
            self.save()
        return self.pending / name if name else None

    def save(self):
        self.pending.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(self.files, ensure_ascii=False), encoding="utf-8")

    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def stop(self):
        self.halt.set()
        if self.thread:
            self.thread.join()

    def wait_phone(self):
        while not (phone["connected"] and not phone["locked"] and phone["catalog"] is not None):
            if self.halt.wait(1):
                return False
        return True

    def copy(self, f, target, taken):
        name, n = f["name"], 1
        while name in taken or (target / name).exists():
            name = f"{Path(f['name']).stem}_{n}{Path(f['name']).suffix}"
            n += 1
        # Через отдельную папку: недокачанный при обрыве файл не попадёт в готовые и не подменит новый.
        shutil.rmtree(self.incoming, ignore_errors=True)
        self.incoming.mkdir()
        if not phone_download(f["key"], self.incoming, name):
            return None
        got = self.incoming / name
        if not got.exists() or got.stat().st_size != f["size"]:
            return None
        got.replace(target / name)
        return name

    def run(self):
        self.report()
        taken = set(self.st["ids"].values()) | set(self.files.values())
        queue_ = list(self.todo)
        while queue_ and not self.halt.is_set():
            if not self.wait_phone():
                return
            name = self.copy(queue_[0], self.pending, taken)
            if not name:
                # Обычно это обрыв связи: ждём iPhone и повторяем. Файл, который не копируется трижды, оставляем на потом.
                key = queue_[0]["key"]
                self.failures[key] = self.failures.get(key, 0) + 1
                if self.failures[key] >= 3:
                    queue_.pop(0)
                continue
            taken.add(name)
            self.copied_any = True
            with self.lock:
                self.files[queue_.pop(0)["key"]] = name
                self.save()
            self.progress.set()
            if len(queue_) % 25 == 0:
                self.report()
        target = self.dest / VIDEO_FOLDER
        videos = list(self.videos)
        while videos and not self.halt.is_set():
            if not self.wait_phone():
                return
            target.mkdir(parents=True, exist_ok=True)
            f = videos.pop(0)
            name = self.copy(f, target, set())
            if name:
                with self.lock:
                    self.video_done[f["key"]] = name
                self.copied_any = True
                self.report()
            else:
                # Телефон мог погаснуть посреди файла: возвращаемся к нему позже, всего три попытки.
                self.failures[f["key"]] = self.failures.get(f["key"], 0) + 1
                if self.failures[f["key"]] < 3:
                    videos.append(f)
        if not self.halt.is_set():
            # «Можно отключить» пишем, только когда скопировано действительно всё.
            complete = self.have() == self.total and len(self.video_done) == len(self.videos)
            self.report(complete)
            if complete and self.copied_any:
                notify("Все фото скопированы на Mac, iPhone можно отключить. Разбор продолжается.")


def adopt_videos(st, videos, folder):
    """Видео, которые уже лежат на Mac, но не записаны из-за прерванного разбора: второй раз их не копируем."""
    taken, found = set(st["videos"].values()), []
    for f in videos:
        if f["key"] in st["videos"]:
            continue
        stem, suffix, n = Path(f["name"]).stem, Path(f["name"]).suffix, 1
        path = folder / f["name"]
        while path.exists():
            if path.name not in taken and path.stat().st_size == f["size"]:
                st["videos"][f["key"]] = path.name
                taken.add(path.name)
                found.append(f["key"])
                break
            path = folder / f"{stem}_{n}{suffix}"
            n += 1
    return found


def compare_pairs(out, port=None):
    """Сравнение соседних кадров может идти долго: показываем, сколько пар осталось.
    port: модель уже загружена для разбора, тогда остаток пар досравнивается на ней без новой загрузки."""
    progress = out / "pairs_progress.json"
    progress.unlink(missing_ok=True)
    external = ["--external-model", "local", "--port", str(port)] if port else []
    worker = spawn([sys.executable, str(here / "describe.py"), "--out", str(out)] + external, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started, shown = time.time(), None
    while worker.poll() is None:
        time.sleep(2)
        try:
            p = json.loads(progress.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if p["done"] == 0 and shown is None:
            started = time.time()  # модель уже загружена, считаем время с первой пары
        if p["total"] and p["done"] != shown:
            shown = p["done"]
            text = f"Сравниваю соседние кадры: {p['done']} из {p['total']}"
            if p["done"] >= 5:
                left = (time.time() - started) / p["done"] * (p["total"] - p["done"])
                text += f", осталось около {max(1, round(left / 60))} мин"
            status(text)


def run_phone(include_video, compress=True):
    uid = phone["uid"]
    st = phone_state(uid)
    folder = phone_dir(uid)
    out, inbox, analyzed = folder / "out", folder / "inbox", folder / "analyzed"
    notes_store = folder / "notes.jsonl"
    for d in (out, inbox, analyzed):
        d.mkdir(parents=True, exist_ok=True)
    holder = ModelHolder()
    pull = compression = None

    def record_videos(keys):
        """Записывает скопированные видео сразу, чтобы сбой или перезапуск не потерял их и очередь сжатия."""
        new = {k: v for k, v in keys.items() if k not in st["videos"]}
        if not new:
            return
        st["videos"].update(new)
        # Отметка ставится при копировании: видео, скопированные без галочки, не сжимаются и в следующие разы.
        if compress:
            st["to_compress"].extend(new)
        save_phone_state(st)

    try:
        dest = Path(st["dest"]) if st["dest"] else default_phone_dest(phone["name"])
        st["dest"] = str(dest)
        dest.mkdir(parents=True, exist_ok=True)
        state.update(out=out, dest=dest, run=folder)
        # Решения, принятые до перезапуска страницы, не теряются.
        control = out / "control.json"
        if control.exists():
            state["decisions"].update(json.loads(control.read_text(encoding="utf-8")))
        mover = Mover(dest, folder / "journal.jsonl")
        state["mover"] = mover
        results = out / "results.jsonl"
        rows = [json.loads(l) for l in results.read_text().splitlines() if l.strip()] if results.exists() else []
        # Строка без записи о копировании остаётся после прерывания посреди порции: такой файл скопируется заново.
        copied_names = set(st["ids"].values())
        if any(r["id"] not in copied_names for r in rows):
            rows = [r for r in rows if r["id"] in copied_names]
            temp = results.with_suffix(".tmp")
            temp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
            temp.replace(results)
        st["done"] = {k: st["ids"][k] for k in st["done"] if k in st["ids"]}
        id_to_key = {v: k for k, v in st["ids"].items()}
        for item_id in st["ids"].values():
            mover.add(item_id, analyzed / item_id)
        journal = folder / "journal.jsonl"
        if journal.exists():
            for line in journal.read_text(encoding="utf-8").splitlines():
                entry = json.loads(line)
                if entry["id"] in mover.current:
                    mover.current[entry["id"]] = Path(entry["to"])
        cities = (layout.ensure_db(), layout.load_cities())[1]
        names = LiveNames(st)
        verdicts = LiveVerdicts(out, notes_store)
        images, videos, _ = split_catalog(known_catalog() or [])
        # От новых к старым: при любой остановке готов сплошной отрезок до сегодняшнего дня, его можно чистить на iPhone.
        images.sort(key=lambda f: -f["date"])
        limit = opt.phone_limit or len(images)
        wanted = [f for f in images if f["key"] in st["done"]]
        wanted += [f for f in images if f["key"] not in st["done"]][:limit]
        total = len(wanted)
        queued = st.setdefault("to_compress", [])
        adopted = adopt_videos(st, videos, dest / VIDEO_FOLDER)
        if compress:
            queued.extend(adopted)
        if adopted:
            save_phone_state(st)
        session_start = len(st["done"])
        if st.get("finished_at"):
            # Запоминаем подтверждённое до новых снимков: после перезапуска их проверку должно быть можно открыть.
            st.setdefault("confirmed_done", session_start)
            save_phone_state(st)
        rows_by_id = {r["id"]: r for r in rows}
        trashed = set(st["trashed"])
        publish("init", {"items": items_payload([r for r in rows if r["id"] not in trashed]), "source": phone["name"], "copies": True, "live": True, "phone": True, "planned": sum(r["id"] not in trashed for r in rows) + sum(f["key"] not in st["ids"] for f in wanted), "again": st["visits"] > 1 and bool(st["done"])})
        # Страница должна знать прежние решения, иначе после перезапуска она предложит проверять их заново.
        for item_id, verdict in list(state["decisions"].items()):
            publish("decision", {"id": item_id, "verdict": verdict})
        set_phase("sort", "Загружаю модель")
        store = out / "llm.jsonl"
        answered = {}
        if store.exists():
            for line in store.read_text(encoding="utf-8").splitlines():
                a = json.loads(line)
                answered[a["id"]] = a
        names.revise(out, rows_by_id, cities, st, quiet=True)
        for item_id, a in answered.items():
            if item_id in rows_by_id and item_id not in trashed:
                publish("sort", sort_event(item_id, names.folder(rows_by_id[item_id], a["category"], cities), a["category"], answer=a, final=True))
        cursor = {"position": store.stat().st_size if store.exists() else 0, "count": 0}
        started = time.time()
        stage = folder / "stage"
        pull = Puller(folder, wanted, st, include_video, dest, total)

        def fetch(job):
            """Копирует и читает следующую порцию в отдельной папке, пока модель разбирает текущую."""
            shutil.rmtree(stage, ignore_errors=True)
            for leftover in inbox.iterdir():
                leftover.unlink()  # недокачанный при обрыве файл не должен попасть в разбор
            taken = set(st["ids"].values())
            for f in job["chunk"]:
                if job["loud"]:
                    status(f"Копирую с iPhone: {len(st['ids']) + len(job['copied']) + 1} из {total}")
                name, n = f["name"], 1
                while name in taken or (inbox / name).exists():
                    name = f"{Path(f['name']).stem}_{n}{Path(f['name']).suffix}"
                    n += 1
                local = pull.take(f["key"])
                if local:
                    local.replace(inbox / name)
                elif pull.active or not phone_download(f["key"], inbox, name) or (inbox / name).stat().st_size != f["size"]:
                    break
                taken.add(name)
                job["copied"].append((f["key"], name))
            if job["copied"]:
                subprocess.run([str(here / "phototriage"), "--in", str(inbox), "--out", str(stage), "--start-index", str(job["start"]), "--photos", "100000", "--screens", "100000"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            job["ready"].set()

        def start_fetch():
            if phone["finish"]:
                return None
            if pull.active:
                # Всё копируется заранее: берём только то, что уже на диске, iPhone для этого не нужен.
                chunk = [f for f in wanted if f["key"] not in st["ids"] and pull.has(f["key"])][:PHONE_BATCH]
            elif not phone["connected"] or phone["locked"] or phone["catalog"] is None:
                return None
            else:
                known = {f["key"] for f in phone["catalog"]}
                chunk = [f for f in wanted if f["key"] not in st["ids"] and f["key"] in known][:PHONE_BATCH]
            if not chunk:
                return None
            # Номер миниатюры по числу строк в файле: список строк мог уменьшиться, а имена файлов не должны совпасть.
            start = sum(1 for _ in results.open(encoding="utf-8")) if results.exists() else 0
            job = {"chunk": chunk, "copied": [], "start": start, "ready": threading.Event(), "loud": not unanswered_left()}
            job["thread"] = threading.Thread(target=fetch, args=(job,), daemon=True)
            job["thread"].start()
            return job

        def unanswered_left():
            done_ids = set(st["done"].values())
            return any(r["id"] not in done_ids for r in rows)

        def merge(job):
            """Переносит прочитанную порцию к остальным: миниатюры, строки результатов и состояние."""
            nonlocal rows, rows_by_id
            fresh = []
            staged = stage / "results.jsonl"
            if staged.exists():
                fresh = [json.loads(l) for l in staged.read_text().splitlines() if l.strip()]
                for sub in ("thumbs", "large"):
                    (out / sub).mkdir(exist_ok=True)
                    for f in (stage / sub).glob("*"):
                        f.replace(out / sub / f.name)
                with results.open("a", encoding="utf-8") as f:
                    for r in fresh:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
            for key, name in job["copied"]:
                (inbox / name).replace(analyzed / name) if (inbox / name).exists() else None
                st["ids"][key] = name
                id_to_key[name] = key
                mover.add(name, analyzed / name)
            rows = rows + fresh
            rows_by_id = {r["id"]: r for r in rows}
            fresh_ids = {r["id"] for r in fresh}
            for key, name in job["copied"]:
                if name not in fresh_ids:
                    st["done"][key] = name  # файл не прочитался, повторно не пытаемся
            save_phone_state(st)
            if fresh:
                publish("items", {"items": items_payload(fresh)})

        job = None
        while True:
            record_videos(pull.videos_copied())
            if state["stop"].is_set():
                holder.stop()
                publish("stopped", {"phone": True, "cleared": cleared_now(st)})
                state["resume"].wait()
                state["resume"].clear()
                state["stop"].clear()
                if phone["finish"]:
                    break
            if phone["finish"]:
                break
            if job is None:
                job = start_fetch()
            unanswered = [r for r in rows if r["id"] not in st["done"].values()]
            if unanswered:
                holder.start()
                phone_model_batch(out, rows_by_id, cities, st, id_to_key, cursor, started, names)
                if not state["stop"].is_set():
                    names.revise(out, rows_by_id, cities, st)
                    verdicts.update()
                unanswered_now = [r for r in rows if r["id"] not in st["done"].values()]
                if unanswered_now and not state["stop"].is_set() and len(unanswered_now) == len(unanswered):
                    status("Модель не ответила на часть снимков, они остаются на следующий запуск")
                    for r in unanswered_now:
                        rows_by_id.pop(r["id"], None)
                    rows = [r for r in rows if r["id"] not in {x["id"] for x in unanswered_now}]
                continue
            if job is not None:
                # Модели нечего разбирать: показываем копирование и ждём порцию.
                job["loud"] = True
                while not job["ready"].wait(1):
                    if phone["finish"] or state["abandon"]:
                        break
                if job["ready"].is_set():
                    merge(job)
                    job = None
                    continue
                break
            if not [f for f in wanted if f["key"] not in st["ids"]]:
                break
            if pull.active and pull.running() and phone["connected"] and not phone["locked"]:
                pull.progress.wait(1)  # следующая порция ещё копируется
                pull.progress.clear()
                continue
            if not phone["connected"] or phone["locked"] or phone["catalog"] is None:
                reason = "locked" if phone["connected"] and phone["locked"] else "disconnected"
                if not phone_wait(reason, len(st["done"]), total, holder, st):
                    break
                # Каталог мог измениться: новые снимки добавятся при следующем подключении.
                continue
            break
        if job is not None:
            job["thread"].join()
            merge(job)
        # Фото разобраны, а видео ещё копируются: ждём, пока не скопируются или пока не нажмут «Завершить».
        holder.stop()
        shown = None
        while pull.running() and not phone["finish"] and not state["abandon"]:
            record_videos(pull.videos_copied())
            if state["stop"].is_set():
                publish("stopped", {"phone": True, "cleared": cleared_now(st)})
                state["resume"].wait()
                state["resume"].clear()
                state["stop"].clear()
            elif not phone["connected"] or phone["locked"] or phone["catalog"] is None:
                reason = "locked" if phone["connected"] and phone["locked"] else "disconnected"
                if not phone_wait(reason, len(st["done"]), total, holder, st):
                    break
            else:
                if shown != len(pull.videos_copied()):
                    shown = len(pull.videos_copied())
                    status(f"Фото разобраны. Копирую видео: {shown} из {len(pull.videos)}, не отключайте iPhone")
                time.sleep(1)
        pull.stop()
        record_videos(pull.videos_copied())
        if include_video and not pull.active and phone["connected"] and not phone["locked"] and not state["abandon"]:
            for f in videos:
                if f["key"] in st["videos"]:
                    continue
                status(f"Копирую видео: {f['name']}")
                target = dest / VIDEO_FOLDER
                target.mkdir(parents=True, exist_ok=True)
                name, n = f["name"], 1
                while (target / name).exists():
                    name = f"{Path(f['name']).stem}_{n}{Path(f['name']).suffix}"
                    n += 1
                if not phone_download(f["key"], target, name):
                    break
                record_videos({f["key"]: name})
                pull.video_done[f["key"]] = name
                pull.report()
        if state["abandon"] or not rows:
            set_phase("done", "Готово")
            publish("finished", {"trashed": 0, "failed": 0, "folder": dest.name, "phone": True, "note_categories": list(NOTE_KINDS), "cleared": cleared_now(st)})
            return
        set_phase("prepare", "Сравниваю соседние кадры")
        # Пары сравниваются по ходу разбора, здесь только остаток последней порции на уже загруженной модели.
        holder.start()
        compare_pairs(out, PHONE_MODEL_PORT)
        holder.stop()
        status("Собираю серии и решения")
        write_user_decisions(out)
        if not build_report(out, notes_store):
            raise RuntimeError("Не удалось собрать решения")
        table = read_categories(out)
        status("Называю папки")
        home = final_layout(out, [r for r in rows if r["id"] in table], cities, table)
        for item_id, name in home.items():
            if item_id not in trashed:
                publish("sort", sort_event(item_id, name, table[item_id]["category"], row=table[item_id], final=True))
        queued_paths = {dest / VIDEO_FOLDER / st["videos"][k]: k for k in queued if k in st["videos"]}
        todo = videos_to_compress(queued_paths) if compress else []
        if compress:
            # В очереди остаются только 4K: остальные видео сжимать незачем.
            queued[:] = [queued_paths[path] for path, _ in todo]
            save_phone_state(st)
        set_phase("review", "Отбираю кандидатов на удаление")
        fresh_ids = [v for k, v in st["done"].items() if v in table and v not in trashed][session_start:]
        publish("review", {"order": sorted(fresh_ids or list(table), key=lambda k: (home.get(k, ""), table[k]["verdict"] != "reject")), "videos": len(st["videos"]), "compress": compress_summary(todo), "phone": True, "delete_read": bool(read_options(out).get("delete_read_screens"))})
        notify("Разбор закончен, проверьте решения")

        def compressed(path):
            queued.remove(queued_paths[path])
            save_phone_state(st)

        wait_confirm(out, notes_store)
        set_phase("finish", "Раскладываю по папкам и отправляю лишнее в Корзину")
        write_user_decisions(out)
        if not build_report(out, notes_store):
            raise RuntimeError("Не удалось пересчитать решения, файлы не тронуты")
        table = read_categories(out)
        home = final_layout(out, [r for r in rows if r["id"] in table], cities, table)
        # Удалёнными считаются только те, чьих файлов на месте уже нет: остальные надо показать снова.
        rejected, done_count, failed, left, placed = apply_run(mover, home, table, skip=trashed)
        status("Ставлю метки Finder для поиска")
        apply_labels(mover, table, rows_by_id)
        # Непроверенные копии остаются на диске: после перезапуска к ним можно вернуться.
        compression = start_compression(todo, compressed, keep_copies=True)
        st["trashed"] = sorted(trashed | (set(rejected) - left))
        st["trash_failed"] = len(left)
        st["finished_at"] = datetime.now().isoformat(timespec="seconds")
        st["confirmed_done"] = len(st["done"])
        save_phone_state(st)
        export_md.content_summary(out, dest, notes_store)
        state["records"] = {"out": out, "store": notes_store, "child": None, "stopped": False}
        set_phase("done", "Готово")
        cleared = cleared_now(st)
        publish("finished", {"trashed": done_count, "failed": failed, "placed": placed, "folder": dest.name, "phone": True, "note_categories": list(NOTE_KINDS), "cleared": cleared})
        if cleared:
            notify(cleared_text(cleared))
        if compression:
            compression.confirm()
            wait_videos(compression)
    except Exception as exc:
        publish("failed", {"text": str(exc)})
    finally:
        if compression:
            compression.cancel()
        if pull:
            pull.stop()
            record_videos(pull.videos_copied())
        holder.stop()
        state["busy"] = False
        phone["finish"] = False
        publish_phone()


def start_phone(include_video, compress=True):
    with changed:
        if state["busy"]:
            return False
        state["busy"] = True
    phone["finish"] = False
    threading.Thread(target=with_awake, args=(run_phone, include_video, compress), daemon=True).start()
    return True


def with_awake(target, *args):
    with KeepAwake():
        target(*args)


def notify(text):
    """Уведомление на Mac: разбор идёт часами, и человек может быть не у экрана."""
    subprocess.run(["osascript", "-e", f'display notification {json.dumps(text, ensure_ascii=False)} with title "Кадр" sound name "Glass"'], capture_output=True)


class KeepAwake:
    """Mac не должен засыпать, пока идёт разбор. Команда сама завершится вместе с сервером."""

    def __enter__(self):
        self.proc = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def __exit__(self, *_):
        self.proc.terminate()


def start_folder(source, copies=False, files=None, compress=True, resume=None):
    with changed:
        if state["busy"]:
            return False
        state["busy"] = True
    threading.Thread(target=with_awake, args=(run_folder, source, copies, files, compress, resume), daemon=True).start()
    return True


def view_existing(out):
    """Показывает готовые результаты. Файлы не перемещаются и не удаляются."""
    state["out"] = out
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines() if line.strip()]
    publish("init", {"items": items_payload(rows), "source": out.name, "copies": True, "live": False})
    table = read_categories(out)
    cities = layout.load_cities()
    target = final_layout(out, rows, cities, table)
    set_phase("sort", "Показываю готовые решения")
    for item_id, folder in target.items():
        publish("sort", sort_event(item_id, folder, table[item_id]["category"], row=table[item_id], final=True))
    set_phase("review", "Отбираю кандидатов на удаление")
    publish("review", {"order": sorted(table, key=lambda k: (target.get(k, ""), table[k]["verdict"] != "reject")), "videos": 0, "readonly": True})


def latest_report_folder():
    if not runs_dir.exists():
        return None
    reports = [p.parent for p in runs_dir.glob("*/out/report.html")]
    return max(reports, key=lambda p: (p / "report.html").stat().st_mtime, default=None)


def sorted_videos():
    """Все видео в папках «Видео» прошлых разборов: среди них ищутся уже сжатые."""
    folders = set()
    for path in runs_dir.glob("iphone-*/state.json"):
        dest = json.loads(path.read_text(encoding="utf-8")).get("dest")
        if dest:
            folders.add(Path(dest) / VIDEO_FOLDER)
    for journal in runs_dir.glob("*/journal.jsonl"):
        for line in journal.read_text(encoding="utf-8").splitlines():
            parent = Path(json.loads(line)["to"]).parent
            if parent.name == VIDEO_FOLDER:
                folders.add(parent)
    return [p for folder in folders if folder.is_dir() for p in folder.iterdir() if p.suffix.lower() in VIDEO_EXTENSIONS and not p.name.startswith(".")]


def last_session():
    """Подтверждённый разбор, чей отчёт сейчас открывается: после перезапуска стартовый экран ведёт к нему."""
    out = latest_report_folder()
    if not out:
        return None
    for name in ("state.json", "finished.json"):
        path = out.parent / name
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            dest, when = data.get("dest"), data.get("finished_at")
            if dest and when and Path(dest).is_dir():
                return {"folder": Path(dest).name, "dest": dest, "when": datetime.fromisoformat(when).timestamp(), "redo": redo_ready(out.parent)}
    return None


def publish_idle():
    publish("idle", {"last": last_session(), "open": open_runs()})


def choose_folder(prompt="Выберите папку"):
    result = subprocess.run(["osascript", "-e", "tell me to activate", "-e", f'POSIX path of (choose folder with prompt {json.dumps(prompt, ensure_ascii=False)})'], capture_output=True, text=True)
    return Path(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else None


def choose_files():
    script = ['-e', 'tell me to activate', '-e', 'set picked to choose file with prompt "Выберите файлы" with multiple selections allowed',
              '-e', 'set out to ""', '-e', 'repeat with f in picked', '-e', 'set out to out & POSIX path of f & linefeed', '-e', 'end repeat', '-e', 'return out']
    result = subprocess.run(["osascript", *script], capture_output=True, text=True)
    return [Path(line) for line in result.stdout.splitlines() if line.strip()] if result.returncode == 0 else []


def safe_relative(rel):
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    if Path(parts[-1]).suffix.lower() not in IMAGE_EXTENSIONS:
        return None
    return Path(*parts)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_bytes(self, body, content_type, code=200):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, code=200):
        self.send_bytes(json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", code)

    def host_allowed(self):
        # Страницы других сайтов не должны читать личные снимки через этот сервер.
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self.host_allowed():
            return self.send_bytes(b"forbidden", "text/plain", 403)
        path = urlsplit(self.path).path
        if path == "/":
            return self.send_bytes((here / "sorter.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/events":
            return self.stream()
        if path == "/search":
            query = parse_qs(urlsplit(self.path).query).get("q", [""])[0]
            return self.send_json({"results": search_results(state["out"] or latest_report_folder(), query)})
        match = VIDEO_URL.match(path)
        if match:
            queue_ = state["videos"]
            item_id, kind = int(match.group(1)), match.group(2)
            if queue_ and kind == "thumb" and item_id in queue_.thumbs:
                return self.send_bytes(queue_.thumbs[item_id], "image/png")
            file = queue_ and kind != "thumb" and queue_.file(item_id, kind)
            if file:
                return self.send_video(file)
            return self.send_bytes(b"not found", "text/plain", 404)
        # После перезапуска страница не знает текущего прогона, поэтому показываем последний готовый.
        out = state["out"] or latest_report_folder()
        if out and MEDIA.match(path):
            file = out / path.lstrip("/")
            if file.exists():
                return self.send_bytes(file.read_bytes(), "image/jpeg")
        if out and path == "/report.html" and (out / "report.html").exists():
            return self.send_bytes((out / "report.html").read_bytes(), "text/html; charset=utf-8")
        self.send_bytes(b"not found", "text/plain", 404)

    def send_video(self, file):
        """Отдаёт видео по частям: без этого плеер не умеет перематывать."""
        try:
            with file.open("rb") as f:
                size = os.fstat(f.fileno()).st_size
                start, end, code = 0, size - 1, 200
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
                if match and any(match.groups()):
                    first, last = match.groups()
                    if first:
                        start, end = int(first), min(int(last), size - 1) if last else size - 1
                    else:
                        start = max(0, size - int(last))
                    code = 206
                    if start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        return self.end_headers()
                self.send_response(code)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                f.seek(start)
                left = end - start + 1
                while left:
                    chunk = f.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # плеер перемотал или закрыл окно

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}

    def do_POST(self):
        # Перемещение и удаление доступны только со своей страницы.
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if not self.host_allowed() or origin not in ALLOWED_ORIGINS or (fetch_site and fetch_site != "same-origin"):
            return self.send_json({"error": "forbidden"}, 403)
        url = urlsplit(self.path)
        routes = {"/choose": self.handle_choose, "/choose-files": self.handle_choose_files, "/start": self.handle_start, "/decide": self.handle_decide, "/stop": self.handle_stop,
                  "/continue": self.handle_continue, "/run/resume": self.handle_run_resume, "/run/redo": self.handle_run_redo, "/run/dismiss": self.handle_run_dismiss, "/restore": self.handle_restore, "/confirm": self.handle_confirm, "/option": self.handle_option, "/reset": self.handle_reset, "/reveal": self.handle_reveal,
                  "/phone/start": self.handle_phone_start, "/phone/finish": self.handle_phone_finish, "/video/decide": self.handle_video_decide, "/video/open": self.handle_video_open, "/video/recheck": self.handle_video_recheck, "/records/stop": self.handle_records_stop, "/records/start": self.handle_records_start, "/export": self.handle_export}
        if url.path == "/upload":
            return self.handle_upload(parse_qs(url.query).get("rel", [""])[0])
        if url.path in routes:
            return routes[url.path]()
        self.send_json({"error": "not found"}, 404)

    def handle_choose(self):
        if state["busy"]:
            return self.send_json({"error": "Разбор уже идёт"}, 409)
        compress = self.read_json().get("compress") is not False
        source = choose_folder()
        if source is None:
            return self.send_json({"cancelled": True})
        return self.send_json({"ok": start_folder(source, compress=compress)})

    def handle_choose_files(self):
        if state["busy"]:
            return self.send_json({"error": "Разбор уже идёт"}, 409)
        compress = self.read_json().get("compress") is not False
        files = choose_files()
        if not files:
            return self.send_json({"cancelled": True})
        return self.send_json({"ok": start_folder(None, files=files, compress=compress)})

    def handle_upload(self, rel):
        length = int(self.headers.get("Content-Length") or 0)
        relative = safe_relative(rel)
        if relative is None or length <= 0 or length > MAX_UPLOAD or state["busy"]:
            self.rfile.read(min(length, MAX_UPLOAD))
            return self.send_json({"skipped": True})
        if state["upload"] is None:
            state["upload"] = runs_dir / f"upload-{datetime.now():%Y%m%d-%H%M%S}"
            state["upload"].mkdir(parents=True, exist_ok=True)
            state["upload"].chmod(0o700)
        target = state["upload"] / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        remaining = length
        with target.open("wb") as f:
            while remaining:
                chunk = self.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        self.send_json({"ok": True})

    def handle_start(self):
        source = state["upload"]
        if source is None:
            return self.send_json({"error": "В папке нет снимков"}, 400)
        state["upload"] = None
        return self.send_json({"ok": start_folder(source, copies=True)})

    def handle_decide(self):
        body = self.read_json()
        item_id, verdict = body.get("id"), body.get("verdict")
        if verdict not in ("keep", "reject", None) or not isinstance(item_id, str):
            return self.send_json({"error": "bad request"}, 400)
        with control_lock:
            if verdict is None:
                state["decisions"].pop(item_id, None)
            else:
                state["decisions"][item_id] = verdict
            out = state["out"]
            if out:
                temp = out / "control.tmp"
                temp.write_text(json.dumps(state["decisions"], ensure_ascii=False), encoding="utf-8")
                temp.replace(out / "control.json")
        publish("decision", {"id": item_id, "verdict": verdict})
        state["recheck"].set()
        self.send_json({"ok": True})

    def handle_run_resume(self):
        run_id = self.read_json().get("id")
        if state["busy"]:
            return self.send_json({"error": "Разбор уже идёт"}, 409)
        if run_id not in {r["id"] for r in open_runs()}:
            return self.send_json({"error": "Этот разбор уже не открыть"}, 404)
        if run_id.startswith("redo:"):
            return self.send_json({"ok": start_redo(run_id[5:], resume=True)})
        return self.send_json({"ok": start_folder(None, resume=run_id)})

    def handle_run_redo(self):
        reset = self.read_json().get("reset") is True
        if state["busy"]:
            return self.send_json({"error": "Разбор уже идёт"}, 409)
        out = latest_report_folder()
        if not out or not redo_ready(out.parent):
            return self.send_json({"error": "Сначала завершите прошлый разбор"}, 409)
        return self.send_json({"ok": start_redo(out.parent.name, reset)})

    def handle_run_dismiss(self):
        """Убирает разбор из списка. Файлы не трогаются, прогресс остаётся в папке прогона."""
        run_id = self.read_json().get("id")
        if state["busy"] or run_id not in {r["id"] for r in open_runs()}:
            return self.send_json({"error": "Сейчас убрать нельзя"}, 409)
        if run_id.startswith("redo:"):
            path = runs_dir / run_id[5:] / "redo.json"
            write_json_file(path, {**read_json_file(path, {}), "status": "dismissed"})
        else:
            session = load_session(runs_dir / run_id)
            session["status"] = "dismissed"
            save_session(runs_dir / run_id, session)
        reset_all()
        self.send_json({"ok": True})

    def handle_stop(self):
        if state["phase"] != "sort":
            return self.send_json({"error": "Сейчас нечего останавливать"}, 409)
        state["stop"].set()
        self.send_json({"ok": True})

    def handle_continue(self):
        state["resume"].set()
        self.send_json({"ok": True})

    def handle_restore(self):
        mover = state["mover"]
        done = state["phase"] == "done" and state["restorable"]
        if mover is None or not (done or state["phase"] in ("sort", "review")):
            return self.send_json({"error": "Сейчас вернуть нельзя"}, 409)
        if state["phase"] == "sort" and not state["stop"].is_set():
            return self.send_json({"error": "Сначала остановите разбор"}, 409)
        if state["videos"]:
            # Копии убираются до возврата: иначе они остались бы в новых папках.
            state["videos"].cancel(discard=True)
        back, left = mover.restore()
        state["restorable"] = False
        state["abandon"] = True
        state["resume"].set()
        state["confirm"].set()
        self.send_json({"ok": True, "back": back, "left": left})

    def handle_option(self):
        """Удалять ли скрины для чтения, текст которых сохранён в Markdown. По умолчанию нет."""
        body = self.read_json()
        out = state["out"]
        if not out:
            return self.send_json({"error": "Сейчас нечего настраивать"}, 409)
        options = read_options(out)
        options["delete_read_screens"] = bool(body.get("delete_read_screens"))
        (out / "options.json").write_text(json.dumps(options), encoding="utf-8")
        self.send_json({"ok": True})

    def handle_confirm(self):
        if state["phase"] != "review":
            return self.send_json({"error": "Сейчас подтверждать нечего"}, 409)
        state["confirm"].set()
        self.send_json({"ok": True})

    def handle_video_decide(self):
        body = self.read_json()
        ids, choice, queue_ = body.get("ids"), body.get("choice"), state["videos"]
        if choice not in ("new", "old", None) or not (ids is None or isinstance(ids, list)):
            return self.send_json({"error": "bad request"}, 400)
        if not queue_ or not queue_.decide(ids, choice):
            return self.send_json({"error": "Сейчас решать нечего"}, 409)
        self.send_json({"ok": True})

    def handle_video_recheck(self):
        """Сравнение уже заменённых видео с исходниками из выбранной папки."""
        if state["busy"]:
            return self.send_json({"error": "Разбор уже идёт"}, 409)
        folder = choose_folder("Выберите папку, куда вы перенесли оригиналы видео из Корзины")
        if folder is None:
            return self.send_json({"cancelled": True})
        try:
            originals = [p for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".")]
            copies = sorted_videos()
            # Если выбрана сама папка разбора, её видео не должны считаться своими же исходниками.
            pairs = video.match_originals(originals, [p for p in copies if p not in originals])
        except OSError as exc:
            return self.send_json({"error": f"Не удалось прочитать папку: {exc.strerror}"}, 409)
        if not pairs:
            return self.send_json({"error": "В этой папке не нашлось оригиналов 4K для уже сжатых видео"}, 404)
        if state["videos"]:
            state["videos"].cancel()
        state["videos"] = RecheckQueue(pairs, publish, trash_files)
        state["videos"].start()
        self.send_json({"ok": True, "found": len(pairs)})

    def handle_video_open(self):
        """Оба файла в QuickTime: на случай, если браузер видео не показывает, и для просмотра на весь экран."""
        item_id, queue_ = self.read_json().get("id"), state["videos"]
        files = [queue_.file(item_id, kind) for kind in ("original", "copy")] if queue_ and isinstance(item_id, int) else []
        if not files or not all(files):
            return self.send_json({"error": "Файл не найден"}, 404)
        subprocess.run(["open", "-a", "QuickTime Player", *map(str, files)])
        self.send_json({"ok": True})

    def handle_phone_start(self):
        body = self.read_json()
        compress = body.get("compress") is not False
        if not phone["connected"] or phone["catalog"] is None:
            offline = offline_phone() if not phone["connected"] else None
            if not offline:
                return self.send_json({"error": "Подключите и разблокируйте iPhone"}, 409)
            # Все фото уже на Mac: продолжаем по запомненному каталогу, видео без iPhone не скопировать.
            phone.update(uid=offline["uid"], name=offline["name"], snapshot=offline["files"])
            return self.send_json({"ok": start_phone(False, compress)})
        return self.send_json({"ok": start_phone(bool(body.get("video")), compress)})

    def handle_phone_finish(self):
        phone["finish"] = True
        phone["change"].set()
        state["resume"].set()
        self.send_json({"ok": True})

    def handle_records_stop(self):
        records = state["records"]
        child = records and records["child"]
        if not child or child.poll() is not None:
            return self.send_json({"error": "Записи сейчас не создаются"}, 409)
        records["stopped"] = True
        child.terminate()
        self.send_json({"ok": True})

    def handle_records_start(self):
        records = state["records"]
        if not records or (records["child"] and records["child"].poll() is None):
            return self.send_json({"error": "Нечего запускать"}, 409)
        body = self.read_json()
        ids = set(body["ids"]) if isinstance(body.get("ids"), list) else records.get("ids")
        threading.Thread(target=run_records, args=(records["out"], records["store"], ids), daemon=True).start()
        self.send_json({"ok": True})

    def handle_export(self):
        records = state["records"]
        if not records or not state["dest"]:
            return self.send_json({"error": "Сначала нужно завершить разбор"}, 409)
        mover = state["mover"]
        root, count = export_md.export(records["out"], state["dest"], mover.current if mover else {}, records["store"])
        subprocess.run(["open", str(root)])
        self.send_json({"ok": True, "count": count})

    def handle_reset(self):
        records = state["records"]
        if records and records["child"] and records["child"].poll() is None:
            records["stopped"] = True
            records["child"].terminate()
        if state["videos"] and state["videos"].confirmed:
            # Новый разбор вместо проверки видео: нерешённые остаются в исходном качестве.
            state["videos"].cancel()
        if state["busy"]:
            for _ in range(50):
                if not state["busy"]:
                    break
                time.sleep(0.1)
        if state["busy"]:
            return self.send_json({"error": "Разбор ещё идёт"}, 409)
        reset_all()
        self.send_json({"ok": True})

    def handle_reveal(self):
        last = None if state["dest"] else last_session()
        target = state["dest"] or (last and Path(last["dest"]))
        if target and target.exists():
            subprocess.run(["open", str(target)])
            return self.send_json({"ok": True})
        self.send_json({"error": "Папка не найдена"}, 404)

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        index, generation, synced = 0, state["generation"], False
        try:
            while generation == state["generation"]:
                with changed:
                    if index >= len(state["events"]) and synced:
                        changed.wait(timeout=15)
                    batch = state["events"][index:] if generation == state["generation"] else []
                index += len(batch)
                if not batch and synced:
                    self.wfile.write(b": keepalive\n\n")
                for kind, data in batch:
                    self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())
                if not synced:
                    # Всё, что было до открытия страницы, показывается сразу, без анимации.
                    self.wfile.write(b"event: synced\ndata: {}\n\n")
                    synced = True
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def stop_children():
    for child in state["children"]:
        if child.poll() is None:
            child.terminate()


atexit.register(stop_children)


def stop_videos():
    if state["videos"]:
        state["videos"].cancel()


# Выполняется раньше остановки процессов: копии, которые негде будет проверить, удаляются.
atexit.register(stop_videos)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if opt.out:
    threading.Thread(target=view_existing, args=(Path(opt.out),), daemon=True).start()
elif opt.files:
    if not start_folder(None, files=[Path(f).expanduser() for f in opt.files]):
        raise SystemExit("Не удалось запустить разбор")
elif opt.source:
    if not start_folder(Path(opt.source).expanduser()):
        raise SystemExit("Не удалось запустить разбор")
else:
    publish_idle()
if not opt.out and not opt.source and not opt.files:
    threading.Thread(target=bridge_loop, daemon=True).start()
server = ThreadingHTTPServer(("127.0.0.1", opt.port), Handler)
server.daemon_threads = True
url = f"http://127.0.0.1:{opt.port}/"
print(url, flush=True)
if not opt.no_open:
    webbrowser.open(url)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
