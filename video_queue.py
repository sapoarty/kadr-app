"""Очередь сжатия видео. Копии делаются в фоне сразу после сортировки, пока человек проверяет фото.
Исходник заменяется только после того, как человек выбрал новую копию и подтвердил разбор."""
import shutil, subprocess, tempfile, threading
from pathlib import Path
import video

FINAL = ("replaced", "kept", "failed")


class VideoQueue:
    """Состояния видео: waiting → running → ready → replaced или kept; failed, если копию сделать не удалось."""

    def __init__(self, paths, publish, spawn, trash, done=lambda path: None, finished=lambda: None, keep_copies=False):
        """done вызывается после решения по видео, чтобы при повторном запуске не браться за него снова.
        keep_copies: непроверенные копии переживают отмену и пригодятся в следующий раз."""
        self.publish, self.spawn, self.trash, self.done, self.finished = publish, spawn, trash, done, finished
        self.keep_copies = keep_copies
        self.paths = [Path(p) for p in paths]
        self.items = []
        for n, path in enumerate(self.paths):
            found = video.info(path)
            self.items.append({"id": n, "name": path.name, "size": path.stat().st_size, "duration": round(found[1], 1) if found else 0,
                               "status": "waiting", "new_size": 0, "choice": None, "error": "", "thumb": False})
        self.lock = threading.RLock()
        self.confirmed = False
        self.halt = threading.Event()
        self.settled = threading.Event()
        self.child = None
        self.thumbs = {}
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.publish("videos", {"items": [dict(i) for i in self.items], "confirmed": False, "keep_copies": self.keep_copies})
        self.thread.start()

    def _changed(self, item):
        self.publish("video", dict(item))

    def _spawn(self, args, **kwargs):
        with self.lock:
            if self.halt.is_set():
                raise OSError("сжатие отменено")
            self.child = self.spawn(args, **kwargs)
            return self.child

    def _run(self):
        for item, path in zip(self.items, self.paths):
            if self.halt.is_set():
                return
            with self.lock:
                item["status"] = "running"
                self._changed(item)
            try:
                copy = video.make_copy(path, self._spawn)
                new_size = copy.stat().st_size if copy else 0
            except OSError:
                copy = None
            if self.halt.is_set():
                # Отмена пришла, пока копия дописывалась.
                if copy and not self.keep_copies:
                    copy.unlink(missing_ok=True)
                return
            if copy:
                self._thumbnail(item, copy)
            with self.lock:
                if copy:
                    item.update(status="ready", new_size=new_size)
                else:
                    item["status"] = "failed"
                self._changed(item)
                self._check()
        self.finished()

    def _thumbnail(self, item, copy):
        """Кадр для ленты в окне сравнения. Без него окно тоже работает."""
        with tempfile.TemporaryDirectory() as folder:
            try:
                subprocess.run(["/usr/bin/qlmanage", "-t", "-s", "240", "-o", folder, str(copy)], capture_output=True, timeout=10)
                picture = next(Path(folder).glob("*.png"), None)
                if picture:
                    self.thumbs[item["id"]] = picture.read_bytes()
                    item["thumb"] = True
            except (OSError, subprocess.SubprocessError):
                pass

    def file(self, item_id, kind):
        """Путь к исходнику или копии для окна сравнения. Только пока есть что сравнивать."""
        with self.lock:
            if not 0 <= item_id < len(self.items) or self.items[item_id]["status"] != "ready":
                return None
            path = self.paths[item_id]
            found = path if kind == "original" else video.ready_path(path)
            return found if found.is_file() else None

    def decide(self, ids, choice):
        """choice: new — заменить копией, old — оставить исходник, None — передумать.
        ids None: всем готовым, по которым решения ещё нет. До «Подтвердить» решение только запоминается."""
        with self.lock:
            if self.halt.is_set():
                return False
            chosen = [i for i in self.items if i["status"] == "ready" and (not i["choice"] if ids is None else i["id"] in ids)]
            for item in chosen:
                item.update(choice=choice, error="")
                if self.confirmed and choice:
                    self._apply(item)
                self._changed(item)
            self._check()
            return bool(chosen)

    def _apply(self, item):
        path = self.paths[item["id"]]
        try:
            if item["choice"] == "new":
                if video.replace(path, video.ready_path(path), self.trash) is None:
                    item.update(choice=None, error="Не получилось заменить: оба файла остались на месте")
                    return
                item["status"] = "replaced"
            else:
                video.ready_path(path).unlink(missing_ok=True)
                item["status"] = "kept"
        except OSError:
            item.update(choice=None, error="Не получилось заменить: проверьте, на месте ли файл")
            return
        self.done(path)

    def confirm(self):
        """Разбор подтверждён: запомненные решения выполняются, дальше они действуют сразу."""
        with self.lock:
            self.confirmed = True
            self.publish("videos_state", {"confirmed": True})
            for item in self.items:
                if item["status"] == "ready" and item["choice"]:
                    self._apply(item)
                    self._changed(item)
            self._check()

    def _check(self):
        if self.confirmed and not self.settled.is_set() and all(i["status"] in FINAL for i in self.items):
            self.settled.set()

    def totals(self):
        with self.lock:
            replaced = [i for i in self.items if i["status"] == "replaced"]
            return {"compressed": len(replaced), "saved": sum(i["size"] - i["new_size"] for i in replaced),
                    "kept": sum(i["status"] == "kept" for i in self.items), "compress_failed": sum(i["status"] == "failed" for i in self.items),
                    "pending": sum(i["status"] not in FINAL for i in self.items)}

    def cancel(self, discard=False):
        """Останавливает сжатие. Исходники не трогаются; копии удаляются, если их негде будет проверить."""
        with self.lock:
            if self.halt.is_set():
                return
            self.halt.set()
            if self.child and self.child.poll() is None:
                self.child.terminate()
        if self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(30)
        if discard or not self.keep_copies:
            for path in self.paths:
                video.ready_path(path).unlink(missing_ok=True)
        self.settled.set()


