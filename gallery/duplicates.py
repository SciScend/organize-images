"""Finding files with exactly the same content.

Two photos are copies when all their bytes are the same, whatever their names,
dates and folders. Only files of the same size are read, and only among the open
folders. What was read is kept in the table `content` together with the size and
the date of the file, so a file that did not change is never read again.

This works apart from the automatic tagging: it needs no model, also runs with
--no-auto, and stops at once when other folders are opened or the program ends.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
import traceback
from pathlib import Path

from . import db

PART = 1 << 20  # bytes read at once; between two parts the work can stop
SHOW_EVERY = 10  # seconds after which what was found so far is shown


def pending(conn: sqlite3.Connection, folder: db.Folder = "") -> list[sqlite3.Row]:
    """The photos to read: not read since they last changed, and another one has the same size."""
    here, params = db.in_folder(folder)
    return conn.execute(
        f"SELECT i.id, i.path, i.size, i.mtime FROM images i WHERE i.missing = 0 AND {here} "
        f"AND i.size IN (SELECT i.size FROM images i WHERE i.missing = 0 AND {here} GROUP BY i.size HAVING COUNT(*) > 1) "
        "AND NOT EXISTS (SELECT 1 FROM content c WHERE c.image_id = i.id AND c.size = i.size AND c.mtime = i.mtime) "
        "ORDER BY i.size, i.id",
        [*params, *params],
    ).fetchall()


def fingerprint(row: sqlite3.Row, stop: threading.Event) -> str | None:
    """Of the whole content. None when the file cannot be read, is not the one that was
    scanned, or the work was stopped: then nothing is known about it."""
    h = hashlib.sha256()
    try:
        with open(row["path"], "rb") as f:
            while part := f.read(PART):
                if stop.is_set():
                    return None
                h.update(part)
            st = os.fstat(f.fileno())
    except OSError:
        return None
    return h.hexdigest() if (st.st_size, st.st_mtime) == (row["size"], row["mtime"]) else None


def find(conn: sqlite3.Connection, folder: db.Folder, stop: threading.Event, progress=lambda done, total: None) -> None:
    rows = pending(conn, folder)
    progress(0, len(rows))
    for n, row in enumerate(rows, 1):
        found = fingerprint(row, stop)
        if stop.is_set():
            return
        if found:
            with conn:  # one at a time: nobody waits for the database while a file is read
                conn.execute("INSERT OR REPLACE INTO content(image_id, size, mtime, hash) "
                             "SELECT id, ?, ?, ? FROM images WHERE id = ?", (row["size"], row["mtime"], found, row["id"]))
        progress(n, len(rows))


class Finder:
    """Looks for copies in a thread of its own, for the folders that are open now."""

    def __init__(self, db_path: Path, log=lambda text: None):
        self.db_path = db_path
        self.log = log
        # `news` grows when there may be something new to show
        self.status = {"working": False, "done": 0, "total": 0, "news": 0}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self, folders: list[str]) -> None:
        with self._lock:
            self._end()
            if not folders:
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(folders, self._stop), name="duplicates", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._end()

    def _end(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(10)  # longer only when the disk does not answer; such a thread writes nothing more

    def _run(self, folders: list[str], stop: threading.Event) -> None:
        shown = time.monotonic()
        self.status.update(working=False, done=0, total=0)

        def progress(done: int, total: int) -> None:
            nonlocal shown
            self.status.update(working=done < total, done=done, total=total)
            if time.monotonic() - shown >= SHOW_EVERY:
                shown = time.monotonic()
                self.status["news"] += 1

        conn = None
        try:
            conn = db.connect(self.db_path)
            find(conn, folders, stop, progress)
        except Exception:
            self.log(traceback.format_exc())
        finally:
            if conn is not None:
                conn.close()
            self.status["working"] = False
            if self.status["done"]:
                self.status["news"] += 1
