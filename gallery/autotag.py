"""Automatic tagging. Every way to a tag has a source, the strongest first (PRIORITY):

file     Read by a model or by hand: the tags in the .md file of a document (see ocr.py). Such a document gets no tags
         from its looks, and from the text only what is almost certain.
text     What speaks for a tag of a document, a card or a screen, together (suggest.py): similar text, similar looks, the words
         of the tag in the text, images taken at the same time, the other pages. The score is the chance that it is right.
         Your rules "words in the text -> tag" (ocr.py) are here too, without a score.
folder   "…/Вила 2023/IMG_1.jpg" gets the tag "вила 2023".
auto     From the looks of a photo: SigLIP scores it against each description in the vocabulary ("бойлер" -> "a photo of an
         electric water heater ..."), and a tag you put on at least a few photos by hand is suggested for photos that look
         very similar to one of them.

Without the models of the search by meaning, or with the setting off, documents get tags as before: from rules, from a few
documents with similar text, and from folders. With by_kind_enabled off every image gets tags from every way.

Automatic tags are recomputed on every run, only the differences are written, they never override your own tags, and never
come back on an image you removed them from.
"""

from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import ai, db, kinds, meaning, ocr, suggest
from .lang import joined, said, tr

BATCH = 4  # one photo takes as long as in a larger group, and a search waits less

_SKIP_DIR = re.compile(
    r"^(dcim|sd ?card\d*|camera|camera ?roll|100andro|\d{3}apple|\d{3}media|pictures?|photos?|images?|img|"
    r"снимки|картинки|screenshots?|whatsapp.*|viber.*|telegram.*|downloads?|сваляния|backups?|"
    r"media|sent|private|misc|other|new folder|нова папка|untitled|exports?|.*cameraexport|"
    r"thumbnails?|\.thumbnails|originals?|edited)$",
    re.IGNORECASE,
)
_LEADING_DATE = re.compile(r"^[\d._\-\s]+(?=\D)")


# ---------------------------------------------------------------- embeddings

def pending(conn: sqlite3.Connection, model_name: str, folder: db.Folder = "") -> list[sqlite3.Row]:
    here, params = db.in_folder(folder)
    return conn.execute(
        "SELECT i.id, i.path, i.mtime, i.rotation FROM images i "
        "LEFT JOIN embeddings e ON e.image_id = i.id "
        f"WHERE i.missing = 0 AND {here} AND (e.image_id IS NULL OR e.model != ? OR e.mtime != i.mtime) "
        "ORDER BY i.id",
        (*params, model_name),
    ).fetchall()


def embed_pending(conn, model, progress=None, stop: threading.Event | None = None, folder: db.Folder = "", give_way=lambda: None) -> int:
    """Compute embeddings for new or changed photos. Returns how many were done.
    give_way: called before each group of photos; waits while somebody searches."""
    from .ai import to_blob

    rows = pending(conn, model.name, folder)
    done = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(rows), BATCH):
            give_way()
            if stop is not None and stop.is_set():
                break
            batch = rows[start:start + BATCH]
            images = list(pool.map(lambda r: _load(model, r), batch))
            ok = [(r, im) for r, im in zip(batch, images) if im is not None]
            vecs = model.embed_images([im for _, im in ok]) if ok else []
            blobs = {r["id"]: to_blob(v) for (r, _), v in zip(ok, vecs)}
            conn.executemany(
                "INSERT OR REPLACE INTO embeddings(image_id, model, mtime, vec) VALUES (?, ?, ?, ?)",
                # unreadable photos get an empty vector so they are not retried every run
                [(r["id"], model.name, r["mtime"], blobs.get(r["id"], b"")) for r in batch],
            )
            conn.commit()
            done += len(batch)
            if progress:
                progress(done, len(rows))
    return done


def _load(model, row):
    im = model.load_image(row["path"])
    return db.turn(im, row["rotation"]) if im is not None else None


def load_embeddings(conn, model_name: str) -> tuple[np.ndarray, np.ndarray]:
    from .ai import from_blob

    rows = conn.execute(
        "SELECT e.image_id, e.vec FROM embeddings e JOIN images i ON i.id = e.image_id "
        "WHERE i.missing = 0 AND e.model = ? AND length(e.vec) > 0 ORDER BY e.image_id",
        (model_name,),
    ).fetchall()
    if not rows:
        return np.zeros(0, dtype=np.int64), np.zeros((0, 0), dtype=np.float32)
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    return ids, np.stack([from_blob(r[1]) for r in rows])