class RecheckQueue(VideoQueue):
    """Видео, заменённые копиями раньше без сравнения: исходники человек достал из Корзины в отдельную папку.
    Сжимать нечего, решения действуют сразу: принятая копия остаётся, иначе на место возвращается исходник."""

    def __init__(self, pairs, publish, trash):
        super().__init__([copy for _, copy in pairs], publish, None, trash)
        self.originals = [Path(original) for original, _ in pairs]
        for item, original in zip(self.items, self.originals):
            item.update(status="ready", size=original.stat().st_size, new_size=item["size"])
        self.confirmed = True

    def start(self):
        self.publish("videos", {"items": [dict(i) for i in self.items], "confirmed": True, "keep_copies": True, "recheck": True})
        self.thread.start()

    def _run(self):
        for item, path in zip(self.items, self.paths):
            if self.halt.is_set():
                return
            if item["status"] == "ready":
                self._thumbnail(item, path)
                with self.lock:
                    self._changed(item)

    def file(self, item_id, kind):
        with self.lock:
            if not 0 <= item_id < len(self.items) or self.items[item_id]["status"] != "ready":
                return None
            found = (self.originals if kind == "original" else self.paths)[item_id]
            return found if found.is_file() else None

    def _apply(self, item):
        original, copy = self.originals[item["id"]], self.paths[item["id"]]
        # Без обоих файлов ничего не трогаем: иначе можно убрать единственный оставшийся.
        if not original.is_file() or not copy.is_file():
            item.update(choice=None, error="Один из файлов пропал: ничего не менялось")
            return
        unused = original if item["choice"] == "new" else copy
        if self.trash([unused])[0] != 1:
            item.update(choice=None, error="Не получилось переместить в Корзину: оба файла остались на месте")
            return
        if item["choice"] == "new":
            item["status"] = "replaced"
            return
        try:
            shutil.move(str(original), str(copy))
            item["status"] = "kept"
        except OSError:
            item.update(status="failed", error=f"Копия в Корзине, а оригинал не перенёсся и лежит здесь: {original}")

    def cancel(self, discard=False):
        """Остановка ничего не удаляет: обе версии каждого нерешённого видео остаются где были."""
        self.halt.set()
        self.settled.set()
