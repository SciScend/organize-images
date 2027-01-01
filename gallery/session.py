"""One run of the program: the open folders, how far opening them is, the open windows."""

from __future__ import annotations

import contextlib
import threading
import time
import traceback
from pathlib import Path

from . import autotag, backup, db, kinds, ocr, verify, words
from .duplicates import Finder
from .lang import joined, said, tr
from .models import Models
from .ranker import Ranker
from .undo import Undo


class Session:
    grace = 10     # seconds without a window before the program stops; a reload takes less
    handover = 20  # the same, after a second start promised to open a window here
    first = 60     # seconds in which the first window must come

    def __init__(self, db_path: Path, tagger=None, rescan: bool = True, log=lambda text: None):
        self.db_path = Path(db_path)
        self.tagger = tagger
        self.rescan = rescan        # False: --no-scan, a known folder opens as it is
        self.log = log
        self.folders: list[str] = []  # the open ones, none until some are chosen
        self.absent: list[dict] = []  # chosen together with them, but could not be opened: path, message
        self.opening: dict = {"state": "idle"}
        self.undo = Undo()
        self.finder = Finder(self.db_path, log)  # of files that are there twice; no reason to keep the program running
        self.models = tagger.models if tagger is not None else Models(self.db_path.parent / "models")
        self.ranker = Ranker(self.models)
        self.skipped: dict[str, int] = {}  # files the last scan did not take, by reason
        self.checked = {"n": 0, "message": ""}  # n grows when the check after show() found something new to see
        self.backup_error = ""      # why the copy at the start was not made, for the user
        self.scan_lock = threading.Lock()
        self.stop = lambda: None    # ends the program; set by whoever runs the server
        self.ended = threading.Event()  # set when the server stops, whatever the reason
        self._lock = threading.Lock()
        self._give_up = threading.Event()
        self._thread: threading.Thread | None = None
        self._windows = 0
        self._windows_lock = threading.Lock()
        self._seen_window = False
        self._quiet_since = time.monotonic()

    # ------------------------------------------------ choosing folders

    @property
    def scope(self) -> db.Folder:
        """The photos that the API works with: the open folders. Before any is open the page shows
        only the start screen, and a program that asks gets everything."""
        return self.folders or ""

    def choices(self, conn) -> dict:
        """What the start screen shows. `default` is what it has ticked: the folders chosen
        last, or the biggest one that exists when there are none or all of them are gone.
        `waiting` is how many photos of a closed folder are not recognised or read yet; the
        open ones are being worked on, and the status of that work tells how far it is."""
        folders = db.roots(conn)
        settings = db.get_settings(conn)
        for f in folders:
            f["waiting"] = 0 if f["path"] in self.folders else self._waiting(conn, settings, f["path"])
        last = db.last_folders(conn)
        there = [f for f in folders if f["exists"]]
        default = [f["path"] for f in folders if f["path"] in last]
        if not any(f["path"] in last for f in there):
            default = [max(there, key=lambda f: f["count"])["path"]] if there else []
        return {"open": self.folders, "absent": self.absent, "last": last, "default": default, "folders": folders}

    def _waiting(self, conn, settings: dict, folder: str) -> int:
        if self.tagger is None or not self.tagger.ok:
            return 0
        ids = {r["id"] for r in autotag.pending(conn, self.tagger.model_name, folder)} if settings["auto_enabled"] == "1" else set()
        if by := ocr.chosen(settings, self.models):
            ids |= {r["id"] for r in ocr.pending(conn, settings, folder=folder, by=by)}
        return len(ids)

    def show(self, conn, paths: list[str]) -> None:
        """Change which of the known folders are open. What is known about them is seen at
        once, and the files are checked for changes in the background; `checked` tells of them."""
        with self._lock:
            paths = list(dict.fromkeys(paths))
            known = {r["path"] for r in conn.execute("SELECT path FROM roots")}
            if not paths:
                raise ValueError(tr("Изберете папка"))
            for path in paths:
                if path not in known:
                    raise ValueError(tr("Папката вече не е в списъка: {path}", path=path))
                if path not in self.folders:
                    db.check_folder(path)
            self._cancel()
            absent = [a for a in self.absent if a["path"] not in paths]
            db.set_last_folders(conn, sorted({*paths, *(a["path"] for a in absent if a["path"] in known)}))
            self._show(paths, absent)
            if self.rescan:
                self._give_up = threading.Event()
                self._thread = threading.Thread(target=self._check, args=(self._give_up,), name="check", daemon=True)
                self._thread.start()

    def _check(self, give_up: threading.Event) -> None:
        conn = None
        try:
            self._lock_scan(give_up)
            try:
                conn = db.connect(self.db_path)
                stats = self._rescan(conn, give_up, careful=True)
            finally:
                self.scan_lock.release()
            self.skipped = stats["skipped"]
            new = any(stats[k] for k in ("added", "updated", "moved", "missing"))
            if new:
                self.finder.start(self.folders)
                if self.tagger is not None:
                    self.tagger.request(full=True)
            if new or stats["away"]:
                self.checked = {"n": self.checked["n"] + 1, "message": joined("\n", stats["away"])}
        except db.ScanStopped:
            pass
        except Exception:
            self.log(traceback.format_exc())
        finally:
            if conn is not None:
                conn.close()

    def open(self, paths: str | list[str]) -> None:
        """Start opening a folder, or several together. Returns at once; `opening` tells how far it is."""
        with self._lock:
            self._cancel()
            paths = [paths] if isinstance(paths, str) else list(dict.fromkeys(paths))
            name = (Path(paths[0]).name or paths[0]) if len(paths) == 1 else tr("{n} папка|{n} папки", n=len(paths))
            self.opening = {"state": "scanning", "paths": paths, "name": name, "done": 0, "total": None}
            self._give_up = threading.Event()
            self._thread = threading.Thread(target=self._open, args=(paths, self._give_up), name="open", daemon=True)
            self._thread.start()

    def cancel(self) -> None:
        """Give up opening, or put away the message why it failed."""
        with self._lock:
            self._cancel()

    def _cancel(self) -> None:
        self._give_up.set()
        if self._thread is not None:
            self._thread.join()
        self.opening = {"state": "idle"}

    def restore(self, name: str) -> None:
        """Go back to a safety copy. All background work stands still meanwhile."""
        if verify.running():
            raise ValueError(tr("Изчакайте да свърши проверката с Opus"))
        self.cancel()
        with self.scan_lock, (self.tagger.paused() if self.tagger is not None else contextlib.nullcontext()):
            self.finder.stop()
            conn = None
            try:
                backup.restore(self.db_path, name)
                self.undo.clear()
                conn = db.connect(self.db_path)
                known = {r["path"] for r in db.roots(conn)}
                self._show([f for f in self.folders if f in known],  # the others were added after the copy
                           [a for a in self.absent if a["path"] in known])
                self._rescan(conn)  # photos that came after the copy
            finally:
                if conn is not None:
                    conn.close()
                self.finder.start(self.folders)

    def scan_again(self, conn) -> dict:
        """Look for changes in the open folders. One that is not there now does not stop the
        others. `away` in the result are the reasons, in words for the user."""
        with self.scan_lock:
            if not self.folders:
                return {**db.scan_all(conn), "away": []}
            stats = self._rescan(conn)
        self.finder.start(self.folders)
        if len(stats["away"]) == len(self.folders):
            raise ValueError(joined("\n", stats["away"]))
        self.skipped = stats["skipped"]
        return stats

    def _rescan(self, conn, give_up: threading.Event | None = None, careful: bool = False) -> dict:
        """careful: nobody asked for it, so also a single folder without photos is left as it is."""
        give_up = give_up or threading.Event()  # a scan that the user asked for is not given up
        there, lost = [], {}
        for f in self.folders:
            try:
                db.check_folder(f)
                if careful or len(self.folders) > 1:
                    self._count(f, give_up)  # one without photos may be the place of an unplugged disk, as in _open
                there.append(f)
            except ValueError as e:
                lost[f] = said(e)
        return {**db.scan_folders(conn, there, stop=give_up, away=[*(a["path"] for a in self.absent), *lost]), "away": list(lost.values())}

    def forget(self, conn, path: str) -> None:
        """Take a folder off the list. The other open ones stay open; without any the
        start screen comes."""
        self.cancel()  # a check that goes on would bring its photos back
        db.remove_root(conn, path)
        if path in self.folders:
            self._show([f for f in self.folders if f != path], self.absent)
        else:
            self.absent = [a for a in self.absent if a["path"] != path]

    def _show(self, folders: list[str], absent: list[dict]) -> None:
        self.folders, self.absent = sorted(folders), absent if folders else []
        self.finder.start(self.folders)
        if self.tagger is not None:
            self.tagger.open_folders(self.folders)

    def _open(self, paths: list[str], give_up: threading.Event) -> None:
        conn = None
        added: list[str] = []
        absent: list[dict] = []
        try:
            conn = db.connect(self.db_path)
            known = {r["path"]: r["count"] for r in db.roots(conn)}
            there, new, total = [], [], {}
            for path in paths:
                try:
                    db.check_folder(path)
                    path = db.add_root(conn, path)
                    if path in there:  # the same one under two names
                        continue
                    if path not in known:
                        added.append(path)
                    if self.rescan or not known.get(path):
                        total[path] = self._count(path, give_up)
                        new.append(path)
                    there.append(path)
                except ValueError as e:
                    absent.append({"path": path, "message": said(e)})
            if new:
                self._scan(conn, new, total, [a["path"] for a in absent], give_up)
            if give_up.is_set():  # it came while the last photo was read
                raise db.ScanStopped
            for path in new:
                if not db.view_counts(conn, path)["all"]:
                    there.remove(path)
                    absent.append({"path": path, "message": tr("Снимките в тази папка не могат да се прочетат: {path}", path=path)})
            if not there:
                raise ValueError(joined("\n", (a["message"] for a in absent)))
            # a new folder that did not open is not remembered; a known one is, it may be on a disk that comes back
            for path in [p for p in added if p not in there]:
                self._forget(conn, [path])
            if self.tagger is None or not self.tagger.ok:
                kinds.classify(conn)  # nobody else will; the text that was read is enough for some
            words.fill(conn)  # so that the first search does not wait for it, for example after an update of the program
            db.set_last_folders(conn, sorted({*there, *(a["path"] for a in absent if a["path"] in known)}))
            self._show(there, absent)
            self.opening = {**self.opening, "state": "ready"}
        except db.ScanStopped:
            self._forget(conn, added)
        except Exception as e:
            self._forget(conn, added)
            if not isinstance(e, ValueError):
                self.log(traceback.format_exc())
            message = said(e) if isinstance(e, ValueError) else tr("Нещо се обърка: {why}", why=said(e))
            self.opening = {**self.opening, "state": "error", "message": message}
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _count(path: str, give_up: threading.Event) -> int:
        """Checked before a scan: an empty folder may be a disk that is not connected, and
        its photos must not be marked as deleted."""
        total = db.count_files(path, give_up)
        if not total:
            raise ValueError(tr("В тази папка няма снимки: {path}", path=path))
        return total

    def _lock_scan(self, give_up: threading.Event) -> None:
        while not self.scan_lock.acquire(timeout=.2):
            if give_up.is_set():
                raise db.ScanStopped

    def _scan(self, conn, paths: list[str], total: dict[str, int], away: list[str], give_up: threading.Event) -> None:
        self._lock_scan(give_up)
        try:
            self.opening = {**self.opening, "total": sum(total[p] for p in db.outermost(paths))}
            stats = db.scan_folders(conn, paths, lambda n: self.opening.update(done=n), every=50, stop=give_up, away=away)
            self.skipped = stats["skipped"]
        finally:
            self.scan_lock.release()

    def _forget(self, conn, added: list[str]) -> None:
        """New folders that did not open do not stay in the list."""
        for path in added:
            try:
                db.remove_root(conn, path)
            except Exception:
                self.log(traceback.format_exc())

    # ------------------------------------------------ open windows

    @property
    def busy(self) -> bool:
        return (self.opening["state"] == "scanning" or self.scan_lock.locked() or verify.running()
                or self.models.getting or (self.tagger is not None and self.tagger.busy))

    def window_opened(self) -> None:
        with self._windows_lock:
            self._windows += 1
            self._seen_window = True

    def window_closed(self) -> None:
        with self._windows_lock:
            self._windows -= 1
            self._quiet_since = time.monotonic()

    def expect_window(self) -> None:
        """A second start will open a window of this copy, so this is no time to stop."""
        self._quiet_since = max(self._quiet_since, time.monotonic() + self.handover - self.grace)

    def watch(self, stop, on_busy=lambda: None, on_no_window=lambda: None) -> None:
        """Call stop() when the last window has been closed for a while and no
        work is left. on_busy() is called once when work goes on without a window,
        on_no_window() when none came at all."""
        self._quiet_since = time.monotonic()
        told = False
        while not self.ended.wait(min(.5, self.grace / 4)):
            if self._windows:
                told = False
                continue
            quiet = time.monotonic() - self._quiet_since
            if not self._seen_window:
                if quiet >= self.first:
                    return on_no_window()
            elif quiet >= self.grace:
                if not self.busy:
                    return stop()
                if not told:
                    told = True
                    on_busy()