def similar(conn, image_id: int, folder: db.Folder = "", kind: str = "", most: int = 60) -> list[int]:
    """The photos that look most like this one, the nearest first. Empty when the model has not seen it."""
    row = conn.execute("SELECT model FROM embeddings WHERE image_id = ? AND length(vec) > 0", (image_id,)).fetchone()
    ids, X = load_embeddings(conn, row[0]) if row else ([], None)
    if not len(ids) or image_id not in ids:
        return []
    here, params = db._shown(folder, kind)
    near = X @ X[int(np.flatnonzero(ids == image_id)[0])]
    near[~np.isin(ids, [r[0] for r in conn.execute(f"SELECT i.id FROM images i WHERE i.missing = 0 AND i.id != ? AND {here}", [image_id, *params])])] = -2
    return [int(ids[k]) for k in np.argsort(-near, kind="stable")[:most] if near[k] > -2]


# ---------------------------------------------------------------- tag sources

def vocab_tags(conn, model, ids, X, settings) -> dict[tuple[int, str], float]:
    entries = [v for v in db.vocab(conn) if v["enabled"]]
    if not entries or not len(ids):
        return {}
    T = model.embed_texts([v["prompt"] for v in entries])
    thr = float(settings["vocab_threshold"])
    k = int(settings["max_auto_tags"])
    out = {}
    for start in range(0, len(ids), 4096):
        P = model.probs(X[start:start + 4096], T)
        for r, row in enumerate(P):
            hits = np.flatnonzero(row >= thr)
            for j in hits[np.argsort(-row[hits])][:k]:
                out[(int(ids[start + r]), entries[j]["tag"])] = float(row[j])
    return out


def learned_tags(conn, ids, X, settings) -> dict[tuple[int, str], float]:
    """Suggest a hand-made tag for photos very similar to one already tagged."""
    if not len(ids):
        return {}
    min_n = int(settings["learn_min_examples"])
    sim_thr = float(settings["learn_similarity"])
    row_of = {int(i): r for r, i in enumerate(ids)}
    manual: dict[str, list[int]] = {}
    for image_id, tag in conn.execute(
        "SELECT it.image_id, t.name FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source = 'manual'"
    ):
        if image_id in row_of:
            manual.setdefault(tag, []).append(row_of[image_id])
    rejected: dict[str, list[int]] = {}
    for image_id, tag in conn.execute(
        "SELECT r.image_id, t.name FROM rejected r JOIN tags t ON t.id = r.tag_id"
    ):
        if image_id in row_of:
            rejected.setdefault(tag, []).append(row_of[image_id])

    def best_sim(rows: list[int]) -> np.ndarray:
        best = np.full(len(ids), -1.0, dtype=np.float32)
        for s in range(0, len(rows), 1024):
            best = np.maximum(best, (X @ X[rows[s:s + 1024]].T).max(axis=1))
        return best

    out = {}
    for tag, pos in manual.items():
        if len(pos) < min_n:
            continue
        sim = best_sim(pos)
        sim[pos] = -1.0  # already tagged
        if tag in rejected:
            # closer to a photo where you removed this tag -> don't suggest
            sim[sim <= best_sim(rejected[tag])] = -1.0
        for r in np.flatnonzero(sim >= sim_thr):
            out[(int(ids[r]), tag)] = float(sim[r])
    return out


def folder_tag_names(path: str, roots: list[str]) -> list[str]:
    # the outermost one: opening a subfolder on its own must not take tags from its photos
    root = min((r for r in roots if db.is_under(path, r)), key=len, default=None)
    if root is None:
        return []
    rel = Path(path).relative_to(root).parent.parts
    out = []
    for part in (Path(root).name, *rel):
        name = _LEADING_DATE.sub("", part).strip(" _-.")
        tag = db.normalize_tag(name.replace("_", " "))
        if not tag or len(tag) > 40 or len(tag) < 2 or _SKIP_DIR.match(tag) or not re.search(r"[^\W\d_]", tag):
            continue
        if tag not in out:
            out.append(tag)
    return out


