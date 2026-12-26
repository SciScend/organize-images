"""One run of the program: the open folder, how far opening one is, the open windows."""

from __future__ import annotations

import contextlib
import threading
import time
import traceback
from pathlib import Path

from . import backup, db, kinds, verify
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
        self.folder = ""            # the open folder, "" until one is chosen
        self.opening: dict = {"state": "idle"}
        self.undo = Undo()
        self.skipped: dict[str, int] = {}  # files the last scan did not take, by reason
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

    # ------------------------------------------------ choosing a folder

    def choices(self, conn) -> dict:
        """What the start screen shows. `default` is the last folder, or the biggest
        one that exists when there is no last folder or it is gone."""
        folders = db.roots(conn)
        last = db.last_folder(conn)
        there = [f for f in folders if f["exists"]]
        default = next((f["path"] for f in there if f["path"] == last), None)
        if default is None and there:
            default = max(there, key=lambda f: f["count"])["path"]
        return {"open": self.folder, "last": last, "default": default or "", "folders": folders}

    def open(self, path: str) -> None:
        """Start opening a folder. Returns at once; `opening` tells how far it is."""
        with self._lock:
            self._cancel()
            name = Path(path).name or path
            self.opening = {"state": "scanning", "path": path, "name": name, "done": 0, "total": None}
            self._give_up = threading.Event()
            self._thread = threading.Thread(target=self._open, args=(path, self._give_up), name="open", daemon=True)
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
            raise ValueError("Изчакайте да свърши проверката с Opus")
        self.cancel()
        with self.scan_lock, (self.tagger.paused() if self.tagger is not None else contextlib.nullcontext()):
            backup.restore(self.db_path, name)
            self.undo.clear()
            conn = db.connect(self.db_path)
            try:
                if self.folder not in {r["path"] for r in db.roots(conn)}:
                    self.folder = ""  # it was added after the copy
                elif Path(self.folder).is_dir():
                    db.scan_root(conn, self.folder)  # photos that came after the copy
            finally:
                conn.close()

    def _open(self, path: str, give_up: threading.Event) -> None:
        conn = None
        added = ""
        try:
            conn = db.connect(self.db_path)
            db.check_folder(path)
            known = {r["path"]: r["count"] for r in db.roots(conn)}
            path = db.add_root(conn, path)
            added = path if path not in known else ""
            if self.rescan or not known.get(path):
                while not self.scan_lock.acquire(timeout=.2):
                    if give_up.is_set():
                        raise db.ScanStopped
                try:
                    self._scan(conn, path, give_up)
                finally:
                    self.scan_lock.release()
            if give_up.is_set():  # it came while the last photo was read
                raise db.ScanStopped
            if self.tagger is None or not self.tagger.ok:
                kinds.classify(conn)  # nobody else will; the text that was read is enough for some
            db.set_last_folder(conn, path)
            self.folder = path
            if self.tagger is not None:
                self.tagger.open_folder(path)
            self.opening = {**self.opening, "state": "ready", "path": path}
        except db.ScanStopped:
            self._forget(conn, added)
        except Exception as e:
            self._forget(conn, added)
            if not isinstance(e, ValueError):
                self.log(traceback.format_exc())
            message = str(e) if isinstance(e, ValueError) else f"Нещо се обърка: {e}"
            self.opening = {**self.opening, "state": "error", "message": message}
        finally:
            if conn is not None:
                conn.close()

    def _scan(self, conn, path: str, give_up: threading.Event) -> None:
        total = db.count_files(path, give_up)
        # checked first: an empty folder may be a disk that is not connected, and
        # its photos must not be marked as deleted
        if not total:
            raise ValueError(f"В тази папка няма снимки: {path}")
        self.opening = {**self.opening, "total": total}
        stats = db.scan_root(conn, path, lambda n: self.opening.update(done=n), every=50, stop=give_up)
        self.skipped = stats["skipped"]
        if not db.view_counts(conn, path)["all"]:
            raise ValueError(f"Снимките в тази папка не могат да се прочетат: {path}")

    def _forget(self, conn, added: str) -> None:
        """A new folder that did not open does not stay in the list."""
        if added:
            try:
                db.remove_root(conn, added)
            except Exception:
                self.log(traceback.format_exc())

    # ------------------------------------------------ open windows

    @property
    def busy(self) -> bool:
        return (self.opening["state"] == "scanning" or self.scan_lock.locked() or verify.running()
                or (self.tagger is not None and self.tagger.busy))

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