def folder_tags(conn) -> dict[tuple[int, str], None]:
    roots = [r["path"] for r in db.roots(conn)]
    alias = dict(conn.execute("SELECT name, tag FROM tag_alias").fetchall())  # renamed and deleted tags
    out = {}
    for image_id, path in conn.execute("SELECT id, path FROM images WHERE missing = 0"):
        for tag in folder_tag_names(path, roots):
            if tag := alias.get(tag, tag):
                out[(image_id, tag)] = None
    return out


Found = dict[tuple[int, str], tuple[float | None, str | None]]  # (image, tag) -> (confidence, note)


# when two sources suggest the same tag for a photo, the earlier one is kept:
# who read the document knows best, then a rule or the text; a guess from the looks is the least
PRIORITY = ("file", "text", "folder", "auto")


def _replace(conn, source: str, pairs: Found) -> int:
    """Swap all tags of one automatic source for a fresh set. Only what is different is written.

    A tag that a lower-priority source already put on the photo is taken over,
    so the result does not depend on which source ran last time.
    """
    weaker = PRIORITY[PRIORITY.index(source) + 1:]
    tag_ids: dict[str, int] = {}
    with conn:
        now = {(r[0], r[1]): (r[2], r[3], r[4]) for r in conn.execute(
            "SELECT it.image_id, t.name, it.score, it.note, it.tag_id FROM image_tags it JOIN tags t ON t.id = it.tag_id WHERE it.source = ?", (source,))}
        conn.executemany("DELETE FROM image_tags WHERE image_id = ? AND tag_id = ?", [(i, now[i, t][2]) for i, t in now.keys() - pairs.keys()])
        fresh = {key: to for key, to in pairs.items() if key not in now or not _same(now[key], to)}
        for (_, tag) in fresh:
            if tag not in tag_ids:
                tag_ids[tag] = db._tag_id(conn, tag)
        conn.executemany(
            "INSERT INTO image_tags(image_id, tag_id, source, score, note) "
            "SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM rejected WHERE image_id = ? AND tag_id = ?) "
            "ON CONFLICT(image_id, tag_id) DO UPDATE SET source = excluded.source, score = excluded.score, "
            f"note = excluded.note WHERE image_tags.source IN ({','.join('?' * (1 + len(weaker)))})",
            [(i, tag_ids[t], source, s, n, i, tag_ids[t], source, *weaker) for (i, t), (s, n) in fresh.items()],
        )
    return len(pairs)


def _same(was: tuple, to: tuple[float | None, str | None]) -> bool:
    """Is there nothing to write? A chance that moves by less than one in a hundred looks the same on the page."""
    (a, note, *_), (b, other) = was, to
    return note == other and (a == b or a is not None and b is not None and abs(a - b) < 0.01)


def _note_split(conn, on: str) -> None:
    """When the different rules for documents begin, count the suggestions that go away,
    so that the page can tell."""
    before = conn.execute("SELECT value FROM settings WHERE key = 'by_kind_was'").fetchone()
    if before and before[0] == on or not conn.execute("SELECT 1 FROM images WHERE kind_by != '' LIMIT 1").fetchone():
        return
    n = conn.execute("SELECT COUNT(*) FROM image_tags it JOIN images i ON i.id = it.image_id "
                     "WHERE it.source = 'auto' AND i.kind = 'document'").fetchone()[0] if on == "1" else 0
    with conn:
        conn.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", [("by_kind_was", on), ("by_kind_dropped", str(n))])


def suggested_by(conn) -> str:
    """Which way has made the suggestions of the documents that are there now: suggest.VERSION, or "" for the older ways,
    whose percents promise more than they keep."""
    row = conn.execute("SELECT value FROM settings WHERE key = 'suggested_by'").fetchone()
    return row[0] if row else ""


def _document_tags(conn, settings: dict, models, look: str) -> Found | None:
    """What suggest.py says about the documents and the other images. None when it cannot be used: it needs the vectors of the search by meaning."""
    if not all(settings[key] == "1" for key in ("by_kind_enabled", "text_learn_enabled", "meaning_enabled")):
        return None
    try:
        return suggest.suggestions(conn, models, look, float(settings["suggest_chance"]))
    except Exception:  # a model that cannot be loaded must not leave the documents without tags
        logging.getLogger(__name__).exception("tags of the documents")
        return None


def retag(conn, model=None, models=None) -> dict:
    """Recompute automatic tags. Without a model only folder and text tags are refreshed.
    models: where the models are borrowed that a new name of a tag needs (models.py)."""
    settings = db.get_settings(conn)
    stats = {"folder": 0, "auto": 0, "text": 0, "file": 0}
    if model is not None:
        _note_split(conn, settings["by_kind_enabled"])
    # in PRIORITY order, so that a stronger source takes over the tags of a weaker one
    stats["file"] = _replace(conn, "file", ocr.file_tags(conn))
    read = ocr.tagged_by_model(conn)
    with conn:  # also without a model, when the suggestions from the looks are not computed again
        conn.executemany("DELETE FROM image_tags WHERE source = 'auto' AND image_id = ?", [(i,) for i in read])
    text = _document_tags(conn, settings, models, model.name if model is not None else models.look if models is not None else ai.DEFAULT_MODEL)
    by = "" if text is None else suggest.VERSION
    if text is None:
        text = ocr.learned_text_tags(conn, settings) if settings["text_learn_enabled"] == "1" else {}
    text.update(ocr.text_tags(conn))  # a rule is certain, so it wins
    if by != suggested_by(conn):
        with conn:  # until all are written, the page must not take the old percents for chances
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('suggested_by', '')")
    stats["text"] = _replace(conn, "text", text)
    if by != suggested_by(conn):
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('suggested_by', ?)", (by,))
    folders = folder_tags(conn) if settings["folder_enabled"] == "1" else {}
    stats["folder"] = _replace(conn, "folder", {k: (None, tr("от името на папката")) for k in folders})
    if model is not None:
        ids, X = load_embeddings(conn, model.name)
        if settings["by_kind_enabled"] == "1" and len(ids):
            # suggest.py has asked also how the other images look
            documents = [r[0] for r in conn.execute(f"SELECT id FROM images WHERE kind {"!= 'photo'" if by else "= 'document'"}")]
            keep = ~np.isin(ids, documents)
            ids, X = ids[keep], X[keep]
        auto: Found = {}
        if settings["auto_enabled"] == "1":
            # SigLIP's probabilities are not calibrated, so no confidence is shown for them
            auto = {k: (None, tr("разпознато от модела")) for k in vocab_tags(conn, model, ids, X, settings)}
        if settings["learn_enabled"] == "1":
            for key, sim in learned_tags(conn, ids, X, settings).items():
                auto[key] = (sim, tr("прилича на снимки, които сте тагнали така"))
        # pages look alike, so how a document looks says nothing next to what is written in it
        stats["auto"] = _replace(conn, "auto", {k: v for k, v in auto.items() if k[0] not in read})
    return stats


# ---------------------------------------------------------------- background worker

class AutoTagger:
    """Runs embedding + retagging in a background thread, one job at a time.

    New photos are recognised and read only in the open folders. The tags are then
    recomputed for all folders, from what is already known about them."""

    def __init__(self, db_path, cache_dir, model_name: str | None = None):
        from .ai import DEFAULT_MODEL, available
        from .models import Models

        self.db_path = db_path
        self.model_name = model_name or DEFAULT_MODEL
        self.models = Models(cache_dir, self.model_name)
        self.ok, why = available()
        self.status = {"state": "idle" if self.ok else "off", "done": 0, "total": 0,
                       "message": why, "updated": time.time()}
        self._wake = threading.Event()
        self._full = False
        self._due = 0.0
        self.folders: list[str] = []  # the open ones
        self._stop = threading.Event()
        self._interrupt = threading.Event()  # stop, or other folders were opened
        self._working = False
        self._turn = threading.Lock()  # held while working, and by whoever needs the worker to stand still
        self._thread = threading.Thread(target=self._loop, name="autotag", daemon=True)

    def start(self):
        if self.ok:
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._interrupt.set()
        self._wake.set()
        self.models.close()

    @property
    def busy(self) -> bool:
        """True while there is work that closing the program would cut off."""
        return self._thread.is_alive() and (self._working or self._wake.is_set())

    def open_folders(self, folders: list[str]):
        """Work on these folders from now on. The rest of the old ones waits until they are opened again."""
        if folders != self.folders:
            self.folders = folders
            self._interrupt.set()
        self.request(full=True)

    def request(self, full: bool = True, delay: float = 0.0):
        """full: embed new photos first; otherwise only recompute tags (after edits)."""
        self._full = self._full or full
        self._due = max(self._due, time.time() + delay)
        self._wake.set()

    @contextlib.contextmanager
    def paused(self, wait: float = 60):
        """No work while this lasts. Afterwards everything is looked at again."""
        self._interrupt.set()
        if not self._turn.acquire(timeout=wait):
            self.request(full=True)
            raise ValueError(tr("Снимките още се обработват. Опитайте пак след малко."))
        try:
            yield
        finally:
            self._turn.release()
            self.request(full=True)

    def _set(self, **kw):
        self.status.update(kw, updated=time.time())

    def _loop(self):
        from .ai import DOWNLOAD_SIZE, NoModel

        def look():
            """The model of the images, which is downloaded the first time."""
            if not self.models.loaded("look"):
                self._set(state="loading", done=0, total=0, message=tr("Зареждане на модела..."))
            return self.models.use("look", lambda size: self._set(
                state="loading", done=size, total=DOWNLOAD_SIZE,
                message=tr("Изтегляне на модела за разпознаване. Става само веднъж, после не трябва интернет.")))

        stopped = self._interrupt.is_set
        give_way = lambda: self.models.give_way(stopped)

        def prepare_texts(conn):
            """For the search by meaning. It is not needed for the tags, so when it fails they are made all the same."""
            on = lambda: db.get_settings(conn)["meaning_enabled"] == "1"
            if not on() or not self.models.searches or self.models.broken("text") or not (waiting := len(meaning.pending(conn))):
                return
            self._set(state="indexing", done=0, total=waiting, message=tr("Подготвяне на текстовете за търсене по смисъл..."))
            try:
                with self.models.use("text") as reader:
                    meaning.usual(conn, reader)
                    meaning.embed_texts(conn, reader, lambda d, t: self._set(done=d, total=t), lambda: stopped() or not on(), give_way)
            except Exception:
                logging.getLogger(__name__).exception("texts for the search by meaning")

        while not self._stop.is_set():
            self._wake.wait()
            while time.time() < self._due and not self._stop.is_set():
                time.sleep(0.2)
            self._turn.acquire()
            self._interrupt.clear()
            if self._stop.is_set():
                self._turn.release()
                return
            self._working = True
            self._wake.clear()
            full, self._full = self._full, False
            folder = self.folders
            conn = db.connect(self.db_path)
            try:
                settings, model = db.get_settings(conn), None
                if settings["auto_enabled"] == "1":
                    model = meaning.LookTexts(conn, self.model_name, look)  # the model itself is loaded only when it is needed
                    if full and (waiting := len(pending(conn, self.model_name, folder))):
                        with look() as eyes:
                            self._set(state="embedding", done=0, total=waiting, message=tr("Разпознаване на снимките…"))
                            embed_pending(conn, eyes, lambda d, t: self._set(done=d, total=t), self._interrupt, folder, give_way)
                if self._interrupt.is_set():
                    continue
                ocr.sync_files(conn)  # .md files written by Claude or by hand come first
                kinds.classify(conn, model)
                prepare_texts(conn)  # the reading may take an hour, and what has a text already can be found meanwhile
                if self._interrupt.is_set():
                    continue
                by = ocr.chosen(settings, self.models)
                if by and ocr.pending(conn, settings, 1, folder, by):
                    # after embedding: only now it is known which new photos are documents
                    self._set(state="ocr", done=0, total=ocr.count_pending(conn, settings, folder, by), message=tr("Разпознаване на текста..."))
                    ocr.run_pending(conn, lambda d, t: self._set(done=d, total=t), self._interrupt, folder, self.models, give_way)
                    if self._interrupt.is_set():
                        continue
                    kinds.classify(conn, model)  # the new text decides the ones the model was not sure about
                prepare_texts(conn)
                if self._interrupt.is_set():
                    continue
                self._set(state="tagging", message=tr("Поставяне на тагове…"))
                stats = retag(conn, model, self.models)
                if model is None:
                    self._set(state="disabled", message=tr("Разпознаването на снимките е изключено"))
                else:
                    self._set(state="ready", message=joined(", ", [tr("Готово: {n} автоматични тага", n=stats["auto"]),
                                                                       *([tr("{n} по текста", n=stats["text"])] if stats["text"] else []),
                                                                       *([tr("{n} от прочетени документи", n=stats["file"])] if stats["file"] else [])]))
            except NoModel as e:
                self._set(state="error", message=said(e))
            except Exception as e:  # keep the server alive; show the error in the UI
                self._set(state="error", message=tr("Грешка при автоматичното тагване: {why}", why=said(e)))
            finally:
                conn.close()
                self._working = False
                self._turn.release()
